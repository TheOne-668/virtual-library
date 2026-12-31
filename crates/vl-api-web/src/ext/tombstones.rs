use std::collections::{HashMap, HashSet};
use std::net::SocketAddr;
use std::path::PathBuf;

use axum::extract::{ConnectInfo, Extension, Path, Query, State};
use axum::http::{HeaderMap, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use axum::{Json, Router};
use chrono::{DateTime, Utc};
use serde::Deserialize;
use serde_json::{json, Value};
use uuid::Uuid;
use vl_core::{SpaceScope, VlError, VlResult};

use crate::WebState;

use super::common::{json_error, parse_uuid, require_admin};

pub fn router() -> Router<WebState> {
    Router::new()
        .route("/api/v1/tombstones", get(list_tombstones))
        .route("/api/v1/tombstones/enriched", get(list_tombstones_enriched_route))
        .route("/api/v1/tombstones/purge", post(purge_tombstones_route))
        .route("/api/v1/tombstones/restore-batch", post(restore_tombstones_batch_route))
        .route("/api/v1/tombstones/:tombstone_id/restore", post(restore_tombstone))
}

#[derive(Debug, Deserialize, Default)]
pub struct TombstoneListQuery {
    pub limit: Option<i64>,
    pub adult_mode: Option<String>,
    pub reason_kind: Option<String>,
    pub category: Option<String>,
    pub q: Option<String>,
    pub include_purged: Option<bool>,
}

#[derive(Debug, Deserialize, Default)]
pub struct TombstonePurgeReq {
    #[serde(default)]
    pub tombstone_ids: Vec<String>,
    pub purge_filter: Option<Value>,
    #[serde(default)]
    pub allow_reimport: bool,
}

#[derive(Debug, Deserialize, Default)]
pub struct TombstoneRestoreBatchReq {
    #[serde(default)]
    pub tombstone_ids: Vec<String>,
}

#[derive(sqlx::FromRow)]
struct EnrichedRow {
    tombstone_id: Uuid,
    scope: String,
    work_id: Option<Uuid>,
    reason: String,
    actor: String,
    created_at: DateTime<Utc>,
    media_type: String,
    title_snapshot: String,
    year_snapshot: Option<i32>,
    tmdb_snapshot: String,
    imdb_snapshot: String,
    identity_fingerprint: String,
    w_title: Option<String>,
    w_year: Option<i32>,
    w_media_type: Option<String>,
    w_primary_category: Option<String>,
    w_classification_state: Option<String>,
    w_tmdb_id: Option<String>,
    w_imdb_id: Option<String>,
    av_code: Option<String>,
    av_category: Option<String>,
}

fn classify_reason(reason: &str) -> (&'static str, &'static str) {
    let s = reason.trim();
    if ["空壳", "空目录", "合集壳", "目录空壳"].iter().any(|k| s.contains(k)) {
        ("empty_shell", "Emby 空目录/合集壳")
    } else if s.contains("批量") {
        ("batch", "批量清理")
    } else if s.contains("合并") || s.contains("去重") {
        ("merged", "合并去重")
    } else if s.is_empty() || ["手动", "删除", "回收站"].iter().any(|k| s.contains(k)) {
        ("manual", "手动删除")
    } else {
        ("other", "其他原因")
    }
}

fn infer_space(r: &EnrichedRow) -> &'static str {
    if r.w_classification_state.is_some() || r.w_primary_category.is_some() {
        let cls = r.w_classification_state.as_deref().unwrap_or("");
        if cls == "av" || r.w_primary_category.as_deref() == Some("AV") {
            return "av";
        }
        if cls == "midnight" || r.w_primary_category.as_deref() == Some("午夜剧场") {
            return "midnight";
        }
        return "regular";
    }
    let fp = r.identity_fingerprint.trim().to_ascii_lowercase();
    let mt = r.media_type.trim().to_ascii_lowercase();
    if fp.starts_with("av:") || fp.starts_with("av_title:") || mt == "av" || r.reason.to_ascii_lowercase().contains("av") {
        "av"
    } else if mt == "midnight" || r.reason.contains("午夜") {
        "midnight"
    } else {
        "regular"
    }
}

