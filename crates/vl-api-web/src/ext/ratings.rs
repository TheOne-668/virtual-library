use std::collections::HashMap;
use std::net::SocketAddr;

use axum::extract::{ConnectInfo, Extension, Path, Query, State};
use axum::http::HeaderMap;
use axum::routing::get;
use axum::{Json, Router};
use chrono::{DateTime, Utc};
use serde::Deserialize;
use serde_json::{json, Value};
use sqlx::QueryBuilder;
use uuid::Uuid;
use vl_core::{SpaceScope, VlError, VlResult};
use vl_domain::{rating_pyramid_flags, work_image_url};

use crate::core_routes::{
    category_top_group, derive_watch_status, display_av_category, favorite_intent_of,
};
use crate::WebState;

use super::common::{enforce_space_access, parse_uuid, push_space_filter, require_auth};

pub fn router() -> Router<WebState> {
    Router::new()
        .route("/api/v1/ratings/summary", get(ratings_summary))
        .route("/api/v1/ratings/works", get(ratings_works))
}

#[derive(Debug, Deserialize, Default)]
pub struct RatingsSummaryQuery {
    pub adult_mode: Option<String>,
    pub space: Option<String>,
}

#[derive(Debug, Deserialize, Default)]
pub struct RatingsWorksQuery {
    pub mode: Option<String>,
    pub tier: Option<String>,
    pub score: Option<i32>,
    pub category: Option<String>,
    pub q: Option<String>,
    pub sort_by: Option<String>,
    pub adult_mode: Option<String>,
    pub space: Option<String>,
    pub page: Option<i64>,
    pub page_size: Option<i64>,
}

#[derive(Debug, Deserialize)]
pub struct FlagToggleReq {
    pub value: bool,
}

#[derive(sqlx::FromRow)]
struct RatingWorkRow {
    work_id: Uuid,
    canonical_title: String,
    original_title: String,
    media_type: String,
    year: Option<i32>,
    rating: Option<f64>,
    personal_rating: Option<f64>,
    personal_note: String,
    rewatch_worthy: Option<bool>,
    rewatch_count: Option<i32>,
    is_favorite: bool,
    is_played: bool,
    playback_position_ticks: Option<i64>,
    last_played_at: Option<DateTime<Utc>>,
    primary_category: String,
    meta_json: Value,
    av_code: Option<String>,
    av_category: Option<String>,
    av_has_zh_sub: Option<bool>,
    av_studio: Option<String>,
}

async fn load_space_works(
    pool: &sqlx::PgPool,
    space: SpaceScope,
    kids_policy: Option<&Value>,
) -> VlResult<Vec<RatingWorkRow>> {
    let mut qb = QueryBuilder::new(
        "SELECT w.work_id, w.canonical_title, w.original_title, w.media_type, w.year, \
                w.rating, w.personal_rating, COALESCE(w.personal_note, '') AS personal_note, \
                w.rewatch_worthy, w.rewatch_count, \
                w.is_favorite, w.is_played, w.playback_position_ticks, w.last_played_at, \
                w.primary_category, COALESCE(w.meta_json, '{}'::jsonb) AS meta_json, \
                am.canonical_code AS av_code, am.primary_av_category AS av_category, \
                am.has_zh_sub AS av_has_zh_sub, am.studio AS av_studio \
         FROM works w LEFT JOIN av_work_meta am ON am.work_id = w.work_id WHERE 1=1",
    );
    push_space_filter(&mut qb, space);
    if let Some(kp) = kids_policy {
        vl_db::models::push_kids_work_filter(&mut qb, kp);
    }
    qb.build_query_as()
        .fetch_all(pool)
        .await
        .map_err(|e| VlError::Db(format!("查询评分作品失败: {e}")))
}

