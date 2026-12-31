use std::collections::HashSet;
use std::time::Instant;

use chrono::{DateTime, NaiveDateTime, Utc};
use serde_json::{json, Value};
use tracing::{debug, info, warn};
use uuid::Uuid;
use vl_connectors::build_direct_client;
use vl_core::config::SOURCE_NAME_PRIMARY;
use vl_core::security::{redact_query_secrets, validate_upstream_url};
use vl_core::{AppConfig, VlError, VlResult};
use vl_db::repo::sync::{
    release_advisory_lock, try_acquire_advisory_lock, ADVISORY_LOCK_SYNC,
};
use vl_db::sqlx::{self, FromRow};
use vl_db::PgPool;

use crate::resolve_probe_token;

const PAGE_LIMIT: usize = 200;
const BATCH_SIZE: usize = 50;
const MAX_PAGES: usize = 500; // 安全上限：10 万条防止死循环分页
const MAX_ERROR_LEN: usize = 500;
const EMBY_FIELDS: &str =
    "ProviderIds,Overview,Genres,ProductionYear,CommunityRating,DateCreated,MediaSources,UserData";

/// 主动同步执行结果。
#[derive(Debug, Clone)]
pub struct EmbySyncOutcome {
    pub updated: bool,
    pub skipped: bool,
    pub counts: Value,
    pub error: Option<String>,
}

/// 主源元数据（短查询读取后立即释放 DB 连接）。
#[derive(Debug, FromRow)]
struct PrimarySourceRow {
    source_id: Uuid,
    name: String,
    base_url: String,
    secret_ref: String,
    user_id: Option<String>,
    config_api_key: Option<String>,
}

/// 匹配既有作品时的最小快照字段。
#[derive(Debug, FromRow)]
struct ExistingWorkRow {
    work_id: Uuid,
    tmdb_id: String,
    imdb_id: String,
    category_locked: bool,
    primary_category: String,
    classification_state: Option<String>,
    is_favorite: bool,
    is_played: bool,
    playback_position_ticks: Option<i64>,
    last_played_at: Option<DateTime<Utc>>,
    meta_json: Value,
    intake_tags: Value,
}

/// 解析后的单条 Emby 资源指标。
struct MediaMetrics {
    media_source_id: String,
    raw_path: String,
    file_name: String,
    container: String,
    size_bytes: i64,
    bitrate: i64,
    width: i32,
    height: i32,
    video_codec: String,
    dynamic_range: String,
    source_type: String,
    quality_summary: String,
}

/// 预处理后的 Emby 作品条目。
struct ParsedEmbyItem {
    emby_item_id: String,
    media_type: &'static str, // "movie" | "tv"
    title: String,
    original_title: String,
    sort_title: String,
    year: Option<i32>,
    overview: String,
    rating: Option<f64>,
    genres: Vec<String>,
    tmdb_id: String,
    imdb_id: String,
    date_created: Option<DateTime<Utc>>,
    user_favorite: bool,
    user_played: bool,
    user_ticks: i64,
    user_last_played: Option<DateTime<Utc>>,
    media: Option<MediaMetrics>,
}

/// 查询主 Emby 源最近一次成功同步时间，供启动错峰与周期判断使用。
pub async fn primary_emby_last_success_at(
    pool: &PgPool,
    cfg: &AppConfig,
) -> VlResult<Option<DateTime<Utc>>> {
    let row: Option<(Option<DateTime<Utc>>,)> = sqlx::query_as(
        "SELECT last_success_at \
         FROM sources \
         WHERE kind = 'emby' \
           AND enabled = TRUE \
           AND COALESCE(scan_enabled, TRUE) = TRUE \
           AND COALESCE(default_sync_domain, 'film') <> 'av' \
           AND COALESCE(role, 'owned_media') NOT IN ('provider_stream', 'integration') \
         ORDER BY is_default_base DESC, (name = $1) DESC, (base_url = $2) DESC, created_at ASC \
         LIMIT 1",
    )
    .bind(SOURCE_NAME_PRIMARY)
    .bind(cfg.emby_new_host.trim_end_matches('/'))
    .fetch_optional(pool)
    .await
    .map_err(|e| VlError::Db(format!("查询主 Emby 源 last_success_at 失败: {e}")))?;

    Ok(row.and_then(|(ts,)| ts))
}

/// 主 Emby 源短事务主动同步（严格遵循 C22 / 红线 2 / 红线 4 / C3 / C4）。
pub async fn sync_primary_emby_source(
    pool: &PgPool,
    cfg: &AppConfig,
    trigger: &str,
) -> EmbySyncOutcome {
    match sync_primary_emby_inner(pool, cfg, trigger).await {
        Ok(outcome) => outcome,
        Err(e) => {
            let safe_err = sanitize_error(&e.to_string());
            warn!(trigger, error = %safe_err, "Emby 主动同步异常退出");
            EmbySyncOutcome {
                updated: false,
                skipped: false,
                counts: json!({ "error": safe_err }),
                error: Some(safe_err),
            }
        }
    }
}

async fn sync_primary_emby_inner(
    pool: &PgPool,
    cfg: &AppConfig,
    trigger: &str,
) -> VlResult<EmbySyncOutcome> {
    let started = Instant::now();

    // 1. 短查询定位主源（不含 AV 域与供源池），立刻释放连接
    let source: Option<PrimarySourceRow> = sqlx::query_as(
        "SELECT source_id, name, base_url, secret_ref, \
                NULLIF(TRIM(COALESCE(config_json->>'user_id', '')), '') AS user_id, \
                NULLIF(TRIM(COALESCE(config_json->>'api_key', '')), '') AS config_api_key \
         FROM sources \
         WHERE kind = 'emby' \
           AND enabled = TRUE \
           AND COALESCE(scan_enabled, TRUE) = TRUE \
           AND COALESCE(default_sync_domain, 'film') <> 'av' \
           AND COALESCE(role, 'owned_media') NOT IN ('provider_stream', 'integration') \
         ORDER BY is_default_base DESC, (name = $1) DESC, (base_url = $2) DESC, created_at ASC \
         LIMIT 1",
    )
    .bind(SOURCE_NAME_PRIMARY)
    .bind(cfg.emby_new_host.trim_end_matches('/'))
    .fetch_optional(pool)
    .await
    .map_err(|e| VlError::Db(format!("读取主 Emby 源失败: {e}")))?;

    let Some(src) = source else {
        debug!("未找到启用的主 Emby 影视源，跳过主动同步");
        return Ok(EmbySyncOutcome {
            updated: false,
            skipped: true,
            counts: json!({ "reason": "no_primary_emby_source" }),
            error: None,
        });
    };

    let base_url = {
        let trimmed = src.base_url.trim().trim_end_matches('/');
        if trimmed.is_empty() {
            cfg.emby_new_host.trim().trim_end_matches('/').to_string()
        } else {
            trimmed.to_string()
        }
    };
    if base_url.is_empty() {
        warn!(source = %src.name, "主 Emby 源缺少 base_url，跳过主动同步");
        return Ok(EmbySyncOutcome {
            updated: false,
            skipped: true,
            counts: json!({ "reason": "missing_base_url" }),
            error: None,
        });
    }

    let Some(token) = resolve_probe_token(
        cfg,
        &base_url,
        &src.secret_ref,
        src.config_api_key.as_deref(),
    ) else {
        debug!(
            source = %src.name,
            secret_ref = %src.secret_ref,
            "未解析到主 Emby 源凭据，跳过主动同步"
        );
        return Ok(EmbySyncOutcome {
            updated: false,
            skipped: true,
            counts: json!({ "reason": "missing_token" }),
            error: None,
        });
    };

    // 2. 获取跨进程 PG advisory lock（autocommit 连接，绝不开启 idle-in-transaction）
    let Some(lock_conn) = try_acquire_advisory_lock(pool, ADVISORY_LOCK_SYNC).await? else {
        info!(source = %src.name, trigger, "已有同步任务持有全局锁，本次跳过");
        return Ok(EmbySyncOutcome {
            updated: false,
            skipped: true,
            counts: json!({ "reason": "advisory_lock_busy" }),
            error: None,
        });
    };

    // 始终确保结束时释放会话锁
    let result = run_locked_emby_sync(pool, &src, &base_url, &token, trigger, started).await;
    release_advisory_lock(lock_conn, ADVISORY_LOCK_SYNC).await;
    result
}