fn norm_title_key(title: &str) -> String {
    title
        .trim()
        .to_ascii_lowercase()
        .chars()
        .filter(|c| !matches!(c, ' ' | '-' | '_' | ':' | '：' | '·' | '\'' | '"' | '(' | ')' | '（' | '）' | '[' | ']' | '【' | '】'))
        .collect()
}

fn build_fingerprint(r: &EnrichedRow, space: &str) -> String {
    if !r.identity_fingerprint.trim().is_empty() {
        return r.identity_fingerprint.trim().chars().take(256).collect();
    }
    if space == "av" {
        if let Some(ref code) = r.av_code {
            let cu = code.trim().to_ascii_uppercase();
            if !cu.is_empty() && !cu.starts_with("EPISODIC:") {
                return format!("av:{cu}");
            }
        }
        let title = r.w_title.as_deref().unwrap_or(&r.title_snapshot);
        let nk = norm_title_key(title);
        return if nk.is_empty() { String::new() } else { format!("av_title:{nk}") };
    }
    let tmdb = r.w_tmdb_id.as_deref().filter(|s| !s.is_empty()).unwrap_or(&r.tmdb_snapshot);
    let imdb = r.w_imdb_id.as_deref().filter(|s| !s.is_empty()).unwrap_or(&r.imdb_snapshot);
    let mt = r.w_media_type.as_deref().filter(|s| !s.is_empty()).unwrap_or(&r.media_type);
    if !tmdb.is_empty() {
        return format!("tmdb:{mt}:{tmdb}");
    }
    if !imdb.is_empty() {
        return format!("imdb:{imdb}");
    }
    let title = r.w_title.as_deref().unwrap_or(&r.title_snapshot);
    let year = r.w_year.or(r.year_snapshot).unwrap_or(0);
    format!("title:{mt}:{}:{year}", norm_title_key(title))
}