async fn ratings_summary(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Query(q): Query<RatingsSummaryQuery>,
) -> VlResult<Json<Value>> {
    let auth = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let scope = SpaceScope::from_web_mode_fail_closed(q.space.as_deref().or(q.adult_mode.as_deref()));
    enforce_space_access(&auth, scope)?;

    let kids_policy = auth.user.is_kids.then_some(&auth.user.kids_policy);
    let mut works = load_space_works(&st.pool, scope, kids_policy).await?;
    works.sort_by(|a, b| {
        b.rewatch_count
            .unwrap_or(0)
            .cmp(&a.rewatch_count.unwrap_or(0))
            .then_with(|| {
                b.rating
                    .unwrap_or(0.0)
                    .partial_cmp(&a.rating.unwrap_or(0.0))
                    .unwrap_or(std::cmp::Ordering::Equal)
            })
            .then_with(|| b.year.unwrap_or(0).cmp(&a.year.unwrap_or(0)))
    });

    let mut dist = [0i64; 11];
    let mut anchors: HashMap<String, Vec<String>> =
        (1..=10).map(|i| (i.to_string(), Vec::new())).collect();
    let mut p_scores: Vec<f64> = Vec::new();
    let mut pub_scores: Vec<f64> = Vec::new();
    let mut diffs: Vec<f64> = Vec::new();
    let mut favorite_count: i64 = 0;
    let mut rewatch_count: i64 = 0;
    let mut unrated_played_count: i64 = 0;
    let (mut t10, mut t9, mut t8, mut t67, mut t15) = (0i64, 0i64, 0i64, 0i64, 0i64);

    for w in &works {
        let sc = w.personal_rating.unwrap_or(0.0).round() as i32;
        if w.is_favorite {
            favorite_count += 1;
        }
        if w.rewatch_worthy.unwrap_or(false) || sc >= 9 {
            rewatch_count += 1;
        }
        if w.is_played && sc <= 0 {
            unrated_played_count += 1;
        }
        if sc > 0 {
            let clamped = sc.clamp(1, 10) as usize;
            dist[clamped] += 1;
            p_scores.push(clamped as f64);
            if let Some(pub_r) = w.rating {
                pub_scores.push(pub_r);
                diffs.push(clamped as f64 - pub_r);
            }
            match clamped {
                10 => t10 += 1,
                9 => t9 += 1,
                8 => t8 += 1,
                6 | 7 => t67 += 1,
                _ => t15 += 1,
            }
            if let Some(list) = anchors.get_mut(&clamped.to_string()) {
                if list.len() < 4 {
                    list.push(w.canonical_title.clone());
                }
            }
        }
    }

    let round2 = |xs: &[f64]| -> f64 {
        if xs.is_empty() {
            0.0
        } else {
            ((xs.iter().sum::<f64>() / xs.len() as f64) * 100.0).round() / 100.0
        }
    };
    let distribution: Vec<Value> = (1..=10)
        .rev()
        .map(|i| json!({ "score": i, "count": dist[i] }))
        .collect();

    Ok(Json(json!({
        "adult_mode": scope.adult_mode(),
        "rated_count": p_scores.len(),
        "favorite_count": favorite_count,
        "rewatch_count": rewatch_count,
        "unrated_played_count": unrated_played_count,
        "hall_count": dist[10],
        "avg_personal": round2(&p_scores),
        "avg_public": round2(&pub_scores),
        "bias_vs_public": round2(&diffs),
        "distribution": distribution,
        "tier_counts": {
            "10": t10,
            "9": t9,
            "8": t8,
            "6_7": t67,
            "1_5": t15,
        },
        "anchors": anchors,
    })))
}