async fn run_locked_emby_sync(
    pool: &PgPool,
    src: &PrimarySourceRow,
    base_url: &str,
    token: &str,
    trigger: &str,
    started: Instant,
) -> VlResult<EmbySyncOutcome> {
    // 3. 短查询记录 sync_runs=running 及历史活跃条目基线（供总数骤降熔断）
    let run_id = Uuid::new_v4();
    let prev_count: i64 = sqlx::query_scalar(
        "SELECT COUNT(DISTINCT work_id)::bigint \
         FROM resource_versions \
         WHERE source_id = $1 AND availability = 'current' AND work_id IS NOT NULL",
    )
    .bind(src.source_id)
    .fetch_one(pool)
    .await
    .map_err(|e| VlError::Db(format!("统计主源历史作品基线失败: {e}")))?;

    sqlx::query(
        "INSERT INTO sync_runs \
            (run_id, source_id, trigger, dry_run, status, complete, started_at, counts, error) \
         VALUES ($1, $2, $3, FALSE, 'running', FALSE, NOW(), '{}'::jsonb, '')",
    )
    .bind(run_id)
    .bind(src.source_id)
    .bind(truncate_chars(trigger, 32))
    .execute(pool)
    .await
    .map_err(|e| VlError::Db(format!("创建 sync_runs 记录失败: {e}")))?;

    // 4. 【C22 关键】无任何 DB 连接持有，执行全部 HTTP 外呼拉取
    let fetch_res = fetch_emby_items(base_url, token, src.user_id.as_deref()).await;
    let (raw_items, total_record_count, user_id_used) = match fetch_res {
        Ok(v) => v,
        Err(err) => {
            let safe_err = sanitize_error(&err.to_string());
            let counts = json!({
                "source": src.name,
                "prev_count": prev_count,
                "received": 0,
                "seconds": round2(started.elapsed().as_secs_f64()),
            });
            finish_sync_run(pool, run_id, src.source_id, false, false, &counts, &safe_err).await;
            warn!(source = %src.name, trigger, error = %safe_err, "Emby 拉取失败，已中止（未改动数据库）");
            return Ok(EmbySyncOutcome {
                updated: false,
                skipped: false,
                counts,
                error: Some(safe_err),
            });
        }
    };

    // 5. 总数安全熔断：读空或骤降 >50% 绝不删库、绝不推进 stale
    let received = raw_items.len() as i64;
    if prev_count > 0 && received == 0 {
        let msg = format!("安全熔断：主源返回空列表（历史基线 {prev_count}），拒绝入库");
        let counts = json!({
            "source": src.name,
            "prev_count": prev_count,
            "received": received,
            "total_record_count": total_record_count,
            "fuse_triggered": true,
            "seconds": round2(started.elapsed().as_secs_f64()),
        });
        finish_sync_run(pool, run_id, src.source_id, false, false, &counts, &msg).await;
        warn!(source = %src.name, prev_count, received, "触发 Emby 总数空列表熔断");
        return Ok(EmbySyncOutcome {
            updated: false,
            skipped: false,
            counts,
            error: Some(msg),
        });
    }
    if prev_count >= 10 && received * 2 < prev_count {
        let msg = format!(
            "安全熔断：拉取数量骤降 >50%（本次 {received} / 历史基线 {prev_count}），拒绝改动数据库"
        );
        let counts = json!({
            "source": src.name,
            "prev_count": prev_count,
            "received": received,
            "total_record_count": total_record_count,
            "fuse_triggered": true,
            "seconds": round2(started.elapsed().as_secs_f64()),
        });
        finish_sync_run(pool, run_id, src.source_id, false, false, &counts, &msg).await;
        warn!(source = %src.name, prev_count, received, "触发 Emby 数量骤降 >50% 安全熔断");
        return Ok(EmbySyncOutcome {
            updated: false,
            skipped: false,
            counts,
            error: Some(msg),
        });
    }

    let complete_scan = total_record_count == 0 || received >= total_record_count;

    // 6. 短查询预加载活跃墓碑（C4 防复活）后立即释放连接
    let (dead_work_ids, dead_fingerprints) = load_active_tombstones(pool).await?;

    // 7. 纯内存解析所有条目
    let mut parsed_items: Vec<ParsedEmbyItem> = Vec::with_capacity(raw_items.len());
    for raw in &raw_items {
        if let Some(p) = parse_emby_item(raw) {
            parsed_items.push(p);
        }
    }

    // 8. 分小批（每 50 条）开启短事务 upsert 到 works + external_ids + resource_versions
    let mut works_created: i64 = 0;
    let mut works_updated: i64 = 0;
    let mut resources_upserted: i64 = 0;
    let mut tombstone_skipped: i64 = 0;
    let mut favorites_synced: i64 = 0;
    let mut played_synced: i64 = 0;
    let mut av_skipped: i64 = 0;
    let mut batch_errors: Vec<String> = Vec::new();

    for (batch_idx, chunk) in parsed_items.chunks(BATCH_SIZE).enumerate() {
        let mut tx = match pool.begin().await {
            Ok(t) => t,
            Err(e) => {
                let msg = sanitize_error(&format!("开启批次 {batch_idx} 短事务失败: {e}"));
                batch_errors.push(msg);
                break;
            }
        };

        let mut batch_failed = false;
        for item in chunk {
            match upsert_single_item(
                &mut tx,
                src.source_id,
                &src.name,
                item,
                &dead_work_ids,
                &dead_fingerprints,
            )
            .await
            {
                Ok(UpsertItemStats::Created { fav, played, rv }) => {
                    works_created += 1;
                    if fav {
                        favorites_synced += 1;
                    }
                    if played {
                        played_synced += 1;
                    }
                    if rv {
                        resources_upserted += 1;
                    }
                }
                Ok(UpsertItemStats::Updated { fav, played, rv }) => {
                    works_updated += 1;
                    if fav {
                        favorites_synced += 1;
                    }
                    if played {
                        played_synced += 1;
                    }
                    if rv {
                        resources_upserted += 1;
                    }
                }
                Ok(UpsertItemStats::TombstoneSkipped) => tombstone_skipped += 1,
                Ok(UpsertItemStats::AvAxisSkipped) => av_skipped += 1,
                Err(e) => {
                    let msg = sanitize_error(&format!(
                        "批次 {batch_idx} 条目 {} 落库失败: {e}",
                        item.emby_item_id
                    ));
                    warn!(source = %src.name, error = %msg, "Emby 单条短事务失败，回滚本批");
                    batch_errors.push(msg);
                    batch_failed = true;
                    break;
                }
            }
        }

        if batch_failed {
            let _ = tx.rollback().await;
            break;
        }
        if let Err(e) = tx.commit().await {
            let msg = sanitize_error(&format!("提交批次 {batch_idx} 短事务失败: {e}"));
            warn!(source = %src.name, error = %msg, "Emby 批次提交失败");
            batch_errors.push(msg);
            break;
        }
    }

    let ok = batch_errors.is_empty();
    let err_msg = if ok {
        String::new()
    } else {
        truncate_chars(&batch_errors.join("；"), MAX_ERROR_LEN)
    };
    let counts = json!({
        "source": src.name,
        "trigger": trigger,
        "user_id_present": !user_id_used.is_empty(),
        "prev_count": prev_count,
        "received": received,
        "parsed": parsed_items.len(),
        "total_record_count": total_record_count,
        "complete_scan": complete_scan,
        "works_created": works_created,
        "works_updated": works_updated,
        "resources_upserted": resources_upserted,
        "tombstone_skipped": tombstone_skipped,
        "av_axis_skipped": av_skipped,
        "favorites_synced": favorites_synced,
        "played_synced": played_synced,
        "seconds": round2(started.elapsed().as_secs_f64()),
    });

    finish_sync_run(
        pool,
        run_id,
        src.source_id,
        ok,
        ok && complete_scan,
        &counts,
        &err_msg,
    )
    .await;

    // 写入审计事件（短语句，失败仅告警不影响主流程）
    if let Err(e) = sqlx::query(
        "INSERT INTO audit_events (id, kind, actor, detail, created_at) \
         VALUES ($1, 'sync_emby', $2, $3, NOW())",
    )
    .bind(Uuid::new_v4())
    .bind(truncate_chars(trigger, 64))
    .bind(json!({
        "source": src.name,
        "ok": ok,
        "works_created": works_created,
        "works_updated": works_updated,
        "resources_upserted": resources_upserted,
        "tombstone_skipped": tombstone_skipped,
        "error": err_msg,
    }))
    .execute(pool)
    .await
    {
        warn!(source = %src.name, error = %e, "写入 sync_emby audit_events 失败");
    }

    if ok {
        info!(
            source = %src.name,
            trigger,
            works_created,
            works_updated,
            resources_upserted,
            tombstone_skipped,
            elapsed_secs = round2(started.elapsed().as_secs_f64()),
            "Emby 主源短事务主动同步完成"
        );
    }

    Ok(EmbySyncOutcome {
        updated: works_created > 0 || works_updated > 0 || resources_upserted > 0,
        skipped: false,
        counts,
        error: if ok { None } else { Some(err_msg) },
    })
}