async fn query_tombstones_enriched(
    pool: &sqlx::PgPool,
    adult_mode: Option<&str>,
    limit: i64,
    reason_kind: &str,
    category: &str,
    q: &str,
    include_purged: bool,
) -> VlResult<Value> {
    let scope = SpaceScope::from_web_mode_fail_closed(adult_mode);
    let target_space = scope.as_str();
    let lim = limit.clamp(1, 5000);

    let rows: Vec<EnrichedRow> = sqlx::query_as(
        "SELECT t.tombstone_id, t.scope, t.work_id, COALESCE(t.reason, '') AS reason, \
                COALESCE(t.actor, '') AS actor, t.created_at, \
                COALESCE(t.media_type, '') AS media_type, \
                COALESCE(t.title_snapshot, '') AS title_snapshot, \
                t.year_snapshot, \
                COALESCE(t.tmdb_snapshot, '') AS tmdb_snapshot, \
                COALESCE(t.imdb_snapshot, '') AS imdb_snapshot, \
                COALESCE(t.identity_fingerprint, '') AS identity_fingerprint, \
                w.canonical_title AS w_title, w.year AS w_year, w.media_type AS w_media_type, \
                w.primary_category AS w_primary_category, w.classification_state AS w_classification_state, \
                w.tmdb_id AS w_tmdb_id, w.imdb_id AS w_imdb_id, \
                am.canonical_code AS av_code, \
                am.primary_av_category AS av_category \
         FROM tombstones t \
         LEFT JOIN works w ON w.work_id = t.work_id \
         LEFT JOIN av_work_meta am ON am.work_id = t.work_id \
         WHERE t.active = TRUE \
         ORDER BY t.created_at DESC",
    )
    .fetch_all(pool)
    .await
    .map_err(|e| VlError::Db(format!("查询墓碑列表失败: {e}")))?;

    let rk_filter = reason_kind.trim();
    let cat_filter = category.trim();
    let q_low = q.trim().to_lowercase();

    let mut by_reason: HashMap<String, i64> = HashMap::new();
    let mut by_category: HashMap<String, i64> = HashMap::new();
    let mut purged_fingerprints: i64 = 0;
    let mut total_in_space: i64 = 0;
    let mut total_filtered: i64 = 0;
    let mut items = Vec::new();

    for r in rows {
        let sp = infer_space(&r);
        if sp != target_space {
            continue;
        }
        let is_purged = r.scope == "fingerprint";
        if is_purged {
            purged_fingerprints += 1;
            if !include_purged {
                continue;
            }
        }
        let (rk, rl) = if is_purged {
            ("purged_fingerprint", "已彻底清除（防复活屏蔽中）")
        } else {
            classify_reason(&r.reason)
        };

        let mut code = r
            .av_code
            .as_deref()
            .unwrap_or("")
            .trim()
            .to_ascii_uppercase();
        if code.is_empty() {
            if let Some(rest) = r.identity_fingerprint.strip_prefix("av:") {
                code = rest.trim().to_ascii_uppercase();
            }
        }

        let cat = if sp == "av" {
            if rk == "empty_shell" && code.is_empty() {
                "空壳/未分类"
            } else {
                let av_cat = r.av_category.as_deref().unwrap_or("").trim();
                if av_cat.is_empty() {
                    "未分类 AV"
                } else {
                    av_cat
                }
            }
        } else {
            let w_cat = r.w_primary_category.as_deref().unwrap_or("").trim();
            if !w_cat.is_empty() {
                w_cat
            } else if sp == "midnight" {
                "午夜剧场"
            } else {
                "未分类"
            }
        };

        total_in_space += 1;
        *by_reason.entry(rk.to_string()).or_insert(0) += 1;
        *by_category.entry(cat.to_string()).or_insert(0) += 1;

        if !rk_filter.is_empty() && rk_filter != "all" && rk != rk_filter {
            continue;
        }
        if !cat_filter.is_empty() && cat_filter != "all" && cat != cat_filter {
            continue;
        }
        let title = r
            .w_title
            .as_deref()
            .filter(|s| !s.is_empty())
            .unwrap_or(&r.title_snapshot);
        if !q_low.is_empty()
            && !title.to_lowercase().contains(&q_low)
            && !code.to_lowercase().contains(&q_low)
            && !r.reason.to_lowercase().contains(&q_low)
            && !cat.to_lowercase().contains(&q_low)
            && !r
                .work_id
                .map(|u| u.to_string())
                .unwrap_or_default()
                .to_lowercase()
                .contains(&q_low)
            && !r.identity_fingerprint.to_lowercase().contains(&q_low)
        {
            continue;
        }

        total_filtered += 1;
        if (items.len() as i64) < lim {
            let prefix = match sp {
                "av" => "/AV",
                "midnight" => "/midnight",
                _ => "/regular",
            };
            let poster_url = r
                .work_id
                .filter(|_| r.w_title.is_some())
                .map(|u| format!("{prefix}/emby/Items/{}/Images/Primary?raw=1", u.simple()))
                .unwrap_or_default();
            items.push(json!({
                "tombstone_id": r.tombstone_id.to_string(),
                "scope": r.scope,
                "work_id": r.work_id.map(|u| u.to_string()),
                "title": title,
                "year": r.w_year.or(r.year_snapshot),
                "media_type": r.w_media_type.as_deref().unwrap_or(&r.media_type),
                "category": cat,
                "category_label": cat,
                "primary_category": r.w_primary_category.as_deref().unwrap_or(""),
                "primary_av_category": r.av_category.as_deref().unwrap_or(""),
                "canonical_code": code,
                "poster_url": poster_url,
                "space": sp,
                "reason": r.reason,
                "reason_kind": rk,
                "reason_label": rl,
                "actor": r.actor,
                "is_purged": is_purged,
                "is_purged_fingerprint": is_purged,
                "identity_fingerprint": r.identity_fingerprint,
                "created_at": r.created_at.to_rfc3339(),
            }));
        }
    }

    Ok(json!({
        "space": target_space,
        "adult_mode": scope.adult_mode(),
        "total": total_filtered,
        "total_in_space": total_in_space,
        "purged_fingerprints": purged_fingerprints,
        "purged_fingerprint_count": purged_fingerprints,
        "facets": {
            "by_reason": by_reason.clone(),
            "by_category": by_category.clone(),
        },
        "reason_counts": by_reason,
        "category_counts": by_category,
        "items": items,
    }))
}

