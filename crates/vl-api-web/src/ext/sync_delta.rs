//! P3 VL ↔ Vela ↔ iCloud 三角增量桥接协议（`Sync Delta API`）。
//!
//! 严格对齐 `vl-vela-interaction-v2.md` §5：
//! - `GET /api/v1/sync/delta?since_seq={u64}&space={mode}&limit=200`：
//!   - `since_seq = 0`（冷启动 / tvOS 缓存重建 / 出门漫游资产目录同步）：仅同步轻量元数据资产、片单、
//!     分类规则与配置快照，**绝不传输任何海报/图片二进制**；
//!   - `since_seq > 0`：返回单调递增序列号增量变更集 + `next_seq` + `has_more`；
//! - `POST /api/v1/sync/delta`：批量幂等提交 `dirty_vl = 1` 变更，执行字段级 LWW 合并与
//!   片单成员 OR-Set 增删，短评并发覆盖自动保留 7 天 `sync_conflict_backups` 冲突备份；
//! - `GET /api/v1/sync/conflicts`：查看 7 天内未过期的短评冲突备份记录。

use std::net::SocketAddr;

use axum::extract::{ConnectInfo, Extension, Query, State};
use axum::http::HeaderMap;
use axum::routing::get;
use axum::{Json, Router};
use chrono::{DateTime, Duration, Utc};
use serde::Deserialize;
use serde_json::{json, Value};
use sqlx::{FromRow, PgPool, QueryBuilder};
use tracing::warn;
use uuid::Uuid;
use vl_core::{SpaceScope, VlError, VlResult};
use vl_db::models::push_kids_work_filter;
use vl_db::repo::app_state::get_state;

use crate::WebState;

use super::common::{enforce_space_access, parse_space_strict, require_auth};

pub fn router() -> Router<WebState> {
    Router::new()
        .route("/api/v1/sync/delta", get(get_sync_delta).post(post_sync_delta))
        .route("/api/v1/sync/conflicts", get(list_sync_conflicts))
}

/// P3 启动幂等建表：`sync_delta_log` + `sync_conflict_backups`。
pub async fn run_p3_sync_delta_migration(pool: &PgPool) {
    let ddl_log = "CREATE TABLE IF NOT EXISTS sync_delta_log (
        seq BIGSERIAL PRIMARY KEY,
        space TEXT NOT NULL DEFAULT 'regular',
        entity_type TEXT NOT NULL,
        entity_key TEXT NOT NULL,
        user_id UUID,
        op TEXT NOT NULL DEFAULT 'upsert',
        payload_json JSONB NOT NULL DEFAULT '{}'::jsonb,
        updated_at_ms BIGINT NOT NULL,
        device_id TEXT NOT NULL DEFAULT '',
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )";
    if let Err(e) = sqlx::query(ddl_log).execute(pool).await {
        warn!("P3 创建 sync_delta_log 表失败：{e}");
        return;
    }
    let _ = sqlx::query(
        "CREATE INDEX IF NOT EXISTS idx_sync_delta_space_seq ON sync_delta_log (space, seq)",
    )
    .execute(pool)
    .await;

    let ddl_conflict = "CREATE TABLE IF NOT EXISTS sync_conflict_backups (
        backup_id UUID PRIMARY KEY,
        user_id UUID,
        entity_key TEXT NOT NULL,
        field_name TEXT NOT NULL,
        old_value TEXT NOT NULL DEFAULT '',
        new_value TEXT NOT NULL DEFAULT '',
        device_id TEXT NOT NULL DEFAULT '',
        expires_at TIMESTAMPTZ NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )";
    if let Err(e) = sqlx::query(ddl_conflict).execute(pool).await {
        warn!("P3 创建 sync_conflict_backups 表失败：{e}");
    }
}

fn parse_sync_space(raw: Option<&str>, hdr: Option<&str>) -> VlResult<SpaceScope> {
    let val = raw
        .or(hdr)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or("regular");
    let mapped = match val.to_ascii_lowercase().as_str() {
        "av" | "private_vault" | "only" => "only",
        "midnight" | "extended" | "include" => "include",
        _ => "exclude",
    };
    parse_space_strict(Some(mapped), true)
}