/// 无 DB 连接外呼 Emby：先取管理员/首个用户 ID，再分页拉取全量 Movie/Series。
async fn fetch_emby_items(
    base_url: &str,
    token: &str,
    configured_uid: Option<&str>,
) -> VlResult<(Vec<Value>, i64, String)> {
    let client = build_direct_client(30)?;
    let base = base_url.trim_end_matches('/');

    // 1) 定位用户 ID（优先 config_json.user_id，否则查 /emby/Users）
    let uid = if let Some(u) = configured_uid.map(str::trim).filter(|s| !s.is_empty()) {
        u.to_string()
    } else {
        let users_url = format!("{base}/emby/Users");
        validate_upstream_url(&users_url).map_err(VlError::BadRequest)?;
        let resp = client
            .get(&users_url)
            .header("X-Emby-Token", token)
            .header("Accept", "application/json")
            .send()
            .await
            .map_err(|e| VlError::Upstream(format!("请求 /emby/Users 失败: {}", sanitize_reqwest_err(e))))?;
        let status = resp.status();
        if !status.is_success() {
            return Err(VlError::Upstream(format!("/emby/Users 返回 HTTP {status}")));
        }
        let users_json: Value = resp
            .json()
            .await
            .map_err(|e| VlError::Upstream(format!("解析 /emby/Users JSON 失败: {e}")))?;
        pick_primary_user_id(&users_json)
            .ok_or_else(|| VlError::Upstream("/emby/Users 未返回任何可用用户 ID".to_string()))?
    };

    // 2) 分页拉取 Movie,Series（固定 Limit=200）
    let mut all_items: Vec<Value> = Vec::new();
    let mut total_record_count: i64 = 0;
    let mut start_index: usize = 0;

    for _page in 0..MAX_PAGES {
        let page_url = format!(
            "{base}/emby/Users/{uid}/Items?IncludeItemTypes=Movie,Series&Recursive=true&Fields={EMBY_FIELDS}&Limit={PAGE_LIMIT}&StartIndex={start_index}"
        );
        validate_upstream_url(&page_url).map_err(VlError::BadRequest)?;
        let resp = client
            .get(&page_url)
            .header("X-Emby-Token", token)
            .header("Accept", "application/json")
            .send()
            .await
            .map_err(|e| {
                VlError::Upstream(format!(
                    "分页请求 /emby/Users/*/Items (StartIndex={start_index}) 失败: {}",
                    sanitize_reqwest_err(e)
                ))
            })?;
        let status = resp.status();
        if !status.is_success() {
            return Err(VlError::Upstream(format!(
                "分页拉取 Items (StartIndex={start_index}) 返回 HTTP {status}"
            )));
        }
        let body: Value = resp
            .json()
            .await
            .map_err(|e| VlError::Upstream(format!("解析 Items JSON 失败: {e}")))?;

        if let Some(trc) = body.get("TotalRecordCount").and_then(Value::as_i64) {
            if trc > total_record_count {
                total_record_count = trc;
            }
        }
        let items = match body.get("Items").and_then(Value::as_array) {
            Some(arr) => arr,
            None => {
                return Err(VlError::Upstream(
                    "Emby Items 接口返回缺少 Items 数组".to_string(),
                ));
            }
        };
        let page_len = items.len();
        if page_len == 0 {
            break;
        }
        all_items.extend(items.iter().cloned());
        start_index += page_len;
        if total_record_count > 0 && (start_index as i64) >= total_record_count {
            break;
        }
        if page_len < PAGE_LIMIT {
            break;
        }
    }

    Ok((all_items, total_record_count, uid))
}

fn pick_primary_user_id(users_json: &Value) -> Option<String> {
    let arr = users_json.as_array()?;
    let mut first_id: Option<String> = None;
    for u in arr {
        let Some(id) = u.get("Id").and_then(Value::as_str).map(str::trim) else {
            continue;
        };
        if id.is_empty() {
            continue;
        }
        if first_id.is_none() {
            first_id = Some(id.to_string());
        }
        let is_admin = u
            .get("Policy")
            .and_then(|p| p.get("IsAdministrator"))
            .and_then(Value::as_bool)
            .unwrap_or(false);
        if is_admin {
            return Some(id.to_string());
        }
    }
    first_id
}

async fn load_active_tombstones(pool: &PgPool) -> VlResult<(HashSet<Uuid>, HashSet<String>)> {
    let rows: Vec<(String, Option<Uuid>, Option<String>)> = sqlx::query_as(
        "SELECT scope, work_id, identity_fingerprint \
         FROM tombstones \
         WHERE active = TRUE AND scope IN ('work', 'fingerprint')",
    )
    .fetch_all(pool)
    .await
    .map_err(|e| VlError::Db(format!("加载活跃墓碑失败: {e}")))?;

    let mut dead_work_ids = HashSet::new();
    let mut dead_fingerprints = HashSet::new();
    for (scope, wid, fp) in rows {
        if scope == "work" {
            if let Some(id) = wid {
                dead_work_ids.insert(id);
            }
        }
        if let Some(s) = fp {
            let trimmed = s.trim();
            if !trimmed.is_empty() {
                dead_fingerprints.insert(trimmed.to_string());
            }
        }
    }
    Ok((dead_work_ids, dead_fingerprints))
}

enum UpsertItemStats {
    Created { fav: bool, played: bool, rv: bool },
    Updated { fav: bool, played: bool, rv: bool },
    TombstoneSkipped,
    AvAxisSkipped,
}

