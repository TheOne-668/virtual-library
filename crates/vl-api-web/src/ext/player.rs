use std::collections::{HashMap, HashSet};
use std::net::SocketAddr;

use axum::body::Bytes;
use axum::extract::{ConnectInfo, Extension, Path, Query, State};
use axum::http::HeaderMap;
use axum::routing::{get, post};
use axum::{Json, Router};
use chrono::{DateTime, Utc};
use serde::Deserialize;
use serde_json::{json, Value};
use sqlx::QueryBuilder;
use uuid::Uuid;
use vl_core::{
    sign_playback_ticket, SpaceScope, VlError, VlResult, DEFAULT_TICKET_TTL_SECS,
};
use vl_db::repo::app_state::{get_state, set_state};
use vl_domain::work_image_url;

use crate::WebState;

use super::common::{
    enforce_space_access, parse_space_strict, parse_uuid, personal_state_key, push_space_filter,
    require_auth,
};

pub fn router() -> Router<WebState> {
    Router::new()
        .route("/api/v1/discover/feed", get(player_discover_feed))
        .route("/api/v1/works/batch-match", post(player_batch_match))
        .route("/api/v1/works/:work_id/playback-ticket", post(player_playback_ticket))
        .route("/api/v1/import/lite-vault", post(player_import_lite_vault))
}

const AV_NON_STANDARD_CATS: &[&str] = &[
    "成人短剧",
    "探花约拍",
    "网红博主",
    "国产剧情",
    "私拍自拍",
    "中文主播",
    "韩国 BJ",
    "欧美主播",
    "其他精选",
];

#[derive(Debug, Deserialize, Default)]
pub struct DiscoverFeedQuery {
    pub adult_mode: Option<String>,
    pub limit: Option<i64>,
}

#[derive(Debug, Deserialize)]
pub struct BatchMatchReq {
    #[serde(default = "default_exclude")]
    pub adult_mode: String,
    #[serde(default)]
    pub keys: Vec<String>,
}

fn default_exclude() -> String {
    "exclude".into()
}

#[derive(Debug, Deserialize, Default)]
pub struct LiteVaultImportReq {
    #[serde(default = "default_schema_v1")]
    pub schema_version: i32,
    #[serde(default)]
    pub works: Vec<Value>,
    #[serde(default)]
    pub collections: Vec<Value>,
    #[serde(default)]
    pub favorite_persons: Vec<Value>,
}

fn default_schema_v1() -> i32 {
    1
}

#[derive(sqlx::FromRow)]
struct CompanionWorkRow {
    work_id: Uuid,
    media_type: String,
    canonical_title: String,
    year: Option<i32>,
    rating: Option<f64>,
    personal_rating: Option<f64>,
    tmdb_id: String,
    imdb_id: String,
    primary_category: String,
    asset_status: String,
    best_quality: String,
    is_favorite: bool,
    is_played: bool,
    rewatch_worthy: Option<bool>,
    playback_position_ticks: Option<i64>,
    last_played_at: Option<DateTime<Utc>>,
    created_at: DateTime<Utc>,
    updated_at: DateTime<Utc>,
    av_code: Option<String>,
    av_cat: Option<String>,
    av_playable: Option<bool>,
}

async fn load_scoped_companion_works(
    pool: &sqlx::PgPool,
    space: SpaceScope,
) -> VlResult<Vec<CompanionWorkRow>> {
    let mut qb = QueryBuilder::new(
        "SELECT w.work_id, w.media_type, w.canonical_title, w.year, w.rating, w.personal_rating, \
                COALESCE(w.tmdb_id, '') AS tmdb_id, COALESCE(w.imdb_id, '') AS imdb_id, \
                COALESCE(w.primary_category, '') AS primary_category, \
                COALESCE(w.asset_status, 'owned') AS asset_status, \
                COALESCE(w.best_quality, '') AS best_quality, \
                w.is_favorite, w.is_played, w.rewatch_worthy, w.playback_position_ticks, \
                w.last_played_at, w.created_at, w.updated_at, \
                am.canonical_code AS av_code, am.primary_av_category AS av_cat, am.is_playable AS av_playable \
         FROM works w \
         LEFT JOIN av_work_meta am ON am.work_id = w.work_id \
         WHERE 1=1",
    );
    push_space_filter(&mut qb, space);
    qb.build_query_as()
        .fetch_all(pool)
        .await
        .map_err(|e| VlError::Db(format!("查询发现流作品失败: {e}")))
}

