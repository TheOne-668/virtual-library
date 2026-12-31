pub mod emby_sync;
pub mod mp_sync;
pub mod outbox;

use std::time::{Duration, Instant};

use chrono::Utc;
use tokio::sync::watch;
use tracing::{debug, info, warn};
use vl_connectors::emby::EmbyClient;
use vl_connectors::http::CircuitBreaker;
use vl_core::{AppConfig, VERSION};
use vl_db::repo::sync::{reap_stale_sync_runs, upsert_worker_heartbeat};
use vl_db::PgPool;
use vl_domain::SharedCache;

/// 媒体源探测元数据（仅从数据库短查询读出，释放连接后再外呼 HTTP）。
struct ProbeTarget {
    source_id: String,
    name: String,
    base_url: String,
    secret_ref: String,
    user_id: Option<String>,
    config_api_key: Option<String>,
    prev_health: String,
}

/// 读取 `VL_JOBS_SYNC_ENABLED`（默认 `true`；影子验证可设为 `false` 仅跑心跳与只读巡检）。
fn jobs_sync_enabled() -> bool {
    match std::env::var("VL_JOBS_SYNC_ENABLED") {
        Ok(v) => {
            let trimmed = v.trim().to_ascii_lowercase();
            if trimmed.is_empty() {
                true
            } else {
                !matches!(trimmed.as_str(), "0" | "false" | "no" | "off")
            }
        }
        Err(_) => true,
    }
}

/// 统一后台调度器（与 Web/Emby 共享同进程 `moka` 缓存，完全替代旧 `vl-worker` 核心同步职责）。
///
/// 核心保障：
/// 1. 启动即回收跨重启遗留的僵尸 `sync_runs` 与滞留 `sync_outbox`；
/// 2. 每 60s 写入 `worker_heartbeat`；
/// 3. 每 300s 短事务巡检所有启用 Emby 源（先读后释连接再外呼 HTTP，杜绝 `idle-in-transaction`）；
/// 4. `VL_JOBS_SYNC_ENABLED=true` 时按周期执行 MP 订阅同步、主 Emby 主动同步与 Outbox 消费；
/// 5. 任一同步更新数据后立即 `cache.invalidate_all()`（同进程毫秒生效）；
/// 6. 所有异常均结构化 `tracing::warn!`（脱敏），严禁打印任何 `api_key`/`token`/`password`。
pub async fn run_scheduler(
    pool: PgPool,
    cfg: AppConfig,
    cache: SharedCache,
    mut shutdown: watch::Receiver<bool>,
) {
    let sync_enabled = jobs_sync_enabled();
    info!(
        version = %VERSION,
        sync_enabled,
        sync_interval_hours = cfg.sync_interval_hours,
        mp_sync_interval_minutes = cfg.mp_sync_interval_minutes,
        "后台调度器启动"
    );

    // 1. 启动即回收跨重启遗留的僵尸 running 记录
    match reap_stale_sync_runs(&pool).await {
        Ok(n) if n > 0 => info!(reaped = n, "已回收僵尸 sync_runs 记录"),
        Ok(_) => info!("无僵尸 sync_runs 记录"),
        Err(e) => warn!(error = %e, "启动回收 sync_runs 失败"),
    }

    if sync_enabled {
        match outbox::reap_stale_processing_outbox(&pool).await {
            Ok(n) if n > 0 => info!(reaped = n, "已回收滞留 processing sync_outbox 记录"),
            Ok(_) => debug!("无滞留 sync_outbox 记录"),
            Err(e) => warn!(error = %e, "启动回收 sync_outbox 失败"),
        }
    }

    // 2. 启动即写一次心跳，便于健康检查第一时间感知 worker 在线
    if let Err(e) = upsert_worker_heartbeat(&pool, VERSION).await {
        warn!(error = %e, "启动写入 worker_heartbeat 失败");
    }

    // 共享 45s 熔断器与强制直连 Emby 探测客户端（C23）
    let breaker = CircuitBreaker::new();
    let emby_client = match EmbyClient::new(10, breaker) {
        Ok(c) => Some(c),
        Err(e) => {
            warn!(error = %e, "初始化后台 Emby 探测客户端失败，将跳过定时巡检");
            None
        }
    };

    let mut heartbeat = tokio::time::interval(Duration::from_secs(60));
    heartbeat.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
    // 跳过第 0 tick（启动已写过一次）
    heartbeat.tick().await;

    let mut probe_interval = tokio::time::interval_at(
        tokio::time::Instant::now() + Duration::from_secs(15),
        Duration::from_secs(300),
    );
    probe_interval.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);

    // Outbox 消费：每 120s 检查一次（启动等 45s 错峰）
    let mut outbox_interval = tokio::time::interval_at(
        tokio::time::Instant::now() + Duration::from_secs(45),
        Duration::from_secs(120),
    );
    outbox_interval.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);

    // MP 订阅同步：启动先等 90s 错峰，之后每 300s 检查是否到达 `mp_sync_interval_minutes` 周期
    let mut mp_check_interval = tokio::time::interval_at(
        tokio::time::Instant::now() + Duration::from_secs(90),
        Duration::from_secs(300),
    );
    mp_check_interval.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
    let mp_interval_secs = (cfg.mp_sync_interval_minutes.max(5) * 60) as i64;
    let mut last_mp_fail_at: Option<Instant> = None;

    // 主 Emby 主动同步：启动先等 120s 错峰，之后每 300s 检查 `sources.last_success_at` 避免重启立刻重刷
    let mut emby_sync_check_interval = tokio::time::interval_at(
        tokio::time::Instant::now() + Duration::from_secs(120),
        Duration::from_secs(300),
    );
    emby_sync_check_interval.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
    let emby_interval_secs = (cfg.sync_interval_hours.max(1) * 3600) as i64;
    let mut last_emby_fail_at: Option<Instant> = None;

    loop {
        tokio::select! {
            _ = heartbeat.tick() => {
                if let Err(e) = upsert_worker_heartbeat(&pool, VERSION).await {
                    warn!(error = %e, "写入 worker_heartbeat 失败");
                }
            }
            _ = probe_interval.tick() => {
                if let Some(ref client) = emby_client {
                    run_source_health_probe(&pool, &cfg, &cache, client).await;
                }
            }
            _ = outbox_interval.tick(), if sync_enabled => {
                if let Err(e) = outbox::drain_sync_outbox(&pool).await {
                    warn!(error = %e, "消费 sync_outbox 失败");
                }
            }
            _ = mp_check_interval.tick(), if sync_enabled => {
                if should_run_mp_sync(&pool, &cfg, mp_interval_secs, last_mp_fail_at).await {
                    let outcome = mp_sync::sync_mp_subscriptions(&pool, &cfg, "scheduled").await;
                    if outcome.ok {
                        last_mp_fail_at = None;
                        if outcome.updated {
                            cache.invalidate_all();
                            debug!("MP 订阅同步已更新数据，已失效同进程共享缓存");
                        }
                    } else {
                        last_mp_fail_at = Some(Instant::now());
                    }
                }
            }
            _ = emby_sync_check_interval.tick(), if sync_enabled => {
                if should_run_emby_sync(&pool, &cfg, emby_interval_secs, last_emby_fail_at).await {
                    let outcome = emby_sync::sync_primary_emby_source(&pool, &cfg, "scheduled").await;
                    if outcome.error.is_none() {
                        last_emby_fail_at = None;
                        if outcome.updated {
                            cache.invalidate_all();
                            debug!("主 Emby 同步已更新数据，已失效同进程共享缓存");
                        }
                    } else {
                        last_emby_fail_at = Some(Instant::now());
                    }
                }
            }
            changed = shutdown.changed() => {
                if changed.is_err() || *shutdown.borrow() {
                    info!("后台调度器收到优雅停机信号，退出");
                    break;
                }
            }
        }
    }
}