async fn upsert_single_item(
    tx: &mut sqlx::Transaction<'_, sqlx::Postgres>,
    source_id: Uuid,
    source_name: &str,
    item: &ParsedEmbyItem,
    dead_work_ids: &HashSet<Uuid>,
    dead_fingerprints: &HashSet<String>,
) -> VlResult<UpsertItemStats> {
    // 1) C4 指纹墓碑先验拦截（避免匹配前误建）
    let fps = identity_fingerprints(
        item.media_type,
        &item.title,
        item.year,
        &item.tmdb_id,
        &item.imdb_id,
    );
    if fps.iter().any(|fp| dead_fingerprints.contains(fp)) {
        return Ok(UpsertItemStats::TombstoneSkipped);
    }

    // 2) 红线 2：按 external_ids（tmdb 含别名 / imdb / emby）→ works.tmdb_id/imdb_id → emby_primary_item_id 匹配既有 work_id
    let existing = find_existing_work(tx, source_name, item).await?;

    if let Some(ref w) = existing {
        if dead_work_ids.contains(&w.work_id) {
            return Ok(UpsertItemStats::TombstoneSkipped);
        }
        // 严禁把 AV 独立域作品混进常规影视同步流程
        if w.classification_state.as_deref() == Some("av") || w.primary_category == "AV" {
            return Ok(UpsertItemStats::AvAxisSkipped);
        }
    }

    let (work_id, created, fav_synced, played_synced) = match existing {
        None => {
            // 新建作品前检查 uq_works_tmdb_type 冲突
            let safe_tmdb = if !item.tmdb_id.is_empty()
                && !tmdb_owner_exists(tx, &item.tmdb_id, item.media_type, None).await?
            {
                item.tmdb_id.as_str()
            } else {
                ""
            };
            let wid = Uuid::new_v4();
            let category = default_category(item.media_type, &item.genres);
            let identity_status = if !safe_tmdb.is_empty() {
                "confirmed"
            } else {
                "provisional"
            };
            let genres_json = json!(item.genres);
            let intake_tags_json = json!([source_name]);
            let best_quality = item
                .media
                .as_ref()
                .map(|m| m.quality_summary.as_str())
                .unwrap_or("");
            let meta_json = build_initial_meta_json(item);
            let ticks = if item.user_played { 0 } else { item.user_ticks.max(0) };
            let lp_src = if item.user_last_played.is_some() {
                "emby"
            } else {
                ""
            };

            sqlx::query(
                "INSERT INTO works ( \
                    work_id, media_type, canonical_title, original_title, sort_title, \
                    year, overview, poster_path, backdrop_path, rating, genres, origin_country, \
                    meta_json, tmdb_id, imdb_id, douban_id, identity_status, \
                    primary_category, category_source, category_locked, asset_status, best_quality, \
                    season_count, episode_count, intake_tags, emby_primary_item_id, \
                    is_favorite, is_played, playback_position_ticks, last_played_at, last_played_source, \
                    classification_state, review_status, classification_evidence, \
                    first_seen_at, last_seen_at, created_at, updated_at \
                 ) VALUES ( \
                    $1, $2, $3, $4, $5, \
                    $6, $7, '', '', $8, $9, '[]'::jsonb, \
                    $10, $11, $12, '', $13, \
                    $14, 'auto', FALSE, 'owned', $15, \
                    0, 0, $16, $17, \
                    $18, $19, $20, $21, $22, \
                    'normal', 'confirmed', '{}'::jsonb, \
                    NOW(), NOW(), NOW(), NOW() \
                 )",
            )
            .bind(wid)
            .bind(item.media_type)
            .bind(&item.title)
            .bind(&item.original_title)
            .bind(&item.sort_title)
            .bind(item.year)
            .bind(&item.overview)
            .bind(item.rating)
            .bind(&genres_json)
            .bind(&meta_json)
            .bind(safe_tmdb)
            .bind(&item.imdb_id)
            .bind(identity_status)
            .bind(category)
            .bind(truncate_chars(best_quality, 128))
            .bind(&intake_tags_json)
            .bind(truncate_chars(&item.emby_item_id, 128))
            .bind(item.user_favorite)
            .bind(item.user_played)
            .bind(ticks)
            .bind(item.user_last_played)
            .bind(lp_src)
            .execute(&mut **tx)
            .await
            .map_err(|e| VlError::Db(format!("插入 works 失败: {e}")))?;

            if item.user_favorite {
                let _ = sqlx::query(
                    "INSERT INTO favorites (work_id, note, created_at) \
                     VALUES ($1, '同步自源 Emby 收藏', NOW()) \
                     ON CONFLICT (work_id) DO NOTHING",
                )
                .bind(wid)
                .execute(&mut **tx)
                .await;
            }
            if item.user_played {
                let _ = sqlx::query(
                    "INSERT INTO watch_state (work_id, status, progress_seconds, updated_at) \
                     VALUES ($1, 'watched', 0, NOW()) \
                     ON CONFLICT (work_id) DO NOTHING",
                )
                .bind(wid)
                .execute(&mut **tx)
                .await;
            } else if ticks > 0 {
                let secs = (ticks / 10_000_000).clamp(0, i32::MAX as i64) as i32;
                let _ = sqlx::query(
                    "INSERT INTO watch_state (work_id, status, progress_seconds, updated_at) \
                     VALUES ($1, 'watching', $2, NOW()) \
                     ON CONFLICT (work_id) DO NOTHING",
                )
                .bind(wid)
                .bind(secs)
                .execute(&mut **tx)
                .await;
            }

            (wid, true, item.user_favorite, item.user_played)
        }
        Some(w) => {
            // 3) 检查人工抑制/锁定（红线 4 / C3）
            let (fav_suppressed, state_manual_locked) =
                load_work_suppression_flags(tx, w.work_id, &w.meta_json).await?;

            // 只在缺失时回填 tmdb_id（避免触发 uq_works_tmdb_type）
            let next_tmdb = if w.tmdb_id.is_empty()
                && !item.tmdb_id.is_empty()
                && !tmdb_owner_exists(tx, &item.tmdb_id, item.media_type, Some(w.work_id)).await?
            {
                item.tmdb_id.as_str()
            } else {
                ""
            };
            let next_imdb = if w.imdb_id.is_empty() && !item.imdb_id.is_empty() {
                item.imdb_id.as_str()
            } else {
                ""
            };

            // 仅在 category_locked = FALSE 且当前为未分类/其他时更新自动分类
            let update_category = !w.category_locked
                && matches!(w.primary_category.as_str(), "未分类" | "其他电影" | "其他剧集");
            let candidate_cat = default_category(item.media_type, &item.genres);
            let apply_new_cat = update_category
                && !matches!(candidate_cat, "未分类" | "其他电影" | "其他剧集");

            // 收藏抑制：若已抑制或锁定，或本地已收藏，绝不覆盖
            let add_fav = item.user_favorite && !w.is_favorite && !fav_suppressed && !state_manual_locked;
            // 已看/进度保护：人工锁定绝不覆盖；本地已看绝不退回未看
            let mark_played = item.user_played && !w.is_played && !state_manual_locked;
            let next_ticks = if state_manual_locked || w.is_played || item.user_played {
                None
            } else if item.user_ticks > w.playback_position_ticks.unwrap_or(0) {
                Some(item.user_ticks)
            } else {
                None
            };
            let next_lp = if state_manual_locked {
                None
            } else {
                match (item.user_last_played, w.last_played_at) {
                    (Some(remote), Some(local)) if remote > local => Some(remote),
                    (Some(remote), None) => Some(remote),
                    _ => None,
                }
            };

            let next_intake_tags = append_intake_tag(&w.intake_tags, source_name);
            let best_quality = item
                .media
                .as_ref()
                .map(|m| m.quality_summary.as_str())
                .unwrap_or("");
            let genres_json = if !item.genres.is_empty() {
                Some(json!(item.genres))
            } else {
                None
            };
            let date_created_patch = item.date_created.map(|d| d.to_rfc3339());

            sqlx::query(
                "UPDATE works SET \
                    last_seen_at = NOW(), \
                    updated_at = NOW(), \
                    asset_status = 'owned', \
                    year = COALESCE(year, $2), \
                    overview = CASE WHEN overview = '' AND $3 <> '' THEN $3 ELSE overview END, \
                    rating = COALESCE(rating, $4), \
                    genres = CASE WHEN jsonb_array_length(COALESCE(genres, '[]'::jsonb)) = 0 AND $5::jsonb IS NOT NULL THEN $5::jsonb ELSE genres END, \
                    tmdb_id = CASE WHEN tmdb_id = '' AND $6 <> '' THEN $6 ELSE tmdb_id END, \
                    identity_status = CASE WHEN tmdb_id = '' AND $6 <> '' THEN 'confirmed' ELSE identity_status END, \
                    imdb_id = CASE WHEN imdb_id = '' AND $7 <> '' THEN $7 ELSE imdb_id END, \
                    emby_primary_item_id = CASE WHEN emby_primary_item_id = '' AND $8 <> '' THEN $8 ELSE emby_primary_item_id END, \
                    best_quality = CASE WHEN $9 <> '' THEN $9 ELSE best_quality END, \
                    primary_category = CASE WHEN $10 AND category_locked = FALSE THEN $11 ELSE primary_category END, \
                    is_favorite = CASE WHEN $12 THEN TRUE ELSE is_favorite END, \
                    is_played = CASE WHEN $13 THEN TRUE ELSE is_played END, \
                    playback_position_ticks = COALESCE($14, playback_position_ticks), \
                    last_played_at = COALESCE($15, last_played_at), \
                    last_played_source = CASE WHEN $15 IS NOT NULL THEN 'emby' ELSE last_played_source END, \
                    intake_tags = $16, \
                    meta_json = CASE WHEN $17::text IS NOT NULL AND NOT (COALESCE(meta_json, '{}'::jsonb) ? 'date_created') \
                                     THEN jsonb_set(COALESCE(meta_json, '{}'::jsonb), '{date_created}', to_jsonb($17::text), TRUE) \
                                     ELSE meta_json END \
                 WHERE work_id = $1",
            )
            .bind(w.work_id)
            .bind(item.year)
            .bind(&item.overview)
            .bind(item.rating)
            .bind(genres_json)
            .bind(next_tmdb)
            .bind(next_imdb)
            .bind(truncate_chars(&item.emby_item_id, 128))
            .bind(truncate_chars(best_quality, 128))
            .bind(apply_new_cat)
            .bind(candidate_cat)
            .bind(add_fav)
            .bind(mark_played)
            .bind(next_ticks)
            .bind(next_lp)
            .bind(&next_intake_tags)
            .bind(date_created_patch)
            .execute(&mut **tx)
            .await
            .map_err(|e| VlError::Db(format!("更新 works 失败: {e}")))?;

            if add_fav {
                let _ = sqlx::query(
                    "INSERT INTO favorites (work_id, note, created_at) \
                     VALUES ($1, '同步自源 Emby 收藏', NOW()) \
                     ON CONFLICT (work_id) DO NOTHING",
                )
                .bind(w.work_id)
                .execute(&mut **tx)
                .await;
            }
            if mark_played {
                let _ = sqlx::query(
                    "INSERT INTO watch_state (work_id, status, progress_seconds, updated_at) \
                     VALUES ($1, 'watched', 0, NOW()) \
                     ON CONFLICT (work_id) DO UPDATE SET status = 'watched', progress_seconds = 0, updated_at = NOW()",
                )
                .bind(w.work_id)
                .execute(&mut **tx)
                .await;
            }

            (w.work_id, false, add_fav, mark_played)
        }
    };

    // 4) 幂等登记 external_ids（tmdb / imdb / emby）
    for (provider, scope, ext_val, source_key) in [
        ("tmdb", item.media_type, item.tmdb_id.as_str(), ""),
        ("imdb", item.media_type, item.imdb_id.as_str(), ""),
        ("emby", item.media_type, item.emby_item_id.as_str(), source_name),
    ] {
        if ext_val.is_empty() {
            continue;
        }
        sqlx::query(
            "INSERT INTO external_ids \
                (id, work_id, provider, provider_scope, external_id, source_key, is_primary, confidence, valid_from) \
             VALUES ($1, $2, $3, $4, $5, $6, TRUE, 1.0, NOW()) \
             ON CONFLICT (provider, provider_scope, external_id, source_key) DO NOTHING",
        )
        .bind(Uuid::new_v4())
        .bind(work_id)
        .bind(provider)
        .bind(scope)
        .bind(truncate_chars(ext_val, 128))
        .bind(truncate_chars(source_key, 128))
        .execute(&mut **tx)
        .await
        .map_err(|e| VlError::Db(format!("写入 external_ids({provider}) 失败: {e}")))?;
    }

    // 5) 幂等登记 resource_versions（Movie 及带 MediaSources 的条目）
    let mut rv_upserted = false;
    if let Some(ref m) = item.media {
        let high_bitrate = m.bitrate > 20_000_000;
        sqlx::query(
            "INSERT INTO resource_versions ( \
                resource_id, source_id, source_library_id, emby_item_id, emby_series_id, \
                media_source_id, work_id, path_hash, file_name, container, size_bytes, bitrate, \
                width, height, video_codec, dynamic_range, source_type, high_bitrate, \
                quality_signals, audio_summary, subtitle_summary, emby_date_created, \
                first_seen_at, last_seen_at, missing_streak, availability, provenance, \
                raw_hash, censor_edition, zh_sub_type \
             ) VALUES ( \
                $1, $2, NULL, $3, '', \
                $4, $5, \
                CASE WHEN $6 = '' THEN '' ELSE substr(encode(sha256(convert_to($6, 'UTF8')), 'hex'), 1, 32) END, \
                $7, $8, $9, $10, \
                $11, $12, $13, $14, $15, $16, \
                '{}'::jsonb, '{}'::jsonb, '{}'::jsonb, $17, \
                NOW(), NOW(), 0, 'current', 'emby_observed', \
                '', 'unknown', 'unknown' \
             ) \
             ON CONFLICT (source_id, emby_item_id, media_source_id) DO UPDATE SET \
                work_id = EXCLUDED.work_id, \
                path_hash = CASE WHEN EXCLUDED.path_hash <> '' THEN EXCLUDED.path_hash ELSE resource_versions.path_hash END, \
                file_name = CASE WHEN EXCLUDED.file_name <> '' THEN EXCLUDED.file_name ELSE resource_versions.file_name END, \
                container = CASE WHEN EXCLUDED.container <> '' THEN EXCLUDED.container ELSE resource_versions.container END, \
                size_bytes = CASE WHEN EXCLUDED.size_bytes > 0 THEN EXCLUDED.size_bytes ELSE resource_versions.size_bytes END, \
                bitrate = CASE WHEN EXCLUDED.bitrate > 0 THEN EXCLUDED.bitrate ELSE resource_versions.bitrate END, \
                width = CASE WHEN EXCLUDED.width > 0 THEN EXCLUDED.width ELSE resource_versions.width END, \
                height = CASE WHEN EXCLUDED.height > 0 THEN EXCLUDED.height ELSE resource_versions.height END, \
                video_codec = CASE WHEN EXCLUDED.video_codec <> '' THEN EXCLUDED.video_codec ELSE resource_versions.video_codec END, \
                dynamic_range = CASE WHEN EXCLUDED.dynamic_range <> '' THEN EXCLUDED.dynamic_range ELSE resource_versions.dynamic_range END, \
                source_type = CASE WHEN EXCLUDED.source_type <> '' THEN EXCLUDED.source_type ELSE resource_versions.source_type END, \
                high_bitrate = EXCLUDED.high_bitrate, \
                emby_date_created = COALESCE(EXCLUDED.emby_date_created, resource_versions.emby_date_created), \
                last_seen_at = NOW(), \
                missing_streak = 0, \
                availability = 'current'",
        )
        .bind(Uuid::new_v4())
        .bind(source_id)
        .bind(truncate_chars(&item.emby_item_id, 128))
        .bind(truncate_chars(&m.media_source_id, 256))
        .bind(work_id)
        .bind(&m.raw_path)
        .bind(truncate_chars(&m.file_name, 1024))
        .bind(truncate_chars(&m.container, 32))
        .bind(m.size_bytes)
        .bind(m.bitrate)
        .bind(m.width)
        .bind(m.height)
        .bind(truncate_chars(&m.video_codec, 32))
        .bind(truncate_chars(&m.dynamic_range, 32))
        .bind(truncate_chars(&m.source_type, 32))
        .bind(high_bitrate)
        .bind(item.date_created)
        .execute(&mut **tx)
        .await
        .map_err(|e| VlError::Db(format!("upsert resource_versions 失败: {e}")))?;
        rv_upserted = true;
    }

    if created {
        Ok(UpsertItemStats::Created {
            fav: fav_synced,
            played: played_synced,
            rv: rv_upserted,
        })
    } else {
        Ok(UpsertItemStats::Updated {
            fav: fav_synced,
            played: played_synced,
            rv: rv_upserted,
        })
    }
}

