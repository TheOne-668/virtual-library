use axum::body::Bytes;
use axum::extract::{Path, State};
use axum::http::{HeaderMap, Uri};
use axum::{Extension, Json};
use chrono::Utc;
use serde_json::{json, Value};
use tracing::warn;
use uuid::Uuid;
use vl_core::{SpaceScope, VlError, VlResult};
use vl_db::models::AuthUser;
use vl_db::repo::app_state::{get_state, set_state};

use crate::auth::require_emby_auth;
use crate::helpers::{
    fmt_emby_dt, load_work_by_id_in_space, parse_uuid_hex, player_is_movie, require_space,
    AV_EP_PREFIX, EP_PREFIX, SEASON_PREFIX,
};
use crate::{EmbyState, RequestSpace};

/// `POST /Users/{user_id}/FavoriteItems/{item_id}` & `/emby/...`
pub async fn mark_favorite(
    State(st): State<EmbyState>,
    Path((_user_id, item_id)): Path<(String, String)>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<Json<Value>> {
    let scope = require_space(space)?;
    let user = require_emby_auth(&st, &headers, uri.query(), Some(scope)).await?;
    let res = set_favorite(&st, scope, &user, &item_id, true).await?;
    Ok(Json(res))
}

/// `DELETE /Users/{user_id}/FavoriteItems/{item_id}` & `POST .../Delete` (+ `/emby/...`)
pub async fn unmark_favorite(
    State(st): State<EmbyState>,
    Path((_user_id, item_id)): Path<(String, String)>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<Json<Value>> {
    let scope = require_space(space)?;
    let user = require_emby_auth(&st, &headers, uri.query(), Some(scope)).await?;
    let res = set_favorite(&st, scope, &user, &item_id, false).await?;
    Ok(Json(res))
}

/// `POST /Users/{user_id}/PlayedItems/{item_id}` & `/emby/...`
pub async fn mark_played(
    State(st): State<EmbyState>,
    Path((_user_id, item_id)): Path<(String, String)>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<Json<Value>> {
    let scope = require_space(space)?;
    let user = require_emby_auth(&st, &headers, uri.query(), Some(scope)).await?;
    let res = set_played(&st, scope, &user, &item_id, true).await?;
    Ok(Json(res))
}

/// `DELETE /Users/{user_id}/PlayedItems/{item_id}` & `POST .../Delete` (+ `/emby/...`)
pub async fn unmark_played(
    State(st): State<EmbyState>,
    Path((_user_id, item_id)): Path<(String, String)>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<Json<Value>> {
    let scope = require_space(space)?;
    let user = require_emby_auth(&st, &headers, uri.query(), Some(scope)).await?;
    let res = set_played(&st, scope, &user, &item_id, false).await?;
    Ok(Json(res))
}

/// `POST /Users/{user_id}/Items/{item_id}/UserData` & `/emby/...`
pub async fn update_item_userdata(
    State(st): State<EmbyState>,
    Path((_user_id, item_id)): Path<(String, String)>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
    body_bytes: Bytes,
) -> VlResult<Json<Value>> {
    let scope = require_space(space)?;
    let user = require_emby_auth(&st, &headers, uri.query(), Some(scope)).await?;
    let body: Value = serde_json::from_slice(&body_bytes).unwrap_or_else(|_| json!({}));

    // 先验证条目存在且属本空间
    let _ = current_userdata(&st, scope, &user, &item_id).await?;

    if let Some(fav) = body.get("IsFavorite").and_then(|v| v.as_bool()) {
        set_favorite(&st, scope, &user, &item_id, fav).await?;
    }
    if let Some(played) = body.get("Played").and_then(|v| v.as_bool()) {
        set_played(&st, scope, &user, &item_id, played).await?;
    }
    if body.get("Rating").is_some() {
        set_rating(&st, scope, &user, &item_id, body.get("Rating")).await?;
    }
    let pos_opt = body
        .get("PlaybackPositionTicks")
        .or_else(|| body.get("PositionTicks"))
        .and_then(|v| v.as_i64().or_else(|| v.as_f64().map(|f| f as i64)));
    let pc_opt = body.get("PlayCount").and_then(|v| v.as_i64());
    if pos_opt.is_some() || pc_opt.is_some() {
        let cur = current_userdata(&st, scope, &user, &item_id).await?;
        let pos = pos_opt
            .unwrap_or_else(|| cur.get("PlaybackPositionTicks").and_then(|v| v.as_i64()).unwrap_or(0))
            .max(0);
        set_progress(&st, scope, &user, &item_id, pos, pc_opt.map(|x| x.max(0) as i32)).await?;
    }

    let out = current_userdata(&st, scope, &user, &item_id).await?;
    Ok(Json(out))
}

async fn resolve_work_uuid(st: &EmbyState, item_id: &str) -> Option<Uuid> {
    let clean = item_id.strip_prefix(AV_EP_PREFIX).unwrap_or(item_id);
    if let Some(ep_hex) = clean.strip_prefix(EP_PREFIX) {
        let eid = parse_uuid_hex(ep_hex)?;
        let row: Option<(Uuid,)> = sqlx::query_as("SELECT work_id FROM episodes WHERE episode_id = $1")
            .bind(eid)
            .fetch_optional(&st.pool)
            .await
            .ok()?;
        return row.map(|(w,)| w);
    }
    if let Some(rest) = clean.strip_prefix(SEASON_PREFIX) {
        let (wid_s, _) = rest.rsplit_once('_')?;
        return parse_uuid_hex(wid_s);
    }
    if let Some(id) = parse_uuid_hex(clean) {
        let exists: Option<(Uuid,)> = sqlx::query_as("SELECT work_id FROM works WHERE work_id = $1")
            .bind(id)
            .fetch_optional(&st.pool)
            .await
            .ok()?;
        if exists.is_some() {
            return Some(id);
        }
        let ep_w: Option<(Uuid,)> = sqlx::query_as("SELECT work_id FROM episodes WHERE episode_id = $1")
            .bind(id)
            .fetch_optional(&st.pool)
            .await
            .ok()?;
        return ep_w.map(|(w,)| w);
    }
    None
}

async fn set_favorite(
    st: &EmbyState,
    scope: SpaceScope,
    user: &AuthUser,
    item_id: &str,
    fav: bool,
) -> VlResult<Value> {
    let wid_opt = resolve_work_uuid(st, item_id).await;
    let Some(wid) = wid_opt else {
        // 兼容演职员收藏（按空间隔离存 app_state.favorite_persons）
        if let Some(res) = toggle_person_favorite(st, scope, item_id, fav).await? {
            return Ok(res);
        }
        return Err(VlError::NotFound("item not found".into()));
    };

    let w = load_work_by_id_in_space(&st.pool, scope, wid, true)
        .await?
        .ok_or_else(|| VlError::NotFound("work not found".into()))?;

    if user.is_admin() {
        sqlx::query("UPDATE works SET is_favorite = $1, updated_at = NOW() WHERE work_id = $2")
            .bind(fav)
            .bind(wid)
            .execute(&st.pool)
            .await
            .map_err(|e| VlError::Db(format!("更新收藏失败: {e}")))?;
        if fav {
            let _ = sqlx::query(
                "INSERT INTO favorites (work_id, note, created_at) VALUES ($1, 'VL 虚拟服收藏', NOW()) \
                 ON CONFLICT (work_id) DO NOTHING",
            )
            .bind(wid)
            .execute(&st.pool)
            .await;
            let _ = sqlx::query(
                "DELETE FROM favorite_suppressions WHERE user_id = $1 AND work_id = $2",
            )
            .bind(user.user_id)
            .bind(wid)
            .execute(&st.pool)
            .await;
        } else {
            let _ = sqlx::query("DELETE FROM favorites WHERE work_id = $1")
                .bind(wid)
                .execute(&st.pool)
                .await;
            let _ = sqlx::query(
                "INSERT INTO favorite_suppressions (user_id, work_id, reason, suppressed_at) \
                 VALUES ($1, $2, 'emby_unfavorite', NOW()) \
                 ON CONFLICT (user_id, work_id) DO UPDATE SET suppressed_at = NOW()",
            )
            .bind(user.user_id)
            .bind(wid)
            .execute(&st.pool)
            .await;
        }
    } else {
        sqlx::query(
            "INSERT INTO user_work_state (user_id, work_id, is_favorite, favorite_intent, updated_at) \
             VALUES ($1, $2, $3, $4, NOW()) \
             ON CONFLICT (user_id, work_id) DO UPDATE SET is_favorite = EXCLUDED.is_favorite, favorite_intent = EXCLUDED.favorite_intent, updated_at = NOW()",
        )
        .bind(user.user_id)
        .bind(wid)
        .bind(fav)
        .bind(if fav { "loved" } else { "" })
        .execute(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("更新用户收藏失败: {e}")))?;
    }

    st.cache.invalidate_all();
    let pos = w.playback_position_ticks.unwrap_or(0).max(0);
    let played = w.is_played;
    let mut out = json!({
        "PlaybackPositionTicks": pos,
        "PlayCount": if played { 1 } else { 0 },
        "IsFavorite": fav,
        "Played": played,
        "PlayedPercentage": if played { 100.0 } else { 0.0 },
        "Key": item_id,
    });
    if let Some(lp) = fmt_emby_dt(w.last_played_at) {
        out["LastPlayedDate"] = Value::String(lp);
    }
    Ok(out)
}

async fn toggle_person_favorite(
    st: &EmbyState,
    scope: SpaceScope,
    item_id: &str,
    fav: bool,
) -> VlResult<Option<Value>> {
    let pid_low = item_id.trim().to_lowercase();
    let mut raw = get_state(&st.pool, "favorite_persons")
        .await
        .ok()
        .flatten()
        .unwrap_or_else(|| json!({ "items": [] }));
    let items = raw
        .get_mut("items")
        .and_then(|v| v.as_array_mut());
    let Some(arr) = items else {
        return Ok(None);
    };
    let sc = scope.as_str();
    if !fav {
        let before = arr.len();
        arr.retain(|p| {
            let pid = p.get("person_id").and_then(|v| v.as_str()).unwrap_or("").to_lowercase();
            let psc = p.get("scope").and_then(|v| v.as_str()).unwrap_or("regular");
            !(pid == pid_low && psc.eq_ignore_ascii_case(sc))
        });
        if arr.len() != before {
            let _ = set_state(&st.pool, "favorite_persons", &raw).await;
            return Ok(Some(json!({
                "PlaybackPositionTicks": 0,
                "PlayCount": 0,
                "IsFavorite": false,
                "Played": false,
                "Key": item_id,
            })));
        }
    }
    Ok(None)
}

async fn set_played(
    st: &EmbyState,
    scope: SpaceScope,
    user: &AuthUser,
    item_id: &str,
    played: bool,
) -> VlResult<Value> {
    let clean = item_id.strip_prefix(AV_EP_PREFIX).unwrap_or(item_id);
    let now = Utc::now();

    if let Some(ep_hex) = clean.strip_prefix(EP_PREFIX) {
        let eid = parse_uuid_hex(ep_hex).ok_or_else(|| VlError::NotFound("episode not found".into()))?;
        let ep_row: Option<(Uuid, bool)> = sqlx::query_as(
            "SELECT work_id, COALESCE(is_played, FALSE) FROM episodes WHERE episode_id = $1",
        )
        .bind(eid)
        .fetch_optional(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("查询单集失败: {e}")))?;
        let Some((wid, was_played)) = ep_row else {
            return Err(VlError::NotFound("episode not found".into()));
        };
        let w = load_work_by_id_in_space(&st.pool, scope, wid, true)
            .await?
            .ok_or_else(|| VlError::NotFound("work not found".into()))?;

        if user.is_admin() {
            if was_played != played {
                sqlx::query(
                    "UPDATE episodes SET is_played = $1, last_played_source = 'manual', \
                     playback_position_ticks = CASE WHEN $1 THEN 0 ELSE playback_position_ticks END, \
                     last_played_at = CASE WHEN $1 THEN NOW() ELSE last_played_at END \
                     WHERE episode_id = $2",
                )
                .bind(played)
                .bind(eid)
                .execute(&st.pool)
                .await
                .map_err(|e| VlError::Db(format!("更新单集已看失败: {e}")))?;
                let _ = sqlx::query(
                    "INSERT INTO watch_events (id, work_id, episode_id, kind, detail, created_at) \
                     VALUES ($1, $2, $3, $4, '{}'::jsonb, NOW())",
                )
                .bind(Uuid::new_v4())
                .bind(wid)
                .bind(eid)
                .bind(if played { "played" } else { "unplayed" })
                .execute(&st.pool)
                .await;
                if scope != SpaceScope::Av && played {
                    warn!(work_id = %wid, episode_id = %eid, "Trakt 单集已看回推待接通");
                }
            }
        } else {
            sqlx::query(
                "INSERT INTO user_episode_state (user_id, episode_id, is_played, playback_position_ticks, last_played_at, manual_locked, last_played_source, updated_at) \
                 VALUES ($1, $2, $3, 0, CASE WHEN $3 THEN NOW() ELSE NULL END, TRUE, 'manual', NOW()) \
                 ON CONFLICT (user_id, episode_id) DO UPDATE SET is_played = EXCLUDED.is_played, playback_position_ticks = 0, manual_locked = TRUE, updated_at = NOW()",
            )
            .bind(user.user_id)
            .bind(eid)
            .bind(played)
            .execute(&st.pool)
            .await
            .map_err(|e| VlError::Db(format!("更新用户单集已看失败: {e}")))?;
        }
        st.cache.invalidate_all();
        return Ok(json!({
            "PlaybackPositionTicks": 0,
            "PlayCount": if played { 1 } else { 0 },
            "IsFavorite": w.is_favorite,
            "Played": played,
            "PlayedPercentage": if played { 100.0 } else { 0.0 },
            "LastPlayedDate": if played { fmt_emby_dt(Some(now)) } else { None },
            "Key": item_id,
        }));
    }

    let wid = resolve_work_uuid(st, item_id)
        .await
        .ok_or_else(|| VlError::NotFound("work not found".into()))?;
    let w = load_work_by_id_in_space(&st.pool, scope, wid, true)
        .await?
        .ok_or_else(|| VlError::NotFound("work not found".into()))?;

    if user.is_admin() {
        if w.is_played != played {
            sqlx::query(
                "UPDATE works SET is_played = $1, last_played_source = 'manual', \
                 playback_position_ticks = CASE WHEN $1 THEN 0 ELSE playback_position_ticks END, \
                 last_played_at = CASE WHEN $1 THEN NOW() ELSE last_played_at END, \
                 rewatch_count = CASE WHEN $1 THEN COALESCE(rewatch_count, 0) + 1 ELSE rewatch_count END, \
                 updated_at = NOW() \
                 WHERE work_id = $2",
            )
            .bind(played)
            .bind(wid)
            .execute(&st.pool)
            .await
            .map_err(|e| VlError::Db(format!("更新已看失败: {e}")))?;

            if !player_is_movie(&w) {
                let _ = sqlx::query(
                    "UPDATE episodes SET is_played = $1, last_played_source = 'manual', \
                     playback_position_ticks = CASE WHEN $1 THEN 0 ELSE playback_position_ticks END, \
                     last_played_at = CASE WHEN $1 THEN NOW() ELSE last_played_at END \
                     WHERE work_id = $2",
                )
                .bind(played)
                .bind(wid)
                .execute(&st.pool)
                .await;
            }
            let _ = sqlx::query(
                "INSERT INTO watch_state (work_id, status, progress_seconds, updated_at) \
                 VALUES ($1, $2, 0, NOW()) \
                 ON CONFLICT (work_id) DO UPDATE SET status = EXCLUDED.status, progress_seconds = 0, updated_at = NOW()",
            )
            .bind(wid)
            .bind(if played { "watched" } else { "unwatched" })
            .execute(&st.pool)
            .await;
            let _ = sqlx::query(
                "INSERT INTO watch_events (id, work_id, kind, detail, created_at) \
                 VALUES ($1, $2, $3, '{}'::jsonb, NOW())",
            )
            .bind(Uuid::new_v4())
            .bind(wid)
            .bind(if played { "played" } else { "unplayed" })
            .execute(&st.pool)
            .await;
            if scope != SpaceScope::Av && played {
                warn!(work_id = %wid, "Trakt 已看回推待接通");
            }
        }
    } else {
        sqlx::query(
            "INSERT INTO user_work_state (user_id, work_id, is_played, playback_position_ticks, last_played_at, manual_locked, last_played_source, updated_at) \
             VALUES ($1, $2, $3, 0, CASE WHEN $3 THEN NOW() ELSE NULL END, TRUE, 'manual', NOW()) \
             ON CONFLICT (user_id, work_id) DO UPDATE SET is_played = EXCLUDED.is_played, playback_position_ticks = 0, manual_locked = TRUE, updated_at = NOW()",
        )
        .bind(user.user_id)
        .bind(wid)
        .bind(played)
        .execute(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("更新用户已看失败: {e}")))?;
    }

    st.cache.invalidate_all();
    Ok(json!({
        "PlaybackPositionTicks": 0,
        "PlayCount": if played { 1 } else { 0 },
        "IsFavorite": w.is_favorite,
        "Played": played,
        "PlayedPercentage": if played { 100.0 } else { 0.0 },
        "LastPlayedDate": if played { fmt_emby_dt(Some(now)) } else { None },
        "Key": item_id,
    }))
}

async fn set_rating(
    st: &EmbyState,
    scope: SpaceScope,
    user: &AuthUser,
    item_id: &str,
    rating: Option<&Value>,
) -> VlResult<()> {
    let wid = resolve_work_uuid(st, item_id)
        .await
        .ok_or_else(|| VlError::NotFound("item not found".into()))?;
    let _w = load_work_by_id_in_space(&st.pool, scope, wid, true)
        .await?
        .ok_or_else(|| VlError::NotFound("work not found".into()))?;

    let val: Option<f64> = match rating {
        None | Some(Value::Null) => None,
        Some(v) => {
            let fv = v
                .as_f64()
                .ok_or_else(|| VlError::BadRequest("bad rating".into()))?;
            if fv <= 0.0 {
                None
            } else {
                Some(fv.clamp(1.0, 10.0))
            }
        }
    };

    if user.is_admin() {
        let auto_fav = val.map(|x| x >= 8.0).unwrap_or(false);
        let auto_rewatch = val.map(|x| x >= 9.0).unwrap_or(false);
        sqlx::query(
            "UPDATE works SET personal_rating = $1, personal_rating_updated_at = NOW(), \
             is_favorite = CASE WHEN $2 THEN TRUE ELSE is_favorite END, \
             rewatch_worthy = CASE WHEN $3 THEN TRUE ELSE rewatch_worthy END, \
             updated_at = NOW() WHERE work_id = $4",
        )
        .bind(val)
        .bind(auto_fav)
        .bind(auto_rewatch)
        .bind(wid)
        .execute(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("更新评分失败: {e}")))?;
        if scope != SpaceScope::Av {
            warn!(work_id = %wid, ?val, "Trakt 评分回推待接通");
        }
    } else {
        let int_val = val.map(|x| x.round() as i32);
        sqlx::query(
            "INSERT INTO user_work_state (user_id, work_id, personal_rating, personal_rating_updated_at, updated_at) \
             VALUES ($1, $2, $3, NOW(), NOW()) \
             ON CONFLICT (user_id, work_id) DO UPDATE SET personal_rating = EXCLUDED.personal_rating, personal_rating_updated_at = NOW(), updated_at = NOW()",
        )
        .bind(user.user_id)
        .bind(wid)
        .bind(int_val)
        .execute(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("更新用户评分失败: {e}")))?;
    }
    st.cache.invalidate_all();
    Ok(())
}

