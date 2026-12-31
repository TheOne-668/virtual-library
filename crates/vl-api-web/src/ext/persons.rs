use std::collections::{HashMap, HashSet};
use std::net::SocketAddr;

use axum::extract::{ConnectInfo, Extension, Path, Query, State};
use axum::http::{header, HeaderMap, HeaderValue, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::routing::{delete, get, post};
use axum::{Json, Router};
use chrono::Utc;
use serde::Deserialize;
use serde_json::{json, Value};
use sqlx::QueryBuilder;
use uuid::Uuid;
use vl_core::security::md5_hex;
use vl_core::{SpaceScope, VlError, VlResult};
use vl_db::repo::app_state::{get_state, set_state};
use vl_domain::work_image_url;

use crate::core_routes::{
    derive_watch_status, display_av_category, favorite_intent_of, work_provider_playable_info,
};
use crate::WebState;

use super::common::{
    enforce_space_access, personal_state_key, push_space_filter, require_auth, stable_id_hex,
    url_encode, RequestAuth,
};

pub fn router() -> Router<WebState> {
    Router::new()
        .route("/api/v1/persons/avatar", get(get_person_avatar))
        .route("/api/v1/persons/av-avatar", get(get_av_person_avatar))
        .route("/api/v1/persons/search", get(search_persons))
        .route(
            "/api/v1/persons/favorites",
            get(list_favorite_persons).post(add_favorite_person),
        )
        .route("/api/v1/persons/favorites/:name", delete(delete_favorite_person))
        .route("/api/v1/persons/works", get(person_all_works))
        .route("/api/v1/persons/works/want", post(person_work_want))
        .route("/api/v1/persons/avdb-image", get(avdb_cover_proxy_route))
        .route("/api/v1/persons/provider-image", get(av_provider_cover_proxy_route))
}

#[derive(Debug, Deserialize, Default)]
pub struct AvatarQuery {
    pub path: Option<String>,
}

#[derive(Debug, Deserialize, Default)]
pub struct AvAvatarQuery {
    pub name: Option<String>,
}

#[derive(Debug, Deserialize, Default)]
pub struct PersonSearchQuery {
    pub q: Option<String>,
    pub adult_mode: Option<String>,
}

#[derive(Debug, Deserialize, Default)]
pub struct FavPersonsQuery {
    pub adult_mode: Option<String>,
    pub scope: Option<String>,
}

#[derive(Debug, Deserialize)]
pub struct FavoritePersonReq {
    pub name: String,
    #[serde(default)]
    pub scope: String,
    #[serde(default = "default_actor_role")]
    pub role: String,
    #[serde(default)]
    pub note: String,
    pub tmdb_person_id: Option<i64>,
    #[serde(default)]
    pub avatar_path: String,
    #[serde(default)]
    pub known_for: Vec<String>,
}

fn default_actor_role() -> String {
    "演员".into()
}

#[derive(Debug, Deserialize, Default)]
pub struct DeleteFavQuery {
    pub scope: Option<String>,
}

#[derive(Debug, Deserialize, Default)]
pub struct PersonWorksQuery {
    pub name: Option<String>,
    pub adult_mode: Option<String>,
}

#[derive(Debug, Deserialize)]
pub struct PersonWorkWantReq {
    pub name: String,
    pub tmdb_id: String,
    #[serde(default = "default_movie")]
    pub media_type: String,
    pub title: String,
    pub year: Option<i32>,
    #[serde(default)]
    pub poster_path: String,
    #[serde(default)]
    pub adult: bool,
    #[serde(default)]
    pub scope: String,
    #[serde(default = "default_true")]
    pub value: bool,
}

fn default_movie() -> String {
    "movie".into()
}
fn default_true() -> bool {
    true
}

#[derive(Debug, Deserialize, Default)]
pub struct AvdbImageQuery {
    pub url: Option<String>,
    pub number: Option<String>,
}

#[derive(Debug, Deserialize, Default)]
pub struct ProviderImageQuery {
    pub source_id: Option<String>,
    pub item_id: Option<String>,
}

#[derive(sqlx::FromRow)]
struct PersonWorkRow {
    work_id: Uuid,
    canonical_title: String,
    media_type: String,
    year: Option<i32>,
    rating: Option<f64>,
    personal_rating: Option<f64>,
    overview: String,
    tmdb_id: String,
    primary_category: String,
    classification_state: Option<String>,
    review_status: Option<String>,
    asset_status: String,
    is_favorite: bool,
    is_played: bool,
    playback_position_ticks: Option<i64>,
    rewatch_worthy: Option<bool>,
    rewatch_count: Option<i32>,
    is_pinned: Option<bool>,
    meta_json: Value,
    av_canonical_code: Option<String>,
    av_actresses: Option<Value>,
    av_creator_group: Option<String>,
    av_studio: Option<String>,
    av_release_date: Option<String>,
    av_primary_category: Option<String>,
    av_has_zh_sub: Option<bool>,
    av_is_playable: Option<bool>,
}

fn person_fav_scope(p: &Value) -> &'static str {
    match p
        .get("scope")
        .and_then(Value::as_str)
        .unwrap_or("regular")
        .trim()
        .to_ascii_lowercase()
        .as_str()
    {
        "midnight" | "only" => "midnight",
        "av" => "av",
        _ => "regular",
    }
}

fn is_valid_tmdb_avatar_path(p: &str) -> bool {
    let Some(rest) = p.strip_prefix('/') else {
        return false;
    };
    if rest.contains('/') || rest.contains('\\') || rest.contains("..") {
        return false;
    }
    let low = rest.to_ascii_lowercase();
    let ok_ext = [".jpg", ".jpeg", ".png", ".webp"].iter().any(|e| low.ends_with(e));
    ok_ext
        && rest
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '_' | '.' | '-'))
}

async fn load_favorite_persons(pool: &sqlx::PgPool, auth: &RequestAuth) -> VlResult<Vec<Value>> {
    let key = personal_state_key(auth, "favorite_persons");
    let val = get_state(pool, &key).await?;
    Ok(val
        .as_ref()
        .and_then(|v| v.get("items"))
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default())
}

async fn save_favorite_persons(pool: &sqlx::PgPool, auth: &RequestAuth, items: &[Value]) -> VlResult<()> {
    let key = personal_state_key(auth, "favorite_persons");
    set_state(pool, &key, &json!({ "items": items })).await
}

async fn load_person_works_in_space(
    pool: &sqlx::PgPool,
    space: SpaceScope,
    kids_policy: Option<&Value>,
) -> VlResult<Vec<PersonWorkRow>> {
    let mut qb = QueryBuilder::new(
        "SELECT w.work_id, w.canonical_title, w.media_type, w.year, w.rating, w.personal_rating, \
                COALESCE(w.overview, '') AS overview, COALESCE(w.tmdb_id, '') AS tmdb_id, \
                COALESCE(w.primary_category, '') AS primary_category, \
                w.classification_state, w.review_status, \
                COALESCE(w.asset_status, 'owned') AS asset_status, \
                w.is_favorite, w.is_played, w.playback_position_ticks, \
                w.rewatch_worthy, w.rewatch_count, w.is_pinned, \
                COALESCE(w.meta_json, '{}'::jsonb) AS meta_json, \
                am.canonical_code AS av_canonical_code, \
                am.actresses AS av_actresses, am.creator_group AS av_creator_group, \
                am.studio AS av_studio, am.release_date AS av_release_date, \
                am.primary_av_category AS av_primary_category, \
                am.has_zh_sub AS av_has_zh_sub, am.is_playable AS av_is_playable \
         FROM works w LEFT JOIN av_work_meta am ON am.work_id = w.work_id WHERE 1=1",
    );
    push_space_filter(&mut qb, space);
    if let Some(kp) = kids_policy {
        vl_db::models::push_kids_work_filter(&mut qb, kp);
    }
    qb.build_query_as()
        .fetch_all(pool)
        .await
        .map_err(|e| VlError::Db(format!("查询人物关联作品失败: {e}")))
}

async fn load_all_non_av_alive_works(
    pool: &sqlx::PgPool,
    kids_policy: Option<&Value>,
) -> VlResult<Vec<PersonWorkRow>> {
    let mut qb = QueryBuilder::new(
        "SELECT w.work_id, w.canonical_title, w.media_type, w.year, w.rating, w.personal_rating, \
                COALESCE(w.overview, '') AS overview, COALESCE(w.tmdb_id, '') AS tmdb_id, \
                COALESCE(w.primary_category, '') AS primary_category, \
                w.classification_state, w.review_status, \
                COALESCE(w.asset_status, 'owned') AS asset_status, \
                w.is_favorite, w.is_played, w.playback_position_ticks, \
                w.rewatch_worthy, w.rewatch_count, w.is_pinned, \
                COALESCE(w.meta_json, '{}'::jsonb) AS meta_json, \
                NULL::text AS av_canonical_code, \
                NULL::jsonb AS av_actresses, NULL::text AS av_creator_group, \
                NULL::text AS av_studio, NULL::text AS av_release_date, \
                NULL::text AS av_primary_category, \
                NULL::boolean AS av_has_zh_sub, NULL::boolean AS av_is_playable \
         FROM works w \
         WHERE w.merged_into_work_id IS NULL \
           AND COALESCE(w.classification_state, 'normal') <> 'av' \
           AND COALESCE(w.primary_category, '') <> 'AV' \
           AND NOT EXISTS (SELECT 1 FROM tombstones t WHERE t.work_id = w.work_id AND t.active = TRUE AND t.scope = 'work')",
    );
    if let Some(kp) = kids_policy {
        vl_db::models::push_kids_work_filter(&mut qb, kp);
    }
    qb.build_query_as()
        .fetch_all(pool)
        .await
        .map_err(|e| VlError::Db(format!("查询影视作品失败: {e}")))
}