/// 按 redline 2 顺序匹配既有作品：tmdb(主表/别名) → imdb(主表/别名) → external_ids(emby) → emby_primary_item_id。
/// 所有命中都做官方 ID 冲突校验（两边都有且不同绝不误合并）。
async fn find_existing_work(
    tx: &mut sqlx::Transaction<'_, sqlx::Postgres>,
    source_name: &str,
    item: &ParsedEmbyItem,
) -> VlResult<Option<ExistingWorkRow>> {
    // 1) TMDB 主表
    if !item.tmdb_id.is_empty() {
        if let Some(w) = query_work_by_tmdb(tx, &item.tmdb_id, item.media_type).await? {
            return Ok(Some(w));
        }
        // 1b) TMDB 别名（external_ids.provider = 'tmdb'）
        if let Some(w) = query_work_by_external_id(tx, "tmdb", &item.tmdb_id, None, item.media_type).await? {
            if !has_id_conflict(&w, item) {
                return Ok(Some(w));
            }
        }
    }

    // 2) IMDb 主表 / external_ids
    if !item.imdb_id.is_empty() {
        if let Some(w) = query_work_by_imdb(tx, &item.imdb_id, item.media_type).await? {
            if !has_id_conflict(&w, item) {
                return Ok(Some(w));
            }
        }
        if let Some(w) = query_work_by_external_id(tx, "imdb", &item.imdb_id, None, item.media_type).await? {
            if !has_id_conflict(&w, item) {
                return Ok(Some(w));
            }
        }
    }

    // 3) Emby external_ids
    if !item.emby_item_id.is_empty() {
        if let Some(w) =
            query_work_by_external_id(tx, "emby", &item.emby_item_id, Some(source_name), item.media_type).await?
        {
            if !has_id_conflict(&w, item) {
                return Ok(Some(w));
            }
        }

        // 4) works.emby_primary_item_id
        let cand: Option<ExistingWorkRow> = sqlx::query_as(
            "SELECT work_id, tmdb_id, imdb_id, category_locked, primary_category, \
                    classification_state, is_favorite, is_played, playback_position_ticks, \
                    last_played_at, meta_json, intake_tags \
             FROM works \
             WHERE emby_primary_item_id = $1 \
               AND media_type = $2 \
               AND merged_into_work_id IS NULL \
             LIMIT 1",
        )
        .bind(&item.emby_item_id)
        .bind(item.media_type)
        .fetch_optional(&mut **tx)
        .await
        .map_err(|e| VlError::Db(format!("按 emby_primary_item_id 查找作品失败: {e}")))?;

        if let Some(w) = cand {
            if !has_id_conflict(&w, item) {
                return Ok(Some(w));
            }
        }
    }

    Ok(None)
}