#[derive(Debug, Deserialize, Default)]
struct DeltaPullQuery {
    #[serde(default)]
    since_seq: i64,
    #[serde(default)]
    space: Option<String>,
    #[serde(default)]
    adult_mode: Option<String>,
    #[serde(default = "default_delta_limit")]
    limit: i64,
    #[serde(default)]
    include_catalog: Option<String>,
}

fn default_delta_limit() -> i64 {
    200
}

#[derive(Debug, FromRow)]
struct DeltaLogRow {
    seq: i64,
    entity_type: String,
    entity_key: String,
    op: String,
    payload_json: Value,
    updated_at_ms: i64,
    device_id: String,
}

#[derive(Debug, FromRow)]
struct SnapshotWorkRow {
    work_id: Uuid,
    media_type: String,
    canonical_title: String,
    year: Option<i32>,
    tmdb_id: String,
    imdb_id: String,
    primary_category: String,
    sub_category: Option<String>,
    asset_status: String,
    is_favorite: bool,
    is_played: bool,
    playback_position_ticks: Option<i64>,
    personal_rating: Option<f64>,
    personal_review: Option<String>,
    personal_tags: Option<Value>,
    rewatch_worthy: Option<bool>,
    meta_json: Value,
    updated_at: DateTime<Utc>,
    ws_status: Option<String>,
}

async fn current_max_seq(pool: &PgPool) -> i64 {
    sqlx::query_scalar::<_, Option<i64>>("SELECT MAX(seq) FROM sync_delta_log")
        .fetch_one(pool)
        .await
        .ok()
        .flatten()
        .unwrap_or(0)
}