async fn should_run_mp_sync(
    pool: &PgPool,
    cfg: &AppConfig,
    interval_secs: i64,
    last_fail_at: Option<Instant>,
) -> bool {
    if cfg.mp_base_url.trim().is_empty() || cfg.mp_api_token.trim().is_empty() {
        return false;
    }
    // 失败后退避 10 分钟，避免频繁重试
    if let Some(fail_t) = last_fail_at {
        if fail_t.elapsed() < Duration::from_secs(600) {
            return false;
        }
    }
    match mp_sync::mp_sync_last_success_at(pool).await {
        Ok(Some(last_ok)) => {
            let elapsed = (Utc::now() - last_ok).num_seconds();
            elapsed >= interval_secs
        }
        Ok(None) => true,
        Err(e) => {
            warn!(error = %e, "检查 MP 上次成功同步时间失败，本轮跳过");
            false
        }
    }
}

async fn should_run_emby_sync(
    pool: &PgPool,
    cfg: &AppConfig,
    interval_secs: i64,
    last_fail_at: Option<Instant>,
) -> bool {
    // 失败后退避 10 分钟，不浪费整个 24h 周期
    if let Some(fail_t) = last_fail_at {
        if fail_t.elapsed() < Duration::from_secs(600) {
            return false;
        }
    }
    match emby_sync::primary_emby_last_success_at(pool, cfg).await {
        Ok(Some(last_ok)) => {
            let elapsed = (Utc::now() - last_ok).num_seconds();
            elapsed >= interval_secs
        }
        Ok(None) => true,
        Err(e) => {
            warn!(error = %e, "检查主 Emby 源上次成功同步时间失败，本轮跳过");
            false
        }
    }
}