async fn list_tombstones(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Query(q): Query<TombstoneListQuery>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let res = query_tombstones_enriched(
        &st.pool,
        q.adult_mode.as_deref(),
        q.limit.unwrap_or(2000),
        q.reason_kind.as_deref().unwrap_or(""),
        q.category.as_deref().unwrap_or(""),
        q.q.as_deref().unwrap_or(""),
        q.include_purged.unwrap_or(false),
    )
    .await?;
    Ok(Json(res.get("items").cloned().unwrap_or_else(|| json!([]))))
}

async fn list_tombstones_enriched_route(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Query(q): Query<TombstoneListQuery>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let res = query_tombstones_enriched(
        &st.pool,
        q.adult_mode.as_deref(),
        q.limit.unwrap_or(2000),
        q.reason_kind.as_deref().unwrap_or(""),
        q.category.as_deref().unwrap_or(""),
        q.q.as_deref().unwrap_or(""),
        q.include_purged.unwrap_or(false),
    )
    .await?;
    Ok(Json(res))
}

async fn cascade_delete_work_tx(
    tx: &mut sqlx::Transaction<'_, sqlx::Postgres>,
    work_id: Uuid,
    keep_tombstone_id: Option<Uuid>,
) -> VlResult<Option<String>> {
    let pc_path: Option<(Option<String>,)> =
        sqlx::query_as("SELECT path FROM poster_cache WHERE work_id = $1")
            .bind(work_id)
            .fetch_optional(&mut **tx)
            .await
            .map_err(|e| VlError::Db(format!("读取海报缓存路径失败: {e}")))?;

    let ep_ids: Vec<Uuid> = sqlx::query_scalar("SELECT episode_id FROM episodes WHERE work_id = $1")
        .bind(work_id)
        .fetch_all(&mut **tx)
        .await
        .map_err(|e| VlError::Db(format!("查询剧集子表失败: {e}")))?;
    let rv_ids: Vec<Uuid> = sqlx::query_scalar("SELECT resource_id FROM resource_versions WHERE work_id = $1")
        .bind(work_id)
        .fetch_all(&mut **tx)
        .await
        .map_err(|e| VlError::Db(format!("查询资源版本子表失败: {e}")))?;

    sqlx::query("UPDATE works SET merged_into_work_id = NULL WHERE merged_into_work_id = $1")
        .bind(work_id)
        .execute(&mut **tx)
        .await
        .map_err(|e| VlError::Db(format!("解绑合并外键失败: {e}")))?;

    if !rv_ids.is_empty() || !ep_ids.is_empty() {
        sqlx::query("DELETE FROM resource_episode_links WHERE resource_id = ANY($1) OR episode_id = ANY($2)")
            .bind(&rv_ids)
            .bind(&ep_ids)
            .execute(&mut **tx)
            .await
            .map_err(|e| VlError::Db(format!("删除 resource_episode_links 失败: {e}")))?;
    }
    if !ep_ids.is_empty() {
        sqlx::query("DELETE FROM user_episode_state WHERE episode_id = ANY($1)")
            .bind(&ep_ids)
            .execute(&mut **tx)
            .await
            .map_err(|e| VlError::Db(format!("删除 user_episode_state 失败: {e}")))?;
    }

    for tbl in [
        "sync_outbox",
        "playback_events",
        "playback_routing_logs",
        "watch_events",
        "legacy_import_map",
    ] {
        let q_str = format!("DELETE FROM {tbl} WHERE work_id = $1");
        sqlx::query(&q_str)
            .bind(work_id)
            .execute(&mut **tx)
            .await
            .map_err(|e| VlError::Db(format!("清理 {tbl} 失败: {e}")))?;
    }

    sqlx::query("DELETE FROM file_fingerprints WHERE work_id = $1 OR resource_id = ANY($2)")
        .bind(work_id)
        .bind(&rv_ids)
        .execute(&mut **tx)
        .await
        .map_err(|e| VlError::Db(format!("清理 file_fingerprints 失败: {e}")))?;

    if let Some(keep_id) = keep_tombstone_id {
        sqlx::query(
            "DELETE FROM tombstones \
             WHERE (work_id = $1 OR episode_id = ANY($2) OR resource_id = ANY($3)) \
               AND tombstone_id <> $4",
        )
        .bind(work_id)
        .bind(&ep_ids)
        .bind(&rv_ids)
        .bind(keep_id)
        .execute(&mut **tx)
        .await
        .map_err(|e| VlError::Db(format!("清理重复墓碑失败: {e}")))?;
    } else {
        sqlx::query(
            "DELETE FROM tombstones WHERE work_id = $1 OR episode_id = ANY($2) OR resource_id = ANY($3)",
        )
        .bind(work_id)
        .bind(&ep_ids)
        .bind(&rv_ids)
        .execute(&mut **tx)
        .await
        .map_err(|e| VlError::Db(format!("清理关联墓碑失败: {e}")))?;
    }

    for tbl in [
        "episodes",
        "resource_versions",
        "external_ids",
        "intake_records",
        "subscription_intents",
        "favorites",
        "collection_items",
        "watch_state",
        "poster_cache",
        "work_source_membership",
        "user_work_state",
        "favorite_suppressions",
        "user_work_projection",
        "av_work_meta",
        "av_work_identifiers",
        "classification_decisions",
    ] {
        let q_str = format!("DELETE FROM {tbl} WHERE work_id = $1");
        sqlx::query(&q_str)
            .bind(work_id)
            .execute(&mut **tx)
            .await
            .map_err(|e| VlError::Db(format!("清理 {tbl} 失败: {e}")))?;
    }

    sqlx::query("DELETE FROM works WHERE work_id = $1")
        .bind(work_id)
        .execute(&mut **tx)
        .await
        .map_err(|e| VlError::Db(format!("删除 works 主档失败: {e}")))?;

    Ok(pc_path.and_then(|(p,)| p))
}

