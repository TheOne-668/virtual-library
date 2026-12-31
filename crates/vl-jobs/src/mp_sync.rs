use std::collections::HashSet;

use chrono::{DateTime, Utc};
use serde_json::{json, Value};
use tracing::{debug, info, warn};
use uuid::Uuid;
use vl_connectors::build_direct_client;
use vl_core::security::validate_upstream_url;
use vl_core::{AppConfig, VlError, VlResult};
use vl_db::sqlx::{self, FromRow};
use vl_db::PgPool;

use crate::emby_sync::sanitize_error;

const MP_SOURCE_NAME: &str = "MoviePilot订阅中心";
const BATCH_SIZE: usize = 50;

/// MP 订阅同步结果。
#[derive(Debug, Clone)]
pub struct MpSyncOutcome {
    pub updated: bool,
    pub ok: bool,
    pub skipped: bool,
    pub counts: Value,
    pub error: Option<String>,
}

/// 匹配既有作品（严格检查 AV 隔离）。
#[derive(Debug, FromRow)]
struct MatchedWorkRow {
    work_id: Uuid,
    primary_category: String,
    classification_state: Option<String>,
}

#[derive(Debug, FromRow)]
struct ExistingIntentRow {
    id: Uuid,
    status: String,
    detail: Value,
}

/// 读取最近一次 MP 同步成功时间（优先 `sources.last_success_at`，回退 `app_state.mp_sync_status`）。
pub async fn mp_sync_last_success_at(pool: &PgPool) -> VlResult<Option<DateTime<Utc>>> {
    let from_source: Option<(Option<DateTime<Utc>>,)> = sqlx::query_as(
        "SELECT last_success_at FROM sources WHERE name = $1 LIMIT 1",
    )
    .bind(MP_SOURCE_NAME)
    .fetch_optional(pool)
    .await
    .map_err(|e| VlError::Db(format!("读取 MP 源 last_success_at 失败: {e}")))?;

    if let Some((Some(ts),)) = from_source {
        return Ok(Some(ts));
    }

    let state_row: Option<(Value,)> = sqlx::query_as(
        "SELECT value FROM app_state WHERE key = 'mp_sync_status' LIMIT 1",
    )
    .fetch_optional(pool)
    .await
    .map_err(|e| VlError::Db(format!("读取 mp_sync_status 失败: {e}")))?;

    if let Some((val,)) = state_row {
        if val.get("ok").and_then(Value::as_bool) == Some(true) {
            if let Some(at) = val.get("at").and_then(Value::as_str) {
                if let Ok(dt) = DateTime::parse_from_rfc3339(at) {
                    return Ok(Some(dt.with_timezone(&Utc)));
                }
            }
        }
    }
    Ok(None)
}

/// 同步 MoviePilot 订阅中心（只增不减、严格排除 AV 空间 C2 零外泄、失败绝不 panic）。
pub async fn sync_mp_subscriptions(
    pool: &PgPool,
    cfg: &AppConfig,
    trigger: &str,
) -> MpSyncOutcome {
    let base_url = cfg.mp_base_url.trim().trim_end_matches('/');
    let token = cfg.mp_api_token.trim();
    if base_url.is_empty() || token.is_empty() {
        debug!("未配置 MP_BASE_URL 或 MP_API_TOKEN，跳过 MP 订阅同步");
        return MpSyncOutcome {
            updated: false,
            ok: true,
            skipped: true,
            counts: json!({ "reason": "not_configured" }),
            error: None,
        };
    }

    // 1. 无连接外呼 MoviePilot（build_direct_client 强制 no_proxy / trust_env=False）
    let subs = match fetch_mp_subscriptions(base_url, token).await {
        Ok(list) => list,
        Err(e) => {
            let safe_err = sanitize_error(&e.to_string());
            warn!(trigger, error = %safe_err, "MoviePilot 订阅拉取失败，已更新状态并保留既有订阅");
            record_mp_sync_status(pool, trigger, false, &json!({}), &safe_err).await;
            return MpSyncOutcome {
                updated: false,
                ok: false,
                skipped: false,
                counts: json!({}),
                error: Some(safe_err),
            };
        }
    };

    // 2. 拉取成功后才拿 DB 连接，分小批短事务幂等写入 subscription_intents
    match apply_mp_subscriptions(pool, &subs, trigger).await {
        Ok(counts) => {
            record_mp_sync_status(pool, trigger, true, &counts, "").await;
            info!(
                trigger,
                total = counts.get("total").and_then(serde_json::Value::as_i64).unwrap_or(0),
                synced = counts.get("synced").and_then(serde_json::Value::as_i64).unwrap_or(0),
                skipped_av = counts.get("skipped_av").and_then(serde_json::Value::as_i64).unwrap_or(0),
                ended = counts.get("ended").and_then(serde_json::Value::as_i64).unwrap_or(0),
                "MoviePilot 订阅同步完成"
            );
            MpSyncOutcome {
                updated: true,
                ok: true,
                skipped: false,
                counts,
                error: None,
            }
        }
        Err(e) => {
            let safe_err = sanitize_error(&e.to_string());
            warn!(trigger, error = %safe_err, "MoviePilot 订阅落库失败");
            record_mp_sync_status(pool, trigger, false, &json!({}), &safe_err).await;
            MpSyncOutcome {
                updated: false,
                ok: false,
                skipped: false,
                counts: json!({}),
                error: Some(safe_err),
            }
        }
    }
}