fn work_matches_person(w: &PersonWorkRow, name_low: &str, space: SpaceScope, exact: bool) -> bool {
    let cmp = |cand: &str| {
        let cl = cand.trim().to_ascii_lowercase();
        if cl.is_empty() {
            false
        } else if exact {
            cl == name_low
        } else {
            cl.contains(name_low)
        }
    };

    if let Some(ppl) = w.meta_json.get("people").and_then(Value::as_array) {
        for p in ppl {
            if let Some(nm) = p.get("Name").and_then(Value::as_str) {
                if cmp(nm) {
                    return true;
                }
            }
        }
    }

    if matches!(space, SpaceScope::Av) {
        if let Some(acts) = w.av_actresses.as_ref().and_then(Value::as_array) {
            for a in acts {
                if let Some(nm) = a.as_str() {
                    if cmp(nm) {
                        return true;
                    }
                }
            }
        }
        if let Some(ref cg) = w.av_creator_group {
            if cmp(cg) {
                return true;
            }
        }
        if let Some(av_ppl) = w.meta_json.get("av_people").and_then(Value::as_array) {
            for p in av_ppl {
                if let Some(nm) = p.get("name").and_then(Value::as_str) {
                    if cmp(nm) {
                        return true;
                    }
                }
            }
        }
    }
    false
}

async fn get_person_avatar(State(st): State<WebState>, Query(q): Query<AvatarQuery>) -> Response {
    let p = q.path.as_deref().unwrap_or("").trim();
    if !is_valid_tmdb_avatar_path(p) {
        return VlError::BadRequest("invalid avatar path".into()).into_response();
    }
    let fp_md5 = st.cfg.poster_dir.join(format!("person_{}.jpg", md5_hex(p.as_bytes())));
    let fp_sha = st.cfg.poster_dir.join(format!("person_{}.jpg", stable_id_hex(p)));
    for fp in [&fp_md5, &fp_sha] {
        if let Ok(bytes) = tokio::fs::read(fp).await {
            if bytes.len() > 200 {
                let mut resp = (StatusCode::OK, bytes).into_response();
                resp.headers_mut().insert(header::CONTENT_TYPE, HeaderValue::from_static("image/jpeg"));
                resp.headers_mut().insert(header::CACHE_CONTROL, HeaderValue::from_static("public, max-age=2592000"));
                return resp;
            }
        }
    }
    if let Ok(cli) = reqwest::Client::builder()
        .timeout(std::time::Duration::from_secs(15))
        .build()
    {
        let url = format!("https://image.tmdb.org/t/p/w185{p}");
        if let Ok(r) = cli.get(&url).send().await {
            if r.status().is_success() {
                let ctype = r
                    .headers()
                    .get("content-type")
                    .and_then(|v| v.to_str().ok())
                    .unwrap_or("image/jpeg")
                    .to_string();
                if let Ok(bytes) = r.bytes().await {
                    if bytes.len() > 200 && bytes.len() <= 5 * 1024 * 1024 {
                        let _ = tokio::fs::create_dir_all(&st.cfg.poster_dir).await;
                        let _ = tokio::fs::write(&fp_md5, &bytes).await;
                        let mut resp = (StatusCode::OK, bytes.to_vec()).into_response();
                        if let Ok(hv) = HeaderValue::from_str(&ctype) {
                            resp.headers_mut().insert(header::CONTENT_TYPE, hv);
                        } else {
                            resp.headers_mut().insert(header::CONTENT_TYPE, HeaderValue::from_static("image/jpeg"));
                        }
                        resp.headers_mut().insert(header::CACHE_CONTROL, HeaderValue::from_static("public, max-age=2592000"));
                        return resp;
                    }
                }
            }
        }
    }
    VlError::NotFound("avatar not found".into()).into_response()
}

async fn get_av_person_avatar(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Query(q): Query<AvAvatarQuery>,
) -> Response {
    let auth = match require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await {
        Ok(a) => a,
        Err(e) => return e.into_response(),
    };
    if let Err(e) = enforce_space_access(&auth, SpaceScope::Av) {
        return e.into_response();
    }
    let nm = q.name.as_deref().unwrap_or("").trim();
    if nm.is_empty() || nm.chars().count() > 64 {
        return VlError::BadRequest("invalid actor name".into()).into_response();
    }
    let av_dir = st.cfg.poster_dir.join("av");
    let low = nm.to_lowercase();
    let fp_md5 = av_dir.join(format!("person_{}.jpg", md5_hex(low.as_bytes())));
    let fp_sha = av_dir.join(format!("person_{}.jpg", stable_id_hex(&low)));
    for fp in [&fp_md5, &fp_sha] {
        if let Ok(bytes) = tokio::fs::read(fp).await {
            if bytes.len() > 200 {
                let mut resp = (StatusCode::OK, bytes).into_response();
                resp.headers_mut().insert(header::CONTENT_TYPE, HeaderValue::from_static("image/jpeg"));
                resp.headers_mut().insert(header::CACHE_CONTROL, HeaderValue::from_static("private, max-age=604800"));
                return resp;
            }
        }
    }
    // 回源本机 AVDB Gfriends 头像代理并持久化缓存
    if let Ok(Some(mut sess)) = crate::core_routes::ops::open_avdb_session(&st).await {
        if let Ok(payload) = sess
            .request_json(
                reqwest::Method::GET,
                "/api/v1/actors/gfriends/images",
                &[("name", nm.to_string())],
                None,
            )
            .await
        {
            let data_node = payload.get("data").unwrap_or(&payload);
            let arr: Vec<Value> = if let Some(a) = data_node.as_array() {
                a.clone()
            } else {
                ["items", "images", "results"]
                    .iter()
                    .find_map(|k| data_node.get(*k).and_then(Value::as_array).cloned())
                    .unwrap_or_default()
            };
            for im in arr.iter().take(3) {
                let u = im
                    .get("proxy_url")
                    .or_else(|| im.get("url"))
                    .or_else(|| im.get("image_url"))
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .trim();
                if u.is_empty() {
                    continue;
                }
                let got = if u.starts_with('/') {
                    sess.fetch_binary(u, &[]).await
                } else {
                    sess.fetch_binary("/api/v1/actors/gfriends/image-proxy", &[("url", u.to_string())])
                        .await
                };
                if let Some((bytes, ctype)) = got {
                    let _ = tokio::fs::create_dir_all(&av_dir).await;
                    let _ = tokio::fs::write(&fp_md5, &bytes).await;
                    let mut resp = (StatusCode::OK, bytes).into_response();
                    if let Ok(hv) = HeaderValue::from_str(&ctype) {
                        resp.headers_mut().insert(header::CONTENT_TYPE, hv);
                    } else {
                        resp.headers_mut().insert(header::CONTENT_TYPE, HeaderValue::from_static("image/jpeg"));
                    }
                    resp.headers_mut().insert(header::CACHE_CONTROL, HeaderValue::from_static("private, max-age=604800"));
                    return resp;
                }
            }
        }
    }
    // AVDB 无图时自动回退该女优在本地 AV 库内最高分代表作海报，防止收藏页破图
    let fallback_wids: Vec<(Uuid,)> = sqlx::query_as(
        "SELECT w.work_id \
         FROM works w \
         JOIN av_work_meta m ON m.work_id = w.work_id \
         WHERE COALESCE(w.classification_state, 'normal') = 'av' \
           AND w.merged_into_work_id IS NULL \
           AND NOT EXISTS (SELECT 1 FROM tombstones t WHERE t.work_id = w.work_id AND t.active = TRUE AND t.scope = 'work') \
           AND (EXISTS (SELECT 1 FROM jsonb_array_elements_text(COALESCE(m.actresses, '[]'::jsonb)) a WHERE lower(a) = $1) \
                OR lower(COALESCE(w.canonical_title, '')) LIKE $2) \
         ORDER BY COALESCE(w.rating, 0) DESC, COALESCE(w.year, 0) DESC \
         LIMIT 6",
    )
    .bind(&low)
    .bind(format!("%{low}%"))
    .fetch_all(&st.pool)
    .await
    .unwrap_or_default();
    for (wid,) in fallback_wids {
        for cand in [
            av_dir.join(format!("{}_primary_avp23.jpg", wid)),
            av_dir.join(format!("{}_primary.jpg", wid)),
            av_dir.join(format!("{}_primary.jpg", wid.simple())),
            av_dir.join(format!("{}_backdrop.jpg", wid)),
        ] {
            if let Ok(bytes) = tokio::fs::read(&cand).await {
                if bytes.len() > 200 {
                    let mut resp = (StatusCode::OK, bytes).into_response();
                    resp.headers_mut().insert(header::CONTENT_TYPE, HeaderValue::from_static("image/jpeg"));
                    resp.headers_mut().insert(header::CACHE_CONTROL, HeaderValue::from_static("private, max-age=3600"));
                    return resp;
                }
            }
        }
    }
    VlError::NotFound("avatar not found".into()).into_response()
}