fn canonical_key(w: &CompanionWorkRow, is_av: bool) -> String {
    if is_av {
        if let Some(ref code) = w.av_code {
            let c = code.trim();
            if !c.is_empty() && !c.starts_with("EPISODIC:") {
                return format!("code:{}", c.to_ascii_uppercase());
            }
        }
    }
    if !w.tmdb_id.trim().is_empty() {
        let mt = if w.media_type == "tv" { "tv" } else { "movie" };
        return format!("tmdb:{mt}:{}", w.tmdb_id.trim());
    }
    if !w.imdb_id.trim().is_empty() {
        return format!("imdb:{}", w.imdb_id.trim().to_ascii_lowercase());
    }
    format!("work:{}", w.work_id)
}

fn feed_card(w: &CompanionWorkRow, space: SpaceScope, rank: Option<usize>) -> Value {
    let is_av = matches!(space, SpaceScope::Av);
    let hex_id = w.work_id.simple().to_string();
    let cat = if is_av {
        w.av_cat.as_deref().filter(|s| !s.is_empty()).unwrap_or(&w.primary_category)
    } else {
        &w.primary_category
    };
    let playable = if is_av {
        w.av_playable.unwrap_or(w.asset_status == "owned")
    } else {
        w.asset_status == "owned"
    };
    let mut obj = json!({
        "work_id": w.work_id.to_string(),
        "emby_id": hex_id,
        "canonical_key": canonical_key(w, is_av),
        "media_type": w.media_type,
        "title": w.canonical_title,
        "year": w.year,
        "rating": w.rating,
        "personal_rating": w.personal_rating,
        "category": cat,
        "best_quality": w.best_quality,
        "is_favorite": w.is_favorite,
        "is_played": w.is_played,
        "in_library": playable,
        "is_playable": playable,
        "poster_url": work_image_url(space, &hex_id, "Primary", Some("raw=1")),
        "backdrop_url": work_image_url(space, &hex_id, "Backdrop", None),
    });
    if let Some(r) = rank {
        obj["rank"] = json!(r);
    }
    obj
}

fn normalize_match_key(raw: &str) -> (&'static str, String) {
    let s = raw.trim();
    if s.is_empty() {
        return ("", String::new());
    }
    let low = s.to_ascii_lowercase();
    if let Some(rest) = low.strip_prefix("tmdb:movie:") {
        return ("tmdb_movie", s[s.len() - rest.len()..].trim().to_string());
    }
    if let Some(rest) = low.strip_prefix("tmdb:tv:") {
        return ("tmdb_tv", s[s.len() - rest.len()..].trim().to_string());
    }
    if let Some(rest) = low.strip_prefix("tmdb:") {
        return ("tmdb_any", s[s.len() - rest.len()..].trim().to_string());
    }
    if let Some(rest) = low.strip_prefix("imdb:") {
        return ("imdb", rest.trim().to_string());
    }
    if let Some(rest) = low.strip_prefix("code:") {
        return ("code", rest.trim().to_ascii_uppercase());
    }
    if let Some(rest) = low.strip_prefix("work:") {
        return ("work", s[s.len() - rest.len()..].trim().to_string());
    }
    if low.starts_with("tt") && low.len() >= 7 && low[2..].chars().all(|c| c.is_ascii_digit()) {
        return ("imdb", low);
    }
    if s.chars().all(|c| c.is_ascii_digit()) {
        return ("tmdb_any", s.to_string());
    }
    ("code", s.to_ascii_uppercase())
}