async fn query_work_by_tmdb(
    tx: &mut sqlx::Transaction<'_, sqlx::Postgres>,
    tmdb_id: &str,
    media_type: &str,
) -> VlResult<Option<ExistingWorkRow>> {
    sqlx::query_as(
        "SELECT work_id, tmdb_id, imdb_id, category_locked, primary_category, \
                classification_state, is_favorite, is_played, playback_position_ticks, \
                last_played_at, meta_json, intake_tags \
         FROM works \
         WHERE tmdb_id = $1 AND media_type = $2 AND merged_into_work_id IS NULL \
         LIMIT 1",
    )
    .bind(tmdb_id)
    .bind(media_type)
    .fetch_optional(&mut **tx)
    .await
    .map_err(|e| VlError::Db(format!("按 tmdb_id 查找作品失败: {e}")))
}

async fn query_work_by_imdb(
    tx: &mut sqlx::Transaction<'_, sqlx::Postgres>,
    imdb_id: &str,
    media_type: &str,
) -> VlResult<Option<ExistingWorkRow>> {
    sqlx::query_as(
        "SELECT work_id, tmdb_id, imdb_id, category_locked, primary_category, \
                classification_state, is_favorite, is_played, playback_position_ticks, \
                last_played_at, meta_json, intake_tags \
         FROM works \
         WHERE LOWER(imdb_id) = LOWER($1) AND media_type = $2 AND merged_into_work_id IS NULL \
         LIMIT 1",
    )
    .bind(imdb_id)
    .bind(media_type)
    .fetch_optional(&mut **tx)
    .await
    .map_err(|e| VlError::Db(format!("按 imdb_id 查找作品失败: {e}")))
}

async fn query_work_by_external_id(
    tx: &mut sqlx::Transaction<'_, sqlx::Postgres>,
    provider: &str,
    external_id: &str,
    source_key: Option<&str>,
    media_type: &str,
) -> VlResult<Option<ExistingWorkRow>> {
    let row = match source_key {
        Some(sk) => {
            sqlx::query_as(
                "SELECT w.work_id, w.tmdb_id, w.imdb_id, w.category_locked, w.primary_category, \
                        w.classification_state, w.is_favorite, w.is_played, w.playback_position_ticks, \
                        w.last_played_at, w.meta_json, w.intake_tags \
                 FROM external_ids e \
                 JOIN works w ON w.work_id = e.work_id \
                 WHERE e.provider = $1 AND e.external_id = $2 AND e.source_key = $3 \
                   AND w.media_type = $4 AND w.merged_into_work_id IS NULL \
                 ORDER BY e.is_primary DESC \
                 LIMIT 1",
            )
            .bind(provider)
            .bind(external_id)
            .bind(sk)
            .bind(media_type)
            .fetch_optional(&mut **tx)
            .await
        }
        None => {
            sqlx::query_as(
                "SELECT w.work_id, w.tmdb_id, w.imdb_id, w.category_locked, w.primary_category, \
                        w.classification_state, w.is_favorite, w.is_played, w.playback_position_ticks, \
                        w.last_played_at, w.meta_json, w.intake_tags \
                 FROM external_ids e \
                 JOIN works w ON w.work_id = e.work_id \
                 WHERE e.provider = $1 AND e.external_id = $2 \
                   AND w.media_type = $3 AND w.merged_into_work_id IS NULL \
                 ORDER BY e.is_primary DESC \
                 LIMIT 1",
            )
            .bind(provider)
            .bind(external_id)
            .bind(media_type)
            .fetch_optional(&mut **tx)
            .await
        }
    };
    row.map_err(|e| VlError::Db(format!("按 external_ids({provider}) 查找作品失败: {e}")))
}

async fn tmdb_owner_exists(
    tx: &mut sqlx::Transaction<'_, sqlx::Postgres>,
    tmdb_id: &str,
    media_type: &str,
    exclude_work_id: Option<Uuid>,
) -> VlResult<bool> {
    let exists: Option<(i32,)> = match exclude_work_id {
        Some(ex) => {
            sqlx::query_as(
                "SELECT 1 FROM works \
                 WHERE tmdb_id = $1 AND media_type = $2 \
                   AND merged_into_work_id IS NULL AND work_id <> $3 \
                 LIMIT 1",
            )
            .bind(tmdb_id)
            .bind(media_type)
            .bind(ex)
            .fetch_optional(&mut **tx)
            .await
        }
        None => {
            sqlx::query_as(
                "SELECT 1 FROM works \
                 WHERE tmdb_id = $1 AND media_type = $2 \
                   AND merged_into_work_id IS NULL \
                 LIMIT 1",
            )
            .bind(tmdb_id)
            .bind(media_type)
            .fetch_optional(&mut **tx)
            .await
        }
    }
    .map_err(|e| VlError::Db(format!("检查 uq_works_tmdb_type 冲突失败: {e}")))?;
    Ok(exists.is_some())
}