pub async fn set_progress(
    st: &EmbyState,
    scope: SpaceScope,
    user: &AuthUser,
    item_id: &str,
    pos: i64,
    play_count: Option<i32>,
) -> VlResult<()> {
    let clean = item_id.strip_prefix(AV_EP_PREFIX).unwrap_or(item_id);
    if let Some(ep_hex) = clean.strip_prefix(EP_PREFIX) {
        let eid = parse_uuid_hex(ep_hex).ok_or_else(|| VlError::NotFound("episode not found".into()))?;
        if user.is_admin() {
            sqlx::query(
                "UPDATE episodes SET playback_position_ticks = $1, \
                 last_played_at = CASE WHEN $1 > 0 THEN NOW() ELSE last_played_at END, \
                 last_played_source = CASE WHEN $1 > 0 THEN 'vidora' ELSE last_played_source END \
                 WHERE episode_id = $2",
            )
            .bind(pos)
            .bind(eid)
            .execute(&st.pool)
            .await
            .map_err(|e| VlError::Db(format!("更新单集进度失败: {e}")))?;
        } else {
            sqlx::query(
                "INSERT INTO user_episode_state (user_id, episode_id, playback_position_ticks, last_played_at, last_played_source, updated_at) \
                 VALUES ($1, $2, $3, CASE WHEN $3 > 0 THEN NOW() ELSE NULL END, 'vidora', NOW()) \
                 ON CONFLICT (user_id, episode_id) DO UPDATE SET playback_position_ticks = EXCLUDED.playback_position_ticks, updated_at = NOW()",
            )
            .bind(user.user_id)
            .bind(eid)
            .bind(pos)
            .execute(&st.pool)
            .await
            .map_err(|e| VlError::Db(format!("更新用户单集进度失败: {e}")))?;
        }
        return Ok(());
    }

    let wid = resolve_work_uuid(st, item_id)
        .await
        .ok_or_else(|| VlError::NotFound("work not found".into()))?;
    let _w = load_work_by_id_in_space(&st.pool, scope, wid, true)
        .await?
        .ok_or_else(|| VlError::NotFound("work not found".into()))?;

    if user.is_admin() {
        sqlx::query(
            "UPDATE works SET playback_position_ticks = $1, \
             last_played_at = CASE WHEN $1 > 0 THEN NOW() ELSE last_played_at END, \
             last_played_source = CASE WHEN $1 > 0 THEN 'vidora' ELSE last_played_source END, \
             rewatch_count = COALESCE($2, rewatch_count), \
             meta_json = CASE WHEN $1 >= 300000000 AND is_played = FALSE THEN jsonb_set(COALESCE(meta_json, '{}'::jsonb), '{watch_status}', '\"watching\"'::jsonb, true) ELSE meta_json END, \
             updated_at = NOW() WHERE work_id = $3",
        )
        .bind(pos)
        .bind(play_count)
        .bind(wid)
        .execute(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("更新作品进度失败: {e}")))?;
        if pos >= 300_000_000 {
            let _ = sqlx::query(
                "INSERT INTO watch_state (work_id, status, progress_seconds, updated_at) \
                 VALUES ($1, 'watching', $2, NOW()) \
                 ON CONFLICT (work_id) DO UPDATE SET \
                   status = CASE WHEN watch_state.status = 'watched' THEN 'watched' ELSE 'watching' END, \
                   progress_seconds = EXCLUDED.progress_seconds, \
                   updated_at = NOW()",
            )
            .bind(wid)
            .bind((pos / 10_000_000) as i32)
            .execute(&st.pool)
            .await;
        }
    } else {
        sqlx::query(
            "INSERT INTO user_work_state (user_id, work_id, playback_position_ticks, last_played_at, rewatch_count, last_played_source, updated_at) \
             VALUES ($1, $2, $3, CASE WHEN $3 > 0 THEN NOW() ELSE NULL END, COALESCE($4, 0), 'vidora', NOW()) \
             ON CONFLICT (user_id, work_id) DO UPDATE SET playback_position_ticks = EXCLUDED.playback_position_ticks, \
             rewatch_count = COALESCE($4, user_work_state.rewatch_count), updated_at = NOW()",
        )
        .bind(user.user_id)
        .bind(wid)
        .bind(pos)
        .bind(play_count)
        .execute(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("更新用户作品进度失败: {e}")))?;
    }
    st.cache.invalidate_all();
    Ok(())
}