async fn purge_tombstones_route(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<TombstonePurgeReq>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;

    let mut target_ids: Vec<Uuid> = Vec::new();
    let mut seen: HashSet<Uuid> = HashSet::new();
    if !body.tombstone_ids.is_empty() {
        for raw in &body.tombstone_ids {
            if let Ok(id) = Uuid::parse_str(raw.trim()) {
                if seen.insert(id) {
                    target_ids.push(id);
                }
            }
        }
    } else if let Some(ref pf) = body.purge_filter {
        let res = query_tombstones_enriched(
            &st.pool,
            pf.get("adult_mode").and_then(Value::as_str),
            5000,
            pf.get("reason_kind").and_then(Value::as_str).unwrap_or(""),
            pf.get("category").and_then(Value::as_str).unwrap_or(""),
            pf.get("q").and_then(Value::as_str).unwrap_or(""),
            pf.get("include_purged").and_then(Value::as_bool).unwrap_or(false),
        )
        .await?;
        if let Some(arr) = res.get("items").and_then(Value::as_array) {
            for it in arr {
                if let Some(s) = it.get("tombstone_id").and_then(Value::as_str) {
                    if let Ok(id) = Uuid::parse_str(s) {
                        if seen.insert(id) {
                            target_ids.push(id);
                        }
                    }
                }
            }
        }
    }

    if target_ids.is_empty() {
        return Ok(Json(json!({
            "ok": true,
            "purged_tombstones": 0,
            "deleted_works": 0,
            "fingerprints_kept": 0,
            "fingerprints_removed": 0,
            "allow_reimport": body.allow_reimport,
        })));
    }

    let mut purged_tombstones: i64 = 0;
    let mut deleted_works: i64 = 0;
    let mut fingerprints_kept: i64 = 0;
    let mut fingerprints_removed: i64 = 0;
    let mut files_to_delete: Vec<(Uuid, Option<String>)> = Vec::new();

    let mut tx = st
        .pool
        .begin()
        .await
        .map_err(|e| VlError::Db(format!("开启彻底清除事务失败: {e}")))?;

    for tid in target_ids {
        let row_opt: Option<EnrichedRow> = sqlx::query_as(
            "SELECT t.tombstone_id, t.scope, t.work_id, COALESCE(t.reason, '') AS reason, \
                    COALESCE(t.actor, '') AS actor, t.created_at, \
                    COALESCE(t.media_type, '') AS media_type, \
                    COALESCE(t.title_snapshot, '') AS title_snapshot, \
                    t.year_snapshot, \
                    COALESCE(t.tmdb_snapshot, '') AS tmdb_snapshot, \
                    COALESCE(t.imdb_snapshot, '') AS imdb_snapshot, \
                    COALESCE(t.identity_fingerprint, '') AS identity_fingerprint, \
                    w.canonical_title AS w_title, w.year AS w_year, w.media_type AS w_media_type, \
                    w.primary_category AS w_primary_category, w.classification_state AS w_classification_state, \
                    w.tmdb_id AS w_tmdb_id, w.imdb_id AS w_imdb_id, \
                    am.canonical_code AS av_code, \
                    am.primary_av_category AS av_category \
             FROM tombstones t \
             LEFT JOIN works w ON w.work_id = t.work_id \
             LEFT JOIN av_work_meta am ON am.work_id = t.work_id \
             WHERE t.tombstone_id = $1 AND t.active = TRUE",
        )
        .bind(tid)
        .fetch_optional(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("锁定墓碑失败: {e}")))?;

        let Some(r) = row_opt else { continue };

        if body.allow_reimport {
            if let Some(wid) = r.work_id {
                let pc = cascade_delete_work_tx(&mut tx, wid, None).await?;
                files_to_delete.push((wid, pc));
                deleted_works += 1;
            }
            sqlx::query("DELETE FROM tombstones WHERE tombstone_id = $1")
                .bind(tid)
                .execute(&mut *tx)
                .await
                .map_err(|e| VlError::Db(format!("删除防复活指纹失败: {e}")))?;
            fingerprints_removed += 1;
            purged_tombstones += 1;
        } else {
            // C4 默认铁律：保留轻量防复活指纹行（scope='fingerprint', work_id=NULL）
            let sp = infer_space(&r);
            let fp = build_fingerprint(&r, sp);
            let title_snap: String = r
                .w_title
                .as_deref()
                .filter(|s| !s.is_empty())
                .unwrap_or(&r.title_snapshot)
                .chars()
                .take(512)
                .collect();
            let year_snap = r.year_snapshot.or(r.w_year);
            let tmdb_snap = if !r.tmdb_snapshot.is_empty() {
                r.tmdb_snapshot.clone()
            } else {
                r.w_tmdb_id.clone().unwrap_or_default()
            };
            let imdb_snap = if !r.imdb_snapshot.is_empty() {
                r.imdb_snapshot.clone()
            } else {
                r.w_imdb_id.clone().unwrap_or_default()
            };
            let mt_snap = match sp {
                "av" => "av",
                "midnight" => "midnight",
                _ => r.w_media_type.as_deref().unwrap_or(&r.media_type),
            };

            sqlx::query(
                "UPDATE tombstones \
                 SET scope = 'fingerprint', work_id = NULL, episode_id = NULL, resource_id = NULL, \
                     active = TRUE, title_snapshot = $2, year_snapshot = $3, \
                     tmdb_snapshot = $4, imdb_snapshot = $5, media_type = $6, \
                     identity_fingerprint = $7 \
                 WHERE tombstone_id = $1",
            )
            .bind(tid)
            .bind(&title_snap)
            .bind(year_snap)
            .bind(&tmdb_snap)
            .bind(&imdb_snap)
            .bind(mt_snap)
            .bind(&fp)
            .execute(&mut *tx)
            .await
            .map_err(|e| VlError::Db(format!("保存防复活指纹失败: {e}")))?;

            if let Some(wid) = r.work_id {
                let pc = cascade_delete_work_tx(&mut tx, wid, Some(tid)).await?;
                files_to_delete.push((wid, pc));
                deleted_works += 1;
            }
            fingerprints_kept += 1;
            purged_tombstones += 1;
        }
    }

    tx.commit()
        .await
        .map_err(|e| VlError::Db(format!("提交彻底清除事务失败: {e}")))?;

    // 事务提交后再清理磁盘海报文件，不阻塞 DB 连接
    for (wid, pc_path) in files_to_delete {
        let mut cands: Vec<PathBuf> = Vec::new();
        if let Some(p) = pc_path.filter(|s| !s.trim().is_empty()) {
            cands.push(PathBuf::from(p));
        }
        let hex_id = wid.simple().to_string();
        for sp in ["regular", "midnight", "av", ""] {
            let base = if sp.is_empty() {
                st.cfg.poster_dir.clone()
            } else {
                st.cfg.poster_dir.join(sp)
            };
            for ext in ["jpg", "jpeg", "png", "webp"] {
                cands.push(base.join(format!("{wid}.{ext}")));
                cands.push(base.join(format!("{hex_id}.{ext}")));
            }
        }
        for fp in cands {
            let _ = tokio::fs::remove_file(fp).await;
        }
    }

    st.cache.invalidate_all();
    Ok(Json(json!({
        "ok": true,
        "purged_tombstones": purged_tombstones,
        "deleted_works": deleted_works,
        "fingerprints_kept": fingerprints_kept,
        "fingerprints_removed": fingerprints_removed,
        "allow_reimport": body.allow_reimport,
    })))
}