async fn load_work_suppression_flags(
    tx: &mut sqlx::Transaction<'_, sqlx::Postgres>,
    work_id: Uuid,
    meta_json: &Value,
) -> VlResult<(bool, bool)> {
    let meta_optout = meta_json
        .get("rating_fav_optout")
        .and_then(Value::as_bool)
        .unwrap_or(false);

    let (fs_hit, uws_fav_suppressed, uws_locked): (bool, bool, bool) = sqlx::query_as(
        "SELECT \
            EXISTS (SELECT 1 FROM favorite_suppressions WHERE work_id = $1), \
            EXISTS (SELECT 1 FROM user_work_state WHERE work_id = $1 AND favorite_suppressed = TRUE), \
            EXISTS (SELECT 1 FROM user_work_state WHERE work_id = $1 AND manual_locked = TRUE)",
    )
    .bind(work_id)
    .fetch_one(&mut **tx)
    .await
    .map_err(|e| VlError::Db(format!("查询收藏抑制/手动锁状态失败: {e}")))?;

    Ok((meta_optout || fs_hit || uws_fav_suppressed, uws_locked))
}

async fn finish_sync_run(
    pool: &PgPool,
    run_id: Uuid,
    source_id: Uuid,
    ok: bool,
    complete: bool,
    counts: &Value,
    error: &str,
) {
    let status = if ok { "succeeded" } else { "failed" };
    let safe_err = sanitize_error(error);

    if let Err(e) = sqlx::query(
        "UPDATE sync_runs SET \
            status = $2, \
            complete = $3, \
            finished_at = NOW(), \
            counts = $4, \
            error = $5 \
         WHERE run_id = $1",
    )
    .bind(run_id)
    .bind(status)
    .bind(complete)
    .bind(counts)
    .bind(&safe_err)
    .execute(pool)
    .await
    {
        warn!(%run_id, error = %e, "更新 sync_runs 终态失败");
    }

    let health = if ok { "ok" } else { "error" };
    if let Err(e) = sqlx::query(
        "UPDATE sources SET \
            health_status = $2, \
            last_error = $3, \
            last_success_at = CASE WHEN $4 THEN NOW() ELSE last_success_at END, \
            updated_at = NOW() \
         WHERE source_id = $1",
    )
    .bind(source_id)
    .bind(health)
    .bind(&safe_err)
    .bind(ok)
    .execute(pool)
    .await
    {
        warn!(%source_id, error = %e, "更新 sources 同步状态失败");
    }
}

fn has_id_conflict(existing: &ExistingWorkRow, incoming: &ParsedEmbyItem) -> bool {
    if !incoming.tmdb_id.is_empty()
        && !existing.tmdb_id.is_empty()
        && existing.tmdb_id.trim() != incoming.tmdb_id.trim()
    {
        return true;
    }
    if !incoming.imdb_id.is_empty()
        && !existing.imdb_id.is_empty()
        && !existing
            .imdb_id
            .trim()
            .eq_ignore_ascii_case(incoming.imdb_id.trim())
    {
        return true;
    }
    false
}

fn parse_emby_item(raw: &Value) -> Option<ParsedEmbyItem> {
    let emby_item_id = raw.get("Id").and_then(Value::as_str)?.trim().to_string();
    if emby_item_id.is_empty() {
        return None;
    }
    let item_type = raw.get("Type").and_then(Value::as_str).unwrap_or("");
    let media_type = match item_type {
        "Movie" => "movie",
        "Series" => "tv",
        _ => return None,
    };

    let title_raw = raw
        .get("Name")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    let title = if title_raw.is_empty() {
        "未命名".to_string()
    } else {
        truncate_chars(title_raw, 512)
    };
    let orig_raw = raw
        .get("OriginalTitle")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    let original_title = if orig_raw.is_empty() {
        title.clone()
    } else {
        truncate_chars(orig_raw, 512)
    };
    let sort_title = truncate_chars(&title.to_lowercase(), 512);

    let year = raw
        .get("ProductionYear")
        .and_then(Value::as_i64)
        .and_then(|y| i32::try_from(y).ok())
        .filter(|&y| (1880..=2100).contains(&y))
        .or_else(|| {
            raw.get("PremiereDate")
                .and_then(Value::as_str)
                .and_then(|s| s.get(0..4))
                .and_then(|y| y.parse::<i32>().ok())
                .filter(|&y| (1880..=2100).contains(&y))
        });

    let overview = raw
        .get("Overview")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();

    let rating = raw.get("CommunityRating").and_then(Value::as_f64);

    let genres = raw
        .get("Genres")
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(ToOwned::to_owned)
                .collect::<Vec<_>>()
        })
        .unwrap_or_default();

    let pids = raw.get("ProviderIds").and_then(Value::as_object);
    let tmdb_id = norm_provider_id(pids, "tmdb");
    let imdb_id = norm_provider_id(pids, "imdb");
    let date_created = raw
        .get("DateCreated")
        .and_then(Value::as_str)
        .and_then(parse_iso_dt);

    let ud = raw.get("UserData").and_then(Value::as_object);
    let user_favorite = ud
        .and_then(|m| m.get("IsFavorite"))
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let user_played = ud
        .and_then(|m| m.get("Played"))
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let user_ticks = ud
        .and_then(|m| m.get("PlaybackPositionTicks"))
        .and_then(Value::as_i64)
        .unwrap_or(0)
        .max(0);
    let user_last_played = ud
        .and_then(|m| m.get("LastPlayedDate"))
        .and_then(Value::as_str)
        .and_then(parse_iso_dt);

    let media = if media_type == "movie"
        || raw
            .get("MediaSources")
            .and_then(Value::as_array)
            .is_some_and(|a| !a.is_empty())
    {
        Some(extract_media_metrics(raw, &emby_item_id))
    } else {
        None
    };

    Some(ParsedEmbyItem {
        emby_item_id,
        media_type,
        title,
        original_title,
        sort_title,
        year,
        overview,
        rating,
        genres,
        tmdb_id,
        imdb_id,
        date_created,
        user_favorite,
        user_played,
        user_ticks,
        user_last_played,
        media,
    })
}

fn norm_provider_id(pids: Option<&serde_json::Map<String, Value>>, key: &str) -> String {
    let Some(map) = pids else {
        return String::new();
    };
    for (k, v) in map {
        if k.eq_ignore_ascii_case(key) {
            if let Some(s) = v.as_str() {
                let t = s.trim();
                if !t.is_empty() {
                    return t.to_string();
                }
            } else if let Some(n) = v.as_i64() {
                return n.to_string();
            }
        }
    }
    String::new()
}