/// `GET /api/v1/sync/delta` — 增量拉取或冷启动轻量元数据/资产目录重建（零海报二进制）。
async fn get_sync_delta(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Query(q): Query<DeltaPullQuery>,
) -> VlResult<Json<Value>> {
    let auth = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let hdr_space = headers.get("x-vela-space").and_then(|v| v.to_str().ok());
    let space = parse_sync_space(q.space.as_deref().or(q.adult_mode.as_deref()), hdr_space)?;
    enforce_space_access(&auth, space)?;

    let limit = q.limit.clamp(1, 500);
    let since_seq = q.since_seq.max(0);
    let include_catalog = q
        .include_catalog
        .as_deref()
        .map(|s| matches!(s.trim().to_ascii_lowercase().as_str(), "1" | "true" | "yes"))
        .unwrap_or(since_seq == 0);

    // 1. 增量模式（since_seq > 0）
    if since_seq > 0 {
        let rows: Vec<DeltaLogRow> = sqlx::query_as(
            "SELECT seq, entity_type, entity_key, op, payload_json, updated_at_ms, device_id \
             FROM sync_delta_log \
             WHERE space = $1 AND seq > $2 \
             ORDER BY seq ASC LIMIT $3",
        )
        .bind(space.as_str())
        .bind(since_seq)
        .bind(limit + 1)
        .fetch_all(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("拉取增量变更集失败: {e}")))?;

        let has_more = rows.len() as i64 > limit;
        let page_rows = if has_more {
            &rows[..limit as usize]
        } else {
            &rows[..]
        };
        let next_seq = page_rows.last().map(|r| r.seq).unwrap_or(since_seq);
        let items: Vec<Value> = page_rows
            .iter()
            .map(|r| {
                json!({
                    "seq": r.seq,
                    "entity_type": r.entity_type,
                    "entity_key": r.entity_key,
                    "op": r.op,
                    "updated_at_ms": r.updated_at_ms,
                    "device_id": r.device_id,
                    "payload": r.payload_json,
                })
            })
            .collect();

        return Ok(Json(json!({
            "ok": true,
            "mode": "incremental",
            "space": space.as_str(),
            "since_seq": since_seq,
            "next_seq": next_seq,
            "has_more": has_more,
            "server_time_ms": Utc::now().timestamp_millis(),
            "items": items,
        })));
    }

    // 2. 冷启动 / 出门漫游轻量资产目录快照（since_seq == 0，纯 JSON 元数据，零图片二进制）
    let mut qb = QueryBuilder::new(
        "SELECT w.work_id, COALESCE(w.media_type, 'movie') AS media_type, \
                COALESCE(w.canonical_title, '') AS canonical_title, w.year, \
                COALESCE(w.tmdb_id, '') AS tmdb_id, COALESCE(w.imdb_id, '') AS imdb_id, \
                COALESCE(w.primary_category, '') AS primary_category, w.sub_category, \
                COALESCE(w.asset_status, 'owned') AS asset_status, \
                COALESCE(w.is_favorite, FALSE) AS is_favorite, \
                COALESCE(w.is_played, FALSE) AS is_played, \
                w.playback_position_ticks, w.personal_rating, w.personal_review, \
                w.personal_tags, w.rewatch_worthy, COALESCE(w.meta_json, '{}'::jsonb) AS meta_json, \
                w.updated_at, ws.status AS ws_status \
         FROM works w \
         LEFT JOIN watch_state ws ON ws.work_id = w.work_id \
         WHERE w.merged_into_work_id IS NULL \
           AND NOT EXISTS (SELECT 1 FROM tombstones t WHERE t.work_id = w.work_id AND t.active = TRUE AND t.scope = 'work')",
    );
    match space {
        SpaceScope::Av => {
            qb.push(" AND (w.classification_state = 'av' OR upper(COALESCE(w.primary_category, '')) = 'AV')");
        }
        SpaceScope::Midnight => {
            qb.push(" AND (w.classification_state = 'midnight' OR COALESCE(w.primary_category, '') = '午夜剧场') AND COALESCE(w.classification_state, 'normal') <> 'av'");
        }
        SpaceScope::Regular => {
            qb.push(" AND COALESCE(w.classification_state, 'normal') NOT IN ('midnight', 'av') AND COALESCE(w.primary_category, '') NOT IN ('午夜剧场', 'AV')");
        }
    }
    if auth.user.is_kids {
        push_kids_work_filter(&mut qb, &auth.user.kids_policy);
    }
    if !include_catalog {
        // 仅同步有用户状态（收藏/想看/看过/评分/短评）的作品
        qb.push(
            " AND (w.is_favorite = TRUE OR w.is_played = TRUE OR COALESCE(w.playback_position_ticks, 0) > 0 \
               OR w.personal_rating IS NOT NULL OR COALESCE(ws.status, '') IN ('want','watching','watched'))",
        );
    }
    qb.push(" ORDER BY w.updated_at DESC LIMIT ").push_bind(limit);
    let works: Vec<SnapshotWorkRow> = qb
        .build_query_as()
        .fetch_all(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("生成轻量资产目录快照失败: {e}")))?;

    let mut items: Vec<Value> = Vec::with_capacity(works.len() + 32);
    for w in works {
        let canonical_key = if !w.tmdb_id.trim().is_empty() {
            format!("tmdb:{}:{}", w.media_type.to_ascii_lowercase(), w.tmdb_id.trim())
        } else {
            format!("work:{}", w.work_id)
        };
        let watch_status = w
            .ws_status
            .as_deref()
            .filter(|s| matches!(*s, "want" | "watching" | "watched"))
            .or_else(|| w.meta_json.get("watch_status").and_then(Value::as_str))
            .unwrap_or_else(|| {
                if w.is_played {
                    "watched"
                } else if w.playback_position_ticks.unwrap_or(0) >= 300_000_000 {
                    "watching"
                } else {
                    "none"
                }
            });
        items.push(json!({
            "seq": 0,
            "entity_type": "work_vault",
            "entity_key": canonical_key,
            "op": "upsert",
            "updated_at_ms": w.updated_at.timestamp_millis(),
            "device_id": "vl-server",
            "payload": {
                "work_id": w.work_id.to_string(),
                "media_type": w.media_type,
                "title": w.canonical_title,
                "year": w.year,
                "tmdb_id": w.tmdb_id,
                "imdb_id": w.imdb_id,
                "primary_category": w.primary_category,
                "sub_category": w.sub_category,
                "asset_status": w.asset_status,
                "watch_status": watch_status,
                "is_favorite": w.is_favorite,
                "is_played": w.is_played,
                "progress_ticks": w.playback_position_ticks.unwrap_or(0),
                "personal_rating": w.personal_rating,
                "personal_review": w.personal_review,
                "personal_tags": w.personal_tags.unwrap_or_else(|| json!([])),
                "rewatch_worthy": w.rewatch_worthy.unwrap_or(false),
            }
        }));
    }

    // 附带片单定义与轻量分类/视图规则快照（支撑 Vela 出门断连 NAS 打开 VL 虚拟服直连外服播放）
    let cols: Vec<(Uuid, String, String, DateTime<Utc>)> = sqlx::query_as(
        "SELECT collection_id, name, COALESCE(description, ''), updated_at \
         FROM collections ORDER BY updated_at DESC LIMIT 80",
    )
    .fetch_all(&st.pool)
    .await
    .unwrap_or_default();
    for (cid, name, desc, upd) in cols {
        let member_ids: Vec<Uuid> = sqlx::query_scalar(
            "SELECT work_id FROM collection_items WHERE collection_id = $1 ORDER BY sort_order ASC LIMIT 200",
        )
        .bind(cid)
        .fetch_all(&st.pool)
        .await
        .unwrap_or_default();
        items.push(json!({
            "seq": 0,
            "entity_type": "collection",
            "entity_key": format!("col:{cid}"),
            "op": "upsert",
            "updated_at_ms": upd.timestamp_millis(),
            "device_id": "vl-server",
            "payload": {
                "collection_id": cid.to_string(),
                "name": name,
                "description": desc,
                "work_ids": member_ids.into_iter().map(|u| u.to_string()).collect::<Vec<_>>(),
            }
        }));
    }

    // 附带 VL 虚拟服配置快照（不含任何密钥/凭据）
    let emby_views = get_state(&st.pool, "emby_views_settings")
        .await
        .ok()
        .flatten()
        .unwrap_or_else(|| json!({}));
    let smart_playlists = get_state(&st.pool, "smart_playlists")
        .await
        .ok()
        .flatten()
        .unwrap_or_else(|| json!({ "items": [] }));
    items.push(json!({
        "seq": 0,
        "entity_type": "server_config",
        "entity_key": format!("vl_virtual_catalog:{}", space.as_str()),
        "op": "upsert",
        "updated_at_ms": Utc::now().timestamp_millis(),
        "device_id": "vl-server",
        "payload": {
            "space": space.as_str(),
            "server_name": st.cfg.emby_server_name,
            "emby_views": emby_views,
            "smart_playlists": smart_playlists,
            "no_poster_blobs": true,
        }
    }));

    let head_seq = current_max_seq(&st.pool).await;
    Ok(Json(json!({
        "ok": true,
        "mode": "snapshot",
        "space": space.as_str(),
        "since_seq": 0,
        "next_seq": head_seq,
        "has_more": false,
        "server_time_ms": Utc::now().timestamp_millis(),
        "items": items,
    })))
}