async fn search_persons(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Query(q): Query<PersonSearchQuery>,
) -> VlResult<Json<Value>> {
    let auth = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let kw = q.q.as_deref().unwrap_or("").trim();
    let scope = SpaceScope::from_web_mode_fail_closed(q.adult_mode.as_deref());
    enforce_space_access(&auth, scope)?;
    if kw.is_empty() {
        return Ok(Json(json!({ "query": "", "items": [] })));
    }
    let kw_low = kw.to_lowercase();

    let favs = load_favorite_persons(&st.pool, &auth).await?;
    let fav_names: HashSet<String> = favs
        .iter()
        .filter(|p| person_fav_scope(p) == scope.as_str())
        .filter_map(|p| p.get("name").and_then(Value::as_str).map(|s| s.trim().to_lowercase()))
        .collect();

    let kids_policy = auth.user.is_kids.then_some(&auth.user.kids_policy);
    let works = load_person_works_in_space(&st.pool, scope, kids_policy).await?;

    // AV 域不查 TMDB，仅从本地 AV 账本检索
    if matches!(scope, SpaceScope::Av) {
        let mut grouped: HashMap<String, (String, &'static str, Vec<&PersonWorkRow>)> = HashMap::new();
        for w in &works {
            if let Some(acts) = w.av_actresses.as_ref().and_then(Value::as_array) {
                for a in acts {
                    if let Some(anm) = a.as_str().map(str::trim) {
                        if !anm.is_empty() && anm.to_lowercase().contains(&kw_low) {
                            grouped
                                .entry(anm.to_lowercase())
                                .or_insert_with(|| (anm.to_string(), "女优", Vec::new()))
                                .2
                                .push(w);
                        }
                    }
                }
            }
            if let Some(ref cg) = w.av_creator_group {
                let cgm = cg.trim();
                if !cgm.is_empty() && cgm.to_lowercase().contains(&kw_low) {
                    grouped
                        .entry(cgm.to_lowercase())
                        .or_insert_with(|| (cgm.to_string(), "主播/创作者", Vec::new()))
                        .2
                        .push(w);
                }
            }
            if let Some(ppl) = w.meta_json.get("people").and_then(Value::as_array) {
                for p in ppl {
                    if let Some(pnm) = p.get("Name").and_then(Value::as_str).map(str::trim) {
                        if !pnm.is_empty() && pnm.to_lowercase().contains(&kw_low) {
                            grouped
                                .entry(pnm.to_lowercase())
                                .or_insert_with(|| (pnm.to_string(), "女优", Vec::new()))
                                .2
                                .push(w);
                        }
                    }
                }
            }
        }
        let mut entries: Vec<(String, &'static str, Vec<&PersonWorkRow>)> = grouped.into_values().collect();
        entries.sort_by(|a, b| {
            let a_exact = if a.0.to_lowercase() == kw_low { 0 } else { 1 };
            let b_exact = if b.0.to_lowercase() == kw_low { 0 } else { 1 };
            a_exact.cmp(&b_exact).then_with(|| b.2.len().cmp(&a.2.len()))
        });
        let items: Vec<Value> = entries
            .into_iter()
            .take(10)
            .map(|(nm, role_lbl, wlist)| {
                let samples: Vec<String> = wlist.iter().take(4).map(|w| w.canonical_title.clone()).collect();
                let ava = wlist
                    .first()
                    .map(|w| work_image_url(scope, &w.work_id.simple().to_string(), "Primary", Some("raw=1")))
                    .unwrap_or_default();
                json!({
                    "tmdb_person_id": Value::Null,
                    "name": nm,
                    "original_name": "",
                    "role": role_lbl,
                    "avatar_path": "",
                    "avatar_url": ava,
                    "known_for": samples,
                    "local_work_count": wlist.len(),
                    "local_samples": samples,
                    "popularity": 0,
                    "already_fav": fav_names.contains(&nm.to_lowercase()),
                    "source": "av_local",
                })
            })
            .collect();
        return Ok(Json(json!({ "query": kw, "items": items })));
    }

    // 常规 / 午夜：先查 TMDB /search/person，再合并本地独有演职员
    let local_hits = |name_list: &[String]| -> (usize, Vec<String>) {
        let lows: Vec<String> = name_list
            .iter()
            .map(|s| s.trim().to_lowercase())
            .filter(|s| !s.is_empty())
            .collect();
        if lows.is_empty() {
            return (0, Vec::new());
        }
        let mut matched: Vec<&PersonWorkRow> = works
            .iter()
            .filter(|w| {
                w.meta_json
                    .get("people")
                    .and_then(Value::as_array)
                    .map(|ppl| {
                        ppl.iter().any(|x| {
                            x.get("Name")
                                .and_then(Value::as_str)
                                .map(|nm| {
                                    let nl = nm.trim().to_lowercase();
                                    lows.iter().any(|q| nl == *q || nl.contains(q.as_str()))
                                })
                                .unwrap_or(false)
                        })
                    })
                    .unwrap_or(false)
            })
            .collect();
        matched.sort_by(|a, b| {
            b.rating
                .unwrap_or(0.0)
                .total_cmp(&a.rating.unwrap_or(0.0))
                .then_with(|| b.year.unwrap_or(0).cmp(&a.year.unwrap_or(0)))
        });
        let samples = matched.iter().take(4).map(|w| w.canonical_title.clone()).collect();
        (matched.len(), samples)
    };

    let mut items: Vec<Value> = Vec::new();
    let mut seen_names: HashSet<String> = HashSet::new();

    let tmdb_key_opt = if auth.user.is_kids {
        None
    } else {
        crate::core_routes::works::resolve_tmdb_api_key(&st).await
    };
    if let Some(api_key) = tmdb_key_opt {
        if let Ok(cli) = reqwest::Client::builder()
            .timeout(std::time::Duration::from_secs(12))
            .build()
        {
            if let Ok(resp) = cli
                .get("https://api.themoviedb.org/3/search/person")
                .query(&[
                    ("api_key", api_key.as_str()),
                    ("query", kw),
                    ("language", "zh-CN"),
                    ("include_adult", "true"),
                ])
                .send()
                .await
            {
                if resp.status().is_success() {
                    if let Ok(data) = resp.json::<Value>().await {
                        for p in data
                            .get("results")
                            .and_then(Value::as_array)
                            .into_iter()
                            .flatten()
                            .take(10)
                        {
                            let nm = p.get("name").and_then(Value::as_str).unwrap_or("").trim();
                            if nm.is_empty() {
                                continue;
                            }
                            let orig = p
                                .get("original_name")
                                .and_then(Value::as_str)
                                .unwrap_or("")
                                .trim();
                            let prof = p
                                .get("profile_path")
                                .and_then(Value::as_str)
                                .unwrap_or("")
                                .trim();
                            let role = match p
                                .get("known_for_department")
                                .and_then(Value::as_str)
                                .unwrap_or("")
                            {
                                "Directing" => "导演",
                                "Writing" => "编剧",
                                "Production" => "制片人",
                                _ => "演员",
                            };
                            let mut kf = Vec::new();
                            for k in p
                                .get("known_for")
                                .and_then(Value::as_array)
                                .into_iter()
                                .flatten()
                                .take(4)
                            {
                                let t = k
                                    .get("title")
                                    .or_else(|| k.get("name"))
                                    .and_then(Value::as_str)
                                    .unwrap_or("")
                                    .trim();
                                let yr: String = k
                                    .get("release_date")
                                    .or_else(|| k.get("first_air_date"))
                                    .and_then(Value::as_str)
                                    .unwrap_or("")
                                    .chars()
                                    .take(4)
                                    .collect();
                                if !t.is_empty() {
                                    if yr.is_empty() {
                                        kf.push(t.to_string());
                                    } else {
                                        kf.push(format!("{t}({yr})"));
                                    }
                                }
                            }
                            let mut hit_keys = vec![nm.to_string(), orig.to_string()];
                            if nm.to_lowercase().contains(&kw_low)
                                || orig.to_lowercase().contains(&kw_low)
                            {
                                hit_keys.push(kw.to_string());
                            }
                            let (lcnt, lsamples) = local_hits(&hit_keys);
                            seen_names.insert(nm.to_lowercase());
                            let pop = (p.get("popularity").and_then(Value::as_f64).unwrap_or(0.0)
                                * 10.0)
                                .round()
                                / 10.0;
                            items.push(json!({
                                "tmdb_person_id": p.get("id").cloned().unwrap_or(Value::Null),
                                "name": nm,
                                "original_name": if !orig.is_empty() && orig.to_lowercase() != nm.to_lowercase() { orig } else { "" },
                                "role": role,
                                "avatar_path": prof,
                                "avatar_url": if prof.is_empty() { String::new() } else { format!("/api/v1/persons/avatar?path={}", url_encode(prof)) },
                                "known_for": kf,
                                "local_work_count": lcnt,
                                "local_samples": lsamples,
                                "popularity": pop,
                                "already_fav": fav_names.contains(&nm.to_lowercase()),
                                "source": "tmdb",
                            }));
                        }
                    }
                }
            }
        }
    }

    // 补充本地演职员
    let mut local_people: HashMap<String, (String, Vec<&PersonWorkRow>)> = HashMap::new();
    for w in &works {
        if let Some(ppl) = w.meta_json.get("people").and_then(Value::as_array) {
            for p in ppl {
                if let Some(pnm) = p.get("Name").and_then(Value::as_str).map(str::trim) {
                    let pl = pnm.to_lowercase();
                    if !pnm.is_empty() && pl.contains(&kw_low) && !seen_names.contains(&pl) {
                        local_people
                            .entry(pl)
                            .or_insert_with(|| (pnm.to_string(), Vec::new()))
                            .1
                            .push(w);
                    }
                }
            }
        }
    }
    let mut loc_vec: Vec<(String, Vec<&PersonWorkRow>)> = local_people.into_values().collect();
    loc_vec.sort_by(|a, b| b.1.len().cmp(&a.1.len()));
    for (pnm, mut wlist) in loc_vec.into_iter().take(6) {
        wlist.sort_by(|a, b| {
            b.rating
                .unwrap_or(0.0)
                .total_cmp(&a.rating.unwrap_or(0.0))
                .then_with(|| b.year.unwrap_or(0).cmp(&a.year.unwrap_or(0)))
        });
        let kf: Vec<String> = wlist
            .iter()
            .take(4)
            .map(|w| match w.year {
                Some(y) => format!("{}({y})", w.canonical_title),
                None => w.canonical_title.clone(),
            })
            .collect();
        let samples: Vec<String> = wlist.iter().take(4).map(|w| w.canonical_title.clone()).collect();
        let ava = wlist
            .first()
            .map(|w| work_image_url(scope, &w.work_id.simple().to_string(), "Primary", Some("raw=1")))
            .unwrap_or_default();
        items.push(json!({
            "tmdb_person_id": Value::Null,
            "name": pnm,
            "original_name": "",
            "role": "演员",
            "avatar_path": "",
            "avatar_url": ava,
            "known_for": kf,
            "local_work_count": wlist.len(),
            "local_samples": samples,
            "popularity": 0,
            "already_fav": fav_names.contains(&pnm.to_lowercase()),
            "source": "local",
        }));
    }

    items.sort_by(|a, b| {
        let ae = if a
            .get("name")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_lowercase()
            == kw_low
        {
            0
        } else {
            1
        };
        let be = if b
            .get("name")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_lowercase()
            == kw_low
        {
            0
        } else {
            1
        };
        let ac = a.get("local_work_count").and_then(Value::as_u64).unwrap_or(0);
        let bc = b.get("local_work_count").and_then(Value::as_u64).unwrap_or(0);
        let ap = a.get("popularity").and_then(Value::as_f64).unwrap_or(0.0);
        let bp = b.get("popularity").and_then(Value::as_f64).unwrap_or(0.0);
        ae.cmp(&be)
            .then_with(|| bc.cmp(&ac))
            .then_with(|| bp.total_cmp(&ap))
    });
    items.truncate(10);

    Ok(Json(json!({ "query": kw, "items": items })))
}

async fn list_favorite_persons(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Query(q): Query<FavPersonsQuery>,
) -> VlResult<Json<Value>> {
    let auth = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let raw_mode = q.adult_mode.as_deref().filter(|s| !s.trim().is_empty()).or(q.scope.as_deref());
    let scope = SpaceScope::from_web_mode_fail_closed(raw_mode);
    enforce_space_access(&auth, scope)?;

    let favs = load_favorite_persons(&st.pool, &auth).await?;
    let scoped_favs: Vec<Value> = favs
        .into_iter()
        .filter(|p| person_fav_scope(p) == scope.as_str())
        .collect();
    let kids_policy = auth.user.is_kids.then_some(&auth.user.kids_policy);
    let works = load_person_works_in_space(&st.pool, scope, kids_policy).await?;

    let mut out = Vec::with_capacity(scoped_favs.len());
    for p in scoped_favs {
        let name = p.get("name").and_then(Value::as_str).unwrap_or("").trim();
        if name.is_empty() {
            continue;
        }
        let nl = name.to_ascii_lowercase();
        let mut matched: Vec<&PersonWorkRow> = works
            .iter()
            .filter(|w| work_matches_person(w, &nl, scope, true))
            .collect();
        if auth.user.is_kids && matched.is_empty() {
            continue;
        }
        matched.sort_by(|a, b| {
            b.rating
                .unwrap_or(0.0)
                .partial_cmp(&a.rating.unwrap_or(0.0))
                .unwrap_or(std::cmp::Ordering::Equal)
                .then_with(|| b.year.unwrap_or(0).cmp(&a.year.unwrap_or(0)))
        });

        let ap = p.get("avatar_path").and_then(Value::as_str).unwrap_or("").trim();
        let ava_url = if matches!(scope, SpaceScope::Av) {
            format!("/api/v1/persons/av-avatar?name={}", url_encode(name))
        } else if !ap.is_empty() {
            format!("/api/v1/persons/avatar?path={}", url_encode(ap))
        } else {
            matched
                .first()
                .map(|w| work_image_url(scope, &w.work_id.simple().to_string(), "Primary", Some("raw=1")))
                .unwrap_or_default()
        };

        let sample_titles: Vec<String> = matched.iter().take(4).map(|w| w.canonical_title.clone()).collect();
        out.push(json!({
            "person_id": p.get("person_id").and_then(Value::as_str).map(ToOwned::to_owned).unwrap_or_else(|| stable_id_hex(&format!("person:{name}"))),
            "tmdb_person_id": p.get("tmdb_person_id").cloned().unwrap_or(Value::Null),
            "name": name,
            "role": p.get("role").and_then(Value::as_str).unwrap_or("演员"),
            "note": p.get("note").and_then(Value::as_str).unwrap_or(""),
            "known_for": p.get("known_for").cloned().unwrap_or_else(|| json!([])),
            "created_at": p.get("created_at").and_then(Value::as_str).unwrap_or(""),
            "work_count": matched.len(),
            "tmdb_work_count": p.get("tmdb_work_count").cloned().unwrap_or(Value::Null),
            "sample_titles": sample_titles,
            "avatar_url": ava_url,
            "scope": person_fav_scope(&p),
        }));
    }

    Ok(Json(Value::Array(out)))
}

async fn add_favorite_person(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<FavoritePersonReq>,
) -> VlResult<Json<Value>> {
    let auth = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let name = body.name.trim();
    if name.is_empty() {
        return Err(VlError::BadRequest("请输入人物姓名".into()));
    }
    let scope = match body.scope.trim().to_ascii_lowercase().as_str() {
        "midnight" | "only" => SpaceScope::Midnight,
        "av" => SpaceScope::Av,
        _ => SpaceScope::Regular,
    };
    enforce_space_access(&auth, scope)?;

    let mut favs = load_favorite_persons(&st.pool, &auth).await?;
    let nl = name.to_ascii_lowercase();
    let kf: Vec<String> = body.known_for.into_iter().take(4).collect();

    if let Some(ex) = favs.iter_mut().find(|p| {
        p.get("name").and_then(Value::as_str).unwrap_or("").trim().to_ascii_lowercase() == nl
            && person_fav_scope(p) == scope.as_str()
    }) {
        if let Some(obj) = ex.as_object_mut() {
            if !body.role.trim().is_empty() {
                obj.insert("role".into(), json!(body.role.trim()));
            }
            if !body.note.trim().is_empty() {
                obj.insert("note".into(), json!(body.note.trim()));
            }
            if let Some(pid) = body.tmdb_person_id {
                obj.insert("tmdb_person_id".into(), json!(pid));
            }
            if !body.avatar_path.trim().is_empty() {
                obj.insert("avatar_path".into(), json!(body.avatar_path.trim()));
            }
            if !kf.is_empty() {
                obj.insert("known_for".into(), json!(kf));
            }
        }
    } else {
        favs.insert(
            0,
            json!({
                "person_id": stable_id_hex(&format!("person:{name}")),
                "tmdb_person_id": body.tmdb_person_id,
                "name": name,
                "role": if body.role.trim().is_empty() { "演员" } else { body.role.trim() },
                "note": body.note.trim(),
                "avatar_path": body.avatar_path.trim(),
                "known_for": kf,
                "created_at": Utc::now().to_rfc3339(),
                "scope": scope.as_str(),
            }),
        );
    }

    save_favorite_persons(&st.pool, &auth, &favs).await?;
    st.cache.invalidate_all();
    Ok(Json(json!({
        "ok": true,
        "name": name,
        "person_works_sync": "disabled_no_auto_add",
    })))
}

async fn delete_favorite_person(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(name): Path<String>,
    Query(q): Query<DeleteFavQuery>,
) -> VlResult<Json<Value>> {
    let auth = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let nl = name.trim().to_ascii_lowercase();
    let sc = q.scope.as_deref().unwrap_or("").trim().to_ascii_lowercase();
    if matches!(sc.as_str(), "regular" | "midnight" | "av") {
        let sp = SpaceScope::from_web_mode_fail_closed(Some(&sc));
        enforce_space_access(&auth, sp)?;
    }
    let favs = load_favorite_persons(&st.pool, &auth).await?;
    let next: Vec<Value> = favs
        .into_iter()
        .filter(|p| {
            let pnm = p.get("name").and_then(Value::as_str).unwrap_or("").trim().to_ascii_lowercase();
            if pnm != nl {
                return true;
            }
            if matches!(sc.as_str(), "regular" | "midnight" | "av") {
                person_fav_scope(p) != sc
            } else {
                false
            }
        })
        .collect();
    save_favorite_persons(&st.pool, &auth, &next).await?;
    st.cache.invalidate_all();
    Ok(Json(json!({ "ok": true })))
}

async fn person_all_works(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Query(q): Query<PersonWorksQuery>,
) -> VlResult<Json<Value>> {
    let auth = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let person_name = q.name.as_deref().unwrap_or("").trim();
    if person_name.is_empty() {
        return Err(VlError::BadRequest("请输入人物姓名".into()));
    }
    let scope = SpaceScope::from_web_mode_fail_closed(q.adult_mode.as_deref());
    enforce_space_access(&auth, scope)?;

    if matches!(scope, SpaceScope::Av) {
        return person_all_works_av(&st, person_name).await;
    }

    let favs = load_favorite_persons(&st.pool, &auth).await?;
    let nl = person_name.to_lowercase();
    let want_sc = scope.as_str();
    let fav_entry = favs
        .iter()
        .find(|p| {
            p.get("name")
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim()
                .to_lowercase()
                == nl
                && person_fav_scope(p) == want_sc
        })
        .or_else(|| {
            favs.iter().find(|p| {
                p.get("name")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .trim()
                    .to_lowercase()
                    == nl
            })
        });
    let fav_scope = fav_entry.map(person_fav_scope).unwrap_or(scope.as_str());
    let mut pid: Option<i64> = fav_entry
        .and_then(|p| p.get("tmdb_person_id"))
        .and_then(|v| v.as_i64().or_else(|| v.as_str().and_then(|s| s.parse().ok())));

    let kids_policy = auth.user.is_kids.then_some(&auth.user.kids_policy);
    let all_works = load_all_non_av_alive_works(&st.pool, kids_policy).await?;
    let mut by_tmdb: HashMap<(String, String), &PersonWorkRow> = HashMap::new();
    let mut local_matched: Vec<&PersonWorkRow> = Vec::new();
    for w in &all_works {
        let tid = w.tmdb_id.trim();
        if !tid.is_empty() {
            by_tmdb
                .entry((w.media_type.clone(), tid.to_string()))
                .or_insert(w);
        }
        if work_matches_person(w, &nl, scope, true) {
            local_matched.push(w);
        }
    }

    let mut tmdb_ok = false;
    let mut entries: Vec<(String, String, String, Vec<String>, Value)> = Vec::new();
    let tmdb_key_opt = if auth.user.is_kids {
        None
    } else {
        crate::core_routes::works::resolve_tmdb_api_key(&st).await
    };
    if let Some(api_key) = tmdb_key_opt {
        if let Ok(cli) = reqwest::Client::builder()
            .timeout(std::time::Duration::from_secs(20))
            .build()
        {
            if pid.is_none() {
                if let Ok(r) = cli
                    .get("https://api.themoviedb.org/3/search/person")
                    .query(&[
                        ("api_key", api_key.as_str()),
                        ("query", person_name),
                        ("language", "zh-CN"),
                        ("include_adult", "true"),
                    ])
                    .send()
                    .await
                {
                    if r.status().is_success() {
                        if let Ok(v) = r.json::<Value>().await {
                            let results = v.get("results").and_then(Value::as_array);
                            if let Some(arr) = results {
                                let picked = arr
                                    .iter()
                                    .find(|p| {
                                        p.get("name")
                                            .and_then(Value::as_str)
                                            .unwrap_or("")
                                            .trim()
                                            .to_lowercase()
                                            == nl
                                    })
                                    .or_else(|| arr.first());
                                pid = picked.and_then(|p| p.get("id")).and_then(Value::as_i64);
                            }
                        }
                    }
                }
            }
            if let Some(person_id) = pid {
                let url = format!("https://api.themoviedb.org/3/person/{person_id}/combined_credits");
                if let Ok(r) = cli
                    .get(&url)
                    .query(&[("api_key", api_key.as_str()), ("language", "zh-CN")])
                    .send()
                    .await
                {
                    if r.status().is_success() {
                        if let Ok(credits) = r.json::<Value>().await {
                            tmdb_ok = true;
                            let mut merged: HashMap<(String, String), (String, Vec<String>, Value)> =
                                HashMap::new();
                            for (sec, default_role) in [("cast", "演员"), ("crew", "主创")] {
                                for it in credits
                                    .get(sec)
                                    .and_then(Value::as_array)
                                    .into_iter()
                                    .flatten()
                                {
                                    let mt = it
                                        .get("media_type")
                                        .and_then(Value::as_str)
                                        .unwrap_or("");
                                    if mt != "movie" && mt != "tv" {
                                        continue;
                                    }
                                    let tid = match it.get("id") {
                                        Some(Value::Number(n)) => n.to_string(),
                                        Some(Value::String(s)) => s.trim().to_string(),
                                        _ => String::new(),
                                    };
                                    if tid.is_empty() {
                                        continue;
                                    }
                                    let title = it
                                        .get("title")
                                        .or_else(|| it.get("name"))
                                        .or_else(|| it.get("original_title"))
                                        .or_else(|| it.get("original_name"))
                                        .and_then(Value::as_str)
                                        .unwrap_or("")
                                        .trim()
                                        .to_string();
                                    if title.is_empty() {
                                        continue;
                                    }
                                    let role_lbl = if sec == "crew" {
                                        match it.get("job").and_then(Value::as_str).unwrap_or("") {
                                            "Director" => "导演",
                                            "Writer" | "Screenplay" => "编剧",
                                            "Producer" | "Executive Producer" => "制片人",
                                            _ => default_role,
                                        }
                                    } else {
                                        default_role
                                    };
                                    let e = merged
                                        .entry((mt.to_string(), tid))
                                        .or_insert_with(|| (title, Vec::new(), it.clone()));
                                    if !e.1.iter().any(|r| r == role_lbl) {
                                        e.1.push(role_lbl.to_string());
                                    }
                                }
                            }
                            entries = merged
                                .into_iter()
                                .map(|((mt, tid), (title, roles, item))| {
                                    (mt, tid, title, roles, item)
                                })
                                .collect();
                        }
                    }
                }
            }
        }
    }

    let is_mid_work = |w: &PersonWorkRow| -> bool {
        w.classification_state.as_deref() == Some("midnight") || w.primary_category == "午夜剧场"
    };
    let is_reg_work = |w: &PersonWorkRow| -> bool {
        !is_mid_work(w) && w.review_status.as_deref() != Some("pending")
    };
    let mode_keep = |w: Option<&PersonWorkRow>, adult_flag: bool| -> bool {
        if matches!(scope, SpaceScope::Regular) {
            if adult_flag {
                return false;
            }
            return w.map(is_reg_work).unwrap_or(true);
        }
        // Midnight
        if fav_scope == "midnight" {
            return true;
        }
        if adult_flag {
            return true;
        }
        w.map(is_mid_work).unwrap_or(false)
    };

    let pack_local_film = |w: &PersonWorkRow, roles: Vec<String>, adult_flag: bool, poster_path: String, fallback_overview: &str| -> Value {
        let ws = if is_mid_work(w) { SpaceScope::Midnight } else { SpaceScope::Regular };
        let (pp_ok, pp_cnt, pp_srcs) = work_provider_playable_info(&w.meta_json);
        let rt = w
            .meta_json
            .get("runtime_ticks")
            .and_then(|v| v.as_i64().or_else(|| v.as_f64().map(|f| f as i64)))
            .unwrap_or(0);
        let pos = w.playback_position_ticks.unwrap_or(0);
        let pct: Value = if w.is_played {
            json!(100.0)
        } else if rt > 0 && pos > 0 {
            json!(((pos as f64 * 100.0 / rt as f64).min(99.0) * 10.0).round() / 10.0)
        } else {
            json!(0.0)
        };
        let ws_val = derive_watch_status(w.is_played, pos, &w.meta_json, false, false);
        let watch_bucket = match ws_val {
            "watched" => "finished",
            "watching" => "watching",
            "want" => "queued",
            _ => "",
        };
        let ov_src = if !w.overview.is_empty() {
            w.overview.as_str()
        } else {
            fallback_overview
        };
        json!({
            "title": w.canonical_title,
            "year": w.year,
            "media_type": w.media_type,
            "tmdb_id": w.tmdb_id,
            "work_id": w.work_id.to_string(),
            "state": if w.asset_status == "owned" { "owned" } else { "intent" },
            "is_favorite": w.is_favorite,
            "favorite_intent": favorite_intent_of(w.is_favorite, &w.meta_json, ws),
            "watch_status": ws_val,
            "watch_bucket": watch_bucket,
            "is_played": w.is_played,
            "is_finished": w.is_played,
            "rating": w.rating,
            "personal_rating": w.personal_rating,
            "rewatch_worthy": w.rewatch_worthy.unwrap_or(false),
            "rewatch_count": w.rewatch_count.unwrap_or(0),
            "is_pinned": w.is_pinned.unwrap_or(false),
            "progress_pct": pct,
            "in_library": w.asset_status == "owned",
            "provider_playable": pp_ok,
            "provider_line_count": pp_cnt,
            "provider_sources": pp_srcs,
            "adult": adult_flag,
            "roles": roles,
            "overview": ov_src.chars().take(140).collect::<String>(),
            "poster_url": work_image_url(ws, &w.work_id.simple().to_string(), "Primary", Some("raw=1")),
            "poster_path": poster_path,
        })
    };

    let mut items: Vec<Value> = Vec::new();
    let mut seen_keys: HashSet<(String, String)> = HashSet::new();

    for (mt, tid, title, roles, item) in entries {
        seen_keys.insert((mt.clone(), tid.clone()));
        let work = by_tmdb.get(&(mt.clone(), tid.clone())).copied();
        let adult_flag = item.get("adult").and_then(Value::as_bool).unwrap_or(false)
            || work.map(is_mid_work).unwrap_or(false);
        if !mode_keep(work, adult_flag) {
            continue;
        }
        let rel = item
            .get("release_date")
            .or_else(|| item.get("first_air_date"))
            .and_then(Value::as_str)
            .unwrap_or("");
        let yr: Option<i32> = rel.get(..4).and_then(|s| s.parse().ok());
        let poster = item
            .get("poster_path")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .to_string();
        let ov = item.get("overview").and_then(Value::as_str).unwrap_or("");
        if let Some(w) = work {
            let mut card = pack_local_film(w, roles, adult_flag, poster, ov);
            if card.get("year").and_then(Value::as_i64).is_none() {
                if let Some(obj) = card.as_object_mut() {
                    obj.insert("year".into(), json!(yr));
                }
            }
            items.push(card);
        } else {
            let rating = item
                .get("vote_average")
                .and_then(Value::as_f64)
                .filter(|&v| v > 0.0)
                .map(|v| (v * 10.0).round() / 10.0);
            items.push(json!({
                "title": title,
                "year": yr,
                "media_type": mt,
                "tmdb_id": tid,
                "work_id": "",
                "state": "outside",
                "is_favorite": false,
                "is_played": false,
                "rating": rating,
                "adult": adult_flag,
                "roles": roles,
                "overview": ov.chars().take(140).collect::<String>(),
                "poster_url": if poster.is_empty() { String::new() } else { format!("/api/v1/persons/avatar?path={}", url_encode(&poster)) },
                "poster_path": poster,
            }));
        }
    }

    for w in local_matched {
        let tid = w.tmdb_id.trim();
        if !tid.is_empty() && seen_keys.contains(&(w.media_type.clone(), tid.to_string())) {
            continue;
        }
        let adult_flag = is_mid_work(w);
        if !mode_keep(Some(w), adult_flag) {
            continue;
        }
        items.push(pack_local_film(w, Vec::new(), adult_flag, String::new(), ""));
    }

    items.sort_by(|a, b| {
        let ay = a.get("year").and_then(Value::as_i64).unwrap_or(0);
        let by = b.get("year").and_then(Value::as_i64).unwrap_or(0);
        let ar = a.get("rating").and_then(Value::as_f64).unwrap_or(0.0);
        let br = b.get("rating").and_then(Value::as_f64).unwrap_or(0.0);
        let at = a.get("title").and_then(Value::as_str).unwrap_or("");
        let bt = b.get("title").and_then(Value::as_str).unwrap_or("");
        by.cmp(&ay).then_with(|| br.total_cmp(&ar)).then_with(|| at.cmp(bt))
    });

    let owned = items.iter().filter(|x| x.get("state").and_then(Value::as_str) == Some("owned")).count();
    let intent = items.iter().filter(|x| x.get("state").and_then(Value::as_str) == Some("intent")).count();
    let outside = items.iter().filter(|x| x.get("state").and_then(Value::as_str) == Some("outside")).count();
    let movie = items.iter().filter(|x| x.get("media_type").and_then(Value::as_str) == Some("movie")).count();
    let tv = items.len().saturating_sub(movie);

    Ok(Json(json!({
        "name": person_name,
        "scope": fav_scope,
        "adult_mode": scope.adult_mode(),
        "tmdb_person_id": pid,
        "tmdb_ok": tmdb_ok,
        "counts": {
            "total": items.len(),
            "owned": owned,
            "intent": intent,
            "outside": outside,
            "not_in_library": intent + outside,
            "movie": movie,
            "tv": tv,
        },
        "items": items,
    })))
}

async fn person_all_works_av(st: &WebState, person_name: &str) -> VlResult<Json<Value>> {
    let works = load_person_works_in_space(&st.pool, SpaceScope::Av, None).await?;
    let nl = person_name.to_lowercase();

    let sub_codes: HashSet<String> = get_state(&st.pool, "avdb_subscriptions_cache")
        .await
        .ok()
        .flatten()
        .and_then(|v| v.get("items").and_then(Value::as_array).cloned())
        .map(|arr| {
            arr.into_iter()
                .filter(|ai| !ai.get("completed").and_then(Value::as_bool).unwrap_or(false))
                .filter_map(|ai| {
                    ai.get("number")
                        .and_then(Value::as_str)
                        .map(|s| s.trim().to_ascii_uppercase())
                        .filter(|s| !s.is_empty())
                })
                .collect()
        })
        .unwrap_or_default();

    let mut by_code: HashMap<String, &PersonWorkRow> = HashMap::new();
    let mut local_matched: Vec<&PersonWorkRow> = Vec::new();
    for w in &works {
        let code_u = w
            .av_canonical_code
            .as_deref()
            .unwrap_or("")
            .trim()
            .to_ascii_uppercase();
        if !code_u.is_empty() {
            by_code.entry(code_u).or_insert(w);
        }
        if work_matches_person(w, &nl, SpaceScope::Av, true) {
            local_matched.push(w);
        }
    }

    let pack_local_av = |w: &PersonWorkRow| -> Value {
        let code_u = w
            .av_canonical_code
            .as_deref()
            .unwrap_or("")
            .trim()
            .to_ascii_uppercase();
        let is_playable = w.av_is_playable.unwrap_or(w.asset_status == "owned");
        let pcat = display_av_category(w.av_primary_category.as_deref().unwrap_or("日本有码"));
        json!({
            "work_id": w.work_id.to_string(),
            "tmdb_id": if code_u.is_empty() { w.work_id.to_string() } else { code_u.clone() },
            "number": code_u,
            "movie_id": "",
            "media_type": "movie",
            "title": if w.canonical_title.is_empty() { code_u.clone() } else { w.canonical_title.clone() },
            "year": w.year,
            "release_date": w.av_release_date.as_deref().unwrap_or(""),
            "rating": w.rating,
            "poster_url": work_image_url(SpaceScope::Av, &w.work_id.simple().to_string(), "Primary", Some("raw=1")),
            "state": if is_playable { "owned" } else { "intent" },
            "is_favorite": w.is_favorite,
            "favorite_intent": w.meta_json.get("favorite_intent").and_then(Value::as_str).unwrap_or(""),
            "is_played": w.is_played,
            "is_finished": w.is_played,
            "personal_rating": w.personal_rating,
            "rewatch_worthy": w.rewatch_worthy.unwrap_or(false),
            "rewatch_count": w.rewatch_count.unwrap_or(0),
            "is_pinned": w.is_pinned.unwrap_or(false),
            "is_subscribed": !code_u.is_empty() && sub_codes.contains(&code_u),
            "studio": w.av_studio.as_deref().unwrap_or(""),
            "has_zh_sub": w.av_has_zh_sub.unwrap_or(false),
            "primary_av_category": pcat,
            "actresses": w.av_actresses.clone().unwrap_or_else(|| json!([])),
            "overview": w.overview.chars().take(140).collect::<String>(),
        })
    };

    let mut items: Vec<Value> = Vec::new();
    let mut seen_codes: HashSet<String> = HashSet::new();
    let mut seen_wids: HashSet<Uuid> = HashSet::new();
    for w in local_matched {
        let code_u = w
            .av_canonical_code
            .as_deref()
            .unwrap_or("")
            .trim()
            .to_ascii_uppercase();
        if !code_u.is_empty() {
            seen_codes.insert(code_u);
        }
        seen_wids.insert(w.work_id);
        items.push(pack_local_av(w));
    }

    let mut avdb_ok = false;
    let mut avdb_warning = String::new();
    match crate::core_routes::ops::open_avdb_session(st).await {
        Ok(Some(mut sess)) => {
            let mut actors: Vec<Value> = Vec::new();
            for (path, params) in [
                (
                    "/api/v1/javdb/search/actors/local",
                    vec![
                        ("q", person_name.to_string()),
                        ("page", "1".to_string()),
                        ("limit", "8".to_string()),
                    ],
                ),
                (
                    "/api/v1/javdb/search",
                    vec![
                        ("q", person_name.to_string()),
                        ("type", "actor".to_string()),
                        ("page", "1".to_string()),
                        ("limit", "8".to_string()),
                    ],
                ),
            ] {
                if let Ok(res) = sess.request_json(reqwest::Method::GET, path, &params, None).await {
                    let data_node = res.get("data").unwrap_or(&res);
                    let found: Vec<Value> = if let Some(a) = data_node.as_array() {
                        a.clone()
                    } else {
                        ["items", "actors", "results", "list"]
                            .iter()
                            .find_map(|k| data_node.get(*k).and_then(Value::as_array).cloned())
                            .unwrap_or_default()
                    };
                    if !found.is_empty() {
                        actors = found;
                        break;
                    }
                }
            }

            let mut actor_id = String::new();
            for a in &actors {
                let aname = a
                    .get("name")
                    .or_else(|| a.get("actor_name"))
                    .or_else(|| a.get("title"))
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .trim();
                let al = aname.to_lowercase();
                if al == nl || al.contains(&nl) {
                    actor_id = a
                        .get("id")
                        .or_else(|| a.get("actor_id"))
                        .or_else(|| a.get("javdb_id"))
                        .map(|v| match v {
                            Value::String(s) => s.trim().to_string(),
                            Value::Number(n) => n.to_string(),
                            _ => String::new(),
                        })
                        .unwrap_or_default();
                    if !actor_id.is_empty() {
                        break;
                    }
                }
            }
            if actor_id.is_empty() {
                if let Some(first) = actors.first() {
                    actor_id = first
                        .get("id")
                        .or_else(|| first.get("actor_id"))
                        .or_else(|| first.get("javdb_id"))
                        .map(|v| match v {
                            Value::String(s) => s.trim().to_string(),
                            Value::Number(n) => n.to_string(),
                            _ => String::new(),
                        })
                        .unwrap_or_default();
                }
            }

            let mut ext_movies: Vec<Value> = Vec::new();
            let mut seen_ext: HashSet<String> = HashSet::new();
            if !actor_id.is_empty() {
                for page in 1..=3 {
                    let Ok(res) = sess
                        .request_json(
                            reqwest::Method::GET,
                            "/api/v1/javdb/movies/tags",
                            &[
                                ("actor_id", actor_id.clone()),
                                ("page", page.to_string()),
                                ("limit", "40".to_string()),
                            ],
                            None,
                        )
                        .await
                    else {
                        break;
                    };
                    avdb_ok = true;
                    let data_node = res.get("data").unwrap_or(&res);
                    let arr: Vec<Value> = if let Some(a) = data_node.as_array() {
                        a.clone()
                    } else {
                        ["items", "movies", "results", "list"]
                            .iter()
                            .find_map(|k| data_node.get(*k).and_then(Value::as_array).cloned())
                            .unwrap_or_default()
                    };
                    if arr.is_empty() {
                        break;
                    }
                    let mut added = 0usize;
                    for it in arr {
                        let k = it
                            .get("id")
                            .or_else(|| it.get("movie_id"))
                            .or_else(|| it.get("number"))
                            .map(|v| match v {
                                Value::String(s) => s.trim().to_ascii_uppercase(),
                                Value::Number(n) => n.to_string(),
                                _ => String::new(),
                            })
                            .unwrap_or_default();
                        if !k.is_empty() && !seen_ext.insert(k) {
                            continue;
                        }
                        ext_movies.push(it);
                        added += 1;
                    }
                    if added == 0 {
                        break;
                    }
                }
            }
            if ext_movies.is_empty() {
                if let Ok(res) = sess
                    .request_json(
                        reqwest::Method::GET,
                        "/api/v1/javdb/search",
                        &[
                            ("q", person_name.to_string()),
                            ("page", "1".to_string()),
                            ("limit", "40".to_string()),
                        ],
                        None,
                    )
                    .await
                {
                    avdb_ok = true;
                    let data_node = res.get("data").unwrap_or(&res);
                    ext_movies = if let Some(a) = data_node.as_array() {
                        a.clone()
                    } else {
                        ["items", "movies", "results", "list"]
                            .iter()
                            .find_map(|k| data_node.get(*k).and_then(Value::as_array).cloned())
                            .unwrap_or_default()
                    };
                }
            }

            for it in ext_movies {
                let num = it
                    .get("number")
                    .or_else(|| it.get("code"))
                    .or_else(|| it.get("uid"))
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .trim()
                    .to_ascii_uppercase();
                if num.is_empty() || seen_codes.contains(&num) {
                    continue;
                }
                if let Some(w_loc) = by_code.get(&num) {
                    if !seen_wids.contains(&w_loc.work_id) {
                        seen_wids.insert(w_loc.work_id);
                        seen_codes.insert(num);
                        items.push(pack_local_av(w_loc));
                    }
                    continue;
                }
                seen_codes.insert(num.clone());
                let mid = it
                    .get("id")
                    .or_else(|| it.get("movie_id"))
                    .or_else(|| it.get("javdb_id"))
                    .map(|v| match v {
                        Value::String(s) => s.trim().to_string(),
                        Value::Number(n) => n.to_string(),
                        _ => String::new(),
                    })
                    .unwrap_or_default();
                let title = it
                    .get("title")
                    .or_else(|| it.get("name"))
                    .and_then(Value::as_str)
                    .map(str::trim)
                    .filter(|s| !s.is_empty())
                    .unwrap_or(num.as_str())
                    .to_string();
                let rdate: String = it
                    .get("release_date")
                    .or_else(|| it.get("date"))
                    .or_else(|| it.get("publish_date"))
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .chars()
                    .take(10)
                    .collect();
                let yr: Option<i32> = rdate.get(..4).and_then(|s| s.parse().ok());
                let cover = it
                    .get("cover_url")
                    .or_else(|| it.get("thumb_url"))
                    .or_else(|| it.get("poster_url"))
                    .or_else(|| it.get("cover"))
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .trim();
                let studio = match it.get("maker").or_else(|| it.get("studio")) {
                    Some(Value::String(s)) => s.trim().to_string(),
                    Some(Value::Object(o)) => o
                        .get("name")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .trim()
                        .to_string(),
                    _ => String::new(),
                };
                let poster_proxy = if cover.is_empty() {
                    String::new()
                } else {
                    format!(
                        "/api/v1/persons/avdb-image?url={}&number={}",
                        url_encode(cover),
                        url_encode(&num)
                    )
                };
                let score = it
                    .get("score")
                    .or_else(|| it.get("rating"))
                    .and_then(|v| v.as_f64().or_else(|| v.as_str().and_then(|s| s.parse().ok())));
                let has_zh = it
                    .get("has_subtitle")
                    .or_else(|| it.get("has_zh_sub"))
                    .and_then(Value::as_bool)
                    .unwrap_or(false);
                items.push(json!({
                    "work_id": "",
                    "tmdb_id": if mid.is_empty() { num.clone() } else { mid.clone() },
                    "number": num,
                    "movie_id": mid,
                    "media_type": "movie",
                    "title": title,
                    "year": yr,
                    "release_date": rdate,
                    "rating": score,
                    "poster_url": poster_proxy,
                    "state": "outside",
                    "is_favorite": false,
                    "favorite_intent": "",
                    "is_played": false,
                    "is_finished": false,
                    "personal_rating": Value::Null,
                    "rewatch_worthy": false,
                    "rewatch_count": 0,
                    "is_pinned": false,
                    "is_subscribed": sub_codes.contains(&num),
                    "studio": studio,
                    "has_zh_sub": has_zh,
                    "primary_av_category": "",
                    "actresses": [person_name],
                    "overview": "",
                }));
            }
        }
        Ok(None) => {
            avdb_warning = "未启用本机 AVDB，仅展示本地 AV 片库作品".into();
        }
        Err(e) => {
            avdb_warning = format!("AVDB 连接异常：{e}");
        }
    }

    items.sort_by(|a, b| {
        let ad = a.get("release_date").and_then(Value::as_str).unwrap_or("");
        let bd = b.get("release_date").and_then(Value::as_str).unwrap_or("");
        let ay = a.get("year").and_then(Value::as_i64).unwrap_or(0);
        let by = b.get("year").and_then(Value::as_i64).unwrap_or(0);
        bd.cmp(ad).then_with(|| by.cmp(&ay))
    });

    let owned = items.iter().filter(|x| x.get("state").and_then(Value::as_str) == Some("owned")).count();
    let intent = items.iter().filter(|x| x.get("state").and_then(Value::as_str) == Some("intent")).count();
    let outside = items.iter().filter(|x| x.get("state").and_then(Value::as_str) == Some("outside")).count();

    Ok(Json(json!({
        "name": person_name,
        "scope": "av",
        "adult_mode": "av",
        "tmdb_person_id": Value::Null,
        "tmdb_ok": false,
        "avdb_ok": avdb_ok,
        "provider": "avdb",
        "warning": avdb_warning,
        "counts": {
            "total": items.len(),
            "owned": owned,
            "intent": intent,
            "outside": outside,
            "not_in_library": intent + outside,
            "movie": items.len(),
            "tv": 0,
        },
        "items": items,
    })))
}

async fn avdb_cover_proxy_route(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Query(q): Query<AvdbImageQuery>,
) -> Response {
    let auth = match require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await {
        Ok(a) => a,
        Err(e) => return e.into_response(),
    };
    if let Err(e) = enforce_space_access(&auth, SpaceScope::Av) {
        return e.into_response();
    }
    let u = q.url.as_deref().unwrap_or("").trim();
    let number = q.number.as_deref().unwrap_or("").trim();
    if u.is_empty() {
        return VlError::NotFound("image not found".into()).into_response();
    }
    const ALLOWED_REL: &[&str] = &[
        "/api/v1/img-proxy",
        "/api/v1/articles/r18-gallery/image",
        "/api/v1/articles/javdb-gallery/image",
        "/api/v1/actors/gfriends/image-proxy",
        "/static/",
    ];
    if u.starts_with('/') {
        if u.contains("..") || !ALLOWED_REL.iter().any(|p| u.starts_with(p)) {
            return VlError::NotFound("image not found".into()).into_response();
        }
    } else if u.starts_with("http://") || u.starts_with("https://") {
        if let Ok(parsed) = reqwest::Url::parse(u) {
            let host = parsed.host_str().unwrap_or("").to_ascii_lowercase();
            if host.is_empty() || host == "localhost" || host == "localhost.localdomain" {
                return VlError::NotFound("image not found".into()).into_response();
            }
            if let Ok(ip) = host.parse::<std::net::IpAddr>() {
                let bad = match ip {
                    std::net::IpAddr::V4(v4) => {
                        v4.is_loopback() || v4.is_private() || v4.is_link_local() || v4.is_multicast()
                    }
                    std::net::IpAddr::V6(v6) => v6.is_loopback() || v6.is_multicast(),
                };
                if bad {
                    return VlError::NotFound("image not found".into()).into_response();
                }
            }
        } else {
            return VlError::NotFound("image not found".into()).into_response();
        }
    } else {
        return VlError::NotFound("image not found".into()).into_response();
    }

    let av_dir = st.cfg.poster_dir.join("av");
    let cache_fp = av_dir.join(format!("ext_{}.jpg", md5_hex(u.as_bytes())));
    if let Ok(bytes) = tokio::fs::read(&cache_fp).await {
        if bytes.len() > 500 {
            let mut resp = (StatusCode::OK, bytes).into_response();
            resp.headers_mut().insert(header::CONTENT_TYPE, HeaderValue::from_static("image/jpeg"));
            resp.headers_mut().insert(header::CACHE_CONTROL, HeaderValue::from_static("private, no-store"));
            return resp;
        }
    }
    if let Ok(Some(mut sess)) = crate::core_routes::ops::open_avdb_session(&st).await {
        let mut got = if u.starts_with('/') {
            sess.fetch_binary(u, &[]).await
        } else {
            sess.fetch_binary(
                "/api/v1/img-proxy/",
                &[("url", u.to_string()), ("referer", "https://javdb.com/".to_string())],
            )
            .await
        };
        if got.is_none() && !number.is_empty() && u.starts_with("http") {
            got = sess
                .fetch_binary(
                    "/api/v1/articles/javdb-gallery/image",
                    &[("number", number.to_string()), ("source_url", u.to_string())],
                )
                .await;
        }
        if let Some((bytes, ctype)) = got {
            let _ = tokio::fs::create_dir_all(&av_dir).await;
            let _ = tokio::fs::write(&cache_fp, &bytes).await;
            let mut resp = (StatusCode::OK, bytes).into_response();
            if let Ok(hv) = HeaderValue::from_str(&ctype) {
                resp.headers_mut().insert(header::CONTENT_TYPE, hv);
            } else {
                resp.headers_mut().insert(header::CONTENT_TYPE, HeaderValue::from_static("image/jpeg"));
            }
            resp.headers_mut().insert(header::CACHE_CONTROL, HeaderValue::from_static("private, no-store"));
            return resp;
        }
    }
    VlError::NotFound("image not found".into()).into_response()
}

async fn av_provider_cover_proxy_route(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Query(_q): Query<ProviderImageQuery>,
) -> Response {
    let auth = match require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await {
        Ok(a) => a,
        Err(e) => return e.into_response(),
    };
    if let Err(e) = enforce_space_access(&auth, SpaceScope::Av) {
        return e.into_response();
    }
    VlError::NotFound("image not found".into()).into_response()
}

async fn person_work_want(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<PersonWorkWantReq>,
) -> Response {
    let auth = match require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await {
        Ok(a) => a,
        Err(e) => return e.into_response(),
    };
    let mt = if body.media_type == "movie" { "movie" } else { "tv" };
    let tid = body.tmdb_id.trim();
    let title = body.title.trim();
    if tid.is_empty() || title.is_empty() {
        return VlError::BadRequest("缺少 TMDB ID 或片名".into()).into_response();
    }

    let existing: Result<Option<(Uuid, String, bool)>, _> = sqlx::query_as(
        "SELECT work_id, COALESCE(asset_status, 'owned'), is_favorite \
         FROM works WHERE tmdb_id = $1 AND media_type = $2 AND merged_into_work_id IS NULL LIMIT 1",
    )
    .bind(tid)
    .bind(mt)
    .fetch_optional(&st.pool)
    .await;

    let existing_row = match existing {
        Ok(v) => v,
        Err(e) => return VlError::Db(format!("查询意向作品失败: {e}")).into_response(),
    };

    if !body.value {
        let Some((wid, asset_status, _)) = existing_row else {
            return Json(json!({
                "ok": true,
                "work_id": "",
                "created": false,
                "state": "outside",
                "is_favorite": false,
            }))
            .into_response();
        };
        let _ = sqlx::query(
            "INSERT INTO user_work_state (user_id, work_id, is_favorite, favorite_intent, updated_at) \
             VALUES ($1, $2, FALSE, '', NOW()) \
             ON CONFLICT (user_id, work_id) DO UPDATE SET is_favorite = FALSE, favorite_intent = '', updated_at = NOW()",
        )
        .bind(auth.user.user_id)
        .bind(wid)
        .execute(&st.pool)
        .await;
        if auth.is_super() {
            let _ = sqlx::query("UPDATE works SET is_favorite = FALSE, updated_at = NOW() WHERE work_id = $1")
                .bind(wid)
                .execute(&st.pool)
                .await;
        }
        st.cache.invalidate_all();
        return Json(json!({
            "ok": true,
            "work_id": wid.to_string(),
            "created": false,
            "state": if asset_status == "owned" { "owned" } else { "intent" },
            "is_favorite": false,
        }))
        .into_response();
    }

    if let Some((wid, asset_status, _)) = existing_row {
        // 检查活跃墓碑
        let dead: Result<Option<(Uuid,)>, _> = sqlx::query_as(
            "SELECT tombstone_id FROM tombstones WHERE work_id = $1 AND active = TRUE AND scope = 'work' LIMIT 1",
        )
        .bind(wid)
        .fetch_optional(&st.pool)
        .await;
        if matches!(dead, Ok(Some(_))) {
            return super::common::json_error(
                StatusCode::CONFLICT,
                "该作品已手动删除（墓碑），不自动加回",
            );
        }
        if let Err(e) = sqlx::query(
            "INSERT INTO user_work_state (user_id, work_id, is_favorite, favorite_intent, updated_at) \
             VALUES ($1, $2, TRUE, 'loved', NOW()) \
             ON CONFLICT (user_id, work_id) DO UPDATE SET is_favorite = TRUE, favorite_intent = 'loved', updated_at = NOW()",
        )
        .bind(auth.user.user_id)
        .bind(wid)
        .execute(&st.pool)
        .await
        {
            return VlError::Db(format!("收藏作品失败: {e}")).into_response();
        }
        if auth.is_super() {
            let _ = sqlx::query("UPDATE works SET is_favorite = TRUE, updated_at = NOW() WHERE work_id = $1")
                .bind(wid)
                .execute(&st.pool)
                .await;
        }
        st.cache.invalidate_all();
        return Json(json!({
            "ok": true,
            "work_id": wid.to_string(),
            "created": false,
            "state": if asset_status == "owned" { "owned" } else { "intent" },
            "is_favorite": true,
        }))
        .into_response();
    }

    // 检查防复活指纹墓碑
    let fp_key = format!("tmdb:{mt}:{tid}");
    let fp_hit: Result<Option<(Uuid,)>, _> = sqlx::query_as(
        "SELECT tombstone_id FROM tombstones WHERE active = TRUE AND identity_fingerprint = $1 LIMIT 1",
    )
    .bind(&fp_key)
    .fetch_optional(&st.pool)
    .await;
    if matches!(fp_hit, Ok(Some(_))) {
        return super::common::json_error(
            StatusCode::CONFLICT,
            "该作品已手动删除（墓碑），不自动加回",
        );
    }

    let want_midnight = body.adult || matches!(body.scope.trim().to_ascii_lowercase().as_str(), "midnight" | "only");
    let target_space = if want_midnight { SpaceScope::Midnight } else { SpaceScope::Regular };
    if let Err(e) = enforce_space_access(&auth, target_space) {
        return e.into_response();
    }

    let wid = Uuid::new_v4();
    let cls_state = if want_midnight { "midnight" } else { "normal" };
    let primary_cat = if want_midnight { "午夜剧场" } else { "未分类" };
    let poster = if body.poster_path.trim().is_empty() {
        String::new()
    } else {
        format!("https://image.tmdb.org/t/p/w500{}", body.poster_path.trim())
    };
    let meta = json!({
        "people": [{ "Name": body.name.trim(), "Role": "演员", "Type": "Actor" }],
        "midnight_intake": want_midnight,
    });

    let res = async {
        let mut tx = st
            .pool
            .begin()
            .await
            .map_err(|e| VlError::Db(format!("开启登记意向事务失败: {e}")))?;
        sqlx::query(
            "INSERT INTO works (work_id, media_type, canonical_title, original_title, sort_title, year, overview, poster_path, backdrop_path, \
                                genres, origin_country, meta_json, tmdb_id, imdb_id, douban_id, identity_status, primary_category, category_source, \
                                category_locked, classification_state, review_status, asset_status, best_quality, season_count, episode_count, \
                                emby_primary_item_id, is_favorite, is_played, playback_position_ticks, first_seen_at, last_seen_at, created_at, updated_at) \
             VALUES ($1, $2, $3, $3, $3, $4, '', $5, '', '[]'::jsonb, '[]'::jsonb, $6, $7, '', '', 'provisional', $8, 'auto', \
                     FALSE, $9, 'confirmed', 'intent', '', 0, 0, '', TRUE, FALSE, 0, NOW(), NOW(), NOW(), NOW())",
        )
        .bind(wid)
        .bind(mt)
        .bind(title)
        .bind(body.year)
        .bind(&poster)
        .bind(&meta)
        .bind(tid)
        .bind(primary_cat)
        .bind(cls_state)
        .execute(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("创建意向作品失败: {e}")))?;

        sqlx::query(
            "INSERT INTO user_work_state (user_id, work_id, is_favorite, favorite_intent, updated_at) \
             VALUES ($1, $2, TRUE, 'loved', NOW()) \
             ON CONFLICT (user_id, work_id) DO UPDATE SET is_favorite = TRUE, favorite_intent = 'loved', updated_at = NOW()",
        )
        .bind(auth.user.user_id)
        .bind(wid)
        .execute(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("记录意向收藏状态失败: {e}")))?;

        tx.commit()
            .await
            .map_err(|e| VlError::Db(format!("提交登记意向事务失败: {e}")))?;
        Ok::<(), VlError>(())
    }
    .await;

    if let Err(e) = res {
        return e.into_response();
    }
    st.cache.invalidate_all();
    Json(json!({
        "ok": true,
        "work_id": wid.to_string(),
        "created": true,
        "state": "intent",
        "is_favorite": true,
    }))
    .into_response()
}