async fn restore_tombstones_batch_route(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<TombstoneRestoreBatchReq>,
) -> VlResult<Json<Value>> {
    let auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let mut restored: i64 = 0;
    let mut skipped_purged: i64 = 0;

    let mut tx = st
        .pool
        .begin()
        .await
        .map_err(|e| VlError::Db(format!("开启批量恢复事务失败: {e}")))?;

    for raw in &body.tombstone_ids {
        let Ok(tid) = Uuid::parse_str(raw.trim()) else {
            continue;
        };
        let row_opt: Option<(String, Option<Uuid>, bool)> =
            sqlx::query_as("SELECT scope, work_id, active FROM tombstones WHERE tombstone_id = $1 FOR UPDATE")
                .bind(tid)
                .fetch_optional(&mut *tx)
                .await
                .map_err(|e| VlError::Db(format!("查询墓碑失败: {e}")))?;
        let Some((scope, work_id, active)) = row_opt else {
            continue;
        };
        if !active {
            continue;
        }
        if scope == "fingerprint" || work_id.is_none() {
            skipped_purged += 1;
            continue;
        }
        sqlx::query(
            "UPDATE tombstones SET active = FALSE, restored_at = NOW(), restored_by = $2 WHERE tombstone_id = $1",
        )
        .bind(tid)
        .bind(&auth.user.username)
        .execute(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("恢复墓碑失败: {e}")))?;
        restored += 1;
    }

    tx.commit()
        .await
        .map_err(|e| VlError::Db(format!("提交批量恢复事务失败: {e}")))?;

    st.cache.invalidate_all();
    Ok(Json(json!({
        "ok": true,
        "restored": restored,
        "skipped_purged": skipped_purged,
    })))
}