/// 周期性短事务巡检（C22 铁律）：
/// - 第 1 步：单条短查询读取启用的 Emby 源清单，查询结束立即归还数据库连接；
/// - 第 2 步：无 DB 连接持有状态下逐源调用 `EmbyClient::probe_line`（无 `uid` 自动走 `/emby/System/Info`）；
/// - 第 3 步：逐源独立短 UPDATE 回写 `health_status` / `last_error` / `last_success_at`；
/// - 状态发生变化时立即失效同进程共享 `moka` 缓存。
async fn run_source_health_probe(
    pool: &PgPool,
    cfg: &AppConfig,
    cache: &SharedCache,
    client: &EmbyClient,
) {
    let rows: Result<Vec<(String, String, String, String, Option<String>, Option<String>, String)>, _> =
        vl_db::sqlx::query_as(
            "SELECT source_id::text, name, base_url, secret_ref, \
                    NULLIF(TRIM(COALESCE(config_json->>'user_id', '')), ''), \
                    NULLIF(TRIM(COALESCE(config_json->>'api_key', '')), ''), \
                    health_status \
             FROM sources \
             WHERE enabled = TRUE \
               AND kind IN ('emby', 'emby_provider', 'emby_favorites') \
             ORDER BY name ASC",
        )
        .fetch_all(pool)
        .await;

    let targets: Vec<ProbeTarget> = match rows {
        Ok(list) => list
            .into_iter()
            .map(
                |(source_id, name, base_url, secret_ref, user_id, config_api_key, prev_health)| {
                    ProbeTarget {
                        source_id,
                        name,
                        base_url,
                        secret_ref,
                        user_id,
                        config_api_key,
                        prev_health,
                    }
                },
            )
            .collect(),
        Err(e) => {
            warn!(error = %e, "巡检读取启用媒体源失败");
            return;
        }
    };
    // 此处 DB 查询已结束，连接已立即归还连接池

    if targets.is_empty() {
        debug!("无启用的 Emby 媒体源需要巡检");
        return;
    }

    let mut any_changed = false;
    for target in targets {
        let base_url = target.base_url.trim().trim_end_matches('/');
        if base_url.is_empty() {
            warn!(source = %target.name, "媒体源缺少 base_url，跳过探测");
            continue;
        }

        let token = match resolve_probe_token(cfg, base_url, &target.secret_ref, target.config_api_key.as_deref()) {
            Some(t) => t,
            None => {
                debug!(source = %target.name, secret_ref = %target.secret_ref, "未解析到探测凭据，跳过本次巡检");
                continue;
            }
        };

        let t0 = Instant::now();
        let probe_res = client
            .probe_line(base_url, &token, target.user_id.as_deref())
            .await;
        let latency_ms = t0.elapsed().as_millis() as i64;

        let (health_status, ok, last_error) = match probe_res {
            Ok(code) if (200..400).contains(&code) => {
                debug!(source = %target.name, status = code, latency_ms, "媒体源探测健康");
                ("ok", true, String::new())
            }
            Ok(code) => {
                let status = if code == 401 || code == 403 {
                    "auth_error"
                } else {
                    "unhealthy"
                };
                warn!(source = %target.name, status_code = code, latency_ms, "媒体源探测异常响应");
                (status, false, format!("HTTP {code}"))
            }
            Err(e) => {
                let msg = emby_sync::sanitize_error(&e.to_string());
                warn!(source = %target.name, error = %msg, latency_ms, "媒体源探测失败");
                ("unreachable", false, msg)
            }
        };

        if health_status != target.prev_health {
            any_changed = true;
            info!(
                source = %target.name,
                prev = %target.prev_health,
                next = %health_status,
                latency_ms,
                "媒体源健康状态变化"
            );
        }

        // 独立短 UPDATE 回写状态（不把 HTTP 耗时包进事务）
        let update_res = vl_db::sqlx::query(
            "UPDATE sources SET \
                health_status = $2, \
                last_error = $3, \
                last_success_at = CASE WHEN $4 THEN NOW() ELSE last_success_at END, \
                updated_at = NOW() \
             WHERE source_id = $1::uuid",
        )
        .bind(&target.source_id)
        .bind(health_status)
        .bind(&last_error)
        .bind(ok)
        .execute(pool)
        .await;

        if let Err(e) = update_res {
            warn!(source = %target.name, error = %e, "写回媒体源探测状态失败");
        }
    }

    if any_changed {
        cache.invalidate_all();
        debug!("媒体源状态变更，已失效同进程共享缓存");
    }
}

/// 仅从环境变量或运行时配置解析探测凭据，绝不记录/打印明文 token。
pub(crate) fn resolve_probe_token(
    cfg: &AppConfig,
    base_url: &str,
    secret_ref: &str,
    config_api_key: Option<&str>,
) -> Option<String> {
    let trimmed_ref = secret_ref.trim();
    if trimmed_ref == "env:EMBY_NEW_APIKEY"
        || (!cfg.emby_new_host.is_empty()
            && base_url.eq_ignore_ascii_case(cfg.emby_new_host.trim_end_matches('/')))
    {
        if !cfg.emby_new_apikey.is_empty() {
            return Some(cfg.emby_new_apikey.clone());
        }
    }
    if let Some(env_name) = trimmed_ref.strip_prefix("env:") {
        let env_name = env_name.trim();
        if !env_name.is_empty() {
            if let Ok(val) = std::env::var(env_name) {
                if !val.trim().is_empty() {
                    return Some(val.trim().to_string());
                }
            }
        }
    }
    config_api_key
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(ToOwned::to_owned)
}