async fn fetch_mp_subscriptions(base_url: &str, token: &str) -> VlResult<Vec<Value>> {
    let client = build_direct_client(20)?;
    let url = format!("{base_url}/api/v1/subscribe/");
    validate_upstream_url(&url).map_err(VlError::BadRequest)?;

    let resp = client
        .get(&url)
        .header("X-API-KEY", token)
        .header("Accept", "application/json")
        .send()
        .await
        .map_err(|e| {
            VlError::Upstream(format!(
                "请求 MoviePilot 订阅接口失败: {}",
                sanitize_error(&e.without_url().to_string())
            ))
        })?;

    let status = resp.status();
    if !status.is_success() {
        return Err(VlError::Upstream(format!(
            "MoviePilot 订阅接口返回 HTTP {status}"
        )));
    }

    let body: Value = resp
        .json()
        .await
        .map_err(|e| VlError::Upstream(format!("解析 MoviePilot JSON 失败: {e}")))?;

    let items = if let Some(arr) = body.as_array() {
        arr
    } else if let Some(arr) = body.get("data").and_then(Value::as_array) {
        arr
    } else {
        return Err(VlError::Upstream(
            "MoviePilot 订阅接口返回格式异常（非数组）".to_string(),
        ));
    };

    Ok(items
        .iter()
        .filter(|v| v.is_object())
        .cloned()
        .collect())
}