async fn ratings_works(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Query(q): Query<RatingsWorksQuery>,
) -> VlResult<Json<Value>> {
    let auth = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let scope = SpaceScope::from_web_mode_fail_closed(q.space.as_deref().or(q.adult_mode.as_deref()));
    enforce_space_access(&auth, scope)?;

    let mode = q.mode.as_deref().unwrap_or("rated");
    let tier = q.tier.as_deref().unwrap_or("all");
    let score = q.score.unwrap_or(0).clamp(0, 10);
    let q_low = q.q.as_deref().unwrap_or("").trim().to_ascii_lowercase();
    let cat_filter = q.category.as_deref().unwrap_or("").trim();
    let page = q.page.unwrap_or(1).max(1);
    let page_size = q.page_size.unwrap_or(30).clamp(1, 100);

    let kids_policy = auth.user.is_kids.then_some(&auth.user.kids_policy);
    let all = load_space_works(&st.pool, scope, kids_policy).await?;
    let mut rows: Vec<RatingWorkRow> = all
        .into_iter()
        .filter(|w| {
            let sc = w.personal_rating.unwrap_or(0.0).round() as i32;
            let keep_mode = if mode == "unrated" {
                w.is_played && sc <= 0
            } else if tier == "favorite" {
                w.is_favorite
            } else if tier == "rewatch" {
                w.rewatch_worthy.unwrap_or(false) || sc >= 9
            } else if sc <= 0 {
                false
            } else if score > 0 {
                sc == score
            } else {
                match tier {
                    "10" => sc == 10,
                    "9" => sc == 9,
                    "8" => sc == 8,
                    "6_7" => (6..=7).contains(&sc),
                    "1_5" => (1..=5).contains(&sc),
                    _ => true,
                }
            };
            if !keep_mode {
                return false;
            }
            if !q_low.is_empty()
                && !w.canonical_title.to_ascii_lowercase().contains(&q_low)
                && !w.original_title.to_ascii_lowercase().contains(&q_low)
            {
                return false;
            }
            true
        })
        .collect();

    let mut category_counts: HashMap<String, i64> = HashMap::new();
    for w in &rows {
        *category_counts.entry(w.primary_category.clone()).or_insert(0) += 1;
    }
    if !cat_filter.is_empty() {
        rows.retain(|w| w.primary_category == cat_filter);
    }

    match q.sort_by.as_deref().unwrap_or("my_rating") {
        "rating" => rows.sort_by(|a, b| {
            b.rating
                .unwrap_or(0.0)
                .partial_cmp(&a.rating.unwrap_or(0.0))
                .unwrap_or(std::cmp::Ordering::Equal)
        }),
        "year" => rows.sort_by(|a, b| b.year.unwrap_or(0).cmp(&a.year.unwrap_or(0))),
        _ => rows.sort_by(|a, b| {
            b.personal_rating
                .unwrap_or(0.0)
                .partial_cmp(&a.personal_rating.unwrap_or(0.0))
                .unwrap_or(std::cmp::Ordering::Equal)
                .then_with(|| {
                    b.rating
                        .unwrap_or(0.0)
                        .partial_cmp(&a.rating.unwrap_or(0.0))
                        .unwrap_or(std::cmp::Ordering::Equal)
                })
        }),
    }

    let total = rows.len() as i64;
    let start = ((page - 1) * page_size) as usize;
    let items: Vec<Value> = rows
        .into_iter()
        .skip(start)
        .take(page_size as usize)
        .map(|w| {
            let flags = rating_pyramid_flags(w.personal_rating, w.rewatch_worthy.unwrap_or(false));
            let pr_i = w.personal_rating.map(|v| v.round() as i64).filter(|&v| v > 0);
            let pub_r = w.rating.filter(|&v| v > 0.0);
            let diff = match (pr_i, pub_r) {
                (Some(p), Some(r)) => Some(((p as f64 - r) * 10.0).round() / 10.0),
                _ => None,
            };
            let is_av = matches!(scope, SpaceScope::Av);
            let av_cat = w
                .av_category
                .as_deref()
                .map(display_av_category)
                .filter(|s| !s.is_empty());
            let disp_cat = if is_av {
                av_cat.clone().unwrap_or_else(|| "日本有码".into())
            } else {
                w.primary_category.clone()
            };
            let top_group = if is_av {
                disp_cat.clone()
            } else {
                category_top_group(&w.primary_category, &w.media_type).to_string()
            };
            let av_meta = if is_av {
                json!({
                    "canonical_code": w.av_code.as_deref().unwrap_or(""),
                    "primary_av_category": disp_cat,
                    "has_zh_sub": w.av_has_zh_sub.unwrap_or(false),
                    "studio": w.av_studio.as_deref().unwrap_or(""),
                })
            } else {
                Value::Null
            };
            let ws_val = derive_watch_status(
                w.is_played,
                w.playback_position_ticks.unwrap_or(0),
                &w.meta_json,
                false,
                false,
            );
            let watch_bucket = match ws_val {
                "watched" => "finished",
                "watching" => "watching",
                "want" => "queued",
                _ => "",
            };
            json!({
                "work_id": w.work_id.to_string(),
                "title": w.canonical_title,
                "original_title": w.original_title,
                "media_type": w.media_type,
                "year": w.year,
                "category": disp_cat,
                "primary_category": w.primary_category,
                "top_group": top_group,
                "av_meta": av_meta,
                "rating": pub_r,
                "personal_rating": pr_i,
                "diff": diff,
                "rewatch_worthy": flags.rewatch_pool,
                "hall_of_fame": flags.hall_of_fame,
                "rewatch_count": w.rewatch_count.unwrap_or(0),
                "personal_note": w.personal_note,
                "is_favorite": w.is_favorite,
                "favorite_intent": favorite_intent_of(w.is_favorite, &w.meta_json, scope),
                "is_played": w.is_played,
                "is_finished": w.is_played,
                "watch_status": ws_val,
                "watch_bucket": watch_bucket,
                "last_played_at": w.last_played_at.map(|d| d.to_rfc3339()),
                "poster_url": work_image_url(scope, &w.work_id.simple().to_string(), "Primary", Some("raw=1")),
            })
        })
        .collect();

    Ok(Json(json!({
        "adult_mode": scope.adult_mode(),
        "total": total,
        "page": page,
        "page_size": page_size,
        "category_counts": category_counts,
        "items": items,
    })))
}

