use axum::extract::{ConnectInfo, Extension};
use std::net::SocketAddr;
use std::collections::{HashMap, HashSet};

use axum::extract::{Path, Query, State};
use axum::http::HeaderMap;
use axum::routing::{delete, get, post, put};
use axum::{Json, Router};
use chrono::{DateTime, Duration, Utc};
use serde::Deserialize;
use serde_json::{json, Map, Value};
use sqlx::{FromRow, QueryBuilder};
use tracing::{info, warn};
use uuid::Uuid;
use vl_connectors::avdb::AvdbClient;
use vl_connectors::http::{build_direct_client, CircuitBreaker};
use vl_core::security::{redact_query_secrets, validate_upstream_url};
use vl_core::{SpaceScope, VlError, VlResult};
use vl_db::models::AvWorkMetaRow;
use vl_db::repo::app_state::{get_state, set_state};
use vl_domain::work_image_url;

use super::{
    category_top_group, compute_watch_queue_sets, decode_filename, display_av_category,
    enforce_space, favorite_intent_of, is_loved_favorite, is_work_missing_source,
    normalize_provider_watch_settings, parse_space, push_space_filter, redact_sensitive_json,
    region_decision, require_admin, require_auth, work_provider_playable_info, work_source_label,
    CurrentUser,
};
use crate::WebState;