/// VL Open Discover Feed v1（接入 moka 60s 缓存，写操作通过 `cache.invalidate_all()` 实时失效）。
async fn player_discover_feed(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Query(q): Query<DiscoverFeedQuery>,
) -> VlResult<Json<Value>> {
    let auth = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let space = parse_space_strict(q.adult_mode.as_deref(), true)?;
    enforce_space_access(&auth, space)?;

    let lim = q.limit.unwrap_or(20).clamp(5, 40) as usize;
    let bucket_60s = (super::common::now_unix_secs() / 60.0) as u64;
    let cache_key = format!("discover-feed:{}:{}:{}:{}", space.as_str(), lim, st.cache.epoch(), bucket_60s);
    if let Some(hit) = st.cache.get_json(&cache_key).await {
        return Ok(Json(hit));
    }

    let is_av = matches!(space, SpaceScope::Av);
    let scoped = load_scoped_companion_works(&st.pool, space).await?;

    let is_hero = |w: &CompanionWorkRow| -> bool {
        if !is_av {
            return w.asset_status == "owned";
        }
        let playable = w.av_playable.unwrap_or(w.asset_status == "owned");
        if !playable {
            return false;
        }
        let cat = w.av_cat.as_deref().unwrap_or("");
        if AV_NON_STANDARD_CATS.contains(&cat) {
            return false;
        }
        let has_code = w.av_code.as_deref().map(|c| !c.is_empty() && !c.starts_with("EPISODIC:")).unwrap_or(false);
        has_code || matches!(cat, "国产传媒" | "2D 里番" | "3D 动漫" | "VR专区" | "院线三级" | "R18综艺")
    };

    let mut hero_pool: Vec<&CompanionWorkRow> = scoped.iter().filter(|w| is_hero(w)).collect();
    hero_pool.sort_by(|a, b| {
        b.is_favorite
            .cmp(&a.is_favorite)
            .then_with(|| b.personal_rating.unwrap_or(0.0).partial_cmp(&a.personal_rating.unwrap_or(0.0)).unwrap_or(std::cmp::Ordering::Equal))
            .then_with(|| b.rating.unwrap_or(0.0).partial_cmp(&a.rating.unwrap_or(0.0)).unwrap_or(std::cmp::Ordering::Equal))
            .then_with(|| b.created_at.cmp(&a.created_at))
    });
    let hero_items: Vec<Value> = hero_pool.into_iter().take(8).map(|w| feed_card(w, space, None)).collect();

    let mut in_prog: Vec<&CompanionWorkRow> = scoped
        .iter()
        .filter(|w| w.playback_position_ticks.unwrap_or(0) > 0 && !w.is_played)
        .collect();
    in_prog.sort_by(|a, b| b.last_played_at.unwrap_or(b.updated_at).cmp(&a.last_played_at.unwrap_or(a.updated_at)));
    let continue_items: Vec<Value> = in_prog.into_iter().take(lim.min(12)).map(|w| feed_card(w, space, None)).collect();

    let mut recent_pool: Vec<&CompanionWorkRow> = scoped
        .iter()
        .filter(|w| if is_av { is_hero(w) } else { w.asset_status == "owned" })
        .collect();
    recent_pool.sort_by(|a, b| b.created_at.cmp(&a.created_at));
    let recent_items: Vec<Value> = recent_pool.into_iter().take(lim).map(|w| feed_card(w, space, None)).collect();

    let mut ranked_pool: Vec<&CompanionWorkRow> = scoped
        .iter()
        .filter(|w| w.personal_rating.is_some() || w.rating.is_some())
        .collect();
    ranked_pool.sort_by(|a, b| {
        let sa = a.personal_rating.unwrap_or(0.0) * 1.2 + a.rating.unwrap_or(0.0);
        let sb = b.personal_rating.unwrap_or(0.0) * 1.2 + b.rating.unwrap_or(0.0);
        sb.partial_cmp(&sa)
            .unwrap_or(std::cmp::Ordering::Equal)
            .then_with(|| b.rewatch_worthy.unwrap_or(false).cmp(&a.rewatch_worthy.unwrap_or(false)))
            .then_with(|| b.is_favorite.cmp(&a.is_favorite))
    });
    let ranked_items: Vec<Value> = ranked_pool
        .into_iter()
        .take(lim.min(15))
        .enumerate()
        .map(|(i, w)| feed_card(w, space, Some(i + 1)))
        .collect();

    let scoped_wids: HashSet<Uuid> = scoped.iter().map(|w| w.work_id).collect();
    let owner_filter: Option<Uuid> = if auth.is_super() { None } else { Some(auth.user.user_id) };
    let cols: Vec<(Uuid, Option<Uuid>, String, String)> = sqlx::query_as(
        "SELECT collection_id, owner_user_id, name, description FROM collections ORDER BY updated_at DESC",
    )
    .fetch_all(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询片单失败: {e}")))?;

    let ci_rows: Vec<(Uuid, Uuid)> =
        sqlx::query_as("SELECT collection_id, work_id FROM collection_items")
            .fetch_all(&st.pool)
            .await
            .map_err(|e| VlError::Db(format!("查询片单作品关联失败: {e}")))?;
    let mut col_to_wids: HashMap<Uuid, Vec<Uuid>> = HashMap::new();
    for (cid, wid) in ci_rows {
        if scoped_wids.contains(&wid) {
            col_to_wids.entry(cid).or_default().push(wid);
        }
    }

    let mut curated_lists = Vec::new();
    for (cid, owner_uid, name, desc) in cols {
        if owner_uid != owner_filter {
            continue;
        }
        if let Some(wids) = col_to_wids.get(&cid) {
            if !wids.is_empty() {
                curated_lists.push(json!({
                    "collection_id": cid.to_string(),
                    "title": name,
                    "description": desc,
                    "item_count": wids.len(),
                    "cover_url": work_image_url(space, &wids[0].simple().to_string(), "Primary", Some("raw=1")),
                }));
            }
        }
    }

    let mut category_aspects = serde_json::Map::new();
    if is_av {
        for &c in vl_domain::DEFAULT_LANDSCAPE_AV_CATEGORIES {
            category_aspects.insert(c.to_string(), json!("landscape"));
        }
    }
    let space_meta = json!({
        "id": space.as_str(),
        "display_name": match space {
            SpaceScope::Av => "私人典藏",
            SpaceScope::Midnight => "午夜影院",
            SpaceScope::Regular => "标准影视",
        },
        "accent_hex": match space {
            SpaceScope::Av => "#F472B6",
            SpaceScope::Midnight => "#A78BFA",
            SpaceScope::Regular => "#60A5FA",
        },
        "default_aspect": "portrait",
        "supports_virtual_series": is_av,
        "force_landscape_categories": if is_av { json!(vl_domain::FORCE_LANDSCAPE_AV_CATEGORIES) } else { json!([]) },
        "category_aspects": Value::Object(category_aspects),
    });

    let mut sections = Vec::new();
    if !hero_items.is_empty() {
        sections.push(json!({ "id": "hero", "style": "hero_carousel", "title": "精选推荐", "items": hero_items }));
    }
    if !continue_items.is_empty() {
        sections.push(json!({ "id": "continue", "style": "rail_continue", "title": "继续观看", "items": continue_items }));
    }
    if !recent_items.is_empty() {
        sections.push(json!({ "id": "recent", "style": "rail_poster", "title": "最近入库", "items": recent_items }));
    }
    if !ranked_items.is_empty() {
        sections.push(json!({ "id": "top_rated", "style": "rail_ranked", "title": "高分榜单", "items": ranked_items }));
    }
    if !curated_lists.is_empty() {
        sections.push(json!({ "id": "collections", "style": "curated_lists", "title": "我的片单", "items": curated_lists }));
    }

    let payload = json!({
        "ok": true,
        "schema_version": 1,
        "space": space_meta,
        "sections": sections,
    });
    st.cache.set_json(cache_key, payload.clone()).await;
    Ok(Json(payload))
}

async fn player_batch_match(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<BatchMatchReq>,
) -> VlResult<Json<Value>> {
    let auth = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let space = parse_space_strict(Some(&body.adult_mode), true)?;
    enforce_space_access(&auth, space)?;

    let cleaned: Vec<String> = body
        .keys
        .into_iter()
        .map(|k| k.trim().to_string())
        .filter(|k| !k.is_empty())
        .take(100)
        .collect();
    if cleaned.is_empty() {
        return Err(VlError::BadRequest("keys 不能为空".into()));
    }

    let is_av = matches!(space, SpaceScope::Av);
    let scoped = load_scoped_companion_works(&st.pool, space).await?;

    let mut by_work_id: HashMap<String, &CompanionWorkRow> = HashMap::new();
    let mut by_tmdb_typed: HashMap<(&'static str, String), &CompanionWorkRow> = HashMap::new();
    let mut by_tmdb_any: HashMap<String, &CompanionWorkRow> = HashMap::new();
    let mut by_imdb: HashMap<String, &CompanionWorkRow> = HashMap::new();
    let mut by_code: HashMap<String, &CompanionWorkRow> = HashMap::new();

    for w in &scoped {
        by_work_id.insert(w.work_id.to_string(), w);
        if !w.tmdb_id.trim().is_empty() {
            let tid = w.tmdb_id.trim().to_string();
            let mt = if w.media_type == "tv" { "tv" } else { "movie" };
            by_tmdb_typed.entry((mt, tid.clone())).or_insert(w);
            by_tmdb_any.entry(tid).or_insert(w);
        }
        if !w.imdb_id.trim().is_empty() {
            by_imdb.entry(w.imdb_id.trim().to_ascii_lowercase()).or_insert(w);
        }
        if is_av {
            if let Some(ref code) = w.av_code {
                let c = code.trim().to_ascii_uppercase();
                if !c.is_empty() {
                    by_code.entry(c).or_insert(w);
                }
            }
        }
    }

    let mut matched: HashMap<String, &CompanionWorkRow> = HashMap::new();
    let mut hit_wids: Vec<Uuid> = Vec::new();
    let mut hit_set: HashSet<Uuid> = HashSet::new();

    for orig_k in cleaned {
        let (kind, val) = normalize_match_key(&orig_k);
        let hit = match kind {
            "work" => by_work_id.get(&val).copied(),
            "tmdb_movie" => by_tmdb_typed.get(&("movie", val.clone())).copied().or_else(|| by_tmdb_any.get(&val).copied()),
            "tmdb_tv" => by_tmdb_typed.get(&("tv", val.clone())).copied().or_else(|| by_tmdb_any.get(&val).copied()),
            "tmdb_any" => by_tmdb_any.get(&val).copied(),
            "imdb" => by_imdb.get(&val).copied(),
            "code" => by_code.get(&val).copied(),
            _ => None,
        };
        if let Some(w) = hit {
            matched.insert(orig_k, w);
            if hit_set.insert(w.work_id) {
                hit_wids.push(w.work_id);
            }
        }
    }

    let stream_counts: HashMap<Uuid, i64> = if hit_wids.is_empty() {
        HashMap::new()
    } else {
        let rows: Vec<(Uuid, i64)> = sqlx::query_as(
            "SELECT work_id, count(resource_id)::bigint FROM resource_versions \
             WHERE work_id = ANY($1) GROUP BY work_id",
        )
        .bind(&hit_wids)
        .fetch_all(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("统计可播线路失败: {e}")))?;
        rows.into_iter().collect()
    };

    let mut results = serde_json::Map::new();
    for (orig_k, w) in matched {
        let playable = if is_av {
            w.av_playable.unwrap_or(w.asset_status == "owned")
        } else {
            w.asset_status == "owned"
        };
        let sc = stream_counts.get(&w.work_id).copied().unwrap_or(0).max(if playable { 1 } else { 0 });
        let cat = if is_av {
            w.av_cat.as_deref().filter(|s| !s.is_empty()).unwrap_or(&w.primary_category)
        } else {
            &w.primary_category
        };
        results.insert(
            orig_k,
            json!({
                "matched": true,
                "work_id": w.work_id.to_string(),
                "emby_id": w.work_id.simple().to_string(),
                "media_type": w.media_type,
                "title": w.canonical_title,
                "in_library": playable,
                "is_playable": playable,
                "is_favorite": w.is_favorite,
                "is_played": w.is_played,
                "personal_rating": w.personal_rating.map(|r| r.round() as i32),
                "best_quality": w.best_quality,
                "stream_count": sc,
                "category": cat,
                "poster_url": work_image_url(space, &w.work_id.simple().to_string(), "Primary", Some("raw=1")),
            }),
        );
    }

    Ok(Json(json!({
        "ok": true,
        "space": space.as_str(),
        "matched_count": results.len(),
        "results": results,
    })))
}

async fn player_import_lite_vault(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<LiteVaultImportReq>,
) -> VlResult<Json<Value>> {
    let auth = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let mut allowed: HashSet<String> = HashSet::new();
    for sp in SpaceScope::ALL {
        if auth.can_access_space(sp) {
            allowed.insert(sp.as_str().to_string());
        }
    }
    if allowed.is_empty() {
        return Err(VlError::Forbidden("当前账号无权导入任何空间数据".into()));
    }

    let mut matched_works: i64 = 0;
    let mut updated_reviews: i64 = 0;
    let mut unmatched_count: i64 = 0;
    let mut created_collections: i64 = 0;
    let mut added_collection_items: i64 = 0;
    let mut added_persons: i64 = 0;

    // 仅为授权空间建立索引
    let mut indexes: HashMap<String, HashMap<String, Uuid>> = HashMap::new();
    for sp in SpaceScope::ALL {
        if !allowed.contains(sp.as_str()) {
            continue;
        }
        let works = load_scoped_companion_works(&st.pool, sp).await?;
        let mut idx = HashMap::new();
        for w in works {
            idx.insert(format!("work:{}", w.work_id), w.work_id);
            if !w.tmdb_id.trim().is_empty() {
                let mt = if w.media_type == "tv" { "tv" } else { "movie" };
                let tid = w.tmdb_id.trim();
                idx.insert(format!("tmdb:{mt}:{tid}"), w.work_id);
                idx.entry(format!("tmdb:{tid}")).or_insert(w.work_id);
            }
            if !w.imdb_id.trim().is_empty() {
                idx.insert(format!("imdb:{}", w.imdb_id.trim().to_ascii_lowercase()), w.work_id);
            }
            if matches!(sp, SpaceScope::Av) {
                if let Some(ref code) = w.av_code {
                    let c = code.trim().to_ascii_uppercase();
                    if !c.is_empty() {
                        idx.insert(format!("code:{c}"), w.work_id);
                    }
                }
            }
        }
        indexes.insert(sp.as_str().to_string(), idx);
    }

    let lookup = |sp_name: &str, ck: &str| -> Option<Uuid> {
        let idx = indexes.get(sp_name)?;
        let (kind, val) = normalize_match_key(ck);
        match kind {
            "work" => idx.get(&format!("work:{val}")).copied(),
            "tmdb_movie" => idx.get(&format!("tmdb:movie:{val}")).or_else(|| idx.get(&format!("tmdb:{val}"))).copied(),
            "tmdb_tv" => idx.get(&format!("tmdb:tv:{val}")).or_else(|| idx.get(&format!("tmdb:{val}"))).copied(),
            "tmdb_any" => idx.get(&format!("tmdb:{val}")).copied(),
            "imdb" => idx.get(&format!("imdb:{val}")).copied(),
            "code" => idx.get(&format!("code:{val}")).copied(),
            _ => None,
        }
    };

    let mut tx = st
        .pool
        .begin()
        .await
        .map_err(|e| VlError::Db(format!("开启简版迁入事务失败: {e}")))?;

    for entry in body.works.iter().take(5000) {
        let Some(obj) = entry.as_object() else { continue };
        let sp_name = obj.get("space").and_then(Value::as_str).unwrap_or("regular").trim().to_ascii_lowercase();
        let ck = obj.get("canonical_key").and_then(Value::as_str).unwrap_or("").trim();
        if ck.is_empty() || !indexes.contains_key(&sp_name) {
            continue;
        }
        let Some(wid) = lookup(&sp_name, ck) else {
            unmatched_count += 1;
            continue;
        };
        matched_works += 1;

        let is_fav = obj.get("is_favorite").and_then(Value::as_bool).unwrap_or(false);
        let is_played = obj.get("is_played").and_then(Value::as_bool).unwrap_or(false);
        let rating = obj.get("personal_rating").and_then(Value::as_f64).map(|r| r.round().clamp(1.0, 10.0) as i32);
        let note = obj.get("personal_note").or_else(|| obj.get("personal_review")).and_then(Value::as_str).unwrap_or("").trim();
        let fi = obj.get("favorite_intent").and_then(Value::as_str).unwrap_or("").trim();
        let safe_fi = if matches!(fi, "want" | "loved") { fi } else { "" };

        if is_fav || is_played || rating.is_some() || !note.is_empty() {
            sqlx::query(
                "INSERT INTO user_work_state (user_id, work_id, is_favorite, favorite_intent, is_played, personal_rating, personal_note, updated_at) \
                 VALUES ($1, $2, $3, $4, $5, $6, $7, NOW()) \
                 ON CONFLICT (user_id, work_id) DO UPDATE SET \
                   is_favorite = user_work_state.is_favorite OR EXCLUDED.is_favorite, \
                   favorite_intent = CASE WHEN user_work_state.favorite_intent = '' THEN EXCLUDED.favorite_intent ELSE user_work_state.favorite_intent END, \
                   is_played = user_work_state.is_played OR EXCLUDED.is_played, \
                   personal_rating = COALESCE(user_work_state.personal_rating, EXCLUDED.personal_rating), \
                   personal_note = CASE WHEN user_work_state.personal_note = '' THEN EXCLUDED.personal_note ELSE user_work_state.personal_note END, \
                   updated_at = NOW()",
            )
            .bind(auth.user.user_id)
            .bind(wid)
            .bind(is_fav)
            .bind(safe_fi)
            .bind(is_played)
            .bind(rating)
            .bind(note)
            .execute(&mut *tx)
            .await
            .map_err(|e| VlError::Db(format!("合并简版作品状态失败: {e}")))?;

            if auth.is_super() {
                sqlx::query(
                    "UPDATE works SET \
                       is_favorite = is_favorite OR $2, \
                       is_played = is_played OR $3, \
                       personal_rating = COALESCE(personal_rating, $4), \
                       personal_review = CASE WHEN COALESCE(personal_review, '') = '' AND $5 <> '' THEN $5 ELSE personal_review END, \
                       updated_at = NOW() \
                     WHERE work_id = $1",
                )
                .bind(wid)
                .bind(is_fav)
                .bind(is_played)
                .bind(rating.map(|r| r as f64))
                .bind(note)
                .execute(&mut *tx)
                .await
                .map_err(|e| VlError::Db(format!("合并超管作品主档失败: {e}")))?;
            }
            updated_reviews += 1;
        }
    }

    let owner_uid: Option<Uuid> = if auth.is_super() { None } else { Some(auth.user.user_id) };
    for c_entry in body.collections.iter().take(200) {
        let Some(obj) = c_entry.as_object() else { continue };
        let sp_name = obj.get("space").and_then(Value::as_str).unwrap_or("regular").trim().to_ascii_lowercase();
        if !indexes.contains_key(&sp_name) {
            continue;
        }
        let cname = obj.get("name").or_else(|| obj.get("title")).and_then(Value::as_str).unwrap_or("").trim();
        if cname.is_empty() {
            continue;
        }
        let cdesc = obj.get("description").and_then(Value::as_str).unwrap_or("").trim();

        let existing: Option<(Uuid,)> = if let Some(oid) = owner_uid {
            sqlx::query_as("SELECT collection_id FROM collections WHERE owner_user_id = $1 AND name = $2 LIMIT 1")
                .bind(oid)
                .bind(cname)
                .fetch_optional(&mut *tx)
                .await
        } else {
            sqlx::query_as("SELECT collection_id FROM collections WHERE owner_user_id IS NULL AND name = $1 LIMIT 1")
                .bind(cname)
                .fetch_optional(&mut *tx)
                .await
        }
        .map_err(|e| VlError::Db(format!("查询同名片单失败: {e}")))?;

        let cid = if let Some((id,)) = existing {
            id
        } else {
            let id = Uuid::new_v4();
            sqlx::query(
                "INSERT INTO collections (collection_id, owner_user_id, name, description, kind, rule_json, created_at, updated_at) \
                 VALUES ($1, $2, $3, $4, 'manual', '{}'::jsonb, NOW(), NOW())",
            )
            .bind(id)
            .bind(owner_uid)
            .bind(cname)
            .bind(cdesc)
            .execute(&mut *tx)
            .await
            .map_err(|e| VlError::Db(format!("创建迁入片单失败: {e}")))?;
            created_collections += 1;
            id
        };

        if let Some(keys) = obj.get("item_keys").or_else(|| obj.get("keys")).and_then(Value::as_array) {
            for kv in keys.iter().take(500) {
                if let Some(ck) = kv.as_str() {
                    if let Some(wid) = lookup(&sp_name, ck) {
                        let res = sqlx::query(
                            "INSERT INTO collection_items (id, collection_id, work_id, sort_order, note, created_at) \
                             VALUES ($1, $2, $3, 0, '', NOW()) \
                             ON CONFLICT (collection_id, work_id) DO NOTHING",
                        )
                        .bind(Uuid::new_v4())
                        .bind(cid)
                        .bind(wid)
                        .execute(&mut *tx)
                        .await
                        .map_err(|e| VlError::Db(format!("迁入片单作品失败: {e}")))?;
                        if res.rows_affected() > 0 {
                            added_collection_items += 1;
                        }
                    }
                }
            }
        }
    }

    tx.commit()
        .await
        .map_err(|e| VlError::Db(format!("提交简版迁入事务失败: {e}")))?;

    // 合并收藏人物
    if !body.favorite_persons.is_empty() {
        let pkey = personal_state_key(&auth, "favorite_persons");
        let cur_val = get_state(&st.pool, &pkey).await?;
        let mut items: Vec<Value> = cur_val
            .as_ref()
            .and_then(|v| v.get("items"))
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default();
        let mut existing_keys: HashSet<(String, String)> = items
            .iter()
            .filter_map(|v| {
                let nm = v.get("name")?.as_str()?.trim().to_ascii_lowercase();
                let sc = v.get("scope").and_then(Value::as_str).unwrap_or("regular").trim().to_ascii_lowercase();
                Some((nm, sc))
            })
            .collect();

        for pv in body.favorite_persons.iter().take(500) {
            let Some(obj) = pv.as_object() else { continue };
            let name = obj.get("name").and_then(Value::as_str).unwrap_or("").trim();
            let sc = obj.get("scope").and_then(Value::as_str).unwrap_or("regular").trim().to_ascii_lowercase();
            let norm_sc = match sc.as_str() {
                "midnight" | "only" => "midnight",
                "av" => "av",
                _ => "regular",
            };
            if name.is_empty() || !allowed.contains(norm_sc) {
                continue;
            }
            if existing_keys.insert((name.to_ascii_lowercase(), norm_sc.to_string())) {
                items.insert(
                    0,
                    json!({
                        "person_id": super::common::stable_id_hex(&format!("person:{name}")),
                        "name": name,
                        "role": obj.get("role").and_then(Value::as_str).unwrap_or("演员"),
                        "note": obj.get("note").and_then(Value::as_str).unwrap_or(""),
                        "scope": norm_sc,
                        "created_at": Utc::now().to_rfc3339(),
                    }),
                );
                added_persons += 1;
            }
        }
        if added_persons > 0 {
            set_state(&st.pool, &pkey, &json!({ "items": items })).await?;
        }
    }

    st.cache.invalidate_all();
    Ok(Json(json!({
        "ok": true,
        "schema_version": body.schema_version,
        "matched_works": matched_works,
        "updated_reviews": updated_reviews,
        "unmatched_count": unmatched_count,
        "created_collections": created_collections,
        "added_collection_items": added_collection_items,
        "added_persons": added_persons,
    })))
}

#[derive(Debug, Deserialize, Default)]
pub struct PlaybackTicketParams {
    pub adult_mode: Option<String>,
    pub space: Option<String>,
}

fn normalize_endpoint(raw: &str) -> Option<String> {
    let s = raw.trim().trim_end_matches('/');
    if s.is_empty() {
        return None;
    }
    if s.starts_with("http://") || s.starts_with("https://") {
        Some(s.to_string())
    } else {
        Some(format!("http://{s}"))
    }
}

/// `POST /api/v1/works/:work_id/playback-ticket`
/// 签发绑定 `space + work_id + user_id` 的受限 `vlpt1.` 播放票据（4h TTL）。
async fn player_playback_ticket(
    State(st): State<WebState>,
    Path(work_id_raw): Path<String>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Query(q): Query<PlaybackTicketParams>,
    body_bytes: Bytes,
) -> VlResult<Json<Value>> {
    let auth = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let work_id = parse_uuid(&work_id_raw, "work_id")?;

    let body: PlaybackTicketParams = if body_bytes.is_empty() {
        PlaybackTicketParams::default()
    } else {
        serde_json::from_slice(&body_bytes).unwrap_or_default()
    };

    let row: Option<(Option<String>, String, i64)> = sqlx::query_as(
        "SELECT w.classification_state, COALESCE(w.primary_category, ''), \
                COALESCE(w.playback_position_ticks, 0) \
         FROM works w \
         WHERE w.work_id = $1 \
           AND w.merged_into_work_id IS NULL \
           AND NOT EXISTS ( \
             SELECT 1 FROM tombstones t \
             WHERE t.work_id = w.work_id AND t.active = TRUE AND t.scope = 'work' \
           )",
    )
    .bind(work_id)
    .fetch_optional(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询作品信息失败: {e}")))?;

    let Some((classification_state, primary_category, work_ticks)) = row else {
        return Err(VlError::NotFound("作品不存在".into()));
    };

    let is_av = classification_state.as_deref() == Some("av")
        || primary_category.eq_ignore_ascii_case("AV");
    let is_mid = classification_state.as_deref() == Some("midnight")
        || primary_category == "午夜剧场";
    let work_space = if is_av {
        SpaceScope::Av
    } else if is_mid {
        SpaceScope::Midnight
    } else {
        SpaceScope::Regular
    };

    let requested_raw = body
        .space
        .as_deref()
        .or(body.adult_mode.as_deref())
        .or(q.space.as_deref())
        .or(q.adult_mode.as_deref())
        .map(str::trim)
        .filter(|s| !s.is_empty());

    let space = if let Some(raw) = requested_raw {
        let req_space = parse_space_strict(Some(raw), true)?;
        enforce_space_access(&auth, req_space)?;
        if req_space != work_space {
            return Err(VlError::NotFound("作品不存在".into()));
        }
        req_space
    } else {
        enforce_space_access(&auth, work_space)?;
        work_space
    };

    if st.cfg.api_token.trim().is_empty() {
        return Err(VlError::Internal(
            "服务端未配置 VL_API_TOKEN，无法签发受限播放票据".into(),
        ));
    }

    let resume_ticks = if !auth.is_super() {
        let u_ticks: Option<(Option<i64>,)> = sqlx::query_as(
            "SELECT playback_position_ticks FROM user_work_state \
             WHERE user_id = $1 AND work_id = $2",
        )
        .bind(auth.user.user_id)
        .bind(work_id)
        .fetch_optional(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("查询用户播放断点失败: {e}")))?;
        u_ticks.and_then(|(v,)| v).unwrap_or(work_ticks).max(0)
    } else {
        work_ticks.max(0)
    };

    let (playback_token, expires_in) = sign_playback_ticket(
        &st.cfg.api_token,
        space,
        work_id,
        Some(auth.user.user_id),
        DEFAULT_TICKET_TTL_SECS,
    );

    let lan = normalize_endpoint(&st.cfg.mount_lan_host);
    let tailscale = normalize_endpoint(&st.cfg.mount_tailscale_host);
    let public = std::env::var("VL_PUBLIC_BASE_URL")
        .ok()
        .as_deref()
        .and_then(normalize_endpoint);

    Ok(Json(json!({
        "ok": true,
        "playback_token": playback_token,
        "expires_in": expires_in,
        "space": space.as_str(),
        "work_id": work_id.to_string(),
        "emby_item_id": work_id.simple().to_string(),
        "emby_prefix": format!("{}/emby", space.emby_prefix()),
        "endpoints": {
            "lan": lan,
            "tailscale": tailscale,
            "public": public,
        },
        "resume_ticks": resume_ticks,
        "stream_key": Value::Null,
    })))
}