async fn apply_mp_subscriptions(
    pool: &PgPool,
    subs: &[Value],
    trigger: &str,
) -> VlResult<Value> {
    // 预加载活跃 TMDB 墓碑指纹（C4 防复活）
    let tb_rows: Vec<(Option<String>,)> = sqlx::query_as(
        "SELECT identity_fingerprint \
         FROM tombstones \
         WHERE active = TRUE AND scope IN ('work', 'fingerprint') \
           AND identity_fingerprint IS NOT NULL AND identity_fingerprint <> ''",
    )
    .fetch_all(pool)
    .await
    .map_err(|e| VlError::Db(format!("加载墓碑指纹失败: {e}")))?;

    let dead_fps: HashSet<String> = tb_rows
        .into_iter()
        .filter_map(|(fp,)| fp.map(|s| s.trim().to_string()).filter(|s| !s.is_empty()))
        .collect();

    let total: i64 = subs.len() as i64;
    let mut synced: i64 = 0;
    let mut matched_work: i64 = 0;
    let mut skipped_no_tmdb: i64 = 0;
    let mut skipped_av: i64 = 0;
    let mut skipped_tombstone: i64 = 0;
    let mut ended: i64 = 0;
    let mut seen_intent_ids: HashSet<Uuid> = HashSet::new();

    for chunk in subs.chunks(BATCH_SIZE) {
        let mut tx = pool
            .begin()
            .await
            .map_err(|e| VlError::Db(format!("开启 MP 同步短事务失败: {e}")))?;

        for sub in chunk {
            // 严格排除任何自带 AV 标记的订阅（C2 零外泄）
            if is_av_tagged_subscription(sub) {
                skipped_av += 1;
                continue;
            }

            let media_source = sub
                .get("media_source")
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim()
                .to_ascii_lowercase();
            let tmdb_id = extract_str_or_int(sub.get("media_id"))
                .or_else(|| extract_str_or_int(sub.get("tmdbid")))
                .unwrap_or_default();

            if tmdb_id.is_empty()
                || (!media_source.is_empty() && media_source != "themoviedb")
            {
                skipped_no_tmdb += 1;
                continue;
            }

            let type_str = sub.get("type").and_then(Value::as_str).unwrap_or("");
            let media_type = if type_str == "电影" || type_str.eq_ignore_ascii_case("movie") {
                "movie"
            } else {
                "tv"
            };

            let fp = format!("tmdb:{media_type}:{tmdb_id}");
            if dead_fps.contains(&fp) {
                skipped_tombstone += 1;
                continue;
            }

            // 匹配作品（若命中 AV 域作品，严格跳过，C2 零外泄！）
            let matched: Option<MatchedWorkRow> = sqlx::query_as(
                "SELECT work_id, primary_category, classification_state \
                 FROM works \
                 WHERE tmdb_id = $1 AND media_type = $2 AND merged_into_work_id IS NULL \
                 LIMIT 1",
            )
            .bind(&tmdb_id)
            .bind(media_type)
            .fetch_optional(&mut *tx)
            .await
            .map_err(|e| VlError::Db(format!("查询 MP 订阅匹配作品失败: {e}")))?;

            let work_id = match matched {
                Some(ref w)
                    if w.classification_state.as_deref() == Some("av")
                        || w.primary_category == "AV" =>
                {
                    skipped_av += 1;
                    continue;
                }
                Some(ref w) => {
                    matched_work += 1;
                    Some(w.work_id)
                }
                None => None,
            };

            let state = sub
                .get("state")
                .and_then(Value::as_str)
                .unwrap_or("R")
                .trim();
            let status = if state == "S" { "paused" } else { "active" };
            let title = sub
                .get("name")
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim();
            let year = extract_str_or_int(sub.get("year"))
                .and_then(|s| s.get(0..4).and_then(|y| y.parse::<i32>().ok()));
            let total_ep = sub
                .get("total_episode")
                .and_then(Value::as_i64)
                .unwrap_or(0);
            let mp_lack = sub
                .get("lack_episode")
                .and_then(Value::as_i64)
                .unwrap_or(0);
            let state_label = if state == "S" {
                "已暂停"
            } else if media_type == "tv" && total_ep > 0 && mp_lack <= 0 {
                "已完结"
            } else if media_type == "tv" {
                "追更中"
            } else {
                "订阅中"
            };

            // 查询既有 subscription_intents（无唯一约束，按 tmdb_id + media_type 幂等 upsert）
            let existing: Option<ExistingIntentRow> = sqlx::query_as(
                "SELECT id, status, detail \
                 FROM subscription_intents \
                 WHERE tmdb_id = $1 AND media_type = $2 \
                 ORDER BY last_seen_at DESC \
                 LIMIT 1",
            )
            .bind(&tmdb_id)
            .bind(media_type)
            .fetch_optional(&mut *tx)
            .await
            .map_err(|e| VlError::Db(format!("查询既有 subscription_intents 失败: {e}")))?;

            let mut detail_map = existing
                .as_ref()
                .and_then(|r| r.detail.as_object().cloned())
                .unwrap_or_default();

            if let Some(id_val) = sub.get("id") {
                detail_map.insert("mp_subscribe_id".to_string(), id_val.clone());
            }
            detail_map.insert("state".to_string(), json!(state));
            detail_map.insert("state_label".to_string(), json!(state_label));
            if let Some(season) = sub.get("season") {
                detail_map.insert("season".to_string(), season.clone());
            }
            detail_map.insert("total_episode".to_string(), json!(total_ep));
            detail_map.insert("mp_lack_episode".to_string(), json!(mp_lack));
            detail_map.insert(
                "best_version".to_string(),
                json!(sub.get("best_version").and_then(Value::as_bool).unwrap_or(false)),
            );
            detail_map.insert(
                "poster".to_string(),
                json!(sub.get("poster").and_then(Value::as_str).unwrap_or("")),
            );
            detail_map.insert("title".to_string(), json!(title));
            if let Some(y) = year {
                detail_map.insert("year".to_string(), json!(y));
            }
            detail_map.insert("trigger".to_string(), json!(trigger));

            // 保留既有 vl_scope / vl_adult_mode；无标记时按作品分类或默认 regular 补齐（严禁出现 av）
            let has_scope = detail_map
                .get("vl_scope")
                .and_then(Value::as_str)
                .is_some_and(|s| s == "midnight" || s == "regular");
            if !has_scope {
                let scope = if matched
                    .as_ref()
                    .is_some_and(|w| w.classification_state.as_deref() == Some("midnight") || w.primary_category == "午夜剧场")
                {
                    "midnight"
                } else {
                    "regular"
                };
                detail_map.insert("vl_scope".to_string(), json!(scope));
                detail_map.insert(
                    "vl_adult_mode".to_string(),
                    json!(if scope == "midnight" { "only" } else { "exclude" }),
                );
            }
            detail_map.remove("ended_at");

            let detail_val = Value::Object(detail_map);
            let intent_id = match existing {
                Some(row) => {
                    sqlx::query(
                        "UPDATE subscription_intents SET \
                            work_id = COALESCE($2, work_id), \
                            status = $3, \
                            detail = $4, \
                            last_seen_at = NOW() \
                         WHERE id = $1",
                    )
                    .bind(row.id)
                    .bind(work_id)
                    .bind(status)
                    .bind(&detail_val)
                    .execute(&mut *tx)
                    .await
                    .map_err(|e| VlError::Db(format!("更新 subscription_intents 失败: {e}")))?;
                    let _ = row.status;
                    row.id
                }
                None => {
                    let id = Uuid::new_v4();
                    sqlx::query(
                        "INSERT INTO subscription_intents \
                            (id, work_id, tmdb_id, media_type, status, detail, first_seen_at, last_seen_at) \
                         VALUES ($1, $2, $3, $4, $5, $6, NOW(), NOW())",
                    )
                    .bind(id)
                    .bind(work_id)
                    .bind(&tmdb_id)
                    .bind(media_type)
                    .bind(status)
                    .bind(&detail_val)
                    .execute(&mut *tx)
                    .await
                    .map_err(|e| VlError::Db(format!("插入 subscription_intents 失败: {e}")))?;
                    id
                }
            };
            seen_intent_ids.insert(intent_id);
            synced += 1;
        }

        tx.commit()
            .await
            .map_err(|e| VlError::Db(format!("提交 MP 同步短事务失败: {e}")))?;
    }

    // 只增不减：MP 已移除的订阅仅标 status='ended'，绝不删除行或作品
    let seen_vec: Vec<Uuid> = seen_intent_ids.into_iter().collect();
    let ended_at = Utc::now().to_rfc3339();
    let end_res = if seen_vec.is_empty() {
        sqlx::query(
            "UPDATE subscription_intents SET \
                status = 'ended', \
                detail = jsonb_set( \
                    jsonb_set(COALESCE(detail, '{}'::jsonb), '{ended_at}', to_jsonb($1::text), TRUE), \
                    '{state_label}', to_jsonb('已结束'::text), TRUE \
                ), \
                last_seen_at = NOW() \
             WHERE status <> 'ended' \
               AND COALESCE(detail->>'vl_scope', '') <> 'av'",
        )
        .bind(&ended_at)
        .execute(pool)
        .await
    } else {
        sqlx::query(
            "UPDATE subscription_intents SET \
                status = 'ended', \
                detail = jsonb_set( \
                    jsonb_set(COALESCE(detail, '{}'::jsonb), '{ended_at}', to_jsonb($1::text), TRUE), \
                    '{state_label}', to_jsonb('已结束'::text), TRUE \
                ), \
                last_seen_at = NOW() \
             WHERE status <> 'ended' \
               AND COALESCE(detail->>'vl_scope', '') <> 'av' \
               AND NOT (id = ANY($2))",
        )
        .bind(&ended_at)
        .bind(&seen_vec)
        .execute(pool)
        .await
    };
    match end_res {
        Ok(done) => ended = done.rows_affected() as i64,
        Err(e) => warn!(error = %e, "标记已结束 MP 订阅失败"),
    }

    Ok(json!({
        "total": total,
        "synced": synced,
        "matched_work": matched_work,
        "skipped_no_tmdb": skipped_no_tmdb,
        "skipped_av": skipped_av,
        "skipped_tombstone": skipped_tombstone,
        "ended": ended,
    }))
}