async fn restore_tombstone(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(tombstone_id): Path<String>,
) -> Response {
    let auth = match require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await {
        Ok(a) => a,
        Err(e) => return e.into_response(),
    };
    let tid = match parse_uuid(&tombstone_id, "tombstone_id") {
        Ok(id) => id,
        Err(e) => return e.into_response(),
    };
    let row_opt: Result<Option<(String, Option<Uuid>)>, _> =
        sqlx::query_as("SELECT scope, work_id FROM tombstones WHERE tombstone_id = $1")
            .bind(tid)
            .fetch_optional(&st.pool)
            .await;
    let (scope, work_id) = match row_opt {
        Ok(Some(v)) => v,
        Ok(None) => return VlError::NotFound("tombstone not found".into()).into_response(),
        Err(e) => return VlError::Db(format!("查询墓碑失败: {e}")).into_response(),
    };
    if scope == "fingerprint" || work_id.is_none() {
        return json_error(
            StatusCode::CONFLICT,
            "该条目已彻底清除仅留防复活指纹，无法恢复主档（可选择解除防复活后重新同步）",
        );
    }
    if let Err(e) = sqlx::query(
        "UPDATE tombstones SET active = FALSE, restored_at = NOW(), restored_by = $2 WHERE tombstone_id = $1",
    )
    .bind(tid)
    .bind(&auth.user.username)
    .execute(&st.pool)
    .await
    {
        return VlError::Db(format!("恢复墓碑失败: {e}")).into_response();
    }
    st.cache.invalidate_all();
    Json(json!({ "ok": true })).into_response()
}