#[derive(Debug, Deserialize)]
struct DeltaPushItem {
    entity_type: String,
    entity_key: String,
    #[serde(default = "default_upsert")]
    op: String,
    updated_at_ms: i64,
    #[serde(default)]
    payload: Value,
}

fn default_upsert() -> String {
    "upsert".into()
}

#[derive(Debug, Deserialize)]
struct DeltaPushReq {
    #[serde(default)]
    space: Option<String>,
    #[serde(default)]
    adult_mode: Option<String>,
    #[serde(default)]
    device_id: String,
    #[serde(default)]
    items: Vec<DeltaPushItem>,
}

/// 解析 `work:<uuid>`、纯 UUID 或 `tmdb:<movie|tv>:<id>` 到本地 `work_id`。
pub fn parse_canonical_key(raw: &str) -> (Option<Uuid>, Option<(String, String)>) {
    let trimmed = raw.trim();
    if let Some(u_str) = trimmed.strip_prefix("work:") {
        if let Ok(u) = Uuid::parse_str(u_str) {
            return (Some(u), None);
        }
    }
    if let Ok(u) = Uuid::parse_str(trimmed) {
        return (Some(u), None);
    }
    let parts: Vec<&str> = trimmed.split(':').collect();
    if parts.len() == 3 && parts[0].eq_ignore_ascii_case("tmdb") {
        let mt = parts[1].trim().to_ascii_lowercase();
        let tid = parts[2].trim().to_string();
        if matches!(mt.as_str(), "movie" | "tv") && !tid.is_empty() {
            return (None, Some((mt, tid)));
        }
    }
    (None, None)
}