pub(crate) fn routes() -> Router<WebState> {
    Router::new()
        // 智能片单 CRUD + 推荐模板 + 实时规则试算
        .route(
            "/api/v1/smart-playlists",
            get(list_smart_playlists).post(create_smart_playlist),
        )
        .route(
            "/api/v1/smart-playlists/templates",
            get(list_smart_playlist_templates),
        )
        .route(
            "/api/v1/smart-playlists/preview",
            post(preview_smart_playlist),
        )
        .route("/api/v1/smart-playlists/reorder", post(reorder_smart_playlists))
        .route(
            "/api/v1/smart-playlists/:sp_id",
            put(update_smart_playlist).delete(delete_smart_playlist),
        )
        // 基本盘源管理
        .route("/api/v1/base-sources", get(get_base_sources))
        .route(
            "/api/v1/base-sources/initial/visibility",
            post(set_initial_visibility),
        )
        .route("/api/v1/base-sources/initial", delete(delete_initial_source))
        .route("/api/v1/base-sources/base", post(select_base_source))
        // MP 订阅中心（AV 空间硬隔离）
        .route("/api/v1/mp-subscriptions", get(list_mp_subscriptions))
        .route(
            "/api/v1/mp-subscriptions/sync",
            post(sync_mp_subscriptions_route),
        )
        // 复核队列（V3.1 / V3.4.1 三空间分轨 + L0 AV 域拦截）
        .route("/api/v1/review-queue", get(list_review_queue))
        .route(
            "/api/v1/review-queue/:work_id/confirm",
            post(confirm_review_item),
        )
        .route(
            "/api/v1/review-queue/:work_id/undo",
            post(undo_review_item),
        )
        // AVDB 可插拔客户端配置与双向订阅（红线 3 & C23）
        .route(
            "/api/v1/avdb/config",
            get(get_avdb_config).post(save_avdb_config),
        )
        .route("/api/v1/avdb/subscriptions", get(list_avdb_subscriptions))
        .route(
            "/api/v1/avdb/subscriptions/sync",
            post(sync_avdb_subscriptions_route),
        )
        .route(
            "/api/v1/avdb/subscriptions/push",
            post(push_avdb_subscription_route),
        )
        .route(
            "/api/v1/avdb/subscriptions/:id",
            delete(cancel_avdb_subscription_route),
        )
        .route(
            "/api/v1/avdb/actor-subscriptions/push",
            post(push_avdb_actor_subscription_route),
        )
        .route(
            "/api/v1/avdb/actor-subscriptions/:id",
            delete(cancel_avdb_actor_subscription_route),
        )
        .route("/api/v1/avdb/ping", post(ping_avdb))
        // 外部片单导入（豆瓣 / IMDb / Trakt 链接与文本清单；AV 域硬拦截）
        .route("/api/v1/intake/import-url", post(intake_import_url))
        .route("/api/v1/intake/import-text", post(intake_import_text))
        // Emby Webhook 状态（不泄露密钥）
        .route("/api/v1/emby-webhook/status", get(emby_webhook_status))
        // 缺源中心（/missing 与 /missing-center 双别名兼容）
        .route("/api/v1/missing", get(get_missing_center))
        .route("/api/v1/missing-center", get(get_missing_center))
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
pub struct SpaceQuery {
    pub adult_mode: Option<String>,
    pub space: Option<String>,
    pub limit: Option<i64>,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
struct SmartPlaylistBody {
    name: String,
    desc: Option<String>,
    rule: Option<Value>,
    map_to_emby: Option<bool>,
    template_key: Option<String>,
    scope: Option<String>,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
struct SmartPlaylistPreviewBody {
    rule: Option<Value>,
    adult_mode: Option<String>,
    space: Option<String>,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
struct ReorderBody {
    order: Vec<String>,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
struct BaseVisibilityBody {
    visible: bool,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
struct BaseSelectBody {
    kind: String,
    ref_source_id: Option<Uuid>,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
struct ReviewConfirmBody {
    space: String,
    category: Option<String>,
    note: Option<String>,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
struct AvdbConfigBody {
    base_url: Option<String>,
    username: Option<String>,
    password: Option<String>,
    api_key: Option<String>,
    enabled: Option<bool>,
    test_login: Option<bool>,
    test_ping: Option<bool>,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
struct AvdbPushSubBody {
    number: String,
    movie_id: Option<String>,
    title: Option<String>,
    cover_url: Option<String>,
    release_date: Option<String>,
    require_cnsub: Option<bool>,
    uncensored_mode: Option<String>,
    mode: Option<String>,
    quality: Option<String>,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
struct AvdbPushActorSubBody {
    actor_name: Option<String>,
    actor_id: Option<String>,
    avatar_url: Option<String>,
    require_cnsub: Option<bool>,
    uncensored_mode: Option<String>,
    mode: Option<String>,
    quality: Option<String>,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
struct IntakeTextBody {
    text: String,
    collection_name: Option<String>,
    collection_id: Option<String>,
    default_media_type: Option<String>,
    intake_label: Option<String>,
    add_to_watchlist: Option<bool>,
    adult_mode: Option<String>,
    space: Option<String>,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
struct IntakeUrlBody {
    url: String,
    collection_name: Option<String>,
    collection_id: Option<String>,
    add_to_watchlist: Option<bool>,
    adult_mode: Option<String>,
    space: Option<String>,
}

#[derive(Debug, FromRow)]
struct BaseSourceRow {
    id: Uuid,
    source_key: String,
    name: String,
    kind: String,
    role: String,
    visible: bool,
    enabled: bool,
    ref_source_id: Option<Uuid>,
    config_json: Value,
    last_sync_at: Option<DateTime<Utc>>,
    deleted_at: Option<DateTime<Utc>>,
    member_count: i64,
}

#[derive(Debug, FromRow)]
struct ReviewWorkRow {
    work_id: Uuid,
    canonical_title: String,
    year: Option<i32>,
    media_type: String,
    classification_state: Option<String>,
    primary_category: String,
    review_status: Option<String>,
    asset_status: String,
    tmdb_id: String,
    douban_id: String,
    category_locked: bool,
}

#[derive(Debug, FromRow)]
struct MissingWorkRow {
    work_id: Uuid,
    media_type: String,
    canonical_title: String,
    original_title: String,
    year: Option<i32>,
    rating: Option<f64>,
    primary_category: String,
    tmdb_id: String,
    imdb_id: String,
    identity_status: String,
    asset_status: String,
    is_favorite: bool,
    is_played: bool,
    meta_json: Value,
    stale_cnt: i64,
    current_cnt: i64,
    total_cnt: i64,
}

// ---------------- 智能片单 ----------------

async fn list_smart_playlists(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Query(q): Query<SpaceQuery>,
) -> VlResult<Json<Value>> {
    let user = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let scope = parse_space(q.space.as_deref(), q.adult_mode.as_deref());
    enforce_space(&user, scope)?;

    let items: Vec<Value> = get_state(&st.pool, "smart_playlists")
        .await?
        .and_then(|v| v.get("items").and_then(Value::as_array).cloned())
        .unwrap_or_default();

    let assignments: HashMap<String, String> = get_state(&st.pool, "collection_assignments")
        .await
        .ok()
        .flatten()
        .and_then(|v| v.get("items").and_then(Value::as_object).cloned())
        .map(|m| {
            m.into_iter()
                .filter_map(|(k, v)| v.as_str().map(|s| (k, s.trim().to_string())))
                .collect()
        })
        .unwrap_or_default();

    let mut qb = sqlx::QueryBuilder::new(
        "SELECT w.work_id, w.media_type, w.canonical_title, w.original_title, w.sort_title, \
         w.year, w.overview, w.poster_path, w.backdrop_path, w.rating, w.genres, w.origin_country, \
         w.meta_json, w.tmdb_id, w.imdb_id, w.douban_id, w.identity_status, w.primary_category, \
         w.sub_category, w.category_source, w.category_locked, w.asset_status, w.best_quality, \
         w.season_count, w.episode_count, w.emby_primary_item_id, w.is_favorite, w.is_played, \
         w.playback_position_ticks, w.last_played_at, w.last_played_source, w.personal_rating, \
         w.personal_review, w.personal_tags, w.rewatch_worthy, w.rewatch_count, w.is_pinned, \
         w.classification_state, w.review_status, w.first_seen_at, w.last_seen_at, w.updated_at \
         FROM works w WHERE 1=1",
    );
    super::push_space_filter(&mut qb, scope);
    let works: Vec<vl_db::models::WorkRow> = qb
        .build_query_as()
        .fetch_all(&st.pool)
        .await
        .unwrap_or_default();
    let curated_erotic_wids = if matches!(scope, SpaceScope::Midnight) {
        super::works::load_curated_erotic_ids(&st.pool).await
    } else {
        HashSet::new()
    };

    let assign_label = |k: &str| -> &'static str {
        match k {
            "my" => "我的片单",
            "midnight" => "午夜剧场",
            "subs" => "订阅中心",
            "calendar" => "播出日历",
            "chinese_movies" => "华语电影",
            "foreign_movies" => "外语电影",
            "movie" => "电影",
            "tv" => "电视剧",
            "anime" => "动漫",
            _ => "",
        }
    };

    let mut out = Vec::new();
    for sp in items {
        let rule = sp.get("rule").cloned().unwrap_or_else(|| json!({}));
        let tg = rule.get("top_group").and_then(Value::as_str).unwrap_or("");
        let sp_scope = sp.get("scope").and_then(Value::as_str).unwrap_or("");
        let is_av = tg == "AV" || sp_scope.eq_ignore_ascii_case("av");
        let is_mid = !is_av
            && (tg == "午夜剧场"
                || rule
                    .get("midnight_tier")
                    .and_then(Value::as_str)
                    .map(|s| !s.is_empty())
                    .unwrap_or(false));
        match scope {
            SpaceScope::Av if !is_av => continue,
            SpaceScope::Midnight if !is_mid => continue,
            SpaceScope::Regular if is_av || is_mid => continue,
            _ => {}
        }

        let sp_id = sp.get("id").and_then(Value::as_str).unwrap_or("").to_string();
        let matched = super::works::eval_smart_playlist_rule(
            works.clone(),
            &rule,
            &curated_erotic_wids,
        );
        let covers: Vec<String> = matched
            .iter()
            .take(4)
            .map(|w| work_image_url(scope, &w.work_id.simple().to_string(), "Primary", Some("raw=1")))
            .collect();
        let samples: Vec<String> = matched
            .iter()
            .take(4)
            .map(|w| w.canonical_title.clone())
            .collect();
        let member_titles: Vec<String> = matched
            .iter()
            .map(|w| w.canonical_title.clone())
            .collect();
        let assign_key = assignments
            .get(&format!("uspl_{sp_id}"))
            .filter(|s| !s.is_empty())
            .cloned()
            .unwrap_or_else(|| if is_mid { "midnight".into() } else { "my".into() });

        out.push(json!({
            "id": sp_id,
            "name": sp.get("name").and_then(Value::as_str).unwrap_or(""),
            "desc": sp.get("desc").and_then(Value::as_str).unwrap_or(""),
            "rule": rule,
            "map_to_emby": sp.get("map_to_emby").and_then(Value::as_bool).unwrap_or(true),
            "assignment": assign_key,
            "assignment_label": assign_label(&assign_key),
            "template_key": sp.get("template_key").and_then(Value::as_str).unwrap_or(""),
            "count": matched.len(),
            "is_midnight": is_mid,
            "samples": samples,
            "member_titles": member_titles,
            "covers": covers,
            "created_at": sp.get("created_at").cloned().unwrap_or(Value::Null),
        }));
    }

    Ok(Json(Value::Array(out)))
}

async fn load_all_smart_playlists(st: &WebState) -> VlResult<Vec<Value>> {
    Ok(get_state(&st.pool, "smart_playlists")
        .await?
        .and_then(|v| v.get("items").and_then(Value::as_array).cloned())
        .unwrap_or_default())
}

async fn create_smart_playlist(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<SmartPlaylistBody>,
) -> VlResult<Json<Value>> {
    let _user = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let name = body.name.trim();
    if name.is_empty() || name.chars().count() > 100 {
        return Err(VlError::BadRequest("片单名称长度须在 1~100 字之间".into()));
    }
    let mut items = load_all_smart_playlists(&st).await?;
    if items.iter().any(|x| {
        x.get("name")
            .and_then(Value::as_str)
            .map(|n| n.eq_ignore_ascii_case(name))
            .unwrap_or(false)
    }) {
        return Err(VlError::BadRequest(format!("已有同名智能片单「{name}」")));
    }

    let sp_id = Uuid::new_v4().simple().to_string()[..10].to_string();
    let new_item = json!({
        "id": sp_id,
        "name": name,
        "desc": body.desc.as_deref().unwrap_or("").trim(),
        "rule": body.rule.unwrap_or_else(|| json!({})),
        "map_to_emby": body.map_to_emby.unwrap_or(true),
        "template_key": body.template_key.as_deref().unwrap_or("").trim(),
        "scope": body.scope.as_deref().unwrap_or("regular"),
        "created_at": Utc::now().to_rfc3339(),
    });
    items.insert(0, new_item.clone());
    set_state(&st.pool, "smart_playlists", &json!({ "items": items })).await?;
    st.cache.invalidate_all();

    Ok(Json(json!({
        "ok": true,
        "id": sp_id,
        "playlist": new_item,
        "items": items,
    })))
}

async fn update_smart_playlist(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(sp_id): Path<String>,
    Json(body): Json<SmartPlaylistBody>,
) -> VlResult<Json<Value>> {
    let _user = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let name = body.name.trim();
    if name.is_empty() || name.chars().count() > 100 {
        return Err(VlError::BadRequest("片单名称长度须在 1~100 字之间".into()));
    }
    let mut items = load_all_smart_playlists(&st).await?;
    let mut updated_item = None;
    for it in &mut items {
        if it.get("id").and_then(Value::as_str) == Some(sp_id.as_str()) {
            if let Some(obj) = it.as_object_mut() {
                obj.insert("name".into(), json!(name));
                if let Some(ref d) = body.desc {
                    obj.insert("desc".into(), json!(d.trim()));
                }
                if let Some(ref r) = body.rule {
                    obj.insert("rule".into(), r.clone());
                }
                if let Some(m) = body.map_to_emby {
                    obj.insert("map_to_emby".into(), json!(m));
                }
                if let Some(ref sc) = body.scope {
                    obj.insert("scope".into(), json!(sc));
                }
                updated_item = Some(Value::Object(obj.clone()));
            }
            break;
        }
    }
    let found = updated_item.ok_or_else(|| VlError::NotFound("智能片单不存在".into()))?;
    set_state(&st.pool, "smart_playlists", &json!({ "items": items })).await?;
    st.cache.invalidate_all();

    Ok(Json(json!({ "ok": true, "playlist": found, "items": items })))
}

async fn delete_smart_playlist(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(sp_id): Path<String>,
) -> VlResult<Json<Value>> {
    let _user = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let items: Vec<Value> = load_all_smart_playlists(&st)
        .await?
        .into_iter()
        .filter(|x| x.get("id").and_then(Value::as_str) != Some(sp_id.as_str()))
        .collect();
    set_state(&st.pool, "smart_playlists", &json!({ "items": items })).await?;
    st.cache.invalidate_all();
    Ok(Json(json!({ "ok": true, "items": items })))
}

async fn reorder_smart_playlists(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<ReorderBody>,
) -> VlResult<Json<Value>> {
    let _user = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let items = load_all_smart_playlists(&st).await?;
    let mut by_id: std::collections::HashMap<String, Value> = items
        .iter()
        .filter_map(|x| {
            let id = x.get("id").and_then(Value::as_str)?;
            Some((id.to_string(), x.clone()))
        })
        .collect();
    let mut reordered: Vec<Value> = Vec::with_capacity(items.len());
    for id in &body.order {
        if let Some(v) = by_id.remove(id.trim()) {
            reordered.push(v);
        }
    }
    for it in items {
        if let Some(id) = it.get("id").and_then(Value::as_str) {
            if by_id.contains_key(id) {
                reordered.push(it);
            }
        }
    }
    let out_order: Vec<String> = reordered
        .iter()
        .filter_map(|x| x.get("id").and_then(Value::as_str).map(ToOwned::to_owned))
        .collect();
    set_state(&st.pool, "smart_playlists", &json!({ "items": reordered })).await?;
    st.cache.invalidate_all();
    Ok(Json(json!({ "ok": true, "order": out_order })))
}

#[derive(Debug, Clone, FromRow)]
struct SmartWorkRow {
    work_id: Uuid,
    media_type: String,
    canonical_title: String,
    original_title: String,
    year: Option<i32>,
    overview: String,
    rating: Option<f64>,
    origin_country: Value,
    meta_json: Value,
    tmdb_id: String,
    imdb_id: String,
    primary_category: String,
    sub_category: Option<String>,
    category_locked: bool,
    category_source: String,
    classification_state: Option<String>,
    asset_status: String,
    best_quality: String,
    is_favorite: bool,
    is_played: bool,
    playback_position_ticks: i64,
    last_played_at: Option<DateTime<Utc>>,
    personal_rating: Option<f64>,
    rewatch_worthy: bool,
    last_seen_at: DateTime<Utc>,
}

#[derive(Debug, Clone)]
struct SmartRule {
    top_group: String,
    region: String,
    decade: String,
    year_min: Option<i32>,
    year_max: Option<i32>,
    watched_status: String,
    only_4k: bool,
    quality_tier: String,
    only_playable: bool,
    only_anim: bool,
    only_favorite: bool,
    only_rewatch: bool,
    min_rating: f64,
    min_personal_rating: i32,
    min_diff_vs_public: Option<f64>,
    max_runtime_min: Option<i32>,
    min_days_since_played: Option<i32>,
    midnight_tier: String,
    sort_by: String,
    limit: usize,
}

impl SmartRule {
    fn to_json(&self) -> Value {
        json!({
            "top_group": self.top_group,
            "region": self.region,
            "decade": self.decade,
            "year_min": self.year_min,
            "year_max": self.year_max,
            "watched_status": self.watched_status,
            "only_4k": self.only_4k,
            "quality_tier": self.quality_tier,
            "only_playable": self.only_playable,
            "only_anim": self.only_anim,
            "only_favorite": self.only_favorite,
            "only_rewatch": self.only_rewatch,
            "min_rating": self.min_rating,
            "min_personal_rating": self.min_personal_rating,
            "min_diff_vs_public": self.min_diff_vs_public,
            "max_runtime_min": self.max_runtime_min,
            "min_days_since_played": self.min_days_since_played,
            "midnight_tier": self.midnight_tier,
            "sort_by": self.sort_by,
            "limit": self.limit,
        })
    }

    fn is_midnight(&self) -> bool {
        self.top_group == "午夜剧场" || !self.midnight_tier.is_empty()
    }
}

fn json_opt_f64(v: Option<&Value>) -> Option<f64> {
    match v? {
        Value::Number(n) => n.as_f64(),
        Value::String(s) => {
            let t = s.trim();
            if t.is_empty() {
                None
            } else {
                t.parse::<f64>().ok()
            }
        }
        _ => None,
    }
}

fn json_opt_int_nonzero(v: Option<&Value>, lo: i32, hi: i32) -> Option<i32> {
    let f = json_opt_f64(v)?;
    let n = f as i32;
    if n == 0 {
        None
    } else {
        Some(n.clamp(lo, hi))
    }
}

fn json_bool(v: Option<&Value>) -> bool {
    match v {
        Some(Value::Bool(b)) => *b,
        Some(Value::Number(n)) => n.as_i64().unwrap_or(0) != 0,
        Some(Value::String(s)) => matches!(s.trim().to_ascii_lowercase().as_str(), "1" | "true" | "yes"),
        _ => false,
    }
}

fn normalize_smart_rule(raw: Option<&Value>) -> SmartRule {
    let empty = Map::new();
    let m = raw.and_then(Value::as_object).unwrap_or(&empty);
    let top_group = m
        .get("top_group")
        .or_else(|| m.get("category"))
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();
    let mut region = m
        .get("region")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_ascii_lowercase();
    if region == "west" {
        region = "western".to_string();
    }
    let mut decade = m
        .get("decade")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();
    if decade == "90s" {
        decade = "1990s".to_string();
    }
    let watched_raw = m
        .get("watched_status")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    let watched_status = if matches!(watched_raw, "unwatched" | "watched" | "watching") {
        watched_raw.to_string()
    } else {
        String::new()
    };
    let mid_raw = m
        .get("midnight_tier")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    let midnight_tier = if matches!(mid_raw, "art" | "adult") {
        mid_raw.to_string()
    } else {
        String::new()
    };
    let sort_raw = m
        .get("sort_by")
        .and_then(Value::as_str)
        .unwrap_or("rating")
        .trim();
    let sort_by = if matches!(
        sort_raw,
        "rating" | "my_rating" | "year" | "recent" | "runtime" | "diff" | "stale_played" | "random"
    ) {
        sort_raw.to_string()
    } else {
        "rating".to_string()
    };

    let min_rating = (json_opt_f64(m.get("min_rating")).unwrap_or(0.0).clamp(0.0, 10.0) * 10.0).round() / 10.0;
    let min_personal_rating = (json_opt_f64(m.get("min_personal_rating")).unwrap_or(0.0) as i32).clamp(0, 10);
    let min_diff_vs_public = json_opt_f64(m.get("min_diff_vs_public"))
        .map(|f| (f.clamp(-10.0, 10.0) * 10.0).round() / 10.0);
    let limit = (json_opt_f64(m.get("limit")).unwrap_or(0.0) as i64).clamp(0, 500) as usize;

    SmartRule {
        top_group,
        region,
        decade,
        year_min: json_opt_int_nonzero(m.get("year_min"), 1900, 2100),
        year_max: json_opt_int_nonzero(m.get("year_max"), 1900, 2100),
        watched_status,
        only_4k: json_bool(m.get("only_4k")),
        quality_tier: m
            .get("quality_tier")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .to_string(),
        only_playable: json_bool(m.get("only_playable")),
        only_anim: json_bool(m.get("only_anim")),
        only_favorite: json_bool(m.get("only_favorite")),
        only_rewatch: json_bool(m.get("only_rewatch")),
        min_rating,
        min_personal_rating,
        min_diff_vs_public,
        max_runtime_min: json_opt_int_nonzero(m.get("max_runtime_min"), 10, 600),
        min_days_since_played: json_opt_int_nonzero(m.get("min_days_since_played"), 1, 3650),
        midnight_tier,
        sort_by,
        limit,
    }
}

fn summarize_smart_rule(r: &SmartRule) -> String {
    let mut parts: Vec<String> = Vec::new();
    if !r.top_group.is_empty() {
        parts.push(r.top_group.clone());
    }
    if !r.region.is_empty() {
        let lbl = match r.region.as_str() {
            "cn" => "大陆",
            "hktw" => "港台",
            "western" | "west" => "欧美",
            "kr" => "韩国",
            "jp" => "日本",
            "sea" => "东南亚",
            "other" => "其他地区",
            x => x,
        };
        parts.push(lbl.to_string());
    }
    if r.year_min.is_some() || r.year_max.is_some() {
        parts.push(format!(
            "{}–{}",
            r.year_min.map(|y| y.to_string()).unwrap_or_default(),
            r.year_max.map(|y| y.to_string()).unwrap_or_default()
        ));
    } else if !r.decade.is_empty() {
        let dl = match r.decade.as_str() {
            "2020s" => "2020s",
            "2010s" => "2010s",
            "2000s" => "2000s",
            "1990s" | "90s" => "90年代",
            "classic" => "经典<90",
            x => x,
        };
        parts.push(dl.to_string());
    }
    match r.watched_status.as_str() {
        "unwatched" => parts.push("仅未看".into()),
        "watched" => parts.push("仅已看".into()),
        "watching" => parts.push("仅在看".into()),
        _ => {}
    }
    if r.quality_tier == "hdr_dv" {
        parts.push("杜比/HDR".into());
    } else if r.quality_tier == "4k" || r.only_4k {
        parts.push("4K".into());
    } else if r.quality_tier == "1080p" {
        parts.push("1080p".into());
    } else if r.quality_tier == "low_res" {
        parts.push("非4K/待洗版".into());
    }
    if r.only_playable {
        parts.push("有源可播".into());
    }
    if r.only_anim {
        parts.push("动画".into());
    }
    if r.only_favorite {
        parts.push("已收藏".into());
    }
    if r.only_rewatch {
        parts.push("百看不厌".into());
    }
    if r.min_rating > 0.0 {
        parts.push(format!("公评≥{}", r.min_rating));
    }
    if r.min_personal_rating > 0 {
        parts.push(format!("个人≥{}分", r.min_personal_rating));
    }
    if let Some(diff) = r.min_diff_vs_public {
        parts.push(format!("高于公评≥{diff}"));
    }
    if let Some(rt) = r.max_runtime_min {
        parts.push(format!("≤{rt}分钟"));
    }
    if let Some(days) = r.min_days_since_played {
        parts.push(format!("≥{days}天未看"));
    }
    if !r.midnight_tier.is_empty() {
        parts.push(if r.midnight_tier == "art" { "艺术情色" } else { "感官三级" }.into());
    }
    if r.limit > 0 {
        parts.push(format!("前{}部", r.limit));
    }
    if parts.is_empty() {
        "动态智能规则".into()
    } else {
        parts.join(" · ")
    }
}

fn work_matches_decade(year: Option<i32>, decade: &str) -> bool {
    let Some(y) = year else { return false };
    match decade {
        "2020s" => y >= 2020,
        "2010s" => (2010..=2019).contains(&y),
        "2000s" => (2000..=2009).contains(&y),
        "1990s" | "90s" => (1990..=1999).contains(&y),
        "classic" => y < 1990,
        _ => true,
    }
}

fn smart_work_is_playable(w: &SmartWorkRow) -> bool {
    if w.asset_status == "owned" {
        return true;
    }
    work_provider_playable_info(&w.meta_json).0
}

fn smart_work_runtime_min(w: &SmartWorkRow) -> Option<i32> {
    let ticks = w
        .meta_json
        .get("runtime_ticks")
        .and_then(|v| v.as_i64().or_else(|| v.as_f64().map(|f| f as i64)))
        .unwrap_or(0);
    if ticks > 0 {
        return Some(((ticks as f64 / 600_000_000.0).round() as i32).max(1));
    }
    let rt_min = w
        .meta_json
        .get("runtime_minutes")
        .or_else(|| w.meta_json.get("runtime"))
        .and_then(|v| v.as_i64().or_else(|| v.as_f64().map(|f| f as i64)))
        .unwrap_or(0);
    if rt_min > 0 {
        Some(rt_min as i32)
    } else {
        None
    }
}

fn smart_midnight_tier(w: &SmartWorkRow, curated_erotic: &HashSet<Uuid>) -> &'static str {
    if let Some(manual) = w.meta_json.get("midnight_tier").and_then(Value::as_str) {
        let m = manual.trim().to_ascii_lowercase();
        if m == "art" {
            return "art";
        }
        if m == "adult" {
            return "adult";
        }
    }
    if curated_erotic.contains(&w.work_id) {
        return "art";
    }
    if let Some(pr) = w.personal_rating {
        if pr >= 8.0 {
            return "art";
        }
    }
    let rating = w.rating.unwrap_or(0.0);
    let votes = w
        .meta_json
        .get("tmdb_vote_count")
        .or_else(|| w.meta_json.get("vote_count"))
        .and_then(|v| v.as_i64().or_else(|| v.as_f64().map(|f| f as i64)))
        .unwrap_or(0);
    if rating >= 6.8 && votes >= 100 {
        "art"
    } else {
        "adult"
    }
}

async fn load_smart_works_for_space(
    pool: &vl_db::PgPool,
    user: &CurrentUser,
    scope: SpaceScope,
) -> VlResult<Vec<SmartWorkRow>> {
    if matches!(scope, SpaceScope::Av) {
        return Ok(Vec::new());
    }
    let mut qb = QueryBuilder::new(
        "SELECT w.work_id, w.media_type, w.canonical_title, w.original_title, w.year, \
                COALESCE(w.overview, '') AS overview, w.rating, \
                COALESCE(w.origin_country, '[]'::jsonb) AS origin_country, \
                COALESCE(w.meta_json, '{}'::jsonb) AS meta_json, \
                COALESCE(w.tmdb_id, '') AS tmdb_id, COALESCE(w.imdb_id, '') AS imdb_id, \
                COALESCE(w.primary_category, '') AS primary_category, w.sub_category, \
                w.category_locked, COALESCE(w.category_source, 'auto') AS category_source, \
                w.classification_state, COALESCE(w.asset_status, 'owned') AS asset_status, \
                COALESCE(w.best_quality, '') AS best_quality, ",
    );
    if let Some(uid) = user.user_id.filter(|_| !user.is_admin()) {
        qb.push(
            "COALESCE(uws.is_favorite, FALSE) AS is_favorite, \
             COALESCE(uws.is_played, FALSE) AS is_played, \
             COALESCE(uws.playback_position_ticks, 0)::bigint AS playback_position_ticks, \
             uws.last_played_at AS last_played_at, \
             uws.personal_rating::double precision AS personal_rating, \
             COALESCE(uws.rewatch_worthy, FALSE) AS rewatch_worthy, \
             w.last_seen_at \
             FROM works w \
             LEFT JOIN user_work_state uws ON uws.work_id = w.work_id AND uws.user_id = ",
        );
        qb.push_bind(uid);
        qb.push(" WHERE 1=1");
    } else {
        qb.push(
            "w.is_favorite, w.is_played, \
             COALESCE(w.playback_position_ticks, 0)::bigint AS playback_position_ticks, \
             w.last_played_at, w.personal_rating::double precision AS personal_rating, \
             COALESCE(w.rewatch_worthy, FALSE) AS rewatch_worthy, w.last_seen_at \
             FROM works w WHERE 1=1",
        );
    }
    push_space_filter(&mut qb, scope);
    // C21：智能片单严禁混入未确认 pending 作品
    qb.push(" AND COALESCE(w.review_status, 'confirmed') <> 'pending'");

    qb.build_query_as()
        .fetch_all(pool)
        .await
        .map_err(|e| VlError::Db(format!("加载智能片单候选作品失败: {e}")))
}

async fn load_curated_erotic_ids(pool: &vl_db::PgPool) -> HashSet<Uuid> {
    let rows: Vec<(Uuid,)> = sqlx::query_as(
        "SELECT ci.work_id FROM collection_items ci \
         JOIN collections c ON c.collection_id = ci.collection_id \
         WHERE c.name LIKE '情色高分%'",
    )
    .fetch_all(pool)
    .await
    .unwrap_or_default();
    rows.into_iter().map(|(id,)| id).collect()
}

fn eval_smart_rule<'a>(
    works: &'a [SmartWorkRow],
    r: &SmartRule,
    curated_erotic: &HashSet<Uuid>,
) -> Vec<&'a SmartWorkRow> {
    let allow_midnight = r.is_midnight();
    let now = Utc::now();
    let mut out: Vec<&'a SmartWorkRow> = Vec::new();

    for w in works {
        let is_mid = w.classification_state.as_deref() == Some("midnight")
            || w.primary_category == "午夜剧场";
        if !allow_midnight && is_mid {
            continue;
        }
        if !r.top_group.is_empty() {
            let tg = category_top_group(&w.primary_category, &w.media_type);
            if tg != r.top_group {
                continue;
            }
        }
        if !r.region.is_empty() {
            let rc = region_decision(
                w.sub_category.as_deref(),
                w.category_locked,
                &w.category_source,
                &w.tmdb_id,
                &w.imdb_id,
                &w.origin_country,
                &w.original_title,
                &w.overview,
                is_mid,
            );
            if rc != r.region {
                continue;
            }
        }
        if r.year_min.is_some() || r.year_max.is_some() {
            let Some(y) = w.year else { continue };
            if let Some(ymin) = r.year_min {
                if y < ymin {
                    continue;
                }
            }
            if let Some(ymax) = r.year_max {
                if y > ymax {
                    continue;
                }
            }
        } else if !r.decade.is_empty() && !work_matches_decade(w.year, &r.decade) {
            continue;
        }

        match r.watched_status.as_str() {
            "unwatched" => {
                if w.is_played || w.playback_position_ticks > 0 {
                    continue;
                }
            }
            "watched" => {
                if !w.is_played {
                    continue;
                }
            }
            "watching" => {
                if w.is_played || w.playback_position_ticks <= 0 {
                    continue;
                }
            }
            _ => {}
        }

        let qt = if !r.quality_tier.is_empty() {
            r.quality_tier.as_str()
        } else if r.only_4k {
            "4k"
        } else {
            ""
        };
        if !qt.is_empty() {
            let pbq = w
                .meta_json
                .get("provider_best_quality")
                .and_then(Value::as_str)
                .unwrap_or("");
            let bq = format!("{} {}", w.best_quality, pbq).to_ascii_uppercase();
            let is_4k = bq.contains("2160") || bq.contains("4K");
            let is_hdr = bq.contains("DV")
                || bq.contains("DOLBY")
                || bq.contains("HDR")
                || bq.contains("HLG");
            let is_1080 = bq.contains("1080");
            if qt == "4k" && !is_4k {
                continue;
            }
            if qt == "hdr_dv" && !is_hdr {
                continue;
            }
            if qt == "1080p" && (is_4k || !is_1080) {
                continue;
            }
            if qt == "low_res" && is_4k {
                continue;
            }
        }

        if r.only_playable && !smart_work_is_playable(w) {
            continue;
        }
        if r.only_anim
            && !matches!(
                w.primary_category.as_str(),
                "动画电影" | "国漫" | "日漫" | "欧美动漫"
            )
        {
            continue;
        }
        if r.only_favorite {
            let sp = if is_mid {
                SpaceScope::Midnight
            } else {
                SpaceScope::Regular
            };
            if !is_loved_favorite(w.is_favorite, &w.meta_json, sp, w.personal_rating) {
                continue;
            }
        }
        if r.only_rewatch && !(w.rewatch_worthy || w.personal_rating.unwrap_or(0.0) >= 9.0) {
            continue;
        }
        if r.min_rating > 0.0 && w.rating.unwrap_or(0.0) < r.min_rating {
            continue;
        }
        let pr = w.personal_rating.unwrap_or(0.0);
        if r.min_personal_rating > 0 && (pr as i32) < r.min_personal_rating {
            continue;
        }
        if let Some(min_diff) = r.min_diff_vs_public {
            let Some(pub_r) = w.rating.filter(|&x| x > 0.0) else {
                continue;
            };
            if pr <= 0.0 || (pr - pub_r) < min_diff {
                continue;
            }
        }
        if let Some(max_rt) = r.max_runtime_min {
            let Some(rt) = smart_work_runtime_min(w) else {
                continue;
            };
            if rt > max_rt {
                continue;
            }
        }
        if let Some(min_days) = r.min_days_since_played {
            if let Some(lp) = w.last_played_at {
                if (now - lp) < Duration::days(min_days as i64) {
                    continue;
                }
            }
        }
        if !r.midnight_tier.is_empty() {
            if !is_mid || smart_midnight_tier(w, curated_erotic) != r.midnight_tier {
                continue;
            }
        }
        out.push(w);
    }

    match r.sort_by.as_str() {
        "random" => {
            // 轻量确定性/时间种子伪随机打散（无需额外 rand 依赖）
            let seed = Utc::now().timestamp_nanos_opt().unwrap_or(0) as u64;
            out.sort_by_key(|w| {
                let b = w.work_id.as_bytes();
                let x = u64::from_le_bytes([b[0], b[1], b[2], b[3], b[4], b[5], b[6], b[7]]);
                x.wrapping_mul(6364136223846793005).wrapping_add(seed)
            });
        }
        "my_rating" => out.sort_by(|a, b| {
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
                .then_with(|| b.year.unwrap_or(0).cmp(&a.year.unwrap_or(0)))
        }),
        "year" => out.sort_by(|a, b| {
            b.year.unwrap_or(0).cmp(&a.year.unwrap_or(0)).then_with(|| {
                b.rating
                    .unwrap_or(0.0)
                    .partial_cmp(&a.rating.unwrap_or(0.0))
                    .unwrap_or(std::cmp::Ordering::Equal)
            })
        }),
        "recent" => out.sort_by(|a, b| b.last_seen_at.cmp(&a.last_seen_at)),
        "runtime" => out.sort_by(|a, b| {
            smart_work_runtime_min(a)
                .unwrap_or(9999)
                .cmp(&smart_work_runtime_min(b).unwrap_or(9999))
                .then_with(|| {
                    b.rating
                        .unwrap_or(0.0)
                        .partial_cmp(&a.rating.unwrap_or(0.0))
                        .unwrap_or(std::cmp::Ordering::Equal)
                })
        }),
        "diff" => out.sort_by(|a, b| {
            let da = a.personal_rating.unwrap_or(0.0) - a.rating.unwrap_or(0.0);
            let db = b.personal_rating.unwrap_or(0.0) - b.rating.unwrap_or(0.0);
            db.partial_cmp(&da)
                .unwrap_or(std::cmp::Ordering::Equal)
                .then_with(|| {
                    b.personal_rating
                        .unwrap_or(0.0)
                        .partial_cmp(&a.personal_rating.unwrap_or(0.0))
                        .unwrap_or(std::cmp::Ordering::Equal)
                })
        }),
        "stale_played" => out.sort_by(|a, b| a.last_played_at.cmp(&b.last_played_at)),
        _ => out.sort_by(|a, b| {
            b.rating
                .unwrap_or(0.0)
                .partial_cmp(&a.rating.unwrap_or(0.0))
                .unwrap_or(std::cmp::Ordering::Equal)
                .then_with(|| {
                    b.personal_rating
                        .unwrap_or(0.0)
                        .partial_cmp(&a.personal_rating.unwrap_or(0.0))
                        .unwrap_or(std::cmp::Ordering::Equal)
                })
                .then_with(|| b.year.unwrap_or(0).cmp(&a.year.unwrap_or(0)))
        }),
    }

    if r.limit > 0 && out.len() > r.limit {
        out.truncate(r.limit);
    }
    out
}

fn builtin_smart_playlist_templates() -> Vec<(&'static str, &'static str, &'static str, bool, Value)> {
    vec![
        ("tpl_playable_high", "可播高分未看", "随时能秒播的口碑佳作", false, json!({"watched_status": "unwatched", "only_playable": true, "min_rating": 7.8, "sort_by": "rating", "limit": 100})),
        ("tpl_4k_unwatched", "4K 音画试机", "高码率 4K 未看，挑一部试机", false, json!({"watched_status": "unwatched", "only_4k": true, "only_playable": true, "sort_by": "rating", "limit": 100})),
        ("tpl_bedtime_movie", "睡前轻观影", "105 分钟内紧凑好片，不熬夜", false, json!({"top_group": "电影", "watched_status": "unwatched", "max_runtime_min": 105, "min_rating": 7.5, "sort_by": "rating", "limit": 80})),
        ("tpl_hktw_classic", "港台经典怀旧", "黄金年代港台佳片合集", false, json!({"top_group": "电影", "region": "hktw", "year_min": 1980, "year_max": 2009, "min_rating": 7.2, "sort_by": "rating", "limit": 100})),
        ("tpl_my_hall", "私人高分殿堂", "个人打 9–10 分的心头挚爱", false, json!({"min_personal_rating": 9, "sort_by": "my_rating", "limit": 0})),
        ("tpl_hidden_gem", "私藏反差神作", "大众分不高，但我真心喜欢", false, json!({"min_personal_rating": 8, "min_diff_vs_public": 1.0, "sort_by": "diff", "limit": 60})),
        ("tpl_long_no_rewatch", "久违的老神作", "值得重刷且久未回看的经典", false, json!({"only_rewatch": true, "min_days_since_played": 90, "sort_by": "stale_played", "limit": 60})),
        ("tpl_midnight_art", "午夜艺术精选", "高分质感艺术情色专区", true, json!({"top_group": "午夜剧场", "midnight_tier": "art", "sort_by": "rating", "limit": 100})),
        ("tpl_high_score", "高分精选", "公评 8.5 分以上口碑天花板", false, json!({"min_rating": 8.5, "sort_by": "rating", "limit": 100})),
        ("tpl_cn_movie", "大陆华语精选", "大陆华语电影高分之选", false, json!({"top_group": "电影", "region": "cn", "min_rating": 7.5, "sort_by": "rating", "limit": 100})),
        ("tpl_jp_pick", "日本精选", "日本影视高分精选", false, json!({"region": "jp", "min_rating": 7.5, "sort_by": "rating", "limit": 100})),
        ("tpl_kr_pick", "韩国精选", "韩国影视高分精选", false, json!({"region": "kr", "min_rating": 7.5, "sort_by": "rating", "limit": 100})),
        ("tpl_western_pick", "欧美精选", "欧美电影 8 分以上佳作", false, json!({"top_group": "电影", "region": "western", "min_rating": 8.0, "sort_by": "rating", "limit": 100})),
        ("tpl_anim_pick", "动漫精选", "国漫日漫欧美动漫高分合集", false, json!({"top_group": "动漫", "min_rating": 7.5, "sort_by": "rating", "limit": 100})),
        ("tpl_doc_pick", "纪录片精选", "值得静下心看的纪录片", false, json!({"top_group": "纪录片", "sort_by": "rating", "limit": 100})),
        ("tpl_tv_high", "电视剧高分", "8 分以上剧集追起来", false, json!({"top_group": "电视剧", "min_rating": 8.0, "sort_by": "rating", "limit": 100})),
        ("tpl_90s_classic", "90年代经典", "黄金九十年代电影回望", false, json!({"top_group": "电影", "decade": "1990s", "min_rating": 7.5, "sort_by": "rating", "limit": 100})),
        ("tpl_hdr_pick", "杜比/HDR 精选", "杜比视界与 HDR 画质盛宴", false, json!({"quality_tier": "hdr_dv", "sort_by": "rating", "limit": 100})),
        ("tpl_midnight_high", "午夜高分精选", "午夜剧场公评 7.5 分以上", true, json!({"top_group": "午夜剧场", "min_rating": 7.5, "sort_by": "rating", "limit": 100})),
        ("tpl_midnight_adult", "午夜感官精选", "感官三级专区高分之选", true, json!({"top_group": "午夜剧场", "midnight_tier": "adult", "sort_by": "rating", "limit": 100})),
        ("tpl_midnight_kr", "午夜 · 韩国精选", "韩国午夜作品精选", true, json!({"top_group": "午夜剧场", "region": "kr", "sort_by": "rating", "limit": 100})),
        ("tpl_midnight_jp", "午夜 · 日本精选", "日本午夜作品精选", true, json!({"top_group": "午夜剧场", "region": "jp", "sort_by": "rating", "limit": 100})),
        ("tpl_midnight_hktw", "午夜 · 港台精选", "港台午夜作品精选", true, json!({"top_group": "午夜剧场", "region": "hktw", "sort_by": "rating", "limit": 100})),
        ("tpl_midnight_sea", "午夜 · 东南亚精选", "东南亚午夜作品精选", true, json!({"top_group": "午夜剧场", "region": "sea", "sort_by": "rating", "limit": 100})),
        ("tpl_midnight_western", "午夜 · 欧美精选", "欧美午夜作品精选", true, json!({"top_group": "午夜剧场", "region": "western", "sort_by": "rating", "limit": 100})),
        ("tpl_midnight_other", "午夜 · 其他地区精选", "其他地区午夜作品精选", true, json!({"top_group": "午夜剧场", "region": "other", "sort_by": "rating", "limit": 100})),
        ("tpl_midnight_cn", "午夜 · 大陆精选", "大陆午夜作品精选", true, json!({"top_group": "午夜剧场", "region": "cn", "sort_by": "rating", "limit": 100})),
    ]
}

async fn list_smart_playlist_templates(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Query(q): Query<SpaceQuery>,
) -> VlResult<Json<Value>> {
    let user = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let scope = parse_space(q.space.as_deref(), q.adult_mode.as_deref());
    enforce_space(&user, scope)?;

    // AV 独立域不展示常规/午夜影视智能片单模板
    if matches!(scope, SpaceScope::Av) {
        return Ok(Json(Value::Array(Vec::new())));
    }

    let works = load_smart_works_for_space(&st.pool, &user, scope).await?;
    let curated = if matches!(scope, SpaceScope::Midnight) {
        load_curated_erotic_ids(&st.pool).await
    } else {
        HashSet::new()
    };
    let existing = load_all_smart_playlists(&st).await?;
    let enabled_keys: HashSet<String> = existing
        .iter()
        .filter_map(|x| x.get("template_key").and_then(Value::as_str))
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(ToOwned::to_owned)
        .collect();
    let enabled_names: HashSet<String> = existing
        .iter()
        .filter_map(|x| x.get("name").and_then(Value::as_str))
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(ToOwned::to_owned)
        .collect();

    let min_hits = if works.len() >= 20 { 5 } else { 1 };
    let mut out = Vec::new();
    for (key, name, tagline, is_mid, raw_rule) in builtin_smart_playlist_templates() {
        if matches!(scope, SpaceScope::Regular) && is_mid {
            continue;
        }
        if matches!(scope, SpaceScope::Midnight) && !is_mid {
            continue;
        }
        let rule = normalize_smart_rule(Some(&raw_rule));
        let matched = eval_smart_rule(&works, &rule, &curated);
        if matched.len() < min_hits {
            continue;
        }
        let samples: Vec<String> = matched
            .iter()
            .take(4)
            .map(|w| w.canonical_title.clone())
            .collect();
        let covers: Vec<String> = matched
            .iter()
            .take(4)
            .map(|w| work_image_url(scope, &w.work_id.simple().to_string(), "Primary", Some("raw=1")))
            .collect();
        out.push(json!({
            "template_key": key,
            "name": name,
            "tagline": tagline,
            "desc": summarize_smart_rule(&rule),
            "midnight_only": is_mid,
            "rule": rule.to_json(),
            "count": matched.len(),
            "samples": samples,
            "covers": covers,
            "enabled": enabled_keys.contains(key) || enabled_names.contains(name),
        }));
    }

    Ok(Json(Value::Array(out)))
}

async fn preview_smart_playlist(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<SmartPlaylistPreviewBody>,
) -> VlResult<Json<Value>> {
    let user = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let rule = normalize_smart_rule(body.rule.as_ref());
    let scope = if rule.is_midnight() {
        SpaceScope::Midnight
    } else if body.space.is_some() || body.adult_mode.is_some() {
        parse_space(body.space.as_deref(), body.adult_mode.as_deref())
    } else {
        SpaceScope::Regular
    };
    enforce_space(&user, scope)?;

    if matches!(scope, SpaceScope::Av) {
        return Ok(Json(json!({
            "total": 0,
            "count": 0,
            "desc": summarize_smart_rule(&rule),
            "rule": rule.to_json(),
            "items": [],
            "samples": [],
        })));
    }

    let works = load_smart_works_for_space(&st.pool, &user, scope).await?;
    let curated = if matches!(scope, SpaceScope::Midnight) {
        load_curated_erotic_ids(&st.pool).await
    } else {
        HashSet::new()
    };
    let matched = eval_smart_rule(&works, &rule, &curated);
    let total = matched.len();
    let sample_cards: Vec<Value> = matched
        .iter()
        .take(12)
        .map(|w| {
            let hex = w.work_id.simple().to_string();
            json!({
                "work_id": w.work_id.to_string(),
                "emby_id": hex,
                "title": w.canonical_title,
                "year": w.year,
                "rating": w.rating,
                "personal_rating": w.personal_rating,
                "category": w.primary_category,
                "media_type": w.media_type,
                "poster_url": work_image_url(scope, &hex, "Primary", Some("raw=1")),
            })
        })
        .collect();

    Ok(Json(json!({
        "total": total,
        "count": total,
        "desc": summarize_smart_rule(&rule),
        "rule": rule.to_json(),
        "items": sample_cards,
        "samples": sample_cards,
    })))
}

// ---------------- 基本盘源 ----------------

async fn get_base_sources(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
) -> VlResult<Json<Value>> {
    let _user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let rows: Vec<BaseSourceRow> = sqlx::query_as(
        "SELECT b.id, b.source_key, b.name, b.kind, b.role, b.visible, b.enabled, \
                b.ref_source_id, COALESCE(b.config_json, '{}'::jsonb) AS config_json, \
                b.last_sync_at, b.deleted_at, \
                count(m.id)::bigint AS member_count \
         FROM base_sources b \
         LEFT JOIN work_source_membership m ON m.base_source_id = b.id \
         GROUP BY b.id \
         ORDER BY b.role ASC, b.created_at ASC",
    )
    .fetch_all(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询基本盘构成源失败: {e}")))?;

    let mut initial_id: Option<Uuid> = None;
    let mut base_id: Option<Uuid> = None;
    let mut base_ref_source_id: Option<Uuid> = None;
    let mut initial = Value::Null;
    let mut base = Value::Null;
    let mut list = Vec::new();

    for r in rows {
        let deleted = r.deleted_at.is_some();
        let default_count = r
            .config_json
            .get("default_count")
            .and_then(Value::as_i64)
            .unwrap_or(r.member_count);
        let shown_count = if r.visible && !deleted {
            r.member_count
        } else {
            0
        };
        let bundled = r
            .config_json
            .get("bundled")
            .and_then(Value::as_bool)
            .unwrap_or(false);
        let j = json!({
            "id": r.id,
            "key": r.source_key,
            "source_key": r.source_key,
            "name": r.name,
            "kind": r.kind,
            "role": r.role,
            "visible": r.visible,
            "enabled": r.enabled,
            "deleted": deleted,
            "exists": !deleted,
            "works_count": r.member_count,
            "count": r.member_count,
            "member_count": r.member_count,
            "default_count": default_count,
            "shown_count": shown_count,
            "bundled": bundled,
            "ref_source_id": r.ref_source_id.map(|u| u.to_string()).unwrap_or_default(),
            "last_sync_at": r.last_sync_at.map(|d| d.to_rfc3339()).unwrap_or_default(),
            "config": redact_sensitive_json(&r.config_json),
            "health": "",
            "last_error": "",
        });
        if r.role == "initial" {
            if initial_id.is_none() || !deleted {
                initial_id = Some(r.id);
                initial = j.clone();
            }
        } else if r.role == "base" && !deleted && (r.enabled || base_id.is_none()) {
            base_id = Some(r.id);
            base_ref_source_id = if r.kind == "emby" { r.ref_source_id } else { None };
            base = j.clone();
        }
        list.push(j);
    }

    // 真实 SQL 计算 overlap / union_visible / total_works / hidden_works（1:1 对齐 Python base_sources.py:overview）
    let overlap: i64 = match (initial_id, base_id) {
        (Some(iid), Some(bid)) => sqlx::query_scalar(
            "SELECT count(*)::bigint FROM ( \
                SELECT work_id FROM work_source_membership WHERE base_source_id = $1 \
                INTERSECT \
                SELECT work_id FROM work_source_membership WHERE base_source_id = $2 \
             ) ov",
        )
        .bind(iid)
        .bind(bid)
        .fetch_one(&st.pool)
        .await
        .unwrap_or(0),
        _ => 0,
    };

    let (union_visible, total_works, hidden_works): (i64, i64, i64) = sqlx::query_as(
        "SELECT \
            (SELECT count(DISTINCT m.work_id)::bigint \
             FROM work_source_membership m \
             JOIN base_sources b ON b.id = m.base_source_id \
             WHERE b.visible = TRUE AND b.deleted_at IS NULL), \
            (SELECT count(*)::bigint FROM works), \
            (SELECT count(DISTINCT m.work_id)::bigint \
             FROM work_source_membership m \
             WHERE NOT EXISTS ( \
               SELECT 1 FROM work_source_membership m2 \
               JOIN base_sources b2 ON b2.id = m2.base_source_id \
               WHERE m2.work_id = m.work_id AND b2.visible = TRUE AND b2.deleted_at IS NULL \
             ))",
    )
    .fetch_one(&st.pool)
    .await
    .unwrap_or((0, 0, 0));

    // 查询 emby_sources 并用 ref_source 补全 base.health / base.last_error / base.name
    let emby_rows: Vec<(Uuid, String, Value, bool, String, String)> = sqlx::query_as(
        "SELECT s.source_id, s.name, COALESCE(s.config_json, '{}'::jsonb), s.enabled, \
                COALESCE(s.health_status, ''), COALESCE(s.last_error, '') \
         FROM sources s \
         WHERE s.kind = 'emby' \
         ORDER BY s.created_at ASC",
    )
    .fetch_all(&st.pool)
    .await
    .unwrap_or_default();

    let src_with_lines: std::collections::HashSet<Uuid> = sqlx::query_scalar::<_, Uuid>(
        "SELECT DISTINCT source_id FROM resource_versions WHERE source_id IS NOT NULL",
    )
    .fetch_all(&st.pool)
    .await
    .unwrap_or_default()
    .into_iter()
    .collect();

    let mut emby_sources = Vec::new();
    for (sid, name, cfg, enabled, health, last_error) in emby_rows {
        let custom_name = cfg
            .get("custom_name")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .to_string();
        let display_name = if custom_name.is_empty() {
            name.clone()
        } else {
            custom_name.clone()
        };
        let is_base_ref = base_ref_source_id == Some(sid);
        if is_base_ref {
            if let Some(obj) = base.as_object_mut() {
                obj.insert("health".into(), json!(health));
                obj.insert("last_error".into(), json!(last_error));
                obj.insert("name".into(), json!(display_name));
                obj.insert("custom_name".into(), json!(custom_name));
            }
        }
        if src_with_lines.contains(&sid) || is_base_ref || enabled {
            emby_sources.push(json!({
                "id": sid.to_string(),
                "name": display_name,
                "custom_name": custom_name,
                "enabled": enabled,
            }));
        }
    }

    Ok(Json(json!({
        "initial": initial,
        "base": base,
        "overlap": overlap,
        "union_visible": union_visible,
        "total_works": total_works,
        "hidden_works": hidden_works,
        "emby_sources": emby_sources,
        "items": list,
    })))
}

async fn set_initial_visibility(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<BaseVisibilityBody>,
) -> VlResult<Json<Value>> {
    let _user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let res = sqlx::query(
        "UPDATE base_sources SET visible = $1, updated_at = NOW() \
         WHERE role = 'initial' AND deleted_at IS NULL",
    )
    .bind(body.visible)
    .execute(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("切换初始源可见性失败: {e}")))?;
    st.cache.invalidate_all();
    Ok(Json(json!({ "ok": true, "visible": body.visible, "updated": res.rows_affected() })))
}

async fn delete_initial_source(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
) -> VlResult<Json<Value>> {
    let _user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let res = sqlx::query(
        "UPDATE base_sources SET deleted_at = NOW(), visible = FALSE, enabled = FALSE, updated_at = NOW() \
         WHERE role = 'initial' AND deleted_at IS NULL",
    )
    .execute(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("删除初始源失败: {e}")))?;
    st.cache.invalidate_all();
    Ok(Json(json!({ "ok": true, "deleted": res.rows_affected() })))
}

async fn select_base_source(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<BaseSelectBody>,
) -> VlResult<Json<Value>> {
    let _user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let kind = body.kind.trim();
    if !matches!(kind, "emby" | "trakt_collection" | "none") {
        return Err(VlError::BadRequest("kind 仅支持 emby|trakt_collection|none".into()));
    }
    let mut tx = st.pool.begin().await.map_err(|e| VlError::Db(format!("开启事务失败: {e}")))?;
    sqlx::query("UPDATE base_sources SET enabled = FALSE, updated_at = NOW() WHERE role = 'base' AND deleted_at IS NULL")
        .execute(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("重置基本盘失败: {e}")))?;

    if kind != "none" {
        let key = format!("base:{kind}");
        let name = if kind == "trakt_collection" {
            "Trakt Collection"
        } else {
            "Emby 基本盘"
        };
        sqlx::query(
            "INSERT INTO base_sources (id, source_key, name, kind, role, visible, enabled, ref_source_id, config_json, created_at, updated_at) \
             VALUES ($1, $2, $3, $4, 'base', TRUE, TRUE, $5, '{}'::jsonb, NOW(), NOW()) \
             ON CONFLICT (source_key) DO UPDATE SET \
               kind = EXCLUDED.kind, \
               ref_source_id = EXCLUDED.ref_source_id, \
               enabled = TRUE, \
               visible = TRUE, \
               deleted_at = NULL, \
               updated_at = NOW()",
        )
        .bind(Uuid::new_v4())
        .bind(&key)
        .bind(name)
        .bind(kind)
        .bind(body.ref_source_id)
        .execute(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("保存基本盘源失败: {e}")))?;
    }
    tx.commit().await.map_err(|e| VlError::Db(format!("提交基本盘变更失败: {e}")))?;
    st.cache.invalidate_all();
    Ok(Json(json!({ "ok": true, "kind": kind, "ref_source_id": body.ref_source_id })))
}

// ---------------- MP 订阅 ----------------

async fn list_mp_subscriptions(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Query(q): Query<SpaceQuery>,
) -> VlResult<Json<Value>> {
    let _user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let scope = parse_space(q.space.as_deref(), q.adult_mode.as_deref());

    let mp_status = get_state(&st.pool, "mp_sync_status")
        .await
        .ok()
        .flatten()
        .unwrap_or_else(|| json!({}));
    let mp_configured = !st.cfg.mp_api_token.trim().is_empty();
    let mp_interval = st.cfg.mp_sync_interval_minutes;

    // 红线 1：AV 独立域永久隔离 MoviePilot 常规/午夜影视订阅
    if matches!(scope, SpaceScope::Av) {
        return Ok(Json(json!({
            "space": "av",
            "status": mp_status,
            "configured": mp_configured,
            "interval_minutes": mp_interval,
            "items": [],
            "counts": { "total": 0, "today": 0, "missing": 0, "movie": 0, "tv": 0, "paused": 0, "ended": 0 },
            "note": "AV 独立域不混入 MoviePilot 常规影视订阅",
        })));
    }

    #[derive(sqlx::FromRow)]
    struct MpSubJoinedRow {
        id: Uuid,
        work_id: Option<Uuid>,
        tmdb_id: String,
        media_type: String,
        status: String,
        detail: Value,
        canonical_title: Option<String>,
        classification_state: Option<String>,
        primary_category: Option<String>,
        asset_status: Option<String>,
        personal_rating: Option<f64>,
        rating: Option<f64>,
        genres: Option<Value>,
        season_count: Option<i32>,
        is_played: Option<bool>,
        is_favorite: Option<bool>,
        playback_position_ticks: Option<i64>,
        meta_json: Option<Value>,
    }

    let rows: Vec<MpSubJoinedRow> = sqlx::query_as(
        "SELECT si.id, si.work_id, si.tmdb_id, si.media_type, si.status, si.detail, \
                w.canonical_title, w.classification_state, w.primary_category, w.asset_status, \
                w.personal_rating, w.rating, w.genres, w.season_count, w.is_played, w.is_favorite, \
                w.playback_position_ticks, w.meta_json \
         FROM subscription_intents si \
         LEFT JOIN works w ON w.work_id = si.work_id \
         WHERE si.status <> 'ended' \
         ORDER BY si.last_seen_at DESC LIMIT 500",
    )
    .fetch_all(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询 MP 订阅失败: {e}")))?;

    // 批量查订阅剧集的已入库集号与播出日期
    let tv_wids: Vec<Uuid> = rows
        .iter()
        .filter(|r| r.media_type == "tv")
        .filter_map(|r| r.work_id)
        .collect();
    let mut ep_all_map: HashMap<Uuid, Vec<(i32, i32, String)>> = HashMap::new();
    let mut ep_have_map: HashMap<Uuid, HashSet<(i32, i32)>> = HashMap::new();
    if !tv_wids.is_empty() {
        let all_eps: Vec<(Uuid, i32, i32, Value)> = sqlx::query_as(
            "SELECT work_id, season_number, episode_number, COALESCE(meta_json, '{}'::jsonb) \
             FROM episodes WHERE work_id = ANY($1) AND season_number >= 1",
        )
        .bind(&tv_wids)
        .fetch_all(&st.pool)
        .await
        .unwrap_or_default();
        for (wid, snum, epnum, mj) in all_eps {
            let ad: String = mj
                .get("premiere_date")
                .and_then(Value::as_str)
                .unwrap_or("")
                .chars()
                .take(10)
                .collect();
            ep_all_map.entry(wid).or_default().push((snum, epnum, ad));
        }
        let have_eps: Vec<(Uuid, i32, i32)> = sqlx::query_as(
            "SELECT e.work_id, e.season_number, e.episode_number \
             FROM episodes e \
             JOIN resource_episode_links rel ON rel.episode_id = e.episode_id \
             JOIN resource_versions rv ON rv.resource_id = rel.resource_id \
             WHERE e.work_id = ANY($1) AND rv.availability = 'current'",
        )
        .bind(&tv_wids)
        .fetch_all(&st.pool)
        .await
        .unwrap_or_default();
        for (wid, snum, epnum) in have_eps {
            ep_have_map.entry(wid).or_default().insert((snum, epnum));
        }
    }

    let today_s = Utc::now().format("%Y-%m-%d").to_string();
    let mut items = Vec::new();
    let mut movie_cnt = 0i64;
    let mut tv_cnt = 0i64;
    let mut paused_cnt = 0i64;
    let mut ended_cnt = 0i64;
    let mut missing_cnt = 0i64;
    let mut today_cnt = 0i64;

    for r in rows {
        let is_mid = r.classification_state.as_deref() == Some("midnight")
            || r.primary_category.as_deref() == Some("午夜剧场")
            || r.detail
                .get("scope")
                .and_then(Value::as_str)
                .map(|s| s.eq_ignore_ascii_case("midnight"))
                .unwrap_or(false)
            || r.detail
                .get("vl_scope")
                .and_then(Value::as_str)
                .map(|s| s.eq_ignore_ascii_case("midnight"))
                .unwrap_or(false);
        if matches!(scope, SpaceScope::Midnight) && !is_mid {
            continue;
        }
        if matches!(scope, SpaceScope::Regular) && is_mid {
            continue;
        }
        if r.media_type == "movie" {
            movie_cnt += 1;
        } else if r.media_type == "tv" {
            tv_cnt += 1;
        }
        if r.status == "paused" {
            paused_cnt += 1;
        } else if r.status == "ended" {
            ended_cnt += 1;
        }

        let wid = r.work_id;
        let poster_url = wid
            .map(|w| work_image_url(scope, &w.simple().to_string(), "Primary", Some("raw=1")))
            .or_else(|| r.detail.get("poster").and_then(Value::as_str).map(ToOwned::to_owned))
            .unwrap_or_default();
        let meta = r.meta_json.unwrap_or_else(|| json!({}));
        let fav = r.is_favorite.unwrap_or(false);
        let is_played = r.is_played.unwrap_or(false);
        let asset_status = r.asset_status.unwrap_or_default();
        let prov_avail = meta
            .get("provider_availability")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        let release_date: String = meta
            .get("premiere_date")
            .and_then(Value::as_str)
            .unwrap_or("")
            .chars()
            .take(10)
            .collect();

        // 计算 TV 集数/播出日/缺集
        let season_want = r
            .detail
            .get("season")
            .and_then(|v| v.as_i64().or_else(|| v.as_str().and_then(|s| s.parse().ok())))
            .map(|n| n as i32)
            .filter(|&n| n > 0);
        let mut have_list: Vec<i32> = Vec::new();
        let mut air_dates = serde_json::Map::new();
        let mut max_aired: i32 = 0;
        let mut unaired_eps: i64 = 0;
        let mut airs_today = false;
        if r.media_type == "tv" {
            if let Some(w_uuid) = wid {
                if let Some(hset) = ep_have_map.get(&w_uuid) {
                    let mut nums: Vec<i32> = hset
                        .iter()
                        .filter(|(s, _)| season_want.map(|sw| *s == sw).unwrap_or(true))
                        .map(|(_, e)| *e)
                        .collect();
                    nums.sort_unstable();
                    nums.dedup();
                    have_list = nums;
                }
                if let Some(elist) = ep_all_map.get(&w_uuid) {
                    for (snum, epnum, ad) in elist {
                        if let Some(sw) = season_want {
                            if *snum != sw {
                                continue;
                            }
                        }
                        if !ad.is_empty() {
                            air_dates.insert(epnum.to_string(), json!(ad));
                            if *ad == today_s {
                                airs_today = true;
                            }
                            if *ad <= today_s {
                                max_aired = max_aired.max(*epnum);
                            } else {
                                unaired_eps += 1;
                            }
                        }
                    }
                }
            }
        }
        let max_have_ep = have_list.iter().copied().max().unwrap_or(0);
        let have_eps = have_list.len() as i64;
        let total_ep_hint = r
            .detail
            .get("total_episode")
            .and_then(|v| v.as_i64().or_else(|| v.as_str().and_then(|s| s.parse().ok())))
            .unwrap_or(0);
        let missing_eps = if r.media_type == "tv" {
            if max_aired > 0 {
                (max_aired as i64 - have_eps).max(0)
            } else if total_ep_hint > 0 {
                (total_ep_hint - have_eps).max(0)
            } else {
                r.detail
                    .get("lack_episode")
                    .and_then(|v| v.as_i64().or_else(|| v.as_str().and_then(|s| s.parse().ok())))
                    .unwrap_or(0)
            }
        } else {
            0
        };
        if missing_eps > 0 {
            missing_cnt += 1;
        }
        if airs_today {
            today_cnt += 1;
        }
        let movie_obtained = r.media_type == "movie" && asset_status == "owned";
        let watch_bucket = if is_played {
            "finished"
        } else if r.playback_position_ticks.unwrap_or(0) >= 120 * 10_000_000 {
            "watching"
        } else {
            "queued"
        };

        let vl_scope = if is_mid { "midnight" } else { "regular" };
        let vl_adult_mode = if is_mid { "only" } else { "exclude" };
        let mut obj = serde_json::Map::new();
        if let Some(dmap) = r.detail.as_object() {
            for (k, v) in dmap {
                obj.insert(k.clone(), v.clone());
            }
        }
        obj.insert("id".into(), json!(r.id));
        obj.insert("work_id".into(), json!(wid.map(|w| w.to_string()).unwrap_or_default()));
        obj.insert("tmdb_id".into(), json!(r.tmdb_id));
        obj.insert("media_type".into(), json!(r.media_type));
        obj.insert("status".into(), json!(r.status));
        obj.insert("asset_status".into(), json!(asset_status));
        obj.insert("category".into(), json!(r.primary_category.unwrap_or_default()));
        obj.insert(
            "title".into(),
            json!(r.canonical_title.or_else(|| r.detail.get("title").or_else(|| r.detail.get("name")).and_then(Value::as_str).map(ToOwned::to_owned)).unwrap_or_default()),
        );
        obj.insert("rating".into(), json!(r.rating));
        obj.insert("genres".into(), r.genres.unwrap_or_else(|| json!([])));
        obj.insert("release_date".into(), json!(release_date));
        obj.insert("seasons_total".into(), json!(r.season_count.unwrap_or(0)));
        obj.insert("have_eps".into(), json!(have_eps));
        obj.insert("have_list".into(), json!(have_list));
        obj.insert("max_have_ep".into(), json!(max_have_ep));
        obj.insert("max_aired".into(), json!(max_aired));
        obj.insert("missing_eps".into(), json!(missing_eps));
        obj.insert("unaired_eps".into(), json!(unaired_eps));
        obj.insert("air_dates".into(), Value::Object(air_dates));
        obj.insert("movie_obtained".into(), json!(movie_obtained));
        obj.insert("provider_availability".into(), json!(prov_avail));
        obj.insert("personal_rating".into(), json!(r.personal_rating));
        obj.insert("is_played".into(), json!(is_played));
        obj.insert("is_finished".into(), json!(is_played));
        obj.insert("watch_bucket".into(), json!(watch_bucket));
        obj.insert("is_favorite".into(), json!(fav));
        obj.insert("favorite_intent".into(), json!(favorite_intent_of(fav, &meta, scope)));
        obj.insert("vl_scope".into(), json!(vl_scope));
        obj.insert("vl_adult_mode".into(), json!(vl_adult_mode));
        obj.insert("poster_url".into(), json!(poster_url));
        obj.insert("detail".into(), r.detail);
        items.push(Value::Object(obj));
    }

    let total = items.len() as i64;
    Ok(Json(json!({
        "space": scope.as_str(),
        "status": mp_status,
        "configured": mp_configured,
        "interval_minutes": mp_interval,
        "items": items,
        "counts": {
            "total": total,
            "today": today_cnt,
            "missing": missing_cnt,
            "movie": movie_cnt,
            "tv": tv_cnt,
            "paused": paused_cnt,
            "ended": ended_cnt,
        },
    })))
}

const MP_SOURCE_NAME: &str = "MoviePilot订阅中心";

#[derive(Debug, FromRow)]
struct MpMatchedWorkRow {
    work_id: Uuid,
    primary_category: String,
    classification_state: Option<String>,
}

#[derive(Debug, FromRow)]
struct MpExistingIntentRow {
    id: Uuid,
    detail: Value,
}

fn mp_extract_str_or_int(v: Option<&Value>) -> Option<String> {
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

fn mp_is_av_tagged(sub: &Value) -> bool {
    for key in ["vl_scope", "sync_domain", "domain"] {
        if let Some(val) = sub.get(key).and_then(Value::as_str) {
            if val.trim().eq_ignore_ascii_case("av") {
                return true;
            }
        }
    }
    false
}

async fn record_mp_sync_state(
    pool: &vl_db::PgPool,
    trigger: &str,
    ok: bool,
    counts: &Value,
    error: &str,
) {
    let safe_err = redact_query_secrets(error);
    let payload = json!({
        "at": Utc::now().to_rfc3339(),
        "ok": ok,
        "trigger": trigger,
        "error": safe_err,
        "counts": counts,
    });
    let _ = set_state(pool, "mp_sync_status", &payload).await;
    let health = if ok { "ok" } else { "error" };
    let _ = sqlx::query(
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
    .await;
}

/// `POST /api/v1/mp-subscriptions/sync`：管理台手动触发 MoviePilot 订阅同步（严格排除 AV 域 + 短事务落库）。
async fn sync_mp_subscriptions_route(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
) -> VlResult<Json<Value>> {
    let _user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let base_url = st.cfg.mp_base_url.trim().trim_end_matches('/');
    let token = st.cfg.mp_api_token.trim();
    if base_url.is_empty() || token.is_empty() {
        return Ok(Json(json!({
            "ok": true,
            "skipped": true,
            "synced": 0,
            "total": 0,
            "counts": { "reason": "not_configured" },
            "message": "未配置 MP_BASE_URL 或 MP_API_TOKEN，跳过同步",
        })));
    }

    // 1. 事务外直连 MoviePilot（no_proxy + SSRF 校验 + 零明文密钥日志）
    let url = format!("{base_url}/api/v1/subscribe/");
    validate_upstream_url(&url).map_err(VlError::BadRequest)?;
    let client = build_direct_client(20)?;
    let resp = match client
        .get(&url)
        .header("X-API-KEY", token)
        .header("Accept", "application/json")
        .send()
        .await
    {
        Ok(r) => r,
        Err(e) => {
            let safe_err = redact_query_secrets(&format!("请求 MoviePilot 订阅接口失败: {}", e.without_url()));
            warn!(error = %safe_err, "手动同步 MoviePilot 订阅失败");
            record_mp_sync_state(&st.pool, "manual", false, &json!({}), &safe_err).await;
            return Err(VlError::Upstream(safe_err));
        }
    };

    let status = resp.status();
    if !status.is_success() {
        let err_msg = format!("MoviePilot 订阅接口返回 HTTP {status}");
        warn!(status = status.as_u16(), "手动同步 MoviePilot 订阅失败");
        record_mp_sync_state(&st.pool, "manual", false, &json!({}), &err_msg).await;
        return Err(VlError::Upstream(err_msg));
    }

    let body: Value = resp
        .json()
        .await
        .map_err(|e| VlError::Upstream(format!("解析 MoviePilot JSON 失败: {e}")))?;
    let subs: Vec<Value> = if let Some(arr) = body.as_array() {
        arr.iter().filter(|v| v.is_object()).cloned().collect()
    } else if let Some(arr) = body.get("data").and_then(Value::as_array) {
        arr.iter().filter(|v| v.is_object()).cloned().collect()
    } else {
        let err_msg = "MoviePilot 订阅接口返回格式异常（非数组）";
        record_mp_sync_state(&st.pool, "manual", false, &json!({}), err_msg).await;
        return Err(VlError::Upstream(err_msg.into()));
    };

    // 2. 预加载活跃墓碑指纹（C4 防复活）
    let tb_rows: Vec<(Option<String>,)> = sqlx::query_as(
        "SELECT identity_fingerprint FROM tombstones \
         WHERE active = TRUE AND scope IN ('work', 'fingerprint') \
           AND identity_fingerprint IS NOT NULL AND identity_fingerprint <> ''",
    )
    .fetch_all(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("加载墓碑指纹失败: {e}")))?;
    let dead_fps: HashSet<String> = tb_rows
        .into_iter()
        .filter_map(|(fp,)| fp.map(|s| s.trim().to_string()).filter(|s| !s.is_empty()))
        .collect();

    let total = subs.len() as i64;
    let mut synced = 0i64;
    let mut matched_work = 0i64;
    let mut skipped_no_tmdb = 0i64;
    let mut skipped_av = 0i64;
    let mut skipped_tombstone = 0i64;
    let mut seen_intent_ids: HashSet<Uuid> = HashSet::new();

    // 3. 分批短事务写入 subscription_intents（C22）
    for chunk in subs.chunks(50) {
        let mut tx = st
            .pool
            .begin()
            .await
            .map_err(|e| VlError::Db(format!("开启 MP 同步事务失败: {e}")))?;

        for sub in chunk {
            if mp_is_av_tagged(sub) {
                skipped_av += 1;
                continue;
            }
            let media_source = sub
                .get("media_source")
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim()
                .to_ascii_lowercase();
            let tmdb_id = mp_extract_str_or_int(sub.get("media_id"))
                .or_else(|| mp_extract_str_or_int(sub.get("tmdbid")))
                .unwrap_or_default();
            if tmdb_id.is_empty() || (!media_source.is_empty() && media_source != "themoviedb") {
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

            let matched: Option<MpMatchedWorkRow> = sqlx::query_as(
                "SELECT work_id, primary_category, classification_state \
                 FROM works \
                 WHERE tmdb_id = $1 AND media_type = $2 AND merged_into_work_id IS NULL \
                 LIMIT 1",
            )
            .bind(&tmdb_id)
            .bind(media_type)
            .fetch_optional(&mut *tx)
            .await
            .map_err(|e| VlError::Db(format!("查询 MP 匹配作品失败: {e}")))?;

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

            let state = sub.get("state").and_then(Value::as_str).unwrap_or("R").trim();
            let status_s = if state == "S" { "paused" } else { "active" };
            let title = sub.get("name").and_then(Value::as_str).unwrap_or("").trim();
            let year = mp_extract_str_or_int(sub.get("year"))
                .and_then(|s| s.get(0..4).and_then(|y| y.parse::<i32>().ok()));
            let total_ep = sub.get("total_episode").and_then(Value::as_i64).unwrap_or(0);
            let mp_lack = sub.get("lack_episode").and_then(Value::as_i64).unwrap_or(0);
            let state_label = if state == "S" {
                "已暂停"
            } else if media_type == "tv" && total_ep > 0 && mp_lack <= 0 {
                "已完结"
            } else if media_type == "tv" {
                "追更中"
            } else {
                "订阅中"
            };

            let existing: Option<MpExistingIntentRow> = sqlx::query_as(
                "SELECT id, detail FROM subscription_intents \
                 WHERE tmdb_id = $1 AND media_type = $2 \
                 ORDER BY last_seen_at DESC LIMIT 1",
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
                detail_map.insert("mp_subscribe_id".into(), id_val.clone());
            }
            detail_map.insert("state".into(), json!(state));
            detail_map.insert("state_label".into(), json!(state_label));
            if let Some(season) = sub.get("season") {
                detail_map.insert("season".into(), season.clone());
            }
            detail_map.insert("total_episode".into(), json!(total_ep));
            detail_map.insert("mp_lack_episode".into(), json!(mp_lack));
            detail_map.insert(
                "best_version".into(),
                json!(sub.get("best_version").and_then(Value::as_bool).unwrap_or(false)),
            );
            detail_map.insert(
                "poster".into(),
                json!(sub.get("poster").and_then(Value::as_str).unwrap_or("")),
            );
            detail_map.insert("title".into(), json!(title));
            if let Some(y) = year {
                detail_map.insert("year".into(), json!(y));
            }
            detail_map.insert("trigger".into(), json!("manual"));

            let has_scope = detail_map
                .get("vl_scope")
                .and_then(Value::as_str)
                .is_some_and(|s| s == "midnight" || s == "regular");
            if !has_scope {
                let scope_s = if matched.as_ref().is_some_and(|w| {
                    w.classification_state.as_deref() == Some("midnight")
                        || w.primary_category == "午夜剧场"
                }) {
                    "midnight"
                } else {
                    "regular"
                };
                detail_map.insert("vl_scope".into(), json!(scope_s));
                detail_map.insert(
                    "vl_adult_mode".into(),
                    json!(if scope_s == "midnight" { "only" } else { "exclude" }),
                );
            }
            detail_map.remove("ended_at");

            let detail_val = Value::Object(detail_map);
            let intent_id = match existing {
                Some(row) => {
                    sqlx::query(
                        "UPDATE subscription_intents SET \
                            work_id = COALESCE($2, work_id), status = $3, detail = $4, last_seen_at = NOW() \
                         WHERE id = $1",
                    )
                    .bind(row.id)
                    .bind(work_id)
                    .bind(status_s)
                    .bind(&detail_val)
                    .execute(&mut *tx)
                    .await
                    .map_err(|e| VlError::Db(format!("更新 subscription_intents 失败: {e}")))?;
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
                    .bind(status_s)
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
            .map_err(|e| VlError::Db(format!("提交 MP 同步事务失败: {e}")))?;
    }

    // 只增不减：MP 已移除订阅仅标 ended
    let seen_vec: Vec<Uuid> = seen_intent_ids.into_iter().collect();
    let ended_at = Utc::now().to_rfc3339();
    let ended: i64 = if seen_vec.is_empty() {
        sqlx::query(
            "UPDATE subscription_intents SET status = 'ended', \
                detail = jsonb_set(jsonb_set(COALESCE(detail, '{}'::jsonb), '{ended_at}', to_jsonb($1::text), TRUE), \
                                   '{state_label}', to_jsonb('已结束'::text), TRUE), \
                last_seen_at = NOW() \
             WHERE status <> 'ended' AND COALESCE(detail->>'vl_scope', '') <> 'av'",
        )
        .bind(&ended_at)
        .execute(&st.pool)
        .await
        .map(|r| r.rows_affected() as i64)
        .unwrap_or(0)
    } else {
        sqlx::query(
            "UPDATE subscription_intents SET status = 'ended', \
                detail = jsonb_set(jsonb_set(COALESCE(detail, '{}'::jsonb), '{ended_at}', to_jsonb($1::text), TRUE), \
                                   '{state_label}', to_jsonb('已结束'::text), TRUE), \
                last_seen_at = NOW() \
             WHERE status <> 'ended' AND COALESCE(detail->>'vl_scope', '') <> 'av' AND NOT (id = ANY($2))",
        )
        .bind(&ended_at)
        .bind(&seen_vec)
        .execute(&st.pool)
        .await
        .map(|r| r.rows_affected() as i64)
        .unwrap_or(0)
    };

    let counts = json!({
        "total": total,
        "synced": synced,
        "matched_work": matched_work,
        "skipped_no_tmdb": skipped_no_tmdb,
        "skipped_av": skipped_av,
        "skipped_tombstone": skipped_tombstone,
        "ended": ended,
    });
    record_mp_sync_state(&st.pool, "manual", true, &counts, "").await;
    st.cache.invalidate_all();
    info!(total, synced, skipped_av, ended, "手动同步 MoviePilot 订阅完成");

    Ok(Json(json!({
        "ok": true,
        "trigger": "manual",
        "total": total,
        "synced": synced,
        "matched_work": matched_work,
        "skipped_no_tmdb": skipped_no_tmdb,
        "skipped_av": skipped_av,
        "skipped_tombstone": skipped_tombstone,
        "ended": ended,
        "counts": counts,
    })))
}

// ---------------- 复核队列 ----------------

async fn list_review_queue(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Query(q): Query<SpaceQuery>,
) -> VlResult<Json<Value>> {
    let user = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let scope = parse_space(q.space.as_deref(), q.adult_mode.as_deref());
    enforce_space(&user, scope)?;

    // V3.4.1：常规空间纯净视角直接返回空队列与 0 计数
    if matches!(scope, SpaceScope::Regular) {
        return Ok(Json(json!({
            "counts": { "pending_total": 0, "midnight_grey_total": 0, "av_pending_total": 0 },
            "items": [],
        })));
    }

    let limit = q.limit.unwrap_or(60).clamp(1, 200);
    let rows: Vec<ReviewWorkRow> = sqlx::query_as(
        "SELECT w.work_id, w.canonical_title, w.year, w.media_type, w.classification_state, \
                w.primary_category, w.review_status, w.asset_status, w.tmdb_id, w.douban_id, \
                w.category_locked \
         FROM works w \
         WHERE w.merged_into_work_id IS NULL \
           AND ( \
             COALESCE(w.review_status, 'confirmed') = 'pending' \
             OR ( \
               COALESCE(w.classification_state, 'normal') = 'midnight' \
               AND COALESCE(w.tmdb_id, '') = '' \
               AND COALESCE(w.douban_id, '') = '' \
               AND w.category_locked = FALSE \
             ) \
           ) \
         ORDER BY w.updated_at DESC \
         LIMIT 500",
    )
    .fetch_all(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询复核队列失败: {e}")))?;

    let mut pending_total = 0i64;
    let mut midnight_grey_total = 0i64;
    let mut av_pending_total = 0i64;
    let mut items: Vec<Value> = Vec::new();

    for r in rows {
        let is_av_w = r.classification_state.as_deref() == Some("av") || r.primary_category == "AV";
        if is_av_w {
            av_pending_total += 1;
        } else {
            midnight_grey_total += 1;
        }
        pending_total += 1;

        if matches!(scope, SpaceScope::Midnight) && is_av_w {
            continue;
        }
        if matches!(scope, SpaceScope::Av) && !is_av_w {
            continue;
        }
        if items.len() as i64 >= limit {
            continue;
        }

        let av_meta: Option<AvWorkMetaRow> = if is_av_w {
            sqlx::query_as(
                "SELECT work_id, identity_track, canonical_code, actresses, studio, series_name, \
                        release_date, is_episodic, creator_group, duration_seconds, \
                        primary_av_category, version_categories, has_zh_sub, is_playable, \
                        av_tags, updated_at \
                 FROM av_work_meta WHERE work_id = $1",
            )
            .bind(r.work_id)
            .fetch_optional(&st.pool)
            .await
            .unwrap_or(None)
        } else {
            None
        };

        let can_undo: bool = sqlx::query_scalar(
            "SELECT EXISTS ( \
               SELECT 1 FROM classification_decisions \
               WHERE work_id = $1 AND decision_status = 'confirmed' AND COALESCE(previous_space, '') <> '' \
             )",
        )
        .bind(r.work_id)
        .fetch_one(&st.pool)
        .await
        .unwrap_or(false);

        items.push(json!({
            "work_id": r.work_id,
            "title": r.canonical_title,
            "year": r.year,
            "media_type": r.media_type,
            "classification_state": r.classification_state.as_deref().unwrap_or("normal"),
            "primary_category": r.primary_category,
            "review_status": r.review_status.as_deref().unwrap_or("confirmed"),
            "asset_status": r.asset_status,
            "tmdb_id": r.tmdb_id,
            "douban_id": r.douban_id,
            "reason": if is_av_w { "av_low_confidence" } else if !r.category_locked && r.tmdb_id.is_empty() { "midnight_no_official_id" } else { "legacy_pending_review" },
            "av_meta": av_meta.map(|m| json!({
                "canonical_code": m.canonical_code,
                "primary_av_category": m.primary_av_category,
                "av_tags": m.av_tags,
                "is_playable": m.is_playable,
            })),
            "can_undo": can_undo,
        }));
    }

    Ok(Json(json!({
        "counts": {
            "pending_total": pending_total,
            "midnight_grey_total": midnight_grey_total,
            "av_pending_total": av_pending_total,
        },
        "items": items,
    })))
}

async fn confirm_review_item(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(work_id): Path<Uuid>,
    Json(body): Json<ReviewConfirmBody>,
) -> VlResult<Json<Value>> {
    let user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let target_space = match body.space.trim().to_ascii_lowercase().as_str() {
        "regular" => SpaceScope::Regular,
        "midnight" => SpaceScope::Midnight,
        "av" => SpaceScope::Av,
        _ => return Err(VlError::BadRequest("space 仅支持 regular/midnight/av".into())),
    };

    let row: Option<(String, Option<String>)> = sqlx::query_as(
        "SELECT primary_category, classification_state FROM works WHERE work_id = $1 AND merged_into_work_id IS NULL",
    )
    .bind(work_id)
    .fetch_optional(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询复核作品失败: {e}")))?;
    let (prev_cat, prev_state_opt) = row.ok_or_else(|| VlError::NotFound("作品不存在".into()))?;
    let prev_space = match prev_state_opt.as_deref() {
        Some("av") => SpaceScope::Av,
        Some("midnight") => SpaceScope::Midnight,
        _ if prev_cat == "AV" => SpaceScope::Av,
        _ => SpaceScope::Regular,
    };

    // L0 安全域拦截：AV 域作品禁止被移入常规或午夜空间
    if matches!(prev_space, SpaceScope::Av) && !matches!(target_space, SpaceScope::Av) {
        let _ = sqlx::query(
            "INSERT INTO classification_decisions \
             (decision_id, work_id, space, source_kind, category, confidence, evidence_json, \
              locked, decision_status, previous_space, previous_category, reviewed_by, created_at) \
             VALUES ($1, $2, 'av', 'manual_single', $3, 1.0, $4, FALSE, 'conflict_pending', 'av', $3, $5, NOW())",
        )
        .bind(Uuid::new_v4())
        .bind(work_id)
        .bind(&prev_cat)
        .bind(json!({ "attempted_space": target_space.as_str(), "reason": "av_domain_barrier" }))
        .bind(&user.username)
        .execute(&st.pool)
        .await;
        return Err(VlError::BadRequest("L0 安全域拦截：AV 域作品禁止移入常规或午夜空间".into()));
    }

    let req_cat = body.category.as_deref().map(str::trim).unwrap_or("");
    let next_state = match target_space {
        SpaceScope::Regular => "normal",
        SpaceScope::Midnight => "midnight",
        SpaceScope::Av => "av",
    };
    let next_cat = match target_space {
        SpaceScope::Av => "AV",
        SpaceScope::Midnight => if req_cat.is_empty() { "午夜剧场" } else { req_cat },
        SpaceScope::Regular => {
            if !req_cat.is_empty() {
                req_cat
            } else if prev_cat == "午夜剧场" {
                "电影"
            } else {
                prev_cat.as_str()
            }
        }
    };

    let mut tx = st.pool.begin().await.map_err(|e| VlError::Db(format!("开启复核事务失败: {e}")))?;
    sqlx::query(
        "UPDATE works SET classification_state = $2, primary_category = $3, \
         category_locked = TRUE, review_status = 'confirmed', updated_at = NOW() \
         WHERE work_id = $1",
    )
    .bind(work_id)
    .bind(next_state)
    .bind(next_cat)
    .execute(&mut *tx)
    .await
    .map_err(|e| VlError::Db(format!("确认复核失败: {e}")))?;

    if matches!(target_space, SpaceScope::Av) && !req_cat.is_empty() {
        let _ = sqlx::query(
            "UPDATE av_work_meta SET primary_av_category = $2, version_categories = jsonb_build_array($2::text), updated_at = NOW() WHERE work_id = $1",
        )
        .bind(work_id)
        .bind(req_cat)
        .execute(&mut *tx)
        .await;
    }

    sqlx::query(
        "INSERT INTO classification_decisions \
         (decision_id, work_id, space, source_kind, category, confidence, evidence_json, \
          locked, decision_status, previous_space, previous_category, reviewed_by, created_at) \
         VALUES ($1, $2, $3, 'manual_single', $4, 1.0, $5, TRUE, 'confirmed', $6, $7, $8, NOW())",
    )
    .bind(Uuid::new_v4())
    .bind(work_id)
    .bind(target_space.as_str())
    .bind(next_cat)
    .bind(json!({ "note": body.note.as_deref().unwrap_or("").trim() }))
    .bind(prev_space.as_str())
    .bind(&prev_cat)
    .bind(&user.username)
    .execute(&mut *tx)
    .await
    .map_err(|e| VlError::Db(format!("写入复核审计失败: {e}")))?;

    tx.commit().await.map_err(|e| VlError::Db(format!("提交复核事务失败: {e}")))?;
    st.cache.invalidate_all();

    Ok(Json(json!({
        "ok": true,
        "work_id": work_id,
        "space": target_space.as_str(),
        "primary_category": next_cat,
        "previous_space": prev_space.as_str(),
        "previous_category": prev_cat,
    })))
}

async fn undo_review_item(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(work_id): Path<Uuid>,
) -> VlResult<Json<Value>> {
    let _user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let dec: Option<(Uuid, String, String)> = sqlx::query_as(
        "SELECT decision_id, previous_space, previous_category \
         FROM classification_decisions \
         WHERE work_id = $1 AND decision_status = 'confirmed' AND COALESCE(previous_space, '') <> '' \
         ORDER BY created_at DESC LIMIT 1",
    )
    .bind(work_id)
    .fetch_optional(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询撤销记录失败: {e}")))?;
    let (dec_id, prev_space, prev_cat) =
        dec.ok_or_else(|| VlError::NotFound("无可撤销的复核记录".into()))?;
    let restored_state = if prev_space == "regular" {
        "normal"
    } else {
        prev_space.as_str()
    };

    let mut tx = st.pool.begin().await.map_err(|e| VlError::Db(format!("开启撤销事务失败: {e}")))?;
    sqlx::query(
        "UPDATE works SET classification_state = $2, \
         primary_category = CASE WHEN $3 <> '' THEN $3 ELSE primary_category END, \
         category_locked = FALSE, review_status = 'pending', updated_at = NOW() \
         WHERE work_id = $1",
    )
    .bind(work_id)
    .bind(restored_state)
    .bind(&prev_cat)
    .execute(&mut *tx)
    .await
    .map_err(|e| VlError::Db(format!("撤销复核失败: {e}")))?;
    sqlx::query("UPDATE classification_decisions SET decision_status = 'undone' WHERE decision_id = $1")
        .bind(dec_id)
        .execute(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("标记撤销审计失败: {e}")))?;
    tx.commit().await.map_err(|e| VlError::Db(format!("提交撤销事务失败: {e}")))?;
    st.cache.invalidate_all();

    Ok(Json(json!({
        "ok": true,
        "work_id": work_id,
        "restored_space": prev_space,
        "restored_category": prev_cat,
    })))
}

// ---------------- AVDB 可插拔接入（红线 3 & C23，零明文密钥回显/日志） ----------------

const AVDB_SOURCE_NAME: &str = "AVDB订阅中心";
const AVDB_CACHE_KEY: &str = "avdb_subscriptions_cache";

#[derive(Debug, Clone, FromRow)]
struct AvdbSourceRow {
    source_id: Uuid,
    name: String,
    base_url: String,
    enabled: bool,
    config_json: Value,
    health_status: String,
    last_success_at: Option<DateTime<Utc>>,
    last_error: String,
}

fn percent_encode_component(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for b in s.as_bytes() {
        match *b {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'_' | b'.' | b'~' => {
                out.push(*b as char);
            }
            _ => {
                out.push('%');
                const HEX: &[u8; 16] = b"0123456789ABCDEF";
                out.push(HEX[(b >> 4) as usize] as char);
                out.push(HEX[(b & 0x0f) as usize] as char);
            }
        }
    }
    out
}

fn is_avdb_waiting_msg(err: &str) -> bool {
    let s = err.trim();
    if s.is_empty() {
        return true;
    }
    [
        "暂无符合条件",
        "暂无资源",
        "未找到符合条件",
        "尚未发售",
        "未发售",
        "暂无磁力",
        "暂无可下载",
    ]
    .iter()
    .any(|h| s.contains(h))
}

fn format_avdb_cover_url(raw_url: &str, number: &str, work_id: &str) -> String {
    let wid = work_id.trim();
    if !wid.is_empty() {
        return format!(
            "/AV/emby/Items/{}/Images/Primary?raw=1",
            wid.replace('-', "")
        );
    }
    let u = raw_url.trim();
    if u.is_empty() {
        return String::new();
    }
    if u.starts_with("/api/v1/persons/avdb-image") || u.starts_with("/AV/emby/") {
        return u.to_string();
    }
    if u.starts_with("http://") || u.starts_with("https://") || u.starts_with('/') {
        return format!(
            "/api/v1/persons/avdb-image?url={}&number={}",
            percent_encode_component(u),
            percent_encode_component(&number.trim().to_ascii_uppercase())
        );
    }
    String::new()
}

fn format_avdb_avatar_url(raw_url: &str, actor_name: &str) -> String {
    let u = raw_url.trim();
    if u.is_empty() {
        return String::new();
    }
    if u.starts_with("/api/v1/persons/avdb-image") || u.starts_with("/AV/emby/") {
        return u.to_string();
    }
    if u.starts_with("http://") || u.starts_with("https://") || u.starts_with('/') {
        return format!(
            "/api/v1/persons/avdb-image?url={}&number={}",
            percent_encode_component(u),
            percent_encode_component(actor_name.trim())
        );
    }
    String::new()
}

async fn load_avdb_source_row(pool: &vl_db::PgPool) -> VlResult<Option<AvdbSourceRow>> {
    sqlx::query_as(
        "SELECT source_id, COALESCE(name, 'AVDB订阅中心') AS name, COALESCE(base_url, '') AS base_url, \
                enabled, COALESCE(config_json, '{}'::jsonb) AS config_json, \
                COALESCE(health_status, 'unknown') AS health_status, \
                last_success_at, COALESCE(last_error, '') AS last_error \
         FROM sources WHERE kind = 'avdb' ORDER BY created_at ASC LIMIT 1",
    )
    .fetch_optional(pool)
    .await
    .map_err(|e| VlError::Db(format!("读取 AVDB 源配置失败: {e}")))
}

fn avdb_public_config_json(src: Option<&AvdbSourceRow>) -> Value {
    let Some(s) = src else {
        return json!({
            "configured": false,
            "name": AVDB_SOURCE_NAME,
            "base_url": "",
            "username": "",
            "has_password": false,
            "has_api_key": false,
            "enabled": false,
            "health_status": "unconfigured",
            "last_success_at": Value::Null,
            "last_error": "",
        });
    };
    let cfg = s.config_json.as_object();
    let username = cfg
        .and_then(|m| m.get("username"))
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    let has_password = cfg
        .and_then(|m| m.get("password").or_else(|| m.get("password_enc")))
        .and_then(Value::as_str)
        .map(|v| !v.trim().is_empty())
        .unwrap_or(false)
        || cfg
            .and_then(|m| m.get("password_configured"))
            .and_then(Value::as_bool)
            .unwrap_or(false);
    let has_api_key = cfg
        .and_then(|m| m.get("api_key"))
        .and_then(Value::as_str)
        .map(|v| !v.trim().is_empty())
        .unwrap_or(false);
    let clean_url = s.base_url.trim();
    let configured = !clean_url.is_empty() && (!username.is_empty() || has_api_key);
    json!({
        "configured": configured,
        "source_id": s.source_id.to_string(),
        "name": if s.name.trim().is_empty() { AVDB_SOURCE_NAME } else { s.name.as_str() },
        "base_url": clean_url,
        "username": username,
        "has_password": has_password,
        "has_api_key": has_api_key,
        "enabled": s.enabled,
        "health_status": if s.health_status.trim().is_empty() { "unknown" } else { s.health_status.as_str() },
        "last_success_at": s.last_success_at.map(|d| d.to_rfc3339()),
        "last_error": s.last_error,
    })
}

/// 轻量 AVDB HTTP 客户端（OAuth2 Bearer + 401 自动重登一次 + API Key 兼容 + `no_proxy`）。
pub(crate) struct AvdbHttpSession {
    pub(crate) base_url: String,
    username: String,
    password: String,
    api_key: String,
    pub(crate) access_token: String,
    pub(crate) http: reqwest::Client,
}

/// 从 `sources WHERE kind = 'avdb'` 加载并构建可自动登录的 AVDB 会话（未配置则返回 Ok(None)）。
pub(crate) async fn open_avdb_session(st: &WebState) -> VlResult<Option<AvdbHttpSession>> {
    let Some(src) = load_avdb_source_row(&st.pool).await? else {
        return Ok(None);
    };
    if src.base_url.trim().is_empty() {
        return Ok(None);
    }
    let sess = AvdbHttpSession::from_source(&src, &st.cfg.secret_dir)?;
    Ok(Some(sess))
}

impl AvdbHttpSession {
    fn from_creds(
        base_url: &str,
        username: &str,
        password: &str,
        api_key: &str,
    ) -> VlResult<Self> {
        let root = base_url.trim().trim_end_matches('/').to_string();
        if root.is_empty() {
            return Err(VlError::BadRequest("AVDB 地址未配置".into()));
        }
        validate_upstream_url(&root).map_err(VlError::BadRequest)?;
        Ok(Self {
            base_url: root,
            username: username.trim().to_string(),
            password: password.to_string(),
            api_key: api_key.trim().to_string(),
            access_token: String::new(),
            http: build_direct_client(15)?,
        })
    }

    fn from_source(src: &AvdbSourceRow, secret_dir: &std::path::Path) -> VlResult<Self> {
        let cfg = src.config_json.as_object();
        let username = cfg
            .and_then(|m| m.get("username"))
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        let password_plain = cfg
            .and_then(|m| m.get("password"))
            .and_then(Value::as_str)
            .map(|s| vl_core::vault::decrypt_value(Some(secret_dir), s))
            .unwrap_or_default();
        let password = if !password_plain.is_empty() {
            password_plain
        } else {
            cfg.and_then(|m| m.get("password_enc"))
                .and_then(Value::as_str)
                .map(|s| vl_core::vault::decrypt_value(Some(secret_dir), s))
                .unwrap_or_default()
        };
        let api_key = cfg
            .and_then(|m| m.get("api_key"))
            .and_then(Value::as_str)
            .map(|s| vl_core::vault::decrypt_value(Some(secret_dir), s))
            .unwrap_or_default();
        let mut sess = Self::from_creds(&src.base_url, username, &password, api_key.trim())?;
        if let Some(cached_tok) = cfg
            .and_then(|m| m.get("access_token"))
            .and_then(Value::as_str)
            .map(|s| vl_core::vault::decrypt_value(Some(secret_dir), s))
            .filter(|s| !s.is_empty())
        {
            sess.access_token = cached_tok;
        }
        Ok(sess)
    }

    pub(crate) async fn login(&mut self) -> VlResult<String> {
        if !self.api_key.is_empty() && self.username.is_empty() {
            self.access_token = self.api_key.clone();
            return Ok(self.access_token.clone());
        }
        if self.username.is_empty() {
            return Err(VlError::BadRequest("AVDB 用户名未配置".into()));
        }
        if self.password.is_empty() && !self.api_key.is_empty() {
            self.access_token = self.api_key.clone();
            return Ok(self.access_token.clone());
        }
        let url = format!("{}/api/v1/users/login", self.base_url);
        validate_upstream_url(&url).map_err(VlError::BadRequest)?;
        let form_body = format!(
            "username={}&password={}",
            percent_encode_component(&self.username),
            percent_encode_component(&self.password)
        );
        let resp = self
            .http
            .post(&url)
            .header("Content-Type", "application/x-www-form-urlencoded")
            .body(form_body)
            .send()
            .await
            .map_err(|e| {
                VlError::Upstream(format!(
                    "连接 AVDB 失败: {}",
                    redact_query_secrets(&e.without_url().to_string())
                ))
            })?;
        let status = resp.status();
        if !status.is_success() {
            if self.password.is_empty() {
                return Err(VlError::BadRequest(format!(
                    "AVDB 登录失败 (HTTP {status})，请在「同步中心 → AVDB 配置」重新输入密码并保存"
                )));
            }
            return Err(VlError::BadRequest(format!("AVDB 登录失败 (HTTP {status})")));
        }
        let payload: Value = resp
            .json()
            .await
            .map_err(|e| VlError::Upstream(format!("AVDB 登录响应解析失败: {e}")))?;
        let tok = payload
            .get("access_token")
            .or_else(|| payload.get("data").and_then(|d| d.get("access_token")))
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .to_string();
        if tok.is_empty() {
            let msg = payload
                .get("message")
                .or_else(|| payload.get("detail"))
                .and_then(Value::as_str)
                .unwrap_or("未返回 access_token");
            return Err(VlError::BadRequest(format!("AVDB 登录失败：{msg}")));
        }
        self.access_token = tok.clone();
        Ok(tok)
    }

    pub(crate) async fn request_json(
        &mut self,
        method: reqwest::Method,
        path: &str,
        query: &[(&str, String)],
        json_body: Option<&Value>,
    ) -> VlResult<Value> {
        if self.access_token.is_empty() {
            self.login().await?;
        }
        for attempt in 0..2 {
            let mut url = format!("{}{}", self.base_url, path);
            if !query.is_empty() {
                let qs = query
                    .iter()
                    .map(|(k, v)| format!("{}={}", percent_encode_component(k), percent_encode_component(v)))
                    .collect::<Vec<_>>()
                    .join("&");
                url.push('?');
                url.push_str(&qs);
            }
            validate_upstream_url(&url).map_err(VlError::BadRequest)?;
            let mut req = self
                .http
                .request(method.clone(), &url)
                .header("Authorization", format!("Bearer {}", self.access_token));
            if !self.api_key.is_empty() {
                req = req.header("X-API-KEY", &self.api_key);
            }
            if let Some(jb) = json_body {
                req = req.json(jb);
            }
            let resp = req.send().await.map_err(|e| {
                VlError::Upstream(format!(
                    "请求 AVDB {path} 失败: {}",
                    redact_query_secrets(&e.without_url().to_string())
                ))
            })?;
            let status = resp.status();
            if status.as_u16() == 401 && attempt == 0 {
                self.access_token.clear();
                self.login().await?;
                continue;
            }
            if !status.is_success() {
                let detail = resp
                    .json::<Value>()
                    .await
                    .ok()
                    .and_then(|ej| {
                        ej.get("detail")
                            .or_else(|| ej.get("message"))
                            .or_else(|| ej.get("error"))
                            .and_then(Value::as_str)
                            .map(|s| s.trim().to_string())
                    })
                    .unwrap_or_default();
                let suffix = if detail.is_empty() {
                    String::new()
                } else {
                    format!("：{detail}")
                };
                return Err(VlError::BadRequest(format!(
                    "AVDB {path} 返回 HTTP {status}{suffix}"
                )));
            }
            let val: Value = resp
                .json()
                .await
                .map_err(|e| VlError::Upstream(format!("AVDB {path} 响应非 JSON: {e}")))?;
            return Ok(if val.is_object() {
                val
            } else {
                json!({ "data": val })
            });
        }
        Err(VlError::Upstream(format!("AVDB {path} 认证重试失败")))
    }

    /// 通过 AVDB 鉴权代理拉取二进制图片（401 自动重登一次，限制 <= 12MB 且为 image/*）。
    pub(crate) async fn fetch_binary(
        &mut self,
        path: &str,
        query: &[(&str, String)],
    ) -> Option<(Vec<u8>, String)> {
        if self.access_token.is_empty() && self.login().await.is_err() {
            return None;
        }
        let is_abs = path.starts_with("http://") || path.starts_with("https://");
        let base_target = if is_abs {
            path.to_string()
        } else {
            format!("{}{}", self.base_url, path)
        };
        let is_avdb_host = base_target.starts_with(&self.base_url);
        for attempt in 0..2 {
            let mut url = base_target.clone();
            if !query.is_empty() {
                let qs = query
                    .iter()
                    .map(|(k, v)| {
                        format!(
                            "{}={}",
                            percent_encode_component(k),
                            percent_encode_component(v)
                        )
                    })
                    .collect::<Vec<_>>()
                    .join("&");
                url.push(if url.contains('?') { '&' } else { '?' });
                url.push_str(&qs);
            }
            if validate_upstream_url(&url).is_err() {
                return None;
            }
            let mut req = self.http.get(&url);
            if is_avdb_host {
                req = req.header("Authorization", format!("Bearer {}", self.access_token));
                if !self.api_key.is_empty() {
                    req = req.header("X-API-KEY", &self.api_key);
                }
            }
            let Ok(resp) = req.send().await else {
                return None;
            };
            if resp.status().as_u16() == 401 && attempt == 0 && is_avdb_host {
                self.access_token.clear();
                if self.login().await.is_err() {
                    return None;
                }
                continue;
            }
            if !resp.status().is_success() {
                return None;
            }
            let ctype = resp
                .headers()
                .get("content-type")
                .and_then(|v| v.to_str().ok())
                .unwrap_or("image/jpeg")
                .split(';')
                .next()
                .unwrap_or("image/jpeg")
                .trim()
                .to_ascii_lowercase();
            if !ctype.is_empty() && !ctype.starts_with("image/") {
                return None;
            }
            let Ok(bytes) = resp.bytes().await else {
                return None;
            };
            if bytes.len() < 200 || bytes.len() > 12 * 1024 * 1024 {
                return None;
            }
            return Some((
                bytes.to_vec(),
                if ctype.is_empty() {
                    "image/jpeg".to_string()
                } else {
                    ctype
                },
            ));
        }
        None
    }

    async fn get_javdb_account_status(&mut self) -> Value {
        let benign = ["操作成功", "成功", "ok", "success", "done", ""];
        match self
            .request_json(reqwest::Method::GET, "/api/v1/javdb/account", &[], None)
            .await
        {
            Ok(res) => {
                let raw = res
                    .get("data")
                    .filter(|v| v.is_object())
                    .cloned()
                    .unwrap_or_else(|| res.clone());
                let username = ["username", "email", "account", "nickname"]
                    .iter()
                    .find_map(|k| raw.get(*k).and_then(Value::as_str))
                    .unwrap_or("")
                    .trim()
                    .to_string();
                let explicit_false = [
                    "logged_in",
                    "is_logged_in",
                    "authenticated",
                    "is_authenticated",
                    "valid",
                ]
                .iter()
                .any(|k| raw.get(*k) == Some(&Value::Bool(false)));
                let status_val = raw
                    .get("status")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .trim()
                    .to_ascii_lowercase();
                let truthy_flags = [
                    "logged_in",
                    "is_logged_in",
                    "authenticated",
                    "is_authenticated",
                    "valid",
                    "has_cookie",
                    "cookie_valid",
                ]
                .iter()
                .any(|k| raw.get(*k).and_then(Value::as_bool) == Some(true));
                let logged_in = truthy_flags
                    || matches!(
                        status_val.as_str(),
                        "ok" | "valid" | "logged_in" | "active" | "connected" | "ready"
                    )
                    || (!username.is_empty()
                        && !explicit_false
                        && !matches!(
                            status_val.as_str(),
                            "expired" | "invalid" | "error" | "logged_out" | "disabled"
                        ));
                let mut raw_msg = ["error", "warning", "message"]
                    .iter()
                    .find_map(|k| raw.get(*k).and_then(Value::as_str))
                    .unwrap_or("")
                    .trim()
                    .to_string();
                if benign.contains(&raw_msg.to_ascii_lowercase().as_str()) {
                    raw_msg.clear();
                }
                let mut top_msg = res
                    .get("message")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .trim()
                    .to_string();
                if benign.contains(&top_msg.to_ascii_lowercase().as_str()) {
                    top_msg.clear();
                }
                let msg = if !raw_msg.is_empty() { raw_msg } else { top_msg };
                let warning = if logged_in {
                    String::new()
                } else if !msg.is_empty() {
                    msg
                } else {
                    "上游 JavDB 登录可能已失效或订阅同步已暂停，请前往 AVDB 刷新登录".into()
                };
                json!({
                    "reachable": true,
                    "javdb_logged_in": logged_in,
                    "javdb_username": username,
                    "warning": warning,
                    "raw": redact_sensitive_json(&raw),
                })
            }
            Err(e) => json!({
                "reachable": false,
                "javdb_logged_in": false,
                "javdb_username": "",
                "warning": e.to_string(),
                "raw": {},
            }),
        }
    }

    async fn list_subscriptions(&mut self) -> VlResult<(i64, i64, Vec<Value>, Vec<Value>)> {
        let mut active_items: Vec<Value> = Vec::new();
        let mut active_total: i64 = 0;
        for page in 1..=10 {
            let res = self
                .request_json(
                    reqwest::Method::GET,
                    "/api/v1/javdb/subscriptions",
                    &[
                        ("page", page.to_string()),
                        ("page_size", "100".to_string()),
                        ("sort_by", "create_time".to_string()),
                        ("sort_order", "desc".to_string()),
                    ],
                    None,
                )
                .await?;
            let data = res.get("data").filter(|v| v.is_object()).unwrap_or(&res);
            let arr = data
                .get("items")
                .and_then(Value::as_array)
                .cloned()
                .unwrap_or_default();
            active_total = data
                .get("total")
                .and_then(Value::as_i64)
                .unwrap_or(arr.len() as i64);
            let empty_page = arr.is_empty();
            for it in arr {
                if it.is_object() {
                    active_items.push(it);
                }
            }
            let has_next = data.get("has_next").and_then(Value::as_bool).unwrap_or(false);
            if !has_next || empty_page {
                break;
            }
        }

        let mut completed_items: Vec<Value> = Vec::new();
        let mut completed_total: i64 = 0;
        if let Ok(res_c) = self
            .request_json(
                reqwest::Method::GET,
                "/api/v1/javdb/subscriptions/completed",
                &[("page", "1".to_string()), ("page_size", "100".to_string())],
                None,
            )
            .await
        {
            let data_c = res_c
                .get("data")
                .filter(|v| v.is_object())
                .unwrap_or(&res_c);
            let arr_c = data_c
                .get("items")
                .and_then(Value::as_array)
                .cloned()
                .unwrap_or_default();
            completed_total = data_c
                .get("total")
                .and_then(Value::as_i64)
                .unwrap_or(arr_c.len() as i64);
            for it in arr_c {
                if it.is_object() {
                    completed_items.push(it);
                }
            }
        }
        Ok((active_total, completed_total, active_items, completed_items))
    }

    async fn list_actor_subscriptions(&mut self) -> VlResult<(i64, Vec<Value>)> {
        let mut items: Vec<Value> = Vec::new();
        let mut total: i64 = 0;
        for page in 1..=10 {
            let res = self
                .request_json(
                    reqwest::Method::GET,
                    "/api/v1/javdb/actor-subscriptions",
                    &[("page", page.to_string()), ("page_size", "100".to_string())],
                    None,
                )
                .await?;
            let data = res.get("data").filter(|v| v.is_object()).unwrap_or(&res);
            let arr = data
                .get("items")
                .and_then(Value::as_array)
                .or_else(|| res.get("data").and_then(Value::as_array))
                .cloned()
                .unwrap_or_default();
            total = data
                .get("total")
                .and_then(Value::as_i64)
                .unwrap_or(arr.len() as i64);
            let empty_page = arr.is_empty();
            for it in arr {
                if it.is_object() {
                    items.push(it);
                }
            }
            let has_next = data.get("has_next").and_then(Value::as_bool).unwrap_or(false);
            if !has_next || empty_page || (items.len() as i64) >= total {
                break;
            }
        }
        Ok((total.max(items.len() as i64), items))
    }

    async fn search_javdb(&mut self, q: &str, limit: usize) -> Vec<Value> {
        let kw = q.trim();
        if kw.is_empty() {
            return Vec::new();
        }
        let Ok(res) = self
            .request_json(
                reqwest::Method::GET,
                "/api/v1/javdb/search",
                &[
                    ("q", kw.to_string()),
                    ("page", "1".to_string()),
                    ("limit", limit.clamp(1, 40).to_string()),
                ],
                None,
            )
            .await
        else {
            return Vec::new();
        };
        let data = res.get("data").filter(|v| v.is_object()).unwrap_or(&res);
        for key in ["items", "movies", "results", "list"] {
            if let Some(arr) = data.get(key).and_then(Value::as_array) {
                return arr.iter().filter(|v| v.is_object()).cloned().collect();
            }
        }
        if let Some(arr) = res.get("data").and_then(Value::as_array) {
            return arr.iter().filter(|v| v.is_object()).cloned().collect();
        }
        Vec::new()
    }

    async fn search_javdb_actors(&mut self, name: &str, limit: usize) -> Vec<Value> {
        let nm = name.trim();
        if nm.is_empty() {
            return Vec::new();
        }
        let attempts: [(&str, Vec<(&str, String)>); 2] = [
            (
                "/api/v1/javdb/search/actors/local",
                vec![
                    ("q", nm.to_string()),
                    ("page", "1".to_string()),
                    ("limit", limit.clamp(1, 20).to_string()),
                ],
            ),
            (
                "/api/v1/javdb/search",
                vec![
                    ("q", nm.to_string()),
                    ("type", "actor".to_string()),
                    ("page", "1".to_string()),
                    ("limit", limit.clamp(1, 20).to_string()),
                ],
            ),
        ];
        for (path, params) in attempts {
            if let Ok(res) = self
                .request_json(reqwest::Method::GET, path, &params, None)
                .await
            {
                if let Some(arr) = res.get("data").and_then(Value::as_array) {
                    if !arr.is_empty() {
                        return arr.iter().filter(|v| v.is_object()).cloned().collect();
                    }
                }
                let data = res.get("data").filter(|v| v.is_object()).unwrap_or(&res);
                for key in ["items", "actors", "results", "list"] {
                    if let Some(arr) = data.get(key).and_then(Value::as_array) {
                        if !arr.is_empty() {
                            return arr.iter().filter(|v| v.is_object()).cloned().collect();
                        }
                    }
                }
            }
        }
        Vec::new()
    }
}

async fn enrich_avdb_items(
    pool: &vl_db::PgPool,
    raw_active: &[Value],
    raw_completed: &[Value],
) -> Vec<Value> {
    let meta_rows: Vec<(Uuid, String, bool, Option<f64>)> = sqlx::query_as(
        "SELECT m.work_id, COALESCE(m.canonical_code, ''), m.is_playable, w.rating \
         FROM av_work_meta m \
         LEFT JOIN works w ON w.work_id = m.work_id \
         WHERE COALESCE(m.canonical_code, '') <> ''",
    )
    .fetch_all(pool)
    .await
    .unwrap_or_default();

    let mut av_by_code: HashMap<String, (Uuid, bool, Option<f64>)> = HashMap::new();
    for (wid, code, playable, rating) in meta_rows {
        av_by_code.insert(code.trim().to_ascii_uppercase(), (wid, playable, rating));
    }

    let pack = |row: &Value, is_completed: bool| -> Value {
        let code = row
            .get("number")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .to_ascii_uppercase();
        let (asset_state, work_id, rating) = if let Some((wid, playable, r)) = av_by_code.get(&code)
        {
            (
                if *playable { "owned_playable" } else { "ledger_only" },
                wid.to_string(),
                *r,
            )
        } else {
            ("untracked", String::new(), None)
        };
        let raw_err = row
            .get("last_error")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        let active_flag = row.get("active").and_then(Value::as_bool).unwrap_or(true);
        let sub_state = if is_completed {
            "completed"
        } else if !raw_err.is_empty() && !is_avdb_waiting_msg(raw_err) {
            "source_error"
        } else if !active_flag {
            "paused"
        } else {
            "active"
        };
        let raw_cover = row.get("cover_url").and_then(Value::as_str).unwrap_or("");
        json!({
            "id": row.get("id").cloned().unwrap_or(Value::Null),
            "movie_id": row.get("movie_id").and_then(Value::as_str).unwrap_or(""),
            "number": code,
            "title": row.get("title").and_then(Value::as_str).filter(|s| !s.is_empty()).unwrap_or(&code),
            "cover_url": format_avdb_cover_url(raw_cover, &code, &work_id),
            "release_date": row.get("release_date").and_then(Value::as_str).unwrap_or(""),
            "mode": row.get("mode").and_then(Value::as_str).unwrap_or("priority"),
            "quality": row.get("quality").and_then(Value::as_str).unwrap_or("hd"),
            "require_cnsub": row.get("require_cnsub").and_then(Value::as_bool).unwrap_or(false),
            "uncensored_mode": row.get("uncensored_mode").cloned().unwrap_or(Value::Null),
            "active": active_flag && !is_completed,
            "completed": is_completed,
            "last_checked_at": row.get("last_checked_at").cloned().unwrap_or(Value::Null),
            "last_downloaded_at": row.get("last_downloaded_at").cloned().unwrap_or(Value::Null),
            "last_error": raw_err,
            "last_resource_name": row.get("last_resource_name").and_then(Value::as_str).unwrap_or(""),
            "work_id": work_id,
            "rating": rating,
            "asset_state": asset_state,
            "subscription_state": sub_state,
        })
    };

    let mut out = Vec::with_capacity(raw_active.len() + raw_completed.len());
    for r in raw_active {
        out.push(pack(r, false));
    }
    for r in raw_completed {
        out.push(pack(r, true));
    }
    out
}

async fn enrich_avdb_actors(pool: &vl_db::PgPool, raw_actors: &[Value]) -> Vec<Value> {
    let rows: Vec<(Value,)> = sqlx::query_as("SELECT COALESCE(actresses, '[]'::jsonb) FROM av_work_meta")
        .fetch_all(pool)
        .await
        .unwrap_or_default();
    let mut owned_by_actor: HashMap<String, i64> = HashMap::new();
    for (arr,) in rows {
        if let Some(list) = arr.as_array() {
            for nm in list {
                if let Some(s) = nm.as_str().map(str::trim).filter(|s| !s.is_empty()) {
                    *owned_by_actor.entry(s.to_lowercase()).or_insert(0) += 1;
                }
            }
        }
    }

    let mut out = Vec::with_capacity(raw_actors.len());
    for row in raw_actors {
        let aname = row
            .get("actor_name")
            .or_else(|| row.get("name"))
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        let aid = row
            .get("actor_id")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        let display = if !aname.is_empty() { aname } else { aid };
        let raw_err = row
            .get("last_error")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        let is_active = row.get("active").and_then(Value::as_bool).unwrap_or(true);
        let sub_state = if !raw_err.is_empty() && !is_avdb_waiting_msg(raw_err) {
            "source_error"
        } else if !is_active {
            "paused"
        } else {
            "active"
        };
        let raw_av = row
            .get("avatar_url")
            .or_else(|| row.get("avatar"))
            .and_then(Value::as_str)
            .unwrap_or("");
        let owned = if !aname.is_empty() {
            *owned_by_actor.get(&aname.to_lowercase()).unwrap_or(&0)
        } else {
            0
        };
        let movie_cnt = row
            .get("movie_count")
            .or_else(|| row.get("subscribed_count"))
            .and_then(Value::as_i64)
            .unwrap_or(0);
        out.push(json!({
            "id": row.get("id").cloned().unwrap_or(Value::Null),
            "actor_id": aid,
            "actor_name": display,
            "avatar_url": format_avdb_avatar_url(raw_av, display),
            "mode": row.get("mode").and_then(Value::as_str).unwrap_or("priority"),
            "quality": row.get("quality").and_then(Value::as_str).unwrap_or("hd"),
            "require_cnsub": row.get("require_cnsub").and_then(Value::as_bool).unwrap_or(false),
            "uncensored_mode": row.get("uncensored_mode").cloned().unwrap_or(Value::Null),
            "active": is_active,
            "completed": row.get("completed").and_then(Value::as_bool).unwrap_or(false),
            "last_checked_at": row.get("last_checked_at").cloned().unwrap_or(Value::Null),
            "last_error": raw_err,
            "owned_count": owned,
            "movie_count": movie_cnt,
            "subscription_state": sub_state,
        }));
    }
    out
}

async fn sync_avdb_subscriptions_inner(st: &WebState) -> VlResult<Value> {
    let Some(src) = load_avdb_source_row(&st.pool).await? else {
        return Ok(json!({ "ok": false, "configured": false, "error": "尚未配置 AVDB 订阅中心" }));
    };
    if src.base_url.trim().is_empty() {
        return Ok(json!({ "ok": false, "configured": false, "error": "尚未配置 AVDB 订阅中心" }));
    }
    if !src.enabled {
        return Ok(json!({ "ok": false, "configured": true, "error": "AVDB 订阅中心已禁用" }));
    }

    let mut cli = AvdbHttpSession::from_source(&src, &st.cfg.secret_dir)?;
    // C22 短事务：全部 AVDB 网络拉取在无 DB 事务状态下完成
    if let Err(e) = cli.login().await {
        let msg = e.to_string();
        let _ = sqlx::query(
            "UPDATE sources SET health_status = 'error', last_error = $2, updated_at = NOW() WHERE source_id = $1",
        )
        .bind(src.source_id)
        .bind(&msg)
        .execute(&st.pool)
        .await;
        return Ok(json!({ "ok": false, "configured": true, "error": msg }));
    }
    let account_status = cli.get_javdb_account_status().await;
    let (active_total, completed_total, raw_active, raw_completed) =
        match cli.list_subscriptions().await {
            Ok(v) => v,
            Err(e) => {
                let msg = e.to_string();
                let _ = sqlx::query(
                    "UPDATE sources SET health_status = 'error', last_error = $2, updated_at = NOW() WHERE source_id = $1",
                )
                .bind(src.source_id)
                .bind(&msg)
                .execute(&st.pool)
                .await;
                return Ok(json!({ "ok": false, "configured": true, "error": msg }));
            }
        };
    let (actor_total, raw_actors) = cli.list_actor_subscriptions().await.unwrap_or((0, Vec::new()));

    let items = enrich_avdb_items(&st.pool, &raw_active, &raw_completed).await;
    let actor_items = enrich_avdb_actors(&st.pool, &raw_actors).await;
    let now_iso = Utc::now().to_rfc3339();
    let counts = json!({
        "active_total": active_total,
        "completed_total": completed_total,
        "loaded_items": items.len(),
        "owned_playable": items.iter().filter(|x| x.get("asset_state").and_then(Value::as_str) == Some("owned_playable")).count(),
        "ledger_only": items.iter().filter(|x| x.get("asset_state").and_then(Value::as_str) == Some("ledger_only")).count(),
        "untracked": items.iter().filter(|x| x.get("asset_state").and_then(Value::as_str) == Some("untracked")).count(),
        "paused": items.iter().filter(|x| x.get("subscription_state").and_then(Value::as_str) == Some("paused")).count(),
        "error": items.iter().filter(|x| x.get("subscription_state").and_then(Value::as_str) == Some("source_error")).count(),
        "actor_total": actor_total.max(actor_items.len() as i64),
        "actor_active": actor_items.iter().filter(|x| x.get("subscription_state").and_then(Value::as_str) == Some("active")).count(),
        "actor_paused": actor_items.iter().filter(|x| x.get("subscription_state").and_then(Value::as_str) == Some("paused")).count(),
    });
    let payload = json!({
        "configured": true,
        "synced_at": now_iso,
        "javdb_account": account_status,
        "counts": counts,
        "items": items,
        "actor_items": actor_items,
    });
    set_state(&st.pool, AVDB_CACHE_KEY, &payload).await?;

    let logged_in = account_status
        .get("javdb_logged_in")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let health = if logged_in { "ok" } else { "degraded" };
    let warning = account_status
        .get("warning")
        .and_then(Value::as_str)
        .unwrap_or("");
    let mut cfg_map = src.config_json.as_object().cloned().unwrap_or_default();
    cfg_map.insert("javdb_account".into(), account_status.clone());
    if !cli.access_token.is_empty() {
        cfg_map.insert("access_token".into(), json!(cli.access_token));
    }
    let _ = sqlx::query(
        "UPDATE sources SET health_status = $2, last_success_at = NOW(), last_error = $3, \
                config_json = $4, updated_at = NOW() WHERE source_id = $1",
    )
    .bind(src.source_id)
    .bind(health)
    .bind(warning)
    .bind(Value::Object(cfg_map))
    .execute(&st.pool)
    .await;

    st.cache.invalidate_all();
    let mut out = payload.as_object().cloned().unwrap_or_default();
    out.insert("ok".into(), json!(true));
    Ok(Value::Object(out))
}

async fn get_avdb_config(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
) -> VlResult<Json<Value>> {
    let _user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let src = load_avdb_source_row(&st.pool).await?;
    Ok(Json(avdb_public_config_json(src.as_ref())))
}

async fn save_avdb_config(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<AvdbConfigBody>,
) -> VlResult<Json<Value>> {
    let _user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let existing = load_avdb_source_row(&st.pool).await?;
    let mut cfg_map = existing
        .as_ref()
        .and_then(|s| s.config_json.as_object().cloned())
        .unwrap_or_default();

    let clean_url = body
        .base_url
        .as_deref()
        .map(|s| s.trim().trim_end_matches('/').to_string())
        .unwrap_or_else(|| existing.as_ref().map(|s| s.base_url.clone()).unwrap_or_default());
    if !clean_url.is_empty() {
        validate_upstream_url(&clean_url).map_err(VlError::BadRequest)?;
    }

    let clean_user = body
        .username
        .as_deref()
        .map(|s| s.trim().to_string())
        .unwrap_or_else(|| {
            cfg_map
                .get("username")
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim()
                .to_string()
        });

    let effective_pw = match body.password.as_deref() {
        Some(pw) if !pw.is_empty() => pw.to_string(),
        _ => {
            let p_enc = cfg_map
                .get("password_enc")
                .and_then(Value::as_str)
                .map(|s| vl_core::vault::decrypt_value(Some(&st.cfg.secret_dir), s))
                .unwrap_or_default();
            if !p_enc.is_empty() {
                p_enc
            } else {
                cfg_map
                    .get("password")
                    .and_then(Value::as_str)
                    .map(|s| vl_core::vault::decrypt_value(Some(&st.cfg.secret_dir), s))
                    .unwrap_or_default()
            }
        }
    };
    let effective_key = match body.api_key.as_deref() {
        Some(k) if !k.trim().is_empty() => k.trim().to_string(),
        _ => cfg_map
            .get("api_key")
            .and_then(Value::as_str)
            .map(|s| vl_core::vault::decrypt_value(Some(&st.cfg.secret_dir), s))
            .unwrap_or_default()
            .trim()
            .to_string(),
    };
    let enabled = body
        .enabled
        .unwrap_or_else(|| existing.as_ref().map(|s| s.enabled).unwrap_or(true));

    if clean_url.is_empty() || (clean_user.is_empty() && effective_key.is_empty()) {
        return Err(VlError::BadRequest("请填写 AVDB 地址和用户名（或 API Key）".into()));
    }

    let mut account_status = json!({});
    let mut health = "unknown".to_string();
    let mut last_err = String::new();
    let mut fresh_token = String::new();

    if body.test_login == Some(true) {
        let mut cli = AvdbHttpSession::from_creds(&clean_url, &clean_user, &effective_pw, &effective_key)?;
        cli.login().await?;
        fresh_token = cli.access_token.clone();
        account_status = cli.get_javdb_account_status().await;
        let logged_in = account_status
            .get("javdb_logged_in")
            .and_then(Value::as_bool)
            .unwrap_or(false);
        health = if logged_in { "ok".into() } else { "degraded".into() };
        last_err = account_status
            .get("warning")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
    } else if body.test_ping == Some(true) {
        let client = AvdbClient::new(&clean_url, CircuitBreaker::new())?;
        let healthy = client.ping().await.unwrap_or(false);
        health = if healthy { "ok".into() } else { "unreachable".into() };
    }

    cfg_map.insert("username".into(), json!(clean_user));
    if let Some(ref pw) = body.password {
        if !pw.is_empty() {
            let enc = vl_core::vault::encrypt_password(Some(&st.cfg.secret_dir), pw)
                .map_err(|e| VlError::Internal(format!("加密 AVDB 密码失败: {e}")))?;
            cfg_map.insert("password_enc".into(), json!(enc));
            cfg_map.remove("password");
            cfg_map.insert("password_configured".into(), json!(true));
        }
    }
    if let Some(ref k) = body.api_key {
        if !k.trim().is_empty() {
            let enc = vl_core::vault::encrypt_value(Some(&st.cfg.secret_dir), k.trim())
                .map_err(|e| VlError::Internal(format!("加密 AVDB API Key 失败: {e}")))?;
            cfg_map.insert("api_key".into(), json!(enc));
            cfg_map.insert("has_api_key".into(), json!(true));
        }
    }
    if !fresh_token.is_empty() {
        cfg_map.insert("access_token".into(), json!(fresh_token));
    }
    if account_status.is_object() && !account_status.as_object().map(|m| m.is_empty()).unwrap_or(true) {
        cfg_map.insert("javdb_account".into(), account_status.clone());
    }
    let cfg_val = Value::Object(cfg_map);

    if let Some(ref s) = existing {
        sqlx::query(
            "UPDATE sources SET \
                role = 'integration', \
                default_sync_domain = 'av', \
                base_url = $2, \
                enabled = $3, \
                scan_enabled = FALSE, \
                playback_enabled = FALSE, \
                is_default_base = FALSE, \
                config_json = $4, \
                health_status = $5, \
                last_error = $6, \
                updated_at = NOW() \
             WHERE source_id = $1",
        )
        .bind(s.source_id)
        .bind(&clean_url)
        .bind(enabled)
        .bind(&cfg_val)
        .bind(&health)
        .bind(&last_err)
        .execute(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("更新 AVDB 源配置失败: {e}")))?;
    } else {
        sqlx::query(
            "INSERT INTO sources \
                (source_id, kind, role, default_sync_domain, name, base_url, secret_ref, enabled, \
                 scan_enabled, playback_enabled, is_default_base, config_json, health_status, last_error, created_at, updated_at) \
             VALUES ($1, 'avdb', 'integration', 'av', $2, $3, 'db:avdb_oauth2', $4, \
                     FALSE, FALSE, FALSE, $5, $6, $7, NOW(), NOW()) \
             ON CONFLICT (name) DO UPDATE SET \
                kind = 'avdb', \
                role = 'integration', \
                default_sync_domain = 'av', \
                base_url = EXCLUDED.base_url, \
                enabled = EXCLUDED.enabled, \
                scan_enabled = FALSE, \
                playback_enabled = FALSE, \
                is_default_base = FALSE, \
                config_json = EXCLUDED.config_json, \
                health_status = EXCLUDED.health_status, \
                last_error = EXCLUDED.last_error, \
                updated_at = NOW()",
        )
        .bind(Uuid::new_v4())
        .bind(AVDB_SOURCE_NAME)
        .bind(&clean_url)
        .bind(enabled)
        .bind(&cfg_val)
        .bind(&health)
        .bind(&last_err)
        .execute(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("保存 AVDB 源配置失败: {e}")))?;
    }

    // 若启用且测试登录通过，顺带触发一次订阅同步（失败不回滚已保存配置）
    if enabled && body.test_login == Some(true) {
        let _ = sync_avdb_subscriptions_inner(&st).await;
    }

    let saved = load_avdb_source_row(&st.pool).await?;
    st.cache.invalidate_all();
    Ok(Json(json!({
        "ok": true,
        "config": avdb_public_config_json(saved.as_ref()),
        "javdb_account": account_status,
    })))
}

async fn list_avdb_subscriptions(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
) -> VlResult<Json<Value>> {
    let user = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    enforce_space(&user, SpaceScope::Av)?;
    let src = load_avdb_source_row(&st.pool).await?;
    let pub_cfg = avdb_public_config_json(src.as_ref());
    let configured = pub_cfg
        .get("configured")
        .and_then(Value::as_bool)
        .unwrap_or(false);

    let cache = get_state(&st.pool, AVDB_CACHE_KEY)
        .await?
        .unwrap_or_else(|| {
            json!({
                "synced_at": Value::Null,
                "javdb_account": {},
                "counts": {
                    "active_total": 0, "completed_total": 0, "loaded_items": 0,
                    "owned_playable": 0, "ledger_only": 0, "untracked": 0,
                    "paused": 0, "error": 0, "actor_total": 0,
                    "actor_active": 0, "actor_paused": 0,
                },
                "items": [],
                "actor_items": [],
            })
        });
    let mut out = cache.as_object().cloned().unwrap_or_default();
    out.insert("configured".into(), json!(configured));
    out.insert("config".into(), pub_cfg);
    Ok(Json(Value::Object(out)))
}

async fn sync_avdb_subscriptions_route(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
) -> VlResult<Json<Value>> {
    let _user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let res = sync_avdb_subscriptions_inner(&st).await?;
    Ok(Json(res))
}

async fn push_avdb_subscription_route(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<AvdbPushSubBody>,
) -> VlResult<Json<Value>> {
    let _user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let code = body.number.trim().to_ascii_uppercase();
    if code.is_empty() {
        return Err(VlError::BadRequest("番号不能为空".into()));
    }
    let src = load_avdb_source_row(&st.pool)
        .await?
        .filter(|s| s.enabled && !s.base_url.trim().is_empty())
        .ok_or_else(|| VlError::BadRequest("AVDB 订阅中心未配置或已禁用".into()))?;
    let mut cli = AvdbHttpSession::from_source(&src, &st.cfg.secret_dir)?;

    let mut eff_mid = body.movie_id.as_deref().unwrap_or("").trim().to_string();
    let mut eff_title = body.title.as_deref().unwrap_or("").trim().to_string();
    let mut eff_cover = body.cover_url.as_deref().unwrap_or("").trim().to_string();
    let mut eff_date = body
        .release_date
        .as_deref()
        .unwrap_or("")
        .trim()
        .chars()
        .take(10)
        .collect::<String>();

    if eff_mid.is_empty() || eff_mid.eq_ignore_ascii_case(&code) {
        let hits = cli.search_javdb(&code, 6).await;
        let best = hits
            .iter()
            .find(|h| {
                ["number", "code", "uid"]
                    .iter()
                    .find_map(|k| h.get(*k).and_then(Value::as_str))
                    .map(|v| v.trim().eq_ignore_ascii_case(&code))
                    .unwrap_or(false)
            })
            .or_else(|| hits.first());
        if let Some(b) = best {
            if let Some(fid) = ["id", "movie_id", "javdb_id"]
                .iter()
                .find_map(|k| b.get(*k).and_then(Value::as_str))
                .map(str::trim)
                .filter(|s| !s.is_empty())
            {
                eff_mid = fid.to_string();
            }
            if eff_title.is_empty() {
                eff_title = b.get("title").and_then(Value::as_str).unwrap_or("").trim().to_string();
            }
            if eff_cover.is_empty() {
                eff_cover = ["cover_url", "thumb_url", "poster_url"]
                    .iter()
                    .find_map(|k| b.get(*k).and_then(Value::as_str))
                    .unwrap_or("")
                    .trim()
                    .to_string();
            }
            if eff_date.is_empty() {
                eff_date = ["release_date", "publish_date"]
                    .iter()
                    .find_map(|k| b.get(*k).and_then(Value::as_str))
                    .unwrap_or("")
                    .trim()
                    .chars()
                    .take(10)
                    .collect();
            }
        }
    }

    let req_cnsub = body.require_cnsub.unwrap_or(true);
    let unc_mode = body
        .uncensored_mode
        .as_deref()
        .unwrap_or("allow")
        .trim()
        .to_string();
    let mode = body
        .mode
        .as_deref()
        .filter(|s| !s.trim().is_empty())
        .unwrap_or("priority")
        .trim()
        .to_string();
    let quality = body
        .quality
        .as_deref()
        .filter(|s| !s.trim().is_empty())
        .unwrap_or("hd")
        .trim()
        .to_string();

    let mut payload = Map::new();
    payload.insert("movie_id".into(), json!(if eff_mid.is_empty() { &code } else { &eff_mid }));
    payload.insert("number".into(), json!(code));
    let final_title: String = if eff_title.is_empty() {
        code.clone()
    } else {
        eff_title.chars().take(500).collect()
    };
    payload.insert("title".into(), json!(final_title));
    payload.insert("mode".into(), json!(mode));
    payload.insert("quality".into(), json!(quality));
    payload.insert("require_cnsub".into(), json!(req_cnsub));
    payload.insert("active".into(), json!(true));
    if !eff_cover.is_empty() {
        payload.insert("cover_url".into(), json!(eff_cover.chars().take(2048).collect::<String>()));
    }
    if eff_date.len() == 10 && eff_date.as_bytes()[4] == b'-' && eff_date.as_bytes()[7] == b'-' {
        payload.insert("release_date".into(), json!(eff_date));
    }
    if matches!(unc_mode.as_str(), "force" | "allow" | "forbid" | "ltx_only") {
        payload.insert("uncensored_mode".into(), json!(unc_mode));
    }

    let avdb_res = cli
        .request_json(
            reqwest::Method::POST,
            "/api/v1/javdb/subscriptions",
            &[],
            Some(&Value::Object(payload)),
        )
        .await?;

    // 乐观写入本地缓存
    if let Ok(Some(cache)) = get_state(&st.pool, AVDB_CACHE_KEY).await {
        if let Some(mut data) = cache.as_object().cloned() {
            let mut items = data
                .get("items")
                .and_then(Value::as_array)
                .cloned()
                .unwrap_or_default();
            let exists = items.iter().any(|x| {
                !x.get("completed").and_then(Value::as_bool).unwrap_or(false)
                    && x.get("number")
                        .and_then(Value::as_str)
                        .map(|n| n.trim().eq_ignore_ascii_case(&code))
                        .unwrap_or(false)
            });
            if !exists {
                let inner = avdb_res.get("data").filter(|v| v.is_object()).unwrap_or(&avdb_res);
                let new_id = inner.get("id").cloned().unwrap_or_else(|| json!(code));
                items.insert(
                    0,
                    json!({
                        "id": new_id,
                        "number": code,
                        "movie_id": if eff_mid.is_empty() { &code } else { &eff_mid },
                        "title": final_title,
                        "cover_url": format_avdb_cover_url(&eff_cover, &code, ""),
                        "require_cnsub": req_cnsub,
                        "completed": false,
                        "active": true,
                        "subscription_state": "active",
                        "asset_state": "untracked",
                    }),
                );
                let active_cnt = items
                    .iter()
                    .filter(|x| !x.get("completed").and_then(Value::as_bool).unwrap_or(false))
                    .count();
                data.insert("items".into(), Value::Array(items));
                if let Some(cnts) = data.get_mut("counts").and_then(Value::as_object_mut) {
                    cnts.insert("active_total".into(), json!(active_cnt));
                }
                let _ = set_state(&st.pool, AVDB_CACHE_KEY, &Value::Object(data)).await;
            }
        }
    }

    st.cache.invalidate_all();
    Ok(Json(json!({
        "ok": true,
        "number": code,
        "avdb_response": avdb_res,
    })))
}

async fn cancel_avdb_subscription_route(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(id_or_number): Path<String>,
) -> VlResult<Json<Value>> {
    let _user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let key = id_or_number.trim();
    if key.is_empty() {
        return Err(VlError::BadRequest("番号或订阅 ID 不能为空".into()));
    }
    let code_u = key.to_ascii_uppercase();
    let src = load_avdb_source_row(&st.pool)
        .await?
        .filter(|s| s.enabled && !s.base_url.trim().is_empty())
        .ok_or_else(|| VlError::BadRequest("AVDB 订阅中心未配置或已禁用".into()))?;
    let mut cli = AvdbHttpSession::from_source(&src, &st.cfg.secret_dir)?;

    let mut sub_id: Option<String> = None;
    let cache = get_state(&st.pool, AVDB_CACHE_KEY).await.ok().flatten();
    if let Some(ref c) = cache {
        if let Some(items) = c.get("items").and_then(Value::as_array) {
            for it in items {
                if it.get("completed").and_then(Value::as_bool).unwrap_or(false) {
                    continue;
                }
                let it_num = it.get("number").and_then(Value::as_str).unwrap_or("").trim();
                let it_id = mp_extract_str_or_int(it.get("id")).unwrap_or_default();
                if it_num.eq_ignore_ascii_case(&code_u) || it_id == key {
                    if !it_id.is_empty() {
                        sub_id = Some(it_id);
                        break;
                    }
                }
            }
        }
    }
    if sub_id.is_none() {
        if key.chars().all(|c| c.is_ascii_digit()) {
            sub_id = Some(key.to_string());
        } else if let Ok((_, _, live_active, _)) = cli.list_subscriptions().await {
            for it in live_active {
                let it_num = it.get("number").and_then(Value::as_str).unwrap_or("").trim();
                if it_num.eq_ignore_ascii_case(&code_u) {
                    if let Some(id_s) = mp_extract_str_or_int(it.get("id")) {
                        sub_id = Some(id_s);
                        break;
                    }
                }
            }
        }
    }

    let Some(sid) = sub_id else {
        return Ok(Json(json!({
            "ok": false,
            "number": code_u,
            "message": "AVDB 活跃订阅列表中未找到该番号",
        })));
    };

    let del_path = format!("/api/v1/javdb/subscriptions/{}", percent_encode_component(&sid));
    let avdb_res = cli
        .request_json(reqwest::Method::DELETE, &del_path, &[], None)
        .await?;

    if let Some(mut data) = cache.and_then(|c| c.as_object().cloned()) {
        let items: Vec<Value> = data
            .get("items")
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default()
            .into_iter()
            .filter(|x| {
                let is_comp = x.get("completed").and_then(Value::as_bool).unwrap_or(false);
                if is_comp {
                    return true;
                }
                let x_num = x.get("number").and_then(Value::as_str).unwrap_or("").trim();
                let x_id = mp_extract_str_or_int(x.get("id")).unwrap_or_default();
                !x_num.eq_ignore_ascii_case(&code_u) && x_id != sid
            })
            .collect();
        let active_cnt = items
            .iter()
            .filter(|x| !x.get("completed").and_then(Value::as_bool).unwrap_or(false))
            .count();
        data.insert("items".into(), Value::Array(items));
        if let Some(cnts) = data.get_mut("counts").and_then(Value::as_object_mut) {
            cnts.insert("active_total".into(), json!(active_cnt));
        }
        let _ = set_state(&st.pool, AVDB_CACHE_KEY, &Value::Object(data)).await;
    }

    st.cache.invalidate_all();
    Ok(Json(json!({
        "ok": true,
        "number": code_u,
        "deleted_id": sid,
        "avdb_response": avdb_res,
    })))
}

async fn push_avdb_actor_subscription_route(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<AvdbPushActorSubBody>,
) -> VlResult<Json<Value>> {
    let _user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let mut nm = body.actor_name.as_deref().unwrap_or("").trim().to_string();
    let mut eff_aid = body.actor_id.as_deref().unwrap_or("").trim().to_string();
    let mut eff_avatar = body.avatar_url.as_deref().unwrap_or("").trim().to_string();
    if nm.is_empty() && eff_aid.is_empty() {
        return Err(VlError::BadRequest("女优姓名或 actor_id 不能为空".into()));
    }
    let src = load_avdb_source_row(&st.pool)
        .await?
        .filter(|s| s.enabled && !s.base_url.trim().is_empty())
        .ok_or_else(|| VlError::BadRequest("AVDB 订阅中心未配置或已禁用".into()))?;
    let mut cli = AvdbHttpSession::from_source(&src, &st.cfg.secret_dir)?;

    if eff_aid.is_empty() && !nm.is_empty() {
        let hits = cli.search_javdb_actors(&nm, 12).await;
        let nm_low = nm.to_lowercase();
        let best = hits
            .iter()
            .find(|h| {
                h.get("name")
                    .or_else(|| h.get("actor_name"))
                    .and_then(Value::as_str)
                    .map(|s| s.trim().to_lowercase() == nm_low)
                    .unwrap_or(false)
            })
            .or_else(|| hits.first());
        if let Some(b) = best {
            eff_aid = ["id", "actor_id", "javdb_id"]
                .iter()
                .find_map(|k| b.get(*k).and_then(Value::as_str))
                .unwrap_or("")
                .trim()
                .to_string();
            if nm.is_empty() {
                nm = b
                    .get("name")
                    .or_else(|| b.get("actor_name"))
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .trim()
                    .to_string();
            }
            if eff_avatar.is_empty() {
                eff_avatar = ["avatar_url", "avatar", "image_url"]
                    .iter()
                    .find_map(|k| b.get(*k).and_then(Value::as_str))
                    .unwrap_or("")
                    .trim()
                    .to_string();
            }
        }
    }
    if eff_aid.is_empty() {
        return Err(VlError::BadRequest(format!(
            "AVDB 未检索到女优「{nm}」对应的 JavDB ID，请确认姓名拼写（支持日文原名）"
        )));
    }

    let req_cnsub = body.require_cnsub.unwrap_or(true);
    let unc_mode = body
        .uncensored_mode
        .as_deref()
        .unwrap_or("allow")
        .trim()
        .to_string();
    let mode = body
        .mode
        .as_deref()
        .filter(|s| !s.trim().is_empty())
        .unwrap_or("priority")
        .trim()
        .to_string();
    let quality = body
        .quality
        .as_deref()
        .filter(|s| !s.trim().is_empty())
        .unwrap_or("hd")
        .trim()
        .to_string();
    let final_name: String = if nm.is_empty() {
        eff_aid.clone()
    } else {
        nm.chars().take(200).collect()
    };

    let mut payload = Map::new();
    payload.insert("actor_id".into(), json!(eff_aid));
    payload.insert("actor_name".into(), json!(final_name));
    payload.insert("mode".into(), json!(mode));
    payload.insert("quality".into(), json!(quality));
    payload.insert("require_cnsub".into(), json!(req_cnsub));
    payload.insert("active".into(), json!(true));
    if !eff_avatar.is_empty() {
        payload.insert("avatar_url".into(), json!(eff_avatar.chars().take(2048).collect::<String>()));
    }
    if matches!(unc_mode.as_str(), "force" | "allow" | "forbid" | "ltx_only") {
        payload.insert("uncensored_mode".into(), json!(unc_mode));
    }

    let avdb_res = cli
        .request_json(
            reqwest::Method::POST,
            "/api/v1/javdb/actor-subscriptions",
            &[],
            Some(&Value::Object(payload)),
        )
        .await?;

    // 乐观写入缓存
    if let Ok(Some(cache)) = get_state(&st.pool, AVDB_CACHE_KEY).await {
        if let Some(mut data) = cache.as_object().cloned() {
            let mut actors = data
                .get("actor_items")
                .and_then(Value::as_array)
                .cloned()
                .unwrap_or_default();
            let inner = avdb_res.get("data").filter(|v| v.is_object()).unwrap_or(&avdb_res);
            let new_id = inner.get("id").cloned().unwrap_or_else(|| json!(final_name));
            let exists = actors.iter().any(|x| {
                let x_aid = x.get("actor_id").and_then(Value::as_str).unwrap_or("");
                let x_nm = x.get("actor_name").and_then(Value::as_str).unwrap_or("");
                (!eff_aid.is_empty() && x_aid == eff_aid)
                    || x_nm.eq_ignore_ascii_case(&final_name)
            });
            if !exists {
                actors.insert(
                    0,
                    json!({
                        "id": new_id,
                        "actor_id": eff_aid,
                        "actor_name": final_name,
                        "avatar_url": format_avdb_avatar_url(&eff_avatar, &final_name),
                        "mode": mode,
                        "quality": quality,
                        "require_cnsub": req_cnsub,
                        "uncensored_mode": unc_mode,
                        "active": true,
                        "completed": false,
                        "last_checked_at": Value::Null,
                        "last_error": "",
                        "owned_count": 0,
                        "movie_count": 0,
                        "subscription_state": "active",
                    }),
                );
                let total_a = actors.len();
                let active_a = actors
                    .iter()
                    .filter(|x| x.get("subscription_state").and_then(Value::as_str) == Some("active"))
                    .count();
                data.insert("actor_items".into(), Value::Array(actors));
                if let Some(cnts) = data.get_mut("counts").and_then(Value::as_object_mut) {
                    cnts.insert("actor_total".into(), json!(total_a));
                    cnts.insert("actor_active".into(), json!(active_a));
                }
                let _ = set_state(&st.pool, AVDB_CACHE_KEY, &Value::Object(data)).await;
            }
        }
    }

    st.cache.invalidate_all();
    Ok(Json(json!({
        "ok": true,
        "actor_name": final_name,
        "avdb_response": avdb_res,
    })))
}

async fn cancel_avdb_actor_subscription_route(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(target): Path<String>,
) -> VlResult<Json<Value>> {
    let _user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let key = target.trim();
    if key.is_empty() {
        return Err(VlError::BadRequest("人物订阅标识不能为空".into()));
    }
    let src = load_avdb_source_row(&st.pool)
        .await?
        .filter(|s| s.enabled && !s.base_url.trim().is_empty())
        .ok_or_else(|| VlError::BadRequest("AVDB 订阅中心未配置或已禁用".into()))?;
    let mut cli = AvdbHttpSession::from_source(&src, &st.cfg.secret_dir)?;

    let mut sub_id: Option<String> = None;
    let mut matched_name = key.to_string();
    let key_low = key.to_lowercase();
    let cache = get_state(&st.pool, AVDB_CACHE_KEY).await.ok().flatten();
    if let Some(ref c) = cache {
        if let Some(actors) = c.get("actor_items").and_then(Value::as_array) {
            for it in actors {
                let it_id = mp_extract_str_or_int(it.get("id")).unwrap_or_default();
                let it_aid = it.get("actor_id").and_then(Value::as_str).unwrap_or("").trim();
                let it_nm = it.get("actor_name").and_then(Value::as_str).unwrap_or("").trim();
                if it_id == key || it_aid == key || it_nm.to_lowercase() == key_low {
                    if !it_id.is_empty() {
                        sub_id = Some(it_id);
                        if !it_nm.is_empty() {
                            matched_name = it_nm.to_string();
                        }
                        break;
                    }
                }
            }
        }
    }
    if sub_id.is_none() {
        if key.chars().all(|c| c.is_ascii_digit()) {
            sub_id = Some(key.to_string());
        } else if let Ok((_, live_actors)) = cli.list_actor_subscriptions().await {
            for it in live_actors {
                let it_id = mp_extract_str_or_int(it.get("id")).unwrap_or_default();
                let it_aid = it.get("actor_id").and_then(Value::as_str).unwrap_or("").trim();
                let it_nm = it.get("actor_name").and_then(Value::as_str).unwrap_or("").trim();
                if it_id == key || it_aid == key || it_nm.to_lowercase() == key_low {
                    if !it_id.is_empty() {
                        sub_id = Some(it_id);
                        if !it_nm.is_empty() {
                            matched_name = it_nm.to_string();
                        }
                        break;
                    }
                }
            }
        }
    }

    let Some(sid) = sub_id else {
        return Ok(Json(json!({
            "ok": false,
            "target": key,
            "message": "AVDB 人物订阅列表中未找到该女优",
        })));
    };

    let del_path = format!(
        "/api/v1/javdb/actor-subscriptions/{}",
        percent_encode_component(&sid)
    );
    let avdb_res = cli
        .request_json(reqwest::Method::DELETE, &del_path, &[], None)
        .await?;

    if let Some(mut data) = cache.and_then(|c| c.as_object().cloned()) {
        let matched_low = matched_name.to_lowercase();
        let actors: Vec<Value> = data
            .get("actor_items")
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default()
            .into_iter()
            .filter(|x| {
                let x_id = mp_extract_str_or_int(x.get("id")).unwrap_or_default();
                let x_nm = x
                    .get("actor_name")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .trim()
                    .to_lowercase();
                x_id != sid && x_nm != matched_low
            })
            .collect();
        let total_a = actors.len();
        let active_a = actors
            .iter()
            .filter(|x| x.get("subscription_state").and_then(Value::as_str) == Some("active"))
            .count();
        let paused_a = actors
            .iter()
            .filter(|x| x.get("subscription_state").and_then(Value::as_str) == Some("paused"))
            .count();
        data.insert("actor_items".into(), Value::Array(actors));
        if let Some(cnts) = data.get_mut("counts").and_then(Value::as_object_mut) {
            cnts.insert("actor_total".into(), json!(total_a));
            cnts.insert("actor_active".into(), json!(active_a));
            cnts.insert("actor_paused".into(), json!(paused_a));
        }
        let _ = set_state(&st.pool, AVDB_CACHE_KEY, &Value::Object(data)).await;
    }

    st.cache.invalidate_all();
    Ok(Json(json!({
        "ok": true,
        "target": matched_name,
        "deleted_id": sid,
        "avdb_response": avdb_res,
    })))
}

async fn ping_avdb(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
) -> VlResult<Json<Value>> {
    let _user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let base_url = load_avdb_source_row(&st.pool)
        .await?
        .map(|s| s.base_url)
        .filter(|s| !s.trim().is_empty())
        .unwrap_or_default();
    if base_url.is_empty() {
        return Ok(Json(json!({ "ok": false, "configured": false, "health_status": "unconfigured" })));
    }
    let client = AvdbClient::new(&base_url, CircuitBreaker::new())?;
    let ok = client.ping().await.unwrap_or(false);
    Ok(Json(json!({
        "ok": ok,
        "configured": true,
        "health_status": if ok { "healthy" } else { "unreachable" },
    })))
}

// ---------------- Emby Webhook 状态 ----------------

async fn emby_webhook_status(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
) -> VlResult<Json<Value>> {
    let _user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let secret_configured = tokio::fs::read_to_string(&st.cfg.emby_webhook_secret_file)
        .await
        .map(|s| !s.trim().is_empty())
        .unwrap_or(false);
    let sp = get_state(&st.pool, "sync_policy_settings")
        .await?
        .unwrap_or_else(|| json!({}));
    let event_notify_enabled = sp
        .get("event_notify_enabled")
        .and_then(Value::as_bool)
        .unwrap_or(true);
    Ok(Json(json!({
        "ok": true,
        "secret_configured": secret_configured,
        "sync_interval_hours": st.cfg.sync_interval_hours,
        "event_notify_enabled": event_notify_enabled,
        "runtime": "rust",
    })))
}

// ---------------- 缺源中心 ----------------

async fn get_missing_center(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Query(q): Query<SpaceQuery>,
) -> VlResult<Json<Value>> {
    let user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let scope = parse_space(q.space.as_deref(), q.adult_mode.as_deref());
    let is_av = matches!(scope, SpaceScope::Av);

    // 1:1 对齐 Python routes.py:6041-6142（_missing_center_uncached）：无 LIMIT 截断，
    // 严格区分 C25「全服真缺源 (provider_availability=='missing') vs 基本盘缺·外服可播」
    let mut qb = QueryBuilder::new(
        "SELECT w.work_id, w.media_type, w.canonical_title, w.original_title, w.year, w.rating, \
                w.primary_category, w.tmdb_id, w.imdb_id, w.identity_status, w.asset_status, \
                w.is_favorite, w.is_played, COALESCE(w.meta_json, '{}'::jsonb) AS meta_json, \
                COALESCE(rs.stale_cnt, 0)::bigint AS stale_cnt, \
                COALESCE(rs.current_cnt, 0)::bigint AS current_cnt, \
                COALESCE(rs.total_cnt, 0)::bigint AS total_cnt \
         FROM works w \
         LEFT JOIN ( \
           SELECT work_id, \
                  count(*) FILTER (WHERE availability IN ('suspected_missing', 'long_missing')) AS stale_cnt, \
                  count(*) FILTER (WHERE availability = 'current') AS current_cnt, \
                  count(*) AS total_cnt \
           FROM resource_versions WHERE work_id IS NOT NULL GROUP BY work_id \
         ) rs ON rs.work_id = w.work_id \
         WHERE 1=1",
    );
    push_space_filter(&mut qb, scope);
    if is_av {
        // AV 独立域绝不把无 TMDB/IMDb 当作待匹配问题
        qb.push(" AND (w.asset_status <> 'owned' OR COALESCE(rs.stale_cnt, 0) > 0)");
    } else {
        qb.push(
            " AND (w.asset_status <> 'owned' OR COALESCE(rs.stale_cnt, 0) > 0 \
              OR (COALESCE(w.tmdb_id, '') = '' AND COALESCE(w.imdb_id, '') = ''))",
        );
    }
    qb.push(" ORDER BY w.rating DESC NULLS LAST, w.year DESC NULLS LAST");

    let rows: Vec<MissingWorkRow> = qb
        .build_query_as()
        .fetch_all(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("查询缺源中心失败: {e}")))?;

    let mut missing_rows: Vec<&MissingWorkRow> = Vec::new();
    let mut unmatched_rows: Vec<&MissingWorkRow> = Vec::new();
    let mut stale_rows: Vec<&MissingWorkRow> = Vec::new();
    let mut provider_playable_rows: Vec<&MissingWorkRow> = Vec::new();
    let mut missing_ids: std::collections::HashSet<Uuid> = std::collections::HashSet::new();
    let mut stale_ids: std::collections::HashSet<Uuid> = std::collections::HashSet::new();
    let mut target_id_set: std::collections::HashSet<Uuid> = std::collections::HashSet::new();
    let mut all_id_set: std::collections::HashSet<Uuid> = std::collections::HashSet::new();

    for r in &rows {
        let is_missing = is_work_missing_source(&r.asset_status, &r.meta_json);
        let is_unmatched = !is_av && r.tmdb_id.trim().is_empty() && r.imdb_id.trim().is_empty();
        let is_stale = r.stale_cnt > 0;
        let is_pp = r.asset_status != "owned" && work_provider_playable_info(&r.meta_json).0;

        if is_missing {
            missing_rows.push(r);
            missing_ids.insert(r.work_id);
            target_id_set.insert(r.work_id);
            all_id_set.insert(r.work_id);
        }
        if is_unmatched {
            unmatched_rows.push(r);
            target_id_set.insert(r.work_id);
            all_id_set.insert(r.work_id);
        }
        if is_stale {
            stale_rows.push(r);
            stale_ids.insert(r.work_id);
            target_id_set.insert(r.work_id);
            all_id_set.insert(r.work_id);
        }
        if is_pp {
            provider_playable_rows.push(r);
            all_id_set.insert(r.work_id);
        }
    }

    let target_wids: Vec<Uuid> = all_id_set.into_iter().collect();
    let mut files_map: std::collections::HashMap<Uuid, Vec<String>> = std::collections::HashMap::new();
    let mut col_map: std::collections::HashMap<Uuid, Vec<String>> = std::collections::HashMap::new();
    let mut sub_wids: std::collections::HashSet<Uuid> = std::collections::HashSet::new();
    let mut av_meta_map: std::collections::HashMap<Uuid, (String, String)> = std::collections::HashMap::new();

    if !target_wids.is_empty() {
        let frows: Vec<(Uuid, String)> = sqlx::query_as(
            "SELECT work_id, file_name FROM resource_versions \
             WHERE work_id = ANY($1) AND COALESCE(file_name, '') <> ''",
        )
        .bind(&target_wids)
        .fetch_all(&st.pool)
        .await
        .unwrap_or_default();
        for (wid, fn_raw) in frows {
            let entry = files_map.entry(wid).or_default();
            if entry.len() < 3 {
                let dec = decode_filename(&fn_raw);
                if !entry.contains(&dec) {
                    entry.push(dec);
                }
            }
        }
        let crows: Vec<(Uuid, String)> = sqlx::query_as(
            "SELECT ci.work_id, c.name FROM collection_items ci \
             JOIN collections c ON c.collection_id = ci.collection_id \
             WHERE ci.work_id = ANY($1)",
        )
        .bind(&target_wids)
        .fetch_all(&st.pool)
        .await
        .unwrap_or_default();
        for (wid, cname) in crows {
            col_map.entry(wid).or_default().push(cname);
        }
        let srows: Vec<(Uuid,)> = sqlx::query_as(
            "SELECT DISTINCT work_id FROM subscription_intents \
             WHERE status <> 'ended' AND work_id IS NOT NULL",
        )
        .fetch_all(&st.pool)
        .await
        .unwrap_or_default();
        for (wid,) in srows {
            sub_wids.insert(wid);
        }
        if is_av {
            let arows: Vec<(Uuid, String, String)> = sqlx::query_as(
                "SELECT work_id, COALESCE(primary_av_category, ''), COALESCE(canonical_code, '') \
                 FROM av_work_meta WHERE work_id = ANY($1)",
            )
            .bind(&target_wids)
            .fetch_all(&st.pool)
            .await
            .unwrap_or_default();
            for (wid, pcat, code) in arows {
                av_meta_map.insert(wid, (pcat, code));
            }
        }
    }

    let wq_sets = compute_watch_queue_sets(&st.pool, &user, scope).await?;
    let ps_raw = get_state(&st.pool, "provider_settings")
        .await
        .ok()
        .flatten()
        .unwrap_or_else(|| json!({}));
    let watch_settings = normalize_provider_watch_settings(&ps_raw);

    let pack_list = |list: &mut Vec<&MissingWorkRow>| -> Vec<Value> {
        list.sort_by(|a, b| {
            let ra = a.rating.unwrap_or(0.0);
            let rb = b.rating.unwrap_or(0.0);
            rb.partial_cmp(&ra)
                .unwrap_or(std::cmp::Ordering::Equal)
                .then_with(|| b.year.unwrap_or(0).cmp(&a.year.unwrap_or(0)))
        });
        list.iter()
            .map(|r| {
                let is_missing = missing_ids.contains(&r.work_id);
                let is_unmatched = !is_av && r.tmdb_id.trim().is_empty() && r.imdb_id.trim().is_empty();
                let is_stale = stale_ids.contains(&r.work_id);
                let mut issue_types = Vec::new();
                if is_missing {
                    issue_types.push("missing");
                }
                if is_unmatched {
                    issue_types.push("unmatched");
                }
                if is_stale {
                    issue_types.push("stale");
                }
                let (pp_ok, pp_cnt, pp_srcs) = work_provider_playable_info(&r.meta_json);
                let am = av_meta_map.get(&r.work_id);
                let category = if let Some((pcat, _)) = am {
                    display_av_category(pcat)
                } else {
                    r.primary_category.clone()
                };
                let top_group = if let Some((pcat, _)) = am {
                    display_av_category(pcat)
                } else {
                    category_top_group(&r.primary_category, &r.media_type).to_string()
                };
                let canonical_code = am.map(|(_, c)| c.as_str()).unwrap_or("");
                let hex_id = r.work_id.simple().to_string();
                let checked_at = r.meta_json.get("provider_checked_at").cloned().unwrap_or(Value::Null);
                json!({
                    "work_id": r.work_id,
                    "emby_id": hex_id,
                    "title": r.canonical_title,
                    "original_title": r.original_title,
                    "year": r.year,
                    "rating": r.rating,
                    "category": category,
                    "top_group": top_group,
                    "media_type": r.media_type,
                    "tmdb_id": if is_av { "" } else { r.tmdb_id.as_str() },
                    "imdb_id": if is_av { "" } else { r.imdb_id.as_str() },
                    "canonical_code": canonical_code,
                    "asset_status": r.asset_status,
                    "in_library": r.asset_status == "owned",
                    "provider_playable": pp_ok,
                    "provider_line_count": pp_cnt,
                    "provider_sources": pp_srcs,
                    "source_label": work_source_label(&r.asset_status),
                    "identity_status": r.identity_status,
                    "issue_types": issue_types,
                    "local_resource_count": r.current_cnt,
                    "local_resource_total": r.total_cnt,
                    "local_playable": r.current_cnt > 0,
                    "resource_files": files_map.get(&r.work_id).cloned().unwrap_or_default(),
                    "checked_at": checked_at,
                    "collections": col_map.get(&r.work_id).cloned().unwrap_or_default(),
                    "mp_subscribed": sub_wids.contains(&r.work_id),
                    "is_favorite": r.is_favorite,
                    "favorite_intent": favorite_intent_of(r.is_favorite, &r.meta_json, scope),
                    "is_played": r.is_played,
                    "is_finished": wq_sets.finished_ids.contains(&r.work_id),
                    "poster_url": work_image_url(scope, &hex_id, "Primary", Some("raw=1")),
                })
            })
            .collect()
    };

    let items = pack_list(&mut missing_rows);
    let unmatched_items = pack_list(&mut unmatched_rows);
    let stale_items = pack_list(&mut stale_rows);
    let provider_playable_items = pack_list(&mut provider_playable_rows);

    let mut all_map_rows: Vec<&MissingWorkRow> = rows
        .iter()
        .filter(|r| target_id_set.contains(&r.work_id))
        .collect();
    let all_items = pack_list(&mut all_map_rows);

    Ok(Json(json!({
        "space": scope.as_str(),
        "total_count": all_items.len(),
        "missing_count": items.len(),
        "provider_playable_count": provider_playable_items.len(),
        "provider_playable_items": provider_playable_items,
        "unmatched_count": unmatched_items.len(),
        "stale_count": stale_items.len(),
        "mp_configured": !st.cfg.mp_base_url.is_empty() && !st.cfg.mp_api_token.is_empty(),
        "watch_settings": watch_settings,
        "items": items,
        "all_items": all_items,
        "unmatched_items": unmatched_items,
        "stale_items": stale_items,
    })))
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
struct TextImportBody {
    text: String,
    collection_name: String,
    collection_id: Option<String>,
    default_media_type: String,
    intake_label: String,
    add_to_watchlist: bool,
    adult_mode: Option<String>,
    space: Option<String>,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
struct UrlImportBody {
    url: String,
    collection_name: String,
    collection_id: Option<String>,
    add_to_watchlist: bool,
    adult_mode: Option<String>,
    space: Option<String>,
}

#[derive(Debug, Clone)]
struct ParsedIntakeItem {
    title: String,
    year: Option<i32>,
    media_type: String,
    imdb_id: String,
    tmdb_id: String,
    douban_id: String,
}

fn strip_leading_list_index(s: &str) -> &str {
    let bytes = s.as_bytes();
    let mut i = 0;
    while i < bytes.len() && bytes[i].is_ascii_digit() {
        i += 1;
    }
    if i > 0 && i < bytes.len() {
        let rest = &s[i..];
        for sep in [".", "、", ")", "）", "-", ":", "："] {
            if let Some(after) = rest.strip_prefix(sep) {
                return after.trim();
            }
        }
    }
    s.trim_start_matches(['-', '*', '•', '·', ' '])
}

fn extract_imdb_token(s: &str) -> Option<String> {
    let bytes = s.as_bytes();
    let mut i = 0;
    while i + 8 <= bytes.len() {
        if (bytes[i] == b't' || bytes[i] == b'T')
            && (bytes[i + 1] == b't' || bytes[i + 1] == b'T')
            && (i == 0 || !bytes[i - 1].is_ascii_alphanumeric())
        {
            let mut j = i + 2;
            while j < bytes.len() && bytes[j].is_ascii_digit() {
                j += 1;
            }
            if j - (i + 2) >= 6 && j - (i + 2) <= 10 {
                return Some(format!("tt{}", &s[i + 2..j]));
            }
        }
        i += 1;
    }
    None
}

fn extract_tmdb_token(s: &str) -> Option<String> {
    let low = s.to_ascii_lowercase();
    for prefix in ["tmdb:", "tmdb=", "tmdb/"] {
        if let Some(pos) = low.find(prefix) {
            let after = &s[pos + prefix.len()..];
            let digits: String = after
                .trim_start()
                .chars()
                .take_while(|c| c.is_ascii_digit())
                .collect();
            if !digits.is_empty() {
                return Some(digits);
            }
        }
    }
    None
}

fn extract_year_token(s: &str) -> Option<(i32, String)> {
    let bytes = s.as_bytes();
    let mut i = 0;
    while i + 4 <= bytes.len() {
        if bytes[i..i + 4].iter().all(|b| b.is_ascii_digit()) {
            let prev_ok = i == 0 || !bytes[i - 1].is_ascii_digit();
            let next_ok = i + 4 == bytes.len() || !bytes[i + 4].is_ascii_digit();
            if prev_ok && next_ok {
                if let Ok(y) = s[i..i + 4].parse::<i32>() {
                    if (1900..=2099).contains(&y) {
                        return Some((y, s[i..i + 4].to_string()));
                    }
                }
            }
        }
        i += 1;
    }
    None
}

fn parse_text_intake_lines(text: &str, default_media_type: &str) -> Vec<ParsedIntakeItem> {
    let def_mt = if default_media_type.eq_ignore_ascii_case("tv") {
        "tv"
    } else {
        "movie"
    };
    let mut out = Vec::new();
    let mut seen: HashSet<(String, Option<i32>, String)> = HashSet::new();

    for raw in text.lines() {
        let mut line = raw.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        line = strip_leading_list_index(line).trim();
        if line.is_empty() {
            continue;
        }
        let imdb_id = extract_imdb_token(line).unwrap_or_default();
        let tmdb_id = extract_tmdb_token(line).unwrap_or_default();
        let year_pair = extract_year_token(line);
        let year = year_pair.as_ref().map(|(y, _)| *y);
        let low = line.to_ascii_lowercase();
        let is_tv = line.contains("剧集")
            || line.contains("电视剧")
            || line.contains("美剧")
            || line.contains("日剧")
            || line.contains("韩剧")
            || line.contains("番剧")
            || low.contains(" tv")
            || low.ends_with("tv");
        let media_type = if is_tv { "tv" } else { def_mt }.to_string();

        let mut cleaned = line.to_string();
        if !imdb_id.is_empty() {
            cleaned = cleaned.replace(&imdb_id, " ");
            cleaned = cleaned.replace(&imdb_id.to_ascii_uppercase(), " ");
        }
        if !tmdb_id.is_empty() {
            for p in ["tmdb:", "TMDB:", "tmdb=", "TMDB="] {
                cleaned = cleaned.replace(&format!("{p}{tmdb_id}"), " ");
            }
        }
        if let Some((_, ystr)) = &year_pair {
            cleaned = cleaned.replace(ystr, " ");
        }
        let cleaned: String = cleaned
            .chars()
            .map(|c| {
                if matches!(c, '《' | '》' | '[' | ']' | '【' | '】' | '(' | ')' | '（' | '）') {
                    ' '
                } else {
                    c
                }
            })
            .collect();
        let mut title = cleaned
            .split_whitespace()
            .collect::<Vec<_>>()
            .join(" ");
        for suffix in ["电影", "剧集", "电视剧", "Movie", "movie", "TV", "tv"] {
            if let Some(stripped) = title.strip_suffix(suffix) {
                if stripped.trim().len() >= 1 {
                    title = stripped.trim().to_string();
                }
            }
        }
        title = title
            .trim_matches(|c: char| matches!(c, ' ' | '-' | '—' | '·' | ':' | '：' | '/'))
            .to_string();
        if title.is_empty() && imdb_id.is_empty() && tmdb_id.is_empty() {
            continue;
        }
        let dedup_key = (title.to_ascii_lowercase(), year, imdb_id.clone());
        if !seen.insert(dedup_key) {
            continue;
        }
        out.push(ParsedIntakeItem {
            title: if title.is_empty() {
                if !imdb_id.is_empty() {
                    imdb_id.clone()
                } else {
                    format!("TMDB:{tmdb_id}")
                }
            } else {
                title
            },
            year,
            media_type,
            imdb_id,
            tmdb_id,
            douban_id: String::new(),
        });
    }
    out
}

fn decode_basic_html_entities(s: &str) -> String {
    s.replace("&amp;", "&")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&quot;", "\"")
        .replace("&#39;", "'")
        .replace("&apos;", "'")
        .replace("<![CDATA[", "")
        .replace("]]>", "")
}

fn strip_html_tags(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    let mut in_tag = false;
    for ch in s.chars() {
        match ch {
            '<' => in_tag = true,
            '>' => in_tag = false,
            _ if !in_tag => out.push(ch),
            _ => {}
        }
    }
    decode_basic_html_entities(&out)
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
}

fn extract_tag_inner<'a>(haystack: &'a str, tag: &str) -> Option<&'a str> {
    let low = haystack.to_ascii_lowercase();
    let open = format!("<{tag}");
    let close = format!("</{tag}>");
    let start_pos = low.find(&open)?;
    let gt_rel = haystack[start_pos..].find('>')?;
    let content_start = start_pos + gt_rel + 1;
    let end_rel = low[content_start..].find(&close)?;
    Some(&haystack[content_start..content_start + end_rel])
}

fn parse_external_list_html(body: &str) -> (String, Vec<ParsedIntakeItem>) {
    let mut page_title = extract_tag_inner(body, "title")
        .map(strip_html_tags)
        .unwrap_or_default();
    for suffix in ["- 豆瓣", "| 豆瓣", "- IMDb", "| IMDb", "- Trakt", "| Trakt"] {
        if let Some(idx) = page_title.find(suffix) {
            page_title = page_title[..idx].trim().to_string();
        }
    }

    let mut items = Vec::new();
    let mut seen: HashSet<String> = HashSet::new();

    // 1. 优先解析 RSS <item>（豆瓣个人主页/想看在看看过 RSS）
    let mut cursor = body;
    while let Some(pos) = cursor.to_ascii_lowercase().find("<item>") {
        let rest = &cursor[pos + 6..];
        let Some(end_pos) = rest.to_ascii_lowercase().find("</item>") else {
            break;
        };
        let chunk = &rest[..end_pos];
        cursor = &rest[end_pos + 7..];
        let mut raw_title = extract_tag_inner(chunk, "title")
            .map(strip_html_tags)
            .unwrap_or_default();
        for pref in ["想看", "在看", "看过", "推荐"] {
            if let Some(after) = raw_title.strip_prefix(pref) {
                raw_title = after.trim().to_string();
            }
        }
        let link = extract_tag_inner(chunk, "link")
            .map(strip_html_tags)
            .unwrap_or_default();
        let douban_id = link
            .split("subject/")
            .nth(1)
            .map(|s| s.chars().take_while(|c| c.is_ascii_digit()).collect::<String>())
            .unwrap_or_default();
        let imdb_id = extract_imdb_token(chunk).unwrap_or_default();
        let year = extract_year_token(&raw_title).map(|(y, _)| y);
        let key = if !douban_id.is_empty() {
            format!("db:{douban_id}")
        } else if !imdb_id.is_empty() {
            format!("imdb:{imdb_id}")
        } else {
            raw_title.to_ascii_lowercase()
        };
        if !raw_title.is_empty() && seen.insert(key) {
            items.push(ParsedIntakeItem {
                title: raw_title,
                year,
                media_type: "movie".into(),
                imdb_id,
                tmdb_id: String::new(),
                douban_id,
            });
        }
    }

    // 2. 扫描豆瓣 subject 链接（豆列 / 片单 HTML）
    if items.is_empty() {
        let mut rest = body;
        while let Some(pos) = rest.find("movie.douban.com/subject/") {
            let after = &rest[pos + "movie.douban.com/subject/".len()..];
            let db_id: String = after.chars().take_while(|c| c.is_ascii_digit()).collect();
            rest = after;
            if db_id.len() < 5 || !seen.insert(format!("db:{db_id}")) {
                continue;
            }
            let snippet_end = after.len().min(320);
            let snippet = &after[..snippet_end];
            let title = snippet
                .find('>')
                .and_then(|gt| {
                    let s2 = &snippet[gt + 1..];
                    s2.find("</a>").map(|ed| strip_html_tags(&s2[..ed]))
                })
                .filter(|t| !t.is_empty() && t.chars().count() <= 80)
                .unwrap_or_else(|| format!("豆瓣条目 {db_id}"));
            items.push(ParsedIntakeItem {
                title,
                year: None,
                media_type: "movie".into(),
                imdb_id: String::new(),
                tmdb_id: String::new(),
                douban_id: db_id,
            });
        }
    }

    // 3. 扫描 IMDb tt 编号（IMDb / Trakt 列表 HTML）
    if items.is_empty() {
        let mut rest = body;
        while let Some(imdb_id) = extract_imdb_token(rest) {
            if let Some(idx) = rest.to_ascii_lowercase().find(&imdb_id) {
                rest = &rest[idx + imdb_id.len()..];
            } else {
                break;
            }
            if seen.insert(format!("imdb:{imdb_id}")) {
                items.push(ParsedIntakeItem {
                    title: imdb_id.clone(),
                    year: None,
                    media_type: "movie".into(),
                    imdb_id,
                    tmdb_id: String::new(),
                    douban_id: String::new(),
                });
                if items.len() >= 200 {
                    break;
                }
            }
        }
    }

    (page_title, items)
}

async fn batch_intake_items_impl(
    st: &WebState,
    user: &CurrentUser,
    items: &[ParsedIntakeItem],
    intake_kind: &str,
    intake_label: &str,
    collection_name: &str,
    collection_id_opt: Option<&str>,
    add_to_watchlist: bool,
) -> VlResult<Value> {
    let mut tx = st
        .pool
        .begin()
        .await
        .map_err(|e| VlError::Db(format!("开启片单导入事务失败: {e}")))?;

    // 1. 解析或创建目标片单（如果提供了 collection_id 或 collection_name）
    let mut target_col_id: Option<Uuid> = None;
    let mut target_col_name = collection_name.trim().to_string();
    if let Some(raw_cid) = collection_id_opt.map(str::trim).filter(|s| !s.is_empty()) {
        if let Ok(cid) = Uuid::parse_str(raw_cid) {
            let exists: Option<(String,)> =
                sqlx::query_as("SELECT name FROM collections WHERE collection_id = $1")
                    .bind(cid)
                    .fetch_optional(&mut *tx)
                    .await
                    .unwrap_or(None);
            if let Some((nm,)) = exists {
                target_col_id = Some(cid);
                target_col_name = nm;
            }
        }
    }
    if target_col_id.is_none() && !target_col_name.is_empty() {
        let existing: Option<(Uuid,)> = sqlx::query_as(
            "SELECT collection_id FROM collections \
             WHERE lower(name) = lower($1) AND owner_user_id IS NOT DISTINCT FROM $2 LIMIT 1",
        )
        .bind(&target_col_name)
        .bind(if user.role.eq_ignore_ascii_case("super_admin") {
            None
        } else {
            user.user_id
        })
        .fetch_optional(&mut *tx)
        .await
        .unwrap_or(None);
        if let Some((cid,)) = existing {
            target_col_id = Some(cid);
        } else {
            let new_cid = Uuid::new_v4();
            let owner_uid = if user.role.eq_ignore_ascii_case("super_admin") {
                None
            } else {
                user.user_id
            };
            sqlx::query(
                "INSERT INTO collections (collection_id, name, description, kind, rule_json, owner_user_id, created_at, updated_at) \
                 VALUES ($1, $2, $3, 'manual', '{}'::jsonb, $4, NOW(), NOW())",
            )
            .bind(new_cid)
            .bind(&target_col_name)
            .bind(format!("由 {intake_label} 导入"))
            .bind(owner_uid)
            .execute(&mut *tx)
            .await
            .map_err(|e| VlError::Db(format!("创建导入片单失败: {e}")))?;
            target_col_id = Some(new_cid);
        }
    }

    let mut matched = 0i64;
    let mut created = 0i64;
    let mut added_to_collection = 0i64;
    let mut work_ids: Vec<String> = Vec::new();
    let mut next_sort_order: i32 = if let Some(cid) = target_col_id {
        sqlx::query_scalar::<_, Option<i32>>(
            "SELECT max(sort_order) FROM collection_items WHERE collection_id = $1",
        )
        .bind(cid)
        .fetch_one(&mut *tx)
        .await
        .ok()
        .flatten()
        .unwrap_or(0)
            + 1
    } else {
        1
    };

    for item in items {
        // 按 imdb_id / tmdb_id / douban_id / 规范片名+年份 严格在非 AV 影视域匹配
        let mut found_wid: Option<Uuid> = None;
        if !item.tmdb_id.is_empty() {
            found_wid = sqlx::query_scalar(
                "SELECT work_id FROM works \
                 WHERE tmdb_id = $1 AND merged_into_work_id IS NULL \
                   AND COALESCE(classification_state, 'normal') <> 'av' LIMIT 1",
            )
            .bind(&item.tmdb_id)
            .fetch_optional(&mut *tx)
            .await
            .ok()
            .flatten();
        }
        if found_wid.is_none() && !item.imdb_id.is_empty() {
            found_wid = sqlx::query_scalar(
                "SELECT work_id FROM works \
                 WHERE lower(imdb_id) = lower($1) AND merged_into_work_id IS NULL \
                   AND COALESCE(classification_state, 'normal') <> 'av' LIMIT 1",
            )
            .bind(&item.imdb_id)
            .fetch_optional(&mut *tx)
            .await
            .ok()
            .flatten();
        }
        if found_wid.is_none() && !item.douban_id.is_empty() {
            found_wid = sqlx::query_scalar(
                "SELECT work_id FROM works \
                 WHERE douban_id = $1 AND merged_into_work_id IS NULL \
                   AND COALESCE(classification_state, 'normal') <> 'av' LIMIT 1",
            )
            .bind(&item.douban_id)
            .fetch_optional(&mut *tx)
            .await
            .ok()
            .flatten();
        }
        if found_wid.is_none() && !item.title.is_empty() {
            found_wid = sqlx::query_scalar(
                "SELECT work_id FROM works \
                 WHERE (lower(canonical_title) = lower($1) OR lower(original_title) = lower($1)) \
                   AND ($2::int IS NULL OR year IS NULL OR abs(year - $2) <= 1) \
                   AND merged_into_work_id IS NULL \
                   AND COALESCE(classification_state, 'normal') <> 'av' LIMIT 1",
            )
            .bind(&item.title)
            .bind(item.year)
            .fetch_optional(&mut *tx)
            .await
            .ok()
            .flatten();
        }

        let wid = if let Some(existing) = found_wid {
            matched += 1;
            if add_to_watchlist {
                let _ = sqlx::query(
                    "UPDATE works SET is_favorite = TRUE, updated_at = NOW() WHERE work_id = $1",
                )
                .bind(existing)
                .execute(&mut *tx)
                .await;
            }
            existing
        } else {
            let new_wid = Uuid::new_v4();
            let pcat = if item.media_type == "tv" {
                "其他剧集"
            } else {
                "其他电影"
            };
            let identity_status =
                if !item.tmdb_id.is_empty() || !item.imdb_id.is_empty() || !item.douban_id.is_empty() {
                    "matched"
                } else {
                    "unmatched"
                };
            let meta = json!({
                "intake_source": intake_kind,
                "intake_label": intake_label,
                "favorite_intent": if add_to_watchlist { "want" } else { "" },
            });
            sqlx::query(
                "INSERT INTO works \
                 (work_id, media_type, canonical_title, original_title, sort_title, year, overview, \
                  poster_path, backdrop_path, genres, origin_country, meta_json, tmdb_id, imdb_id, douban_id, \
                  identity_status, primary_category, sub_category, category_source, category_locked, \
                  classification_state, review_status, asset_status, best_quality, season_count, episode_count, \
                  is_favorite, is_played, playback_position_ticks, first_seen_at, last_seen_at, created_at, updated_at) \
                 VALUES ($1, $2, $3, $3, $3, $4, '', '', '', '[]'::jsonb, '[]'::jsonb, $5, $6, $7, $8, \
                         $9, $10, '', 'auto', FALSE, 'normal', 'confirmed', 'intent', '', 0, 0, \
                         $11, FALSE, 0, NOW(), NOW(), NOW(), NOW())",
            )
            .bind(new_wid)
            .bind(&item.media_type)
            .bind(&item.title)
            .bind(item.year)
            .bind(&meta)
            .bind(&item.tmdb_id)
            .bind(&item.imdb_id)
            .bind(&item.douban_id)
            .bind(identity_status)
            .bind(pcat)
            .bind(add_to_watchlist)
            .execute(&mut *tx)
            .await
            .map_err(|e| VlError::Db(format!("创建导入意向作品失败: {e}")))?;
            created += 1;
            new_wid
        };

        let intake_key = if !item.tmdb_id.is_empty() {
            format!("tmdb:{}", item.tmdb_id)
        } else if !item.imdb_id.is_empty() {
            format!("imdb:{}", item.imdb_id)
        } else if !item.douban_id.is_empty() {
            format!("douban:{}", item.douban_id)
        } else {
            format!("title:{}:{}", item.title, item.year.unwrap_or(0))
        };
        let _ = sqlx::query(
            "INSERT INTO intake_records (work_id, intake_kind, intake_key, label, created_at) \
             VALUES ($1, $2, $3, $4, NOW()) ON CONFLICT DO NOTHING",
        )
        .bind(wid)
        .bind(intake_kind)
        .bind(&intake_key)
        .bind(intake_label)
        .execute(&mut *tx)
        .await;

        if let Some(cid) = target_col_id {
            let inserted = sqlx::query(
                "INSERT INTO collection_items (collection_id, work_id, sort_order, created_at) \
                 VALUES ($1, $2, $3, NOW()) ON CONFLICT DO NOTHING",
            )
            .bind(cid)
            .bind(wid)
            .bind(next_sort_order)
            .execute(&mut *tx)
            .await
            .map(|r| r.rows_affected())
            .unwrap_or(0);
            if inserted > 0 {
                added_to_collection += 1;
                next_sort_order += 1;
            }
        }
        work_ids.push(wid.to_string());
    }

    tx.commit()
        .await
        .map_err(|e| VlError::Db(format!("提交片单导入事务失败: {e}")))?;
    st.cache.invalidate_all();

    Ok(json!({
        "ok": true,
        "total": items.len(),
        "matched": matched,
        "created": created,
        "added_to_collection": added_to_collection,
        "collection_id": target_col_id.map(|c| c.to_string()),
        "collection_name": target_col_name,
        "work_ids": work_ids,
    }))
}

/// `POST /api/v1/intake/import-text`：解析多行文本片单并批量收录至影视库与目标片单（AV 域严禁外部影视导入）。
async fn intake_import_text(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<TextImportBody>,
) -> VlResult<Json<Value>> {
    let user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let scope = parse_space(body.space.as_deref(), body.adult_mode.as_deref());
    if matches!(scope, SpaceScope::Av) {
        return Err(VlError::Forbidden(
            "AV 独立空间禁止导入外部影视文本片单".into(),
        ));
    }
    let parsed = parse_text_intake_lines(&body.text, &body.default_media_type);
    if parsed.is_empty() {
        return Ok(Json(json!({
            "ok": false,
            "error": "未解析出有效片名，请每行一条（如：银翼杀手2049 2017）",
            "total": 0,
        })));
    }
    let label = if body.intake_label.trim().is_empty() {
        "文本片单导入"
    } else {
        body.intake_label.trim()
    };
    let res = batch_intake_items_impl(
        &st,
        &user,
        &parsed,
        "text_list",
        label,
        &body.collection_name,
        body.collection_id.as_deref(),
        body.add_to_watchlist,
    )
    .await?;
    Ok(Json(res))
}

/// `POST /api/v1/intake/import-url`：抓取豆瓣 / IMDb / Trakt 白名单片单链接并批量收录（带 SSRF 域白名单与 5MB 上限防护）。
async fn intake_import_url(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<UrlImportBody>,
) -> VlResult<Json<Value>> {
    let user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let scope = parse_space(body.space.as_deref(), body.adult_mode.as_deref());
    if matches!(scope, SpaceScope::Av) {
        return Err(VlError::Forbidden(
            "AV 独立空间禁止导入外部影视片单链接".into(),
        ));
    }
    let raw_url = body.url.trim();
    if raw_url.is_empty() {
        return Ok(Json(json!({
            "ok": false,
            "error": "请输入有效的片单链接（支持豆瓣/IMDb/Trakt）",
            "total": 0,
        })));
    }

    // 豆瓣个人主页自动转公开 RSS
    let mut fetch_url = raw_url.to_string();
    let low_u = fetch_url.to_ascii_lowercase();
    if let Some(pos) = low_u.find("douban.com/people/") {
        if !low_u.contains("/feed/") {
            let after = &fetch_url[pos + "douban.com/people/".len()..];
            let uid: String = after
                .chars()
                .take_while(|c| !matches!(c, '/' | '?' | '#'))
                .collect();
            if !uid.is_empty() {
                fetch_url = format!("https://www.douban.com/feed/people/{uid}/interests");
            }
        }
    }

    // SSRF 防护：仅允许公网白名单域名（douban.com / imdb.com / trakt.tv）
    let parsed_url = reqwest::Url::parse(&fetch_url)
        .map_err(|_| VlError::BadRequest("链接格式无效".into()))?;
    if !matches!(parsed_url.scheme(), "http" | "https") {
        return Err(VlError::BadRequest("仅支持 http/https 链接".into()));
    }
    let host = parsed_url.host_str().unwrap_or("").to_ascii_lowercase();
    let allowed = ["douban.com", "imdb.com", "trakt.tv"]
        .iter()
        .any(|d| host == *d || host.ends_with(&format!(".{d}")));
    if !allowed {
        return Ok(Json(json!({
            "ok": false,
            "error": "仅允许导入豆瓣（douban.com）、IMDb（imdb.com）或 Trakt（trakt.tv）片单链接",
            "total": 0,
        })));
    }

    // 短事务铁律：外呼网络放在数据库事务外，支持代理访问公网，限制响应 5MB
    let client = reqwest::Client::builder()
        .timeout(std::time::Duration::from_secs(20))
        .user_agent("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
        .build()
        .map_err(|e| VlError::Internal(format!("构造抓取客户端失败: {e}")))?;
    let resp = match client
        .get(&fetch_url)
        .header("Accept-Language", "zh-CN,zh;q=0.9,en;q=0.8")
        .send()
        .await
    {
        Ok(r) => r,
        Err(e) => {
            return Ok(Json(json!({
                "ok": false,
                "error": format!("抓取链接失败：{}", redact_query_secrets(&e.to_string())),
                "total": 0,
            })));
        }
    };
    if !resp.status().is_success() {
        return Ok(Json(json!({
            "ok": false,
            "error": format!("目标站点返回 HTTP {}", resp.status().as_u16()),
            "total": 0,
        })));
    }
    let bytes = match resp.bytes().await {
        Ok(b) if b.len() <= 5 * 1024 * 1024 => b,
        Ok(_) => {
            return Ok(Json(json!({
                "ok": false,
                "error": "响应体超过 5MB 上限，已中止解析",
                "total": 0,
            })));
        }
        Err(e) => {
            return Ok(Json(json!({
                "ok": false,
                "error": format!("读取响应失败：{}", redact_query_secrets(&e.to_string())),
                "total": 0,
            })));
        }
    };

    let html_body = String::from_utf8_lossy(&bytes);
    let (page_title, parsed_items) = parse_external_list_html(&html_body);
    if parsed_items.is_empty() {
        return Ok(Json(json!({
            "ok": false,
            "error": "未从该链接解析出影片条目（可能需登录或站点反爬限制，建议改用文本导入）",
            "title": page_title,
            "total": 0,
        })));
    }
    let col_name = if !body.collection_name.trim().is_empty() {
        body.collection_name.trim().to_string()
    } else if !page_title.is_empty() {
        page_title
    } else {
        "链接导入片单".into()
    };
    let label = format!("片单链接：{col_name}");
    let res = batch_intake_items_impl(
        &st,
        &user,
        &parsed_items,
        "list_url",
        &label,
        &col_name,
        body.collection_id.as_deref(),
        body.add_to_watchlist,
    )
    .await?;
    Ok(Json(res))
}