#[allow(dead_code)]
async fn set_work_favorite(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(work_id): Path<String>,
    Json(body): Json<FlagToggleReq>,
) -> VlResult<Json<Value>> {
    let auth = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let wid = parse_uuid(&work_id, "work_id")?;

    let mut tx = st
        .pool
        .begin()
        .await
        .map_err(|e| VlError::Db(format!("开启收藏事务失败: {e}")))?;

    let w_opt: Option<(Option<String>, String, bool)> = sqlx::query_as(
        "SELECT classification_state, primary_category, is_favorite FROM works WHERE work_id = $1",
    )
    .bind(wid)
    .fetch_optional(&mut *tx)
    .await
    .map_err(|e| VlError::Db(format!("查询作品失败: {e}")))?;
    let Some((cls, cat, w_fav)) = w_opt else {
        return Err(VlError::NotFound("work not found".into()));
    };

    let space = if cls.as_deref() == Some("av") || cat == "AV" {
        SpaceScope::Av
    } else if cls.as_deref() == Some("midnight") || cat == "午夜剧场" {
        SpaceScope::Midnight
    } else {
        SpaceScope::Regular
    };
    enforce_space_access(&auth, space)?;

    let (cur_fav, cur_intent): (bool, String) = sqlx::query_as(
        "SELECT is_favorite, COALESCE(favorite_intent, '') FROM user_work_state WHERE user_id = $1 AND work_id = $2",
    )
    .bind(auth.user.user_id)
    .bind(wid)
    .fetch_optional(&mut *tx)
    .await
    .map_err(|e| VlError::Db(format!("读取用户收藏态失败: {e}")))?
    .unwrap_or((w_fav && auth.is_super(), String::new()));

    // C7：外服 want 在 VL 再点升级 loved，再点才取消
    let next_val = if !body.value && cur_fav && cur_intent == "want" {
        true
    } else {
        body.value
    };
    let next_intent = if next_val { "loved" } else { "" };

    sqlx::query(
        "INSERT INTO user_work_state (user_id, work_id, is_favorite, favorite_intent, favorite_suppressed, updated_at) \
         VALUES ($1, $2, $3, $4, FALSE, NOW()) \
         ON CONFLICT (user_id, work_id) DO UPDATE \
         SET is_favorite = EXCLUDED.is_favorite, favorite_intent = EXCLUDED.favorite_intent, updated_at = NOW()",
    )
    .bind(auth.user.user_id)
    .bind(wid)
    .bind(next_val)
    .bind(next_intent)
    .execute(&mut *tx)
    .await
    .map_err(|e| VlError::Db(format!("更新 user_work_state 收藏失败: {e}")))?;

    if auth.is_super() {
        sqlx::query("UPDATE works SET is_favorite = $2, updated_at = NOW() WHERE work_id = $1")
            .bind(wid)
            .bind(next_val)
            .execute(&mut *tx)
            .await
            .map_err(|e| VlError::Db(format!("更新 works 收藏失败: {e}")))?;
        if next_val {
            sqlx::query(
                "INSERT INTO favorites (work_id, note, created_at) VALUES ($1, '管理台收藏', NOW()) \
                 ON CONFLICT (work_id) DO NOTHING",
            )
            .bind(wid)
            .execute(&mut *tx)
            .await
            .map_err(|e| VlError::Db(format!("写入 favorites 表失败: {e}")))?;
        } else {
            sqlx::query("DELETE FROM favorites WHERE work_id = $1")
                .bind(wid)
                .execute(&mut *tx)
                .await
                .map_err(|e| VlError::Db(format!("清理 favorites 表失败: {e}")))?;
        }
    }

    tx.commit()
        .await
        .map_err(|e| VlError::Db(format!("提交收藏事务失败: {e}")))?;

    st.cache.invalidate_all();
    Ok(Json(json!({
        "ok": true,
        "work_id": wid.to_string(),
        "is_favorite": next_val,
        "favorite_intent": next_intent,
    })))
}