async fn current_userdata(
    st: &EmbyState,
    scope: SpaceScope,
    user: &AuthUser,
    item_id: &str,
) -> VlResult<Value> {
    let clean = item_id.strip_prefix(AV_EP_PREFIX).unwrap_or(item_id);
    if let Some(ep_hex) = clean.strip_prefix(EP_PREFIX) {
        let eid = parse_uuid_hex(ep_hex).ok_or_else(|| VlError::NotFound("episode not found".into()))?;
        let row: Option<(Uuid, bool, i64, Option<chrono::DateTime<Utc>>)> = sqlx::query_as(
            "SELECT work_id, COALESCE(is_played, FALSE), COALESCE(playback_position_ticks, 0), last_played_at \
             FROM episodes WHERE episode_id = $1",
        )
        .bind(eid)
        .fetch_optional(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("查询单集 UserData 失败: {e}")))?;
        let Some((wid, played, pos, lp)) = row else {
            return Err(VlError::NotFound("episode not found".into()));
        };
        let w = load_work_by_id_in_space(&st.pool, scope, wid, true)
            .await?
            .ok_or_else(|| VlError::NotFound("work not found".into()))?;
        return Ok(json!({
            "PlaybackPositionTicks": pos,
            "PlayCount": if played { 1 } else { 0 },
            "IsFavorite": w.is_favorite,
            "Played": played,
            "PlayedPercentage": if played { 100.0 } else { 0.0 },
            "LastPlayedDate": fmt_emby_dt(lp),
            "Key": item_id,
        }));
    }

    let wid = resolve_work_uuid(st, item_id)
        .await
        .ok_or_else(|| VlError::NotFound("item not found".into()))?;
    let w = load_work_by_id_in_space(&st.pool, scope, wid, true)
        .await?
        .ok_or_else(|| VlError::NotFound("work not found".into()))?;
    let _ = user;
    let pos = w.playback_position_ticks.unwrap_or(0).max(0);
    let mut out = json!({
        "PlaybackPositionTicks": pos,
        "PlayCount": (if w.is_played { 1 } else { 0 }).max(w.rewatch_count.unwrap_or(0)),
        "IsFavorite": w.is_favorite,
        "Played": w.is_played,
        "PlayedPercentage": if w.is_played { 100.0 } else { 0.0 },
        "Key": item_id,
    });
    if let Some(lp) = fmt_emby_dt(w.last_played_at) {
        out["LastPlayedDate"] = Value::String(lp);
    }
    if let Some(r) = w.personal_rating {
        out["Rating"] = json!(r);
    }
    Ok(out)
}