async fn record_mp_sync_status(
    pool: &PgPool,
    trigger: &str,
    ok: bool,
    counts: &Value,
    error: &str,
) {
    let safe_err = sanitize_error(error);
    let payload = json!({
        "at": Utc::now().to_rfc3339(),
        "ok": ok,
        "trigger": trigger,
        "error": safe_err,
        "counts": counts,
    });

    if let Err(e) = sqlx::query(
        "INSERT INTO app_state (key, value, updated_at) \
         VALUES ('mp_sync_status', $1, NOW()) \
         ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()",
    )
    .bind(&payload)
    .execute(pool)
    .await
    {
        warn!(error = %e, "更新 app_state.mp_sync_status 失败");
    }

    let health = if ok { "ok" } else { "error" };
    if let Err(e) = sqlx::query(
        "UPDATE sources SET \
            health_status = $2, \
            last_error = $3, \
            last_success_at = CASE WHEN $4 THEN NOW() ELSE last_success_at END, \
            updated_at = NOW() \
         WHERE name = $1",
    )
    .bind(MP_SOURCE_NAME)
    .bind(health)
    .bind(&safe_err)
    .bind(ok)
    .execute(pool)
    .await
    {
        warn!(error = %e, "更新 MP sources 状态失败");
    }
}

fn is_av_tagged_subscription(sub: &Value) -> bool {
    for key in ["vl_scope", "sync_domain", "domain"] {
        if let Some(val) = sub.get(key).and_then(Value::as_str) {
            if val.trim().eq_ignore_ascii_case("av") {
                return true;
            }
        }
    }
    false
}

fn extract_str_or_int(v: Option<&Value>) -> Option<String> {
    let val = v?;
    if let Some(s) = val.as_str() {
        let t = s.trim();
        if !t.is_empty() {
            return Some(t.to_string());
        }
    } else if let Some(n) = val.as_i64() {
        return Some(n.to_string());
    }
    None
}