async fn resolve_work_id_by_key(pool: &PgPool, key: &str, payload: &Value) -> Option<Uuid> {
    if let Some(wid) = payload
        .get("work_id")
        .and_then(Value::as_str)
        .and_then(|s| Uuid::parse_str(s.trim()).ok())
    {
        return Some(wid);
    }
    let (u_opt, tmdb_opt) = parse_canonical_key(key);
    if let Some(u) = u_opt {
        return Some(u);
    }
    if let Some((mt, tid)) = tmdb_opt {
        let row: Option<(Uuid,)> = sqlx::query_as(
            "SELECT work_id FROM works WHERE lower(media_type) = $1 AND tmdb_id = $2 AND merged_into_work_id IS NULL LIMIT 1",
        )
        .bind(&mt)
        .bind(&tid)
        .fetch_optional(pool)
        .await
        .ok()
        .flatten();
        return row.map(|(id,)| id);
    }
    None
}

/// `POST /api/v1/sync/delta` — 批量幂等合流提交（字段级 LWW + 7 天短评冲突留痕 + 单调 `server_seq`）。
async fn post_sync_delta(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<DeltaPushReq>,
) -> VlResult<Json<Value>> {
    let auth = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let hdr_space = headers.get("x-vela-space").and_then(|v| v.to_str().ok());
    let space = parse_sync_space(body.space.as_deref().or(body.adult_mode.as_deref()), hdr_space)?;
    enforce_space_access(&auth, space)?;

    if body.items.is_empty() {
        let seq = current_max_seq(&st.pool).await;
        return Ok(Json(json!({ "ok": true, "server_seq": seq, "results": [] })));
    }
    if body.items.len() > 300 {
        return Err(VlError::BadRequest("单次增量提交上限为 300 条".into()));
    }

    let device_id = if body.device_id.trim().is_empty() {
        "vela-client"
    } else {
        body.device_id.trim()
    };

    let mut results = Vec::with_capacity(body.items.len());
    let mut latest_seq = current_max_seq(&st.pool).await;
    let uid_opt = if auth.is_super() {
        None
    } else {
        Some(auth.user.user_id)
    };

    for item in &body.items {
        let etype = item.entity_type.trim().to_ascii_lowercase();
        let ekey = item.entity_key.trim();
        if ekey.is_empty() {
            results.push(json!({ "entity_key": ekey, "status": "lww_ignored", "reason": "empty_key" }));
            continue;
        }

        let mut item_status = "applied";

        if etype == "work_vault" {
            if let Some(wid) = resolve_work_id_by_key(&st.pool, ekey, &item.payload).await {
                let cur_opt: Option<(DateTime<Utc>, Option<String>)> = sqlx::query_as(
                    "SELECT updated_at, personal_review FROM works WHERE work_id = $1 AND merged_into_work_id IS NULL",
                )
                .bind(wid)
                .fetch_optional(&st.pool)
                .await
                .unwrap_or(None);

                if let Some((cur_upd, cur_review)) = cur_opt {
                    let cur_ms = cur_upd.timestamp_millis();
                    if item.updated_at_ms > 0 && item.updated_at_ms < cur_ms {
                        // LWW 服务端更新较新；若客户端带有不同短评，写入 7 天 conflict_backup
                        if let Some(new_rev) = item
                            .payload
                            .get("personal_review")
                            .and_then(Value::as_str)
                            .map(str::trim)
                            .filter(|s| !s.is_empty())
                        {
                            let old_rev = cur_review.as_deref().unwrap_or("").trim();
                            if !old_rev.is_empty() && old_rev != new_rev {
                                let _ = sqlx::query(
                                    "INSERT INTO sync_conflict_backups \
                                     (backup_id, user_id, entity_key, field_name, old_value, new_value, device_id, expires_at) \
                                     VALUES ($1,$2,$3,'personal_review',$4,$5,$6,$7)",
                                )
                                .bind(Uuid::new_v4())
                                .bind(uid_opt)
                                .bind(ekey)
                                .bind(old_rev)
                                .bind(new_rev)
                                .bind(device_id)
                                .bind(Utc::now() + Duration::days(7))
                                .execute(&st.pool)
                                .await;
                                item_status = "conflict_backup";
                            } else {
                                item_status = "lww_ignored";
                            }
                        } else {
                            item_status = "lww_ignored";
                        }
                    } else {
                        // 客户端时间戳胜出：应用字段级合并
                        if let Some(new_rev) = item
                            .payload
                            .get("personal_review")
                            .and_then(Value::as_str)
                            .map(str::trim)
                        {
                            let old_rev = cur_review.as_deref().unwrap_or("").trim();
                            if !old_rev.is_empty() && !new_rev.is_empty() && old_rev != new_rev {
                                let _ = sqlx::query(
                                    "INSERT INTO sync_conflict_backups \
                                     (backup_id, user_id, entity_key, field_name, old_value, new_value, device_id, expires_at) \
                                     VALUES ($1,$2,$3,'personal_review',$4,$5,$6,$7)",
                                )
                                .bind(Uuid::new_v4())
                                .bind(uid_opt)
                                .bind(ekey)
                                .bind(old_rev)
                                .bind(new_rev)
                                .bind(device_id)
                                .bind(Utc::now() + Duration::days(7))
                                .execute(&st.pool)
                                .await;
                                item_status = "conflict_backup";
                            }
                            let _ = sqlx::query("UPDATE works SET personal_review = $2, updated_at = NOW() WHERE work_id = $1")
                                .bind(wid)
                                .bind(new_rev)
                                .execute(&st.pool)
                                .await;
                        }
                        if let Some(fav) = item.payload.get("is_favorite").and_then(Value::as_bool) {
                            let _ = sqlx::query("UPDATE works SET is_favorite = $2, updated_at = NOW() WHERE work_id = $1")
                                .bind(wid)
                                .bind(fav)
                                .execute(&st.pool)
                                .await;
                        }
                        if let Some(pr) = item.payload.get("personal_rating").and_then(Value::as_f64) {
                            let _ = sqlx::query("UPDATE works SET personal_rating = $2, updated_at = NOW() WHERE work_id = $1")
                                .bind(wid)
                                .bind(pr.clamp(0.0, 10.0))
                                .execute(&st.pool)
                                .await;
                        }
                        if let Some(ws) = item.payload.get("watch_status").and_then(Value::as_str) {
                            if matches!(ws, "none" | "want" | "watching" | "watched") {
                                let is_played = ws == "watched";
                                let ticks = item.payload.get("progress_ticks").and_then(Value::as_i64).unwrap_or(0);
                                let _ = sqlx::query(
                                    "UPDATE works SET is_played = $2, playback_position_ticks = $3, \
                                     meta_json = jsonb_set(COALESCE(meta_json, '{}'::jsonb), '{watch_status}', to_jsonb($4::text), true), \
                                     updated_at = NOW() WHERE work_id = $1",
                                )
                                .bind(wid)
                                .bind(is_played)
                                .bind(ticks)
                                .bind(ws)
                                .execute(&st.pool)
                                .await;
                                if ws == "none" {
                                    let _ = sqlx::query("DELETE FROM watch_state WHERE work_id = $1")
                                        .bind(wid)
                                        .execute(&st.pool)
                                        .await;
                                } else {
                                    let _ = sqlx::query(
                                        "INSERT INTO watch_state (work_id, status, progress_seconds, updated_at) \
                                         VALUES ($1, $2, $3, NOW()) \
                                         ON CONFLICT (work_id) DO UPDATE SET status = EXCLUDED.status, progress_seconds = EXCLUDED.progress_seconds, updated_at = NOW()",
                                    )
                                    .bind(wid)
                                    .bind(ws)
                                    .bind((ticks / 10_000_000).max(0) as i32)
                                    .execute(&st.pool)
                                    .await;
                                }
                            }
                        }
                    }
                }
            }
        } else if etype == "playlist_item" {
            // OR-Set 片单成员增删
            let cid_opt = item
                .payload
                .get("collection_id")
                .and_then(Value::as_str)
                .and_then(|s| Uuid::parse_str(s.trim()).ok());
            let wid_opt = resolve_work_id_by_key(&st.pool, ekey, &item.payload).await;
            if let (Some(cid), Some(wid)) = (cid_opt, wid_opt) {
                if item.op.eq_ignore_ascii_case("delete") {
                    let _ = sqlx::query("DELETE FROM collection_items WHERE collection_id = $1 AND work_id = $2")
                        .bind(cid)
                        .bind(wid)
                        .execute(&st.pool)
                        .await;
                } else {
                    let _ = sqlx::query(
                        "INSERT INTO collection_items (id, collection_id, work_id, sort_order, note, created_at) \
                         VALUES ($1, $2, $3, 0, '', NOW()) ON CONFLICT (collection_id, work_id) DO NOTHING",
                    )
                    .bind(Uuid::new_v4())
                    .bind(cid)
                    .bind(wid)
                    .execute(&st.pool)
                    .await;
                }
            }
        }

        if item_status != "lww_ignored" {
            if let Ok((seq,)) = sqlx::query_as::<_, (i64,)>(
                "INSERT INTO sync_delta_log (space, entity_type, entity_key, user_id, op, payload_json, updated_at_ms, device_id) \
                 VALUES ($1,$2,$3,$4,$5,$6,$7,$8) RETURNING seq",
            )
            .bind(space.as_str())
            .bind(&etype)
            .bind(ekey)
            .bind(uid_opt)
            .bind(item.op.trim())
            .bind(&item.payload)
            .bind(item.updated_at_ms)
            .bind(device_id)
            .fetch_one(&st.pool)
            .await
            {
                latest_seq = seq;
            }
        }

        results.push(json!({
            "entity_type": etype,
            "entity_key": ekey,
            "status": item_status,
            "server_seq": latest_seq,
        }));
    }

    st.cache.invalidate_all();
    Ok(Json(json!({
        "ok": true,
        "space": space.as_str(),
        "server_seq": latest_seq,
        "results": results,
    })))
}