fn extract_media_metrics(raw: &Value, item_id: &str) -> MediaMetrics {
    let ms = raw
        .get("MediaSources")
        .and_then(Value::as_array)
        .and_then(|a| a.first())
        .and_then(Value::as_object);

    let media_source_id = ms
        .and_then(|m| m.get("Id"))
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or(item_id)
        .to_string();

    let raw_path = ms
        .and_then(|m| m.get("Path"))
        .and_then(Value::as_str)
        .or_else(|| raw.get("Path").and_then(Value::as_str))
        .unwrap_or("")
        .to_string();

    let file_name = if !raw_path.is_empty() {
        raw_path
            .rsplit(['/', '\\'])
            .next()
            .unwrap_or("")
            .to_string()
    } else {
        ms.and_then(|m| m.get("Name"))
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string()
    };

    let container = ms
        .and_then(|m| m.get("Container"))
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();

    let size_bytes = ms
        .and_then(|m| m.get("Size"))
        .and_then(Value::as_i64)
        .unwrap_or(0)
        .max(0);

    let video = ms
        .and_then(|m| m.get("MediaStreams"))
        .and_then(Value::as_array)
        .and_then(|streams| {
            streams.iter().find(|s| {
                s.get("Type")
                    .and_then(Value::as_str)
                    .is_some_and(|t| t.eq_ignore_ascii_case("Video"))
            })
        })
        .and_then(Value::as_object);

    let bitrate = ms
        .and_then(|m| m.get("Bitrate"))
        .and_then(Value::as_i64)
        .or_else(|| video.and_then(|v| v.get("BitRate")).and_then(Value::as_i64))
        .unwrap_or(0)
        .max(0);

    let mut width = video
        .and_then(|v| v.get("Width"))
        .and_then(Value::as_i64)
        .or_else(|| ms.and_then(|m| m.get("Width")).and_then(Value::as_i64))
        .or_else(|| raw.get("Width").and_then(Value::as_i64))
        .unwrap_or(0)
        .max(0) as i32;
    let mut height = video
        .and_then(|v| v.get("Height"))
        .and_then(Value::as_i64)
        .or_else(|| ms.and_then(|m| m.get("Height")).and_then(Value::as_i64))
        .or_else(|| raw.get("Height").and_then(Value::as_i64))
        .unwrap_or(0)
        .max(0) as i32;

    let path_l = raw_path.to_ascii_lowercase();
    if width == 0 || height == 0 {
        if path_l.contains("2160p") || path_l.contains("4k") || path_l.contains("uhd") {
            width = 3840;
            height = 2160;
        } else if path_l.contains("1440p") {
            width = 2560;
            height = 1440;
        } else if path_l.contains("1080p") || path_l.contains("fhd") {
            width = 1920;
            height = 1080;
        } else if path_l.contains("720p") {
            width = 1280;
            height = 720;
        }
    }

    let video_codec = video
        .and_then(|v| v.get("Codec"))
        .and_then(Value::as_str)
        .map(ToOwned::to_owned)
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| {
            if path_l.contains("hevc") || path_l.contains("h265") || path_l.contains("x265") {
                "hevc".to_string()
            } else if path_l.contains("h264") || path_l.contains("x264") || path_l.contains("avc") {
                "h264".to_string()
            } else if path_l.contains("av1") {
                "av1".to_string()
            } else {
                String::new()
            }
        });

    let range_raw = video
        .and_then(|v| v.get("VideoRangeType").or_else(|| v.get("VideoRange")))
        .and_then(Value::as_str)
        .unwrap_or("");
    let range_l = range_raw.to_ascii_lowercase();
    let dynamic_range = if range_l.contains("dovi") || range_l.contains("dolby") {
        "DV".to_string()
    } else if range_l.contains("hdr10+") || range_l.contains("hdr10plus") {
        "HDR10+".to_string()
    } else if range_l.contains("hdr") {
        "HDR".to_string()
    } else {
        "SDR".to_string()
    };

    let source_type = if path_l.contains("remux") {
        "REMUX".to_string()
    } else if path_l.contains("bluray") || path_l.contains("blu-ray") || path_l.contains("bdrip") {
        "BluRay".to_string()
    } else if path_l.contains("web-dl") || path_l.contains("webdl") {
        "WEB-DL".to_string()
    } else if path_l.contains("webrip") {
        "WEBRip".to_string()
    } else {
        String::new()
    };

    let res_label = if height >= 2000 || width >= 3600 {
        "4K"
    } else if height >= 1000 || width >= 1800 {
        "1080p"
    } else if height >= 700 || width >= 1200 {
        "720p"
    } else {
        ""
    };
    let mut parts: Vec<&str> = Vec::new();
    if !res_label.is_empty() {
        parts.push(res_label);
    }
    if !source_type.is_empty() {
        parts.push(source_type.as_str());
    }
    if dynamic_range != "SDR" {
        parts.push(dynamic_range.as_str());
    }
    let quality_summary = parts.join(" ");

    MediaMetrics {
        media_source_id,
        raw_path,
        file_name,
        container,
        size_bytes,
        bitrate,
        width,
        height,
        video_codec,
        dynamic_range,
        source_type,
        quality_summary,
    }
}

/// 轻量默认分类（绝不自动归为「午夜剧场」或「AV」，以免误污染常规库）。
fn default_category(media_type: &str, genres: &[String]) -> &'static str {
    let has_genre = |targets: &[&str]| {
        genres.iter().any(|g| {
            let gl = g.to_ascii_lowercase();
            targets.iter().any(|t| gl == *t)
        })
    };
    if has_genre(&["documentary", "纪录", "纪录片"]) {
        return "纪录片";
    }
    if has_genre(&["animation", "动画"]) {
        return if media_type == "movie" {
            "动画电影"
        } else {
            "其他剧集"
        };
    }
    if media_type == "tv" && has_genre(&["reality", "talk", "variety", "综艺", "真人秀"]) {
        return "综艺";
    }
    if media_type == "movie" {
        "其他电影"
    } else {
        "其他剧集"
    }
}

fn build_initial_meta_json(item: &ParsedEmbyItem) -> Value {
    let mut map = serde_json::Map::new();
    if let Some(dc) = item.date_created {
        map.insert("date_created".to_string(), Value::String(dc.to_rfc3339()));
    }
    Value::Object(map)
}

fn append_intake_tag(existing: &Value, source_name: &str) -> Value {
    let mut tags: Vec<String> = existing
        .as_array()
        .map(|arr| {
            arr.iter()
                .filter_map(Value::as_str)
                .map(ToOwned::to_owned)
                .collect()
        })
        .unwrap_or_default();
    if !source_name.is_empty() && !tags.iter().any(|t| t == source_name) {
        tags.push(source_name.to_string());
    }
    json!(tags)
}

/// 与 Python `classifier.py:identity_fingerprints` 完全对齐的墓碑指纹生成。
pub(crate) fn identity_fingerprints(
    media_type: &str,
    title: &str,
    year: Option<i32>,
    tmdb_id: &str,
    imdb_id: &str,
) -> Vec<String> {
    let mt = if media_type.eq_ignore_ascii_case("movie") || media_type == "电影" {
        "movie"
    } else {
        "tv"
    };
    let mut out = Vec::new();
    let tmdb = tmdb_id.trim();
    if !tmdb.is_empty() {
        out.push(format!("tmdb:{mt}:{tmdb}"));
    }
    let imdb = imdb_id.trim().to_ascii_lowercase();
    if !imdb.is_empty() {
        out.push(format!("imdb:{mt}:{imdb}"));
    }
    let norm = normalize_title_for_fp(title);
    if !norm.is_empty() {
        out.push(format!("title:{mt}:{norm}:{}", year.unwrap_or(0)));
    }
    out
}

fn normalize_title_for_fp(title: &str) -> String {
    title
        .trim()
        .to_lowercase()
        .chars()
        .filter(|c| {
            !c.is_whitespace()
                && !matches!(
                    c,
                    '-' | '_'
                        | ':'
                        | '：'
                        | '·'
                        | '・'
                        | '\''
                        | '"'
                        | '“'
                        | '”'
                        | '‘'
                        | '’'
                        | '('
                        | ')'
                        | '（'
                        | '）'
                        | '['
                        | ']'
                        | '【'
                        | '】'
                )
        })
        .collect()
}

fn parse_iso_dt(raw: &str) -> Option<DateTime<Utc>> {
    let s = raw.trim();
    if s.is_empty() {
        return None;
    }
    if let Ok(dt) = DateTime::parse_from_rfc3339(s) {
        return Some(dt.with_timezone(&Utc));
    }
    NaiveDateTime::parse_from_str(s, "%Y-%m-%dT%H:%M:%S%.f")
        .or_else(|_| NaiveDateTime::parse_from_str(s, "%Y-%m-%dT%H:%M:%S"))
        .ok()
        .map(|n| n.and_utc())
}

fn sanitize_reqwest_err(e: reqwest::Error) -> String {
    redact_query_secrets(&e.without_url().to_string())
}

pub(crate) fn sanitize_error(raw: &str) -> String {
    let redacted = redact_query_secrets(raw);
    truncate_chars(&redacted, MAX_ERROR_LEN)
}

fn truncate_chars(s: &str, max_chars: usize) -> String {
    if s.chars().count() <= max_chars {
        s.to_string()
    } else {
        s.chars().take(max_chars).collect()
    }
}

fn round2(val: f64) -> f64 {
    (val * 100.0).round() / 100.0
}