async fn list_sync_conflicts(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
) -> VlResult<Json<Value>> {
    let auth = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let rows: Vec<(Uuid, String, String, String, String, String, DateTime<Utc>, DateTime<Utc>)> =
        if auth.is_admin() {
            sqlx::query_as(
                "SELECT backup_id, entity_key, field_name, old_value, new_value, device_id, expires_at, created_at \
                 FROM sync_conflict_backups WHERE expires_at > NOW() ORDER BY created_at DESC LIMIT 50",
            )
            .fetch_all(&st.pool)
            .await
        } else {
            sqlx::query_as(
                "SELECT backup_id, entity_key, field_name, old_value, new_value, device_id, expires_at, created_at \
                 FROM sync_conflict_backups WHERE expires_at > NOW() AND user_id = $1 ORDER BY created_at DESC LIMIT 50",
            )
            .bind(auth.user.user_id)
            .fetch_all(&st.pool)
            .await
        }
        .map_err(|e| VlError::Db(format!("查询同步冲突备份失败: {e}")))?;

    let items: Vec<Value> = rows
        .into_iter()
        .map(|(bid, ekey, fname, old_v, new_v, dev, exp, cat)| {
            json!({
                "backup_id": bid.to_string(),
                "entity_key": ekey,
                "field_name": fname,
                "old_value": old_v,
                "new_value": new_v,
                "device_id": dev,
                "expires_at": exp.to_rfc3339(),
                "created_at": cat.to_rfc3339(),
            })
        })
        .collect();
    Ok(Json(json!({ "ok": true, "total": items.len(), "items": items })))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn canonical_key_parser_handles_uuid_work_prefix_and_tmdb() {
        let u = Uuid::new_v4();
        assert_eq!(parse_canonical_key(&format!("work:{u}")).0, Some(u));
        assert_eq!(parse_canonical_key(&u.to_string()).0, Some(u));
        assert_eq!(
            parse_canonical_key("tmdb:movie:157336").1,
            Some(("movie".into(), "157336".into()))
        );
        assert_eq!(
            parse_canonical_key("tmdb:tv:1399").1,
            Some(("tv".into(), "1399".into()))
        );
        assert_eq!(parse_canonical_key("invalid:key"), (None, None));
    }
}
