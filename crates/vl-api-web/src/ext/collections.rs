use std::collections::{HashMap, HashSet};
use std::net::SocketAddr;

use axum::extract::{ConnectInfo, Extension, Path, Query, State};
use axum::http::{header, HeaderMap, HeaderValue, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::routing::{delete, get, post};
use axum::{Json, Router};
use chrono::{DateTime, Utc};
use serde::Deserialize;
use serde_json::{json, Value};
use uuid::Uuid;
use vl_core::{SpaceScope, VlError, VlResult};
use vl_db::repo::app_state::{get_state, set_state};
use vl_domain::work_image_url;

use crate::WebState;

use super::common::{
    enforce_space_access, parse_uuid, personal_state_key, require_auth, RequestAuth,
};

pub fn router() -> Router<WebState> {
    Router::new()
        .route("/api/v1/collections", get(list_collections).post(create_collection))
        .route("/api/v1/collections/boxsets-order", get(get_boxsets_order))
        .route("/api/v1/collections/reorder", post(reorder_collections))
        .route("/api/v1/collections/assignment", post(set_collection_assignment))
        .route(
            "/api/v1/collections/:collection_id",
            get(get_collection).put(rename_collection).delete(delete_collection),
        )
        .route("/api/v1/collections/:collection_id/cover", get(get_collection_cover))
        .route("/api/v1/collections/:collection_id/items", post(add_work_to_collection))
        .route(
            "/api/v1/collections/:collection_id/items/:work_id",
            delete(remove_work_from_collection),
        )
}

const MOVED_COLLECTION_NAMES: &[&str] = &[
    "订阅中心", "收藏待看", "在看待续",
    "高分未看", "可播高分未看", "最近入库未看",
    "90 分钟内", "90分钟内", "两小时内佳片", "4K 未看", "4K未看",
];

fn is_moved_collection_name(name: &str) -> bool {
    let trimmed = name.trim();
    MOVED_COLLECTION_NAMES.iter().any(|&n| n == trimmed)
}

const ASSIGNMENT_LABELS: &[(&str, &str)] = &[
    ("my", "我的片单"),
    ("midnight", "午夜剧场"),
    ("subs", "订阅中心"),
    ("calendar", "播出日历"),
    ("chinese_movies", "华语电影"),
    ("foreign_movies", "外语电影"),
];

fn assignment_label(key: &str) -> &'static str {
    ASSIGNMENT_LABELS
        .iter()
        .find(|(k, _)| *k == key)
        .map(|(_, v)| *v)
        .unwrap_or("")
}

fn is_valid_assignment(key: &str) -> bool {
    ASSIGNMENT_LABELS.iter().any(|(k, _)| *k == key)
}

fn is_midnight_collection_name(name: &str) -> bool {
    name.contains("午夜") || name.contains("情色") || name.contains("成人") || name.contains("限制")
}

fn is_av_collection(name: &str, assignment: &str) -> bool {
    assignment == "av" || name.starts_with("AV") || name.starts_with('🔞')
}

fn is_midnight_collection(name: &str, assignment: &str) -> bool {
    !is_av_collection(name, assignment)
        && (assignment == "midnight" || is_midnight_collection_name(name))
}

fn owner_visible(owner_user_id: Option<Uuid>, auth: &RequestAuth) -> bool {
    if auth.is_super() {
        owner_user_id.is_none()
    } else {
        owner_user_id == Some(auth.user.user_id)
    }
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
pub struct SpaceModeQuery {
    pub adult_mode: Option<String>,
    pub space: Option<String>,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
pub struct CollectionCreateReq {
    pub name: String,
    pub description: String,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
pub struct CollectionAddWorkReq {
    pub work_id: String,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
pub struct CollectionRenameReq {
    pub name: String,
    pub description: Option<String>,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
pub struct CollectionsReorderReq {
    pub order: Vec<String>,
    pub hidden: Option<Vec<String>>,
    pub adult_mode: Option<String>,
    pub space: Option<String>,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
pub struct CollectionAssignmentReq {
    #[serde(alias = "id")]
    pub boxset_id: String,
    pub container_key: String,
    pub adult_mode: Option<String>,
    pub space: Option<String>,
}

/// 与 Python `db/session.py` / `vl-api-emby` 完全一致的三模式标准键。
fn collections_mode_key(scope: SpaceScope) -> &'static str {
    match scope {
        SpaceScope::Regular => "living_room",
        SpaceScope::Midnight => "midnight_only",
        SpaceScope::Av => "av_only",
    }
}

fn legacy_mode_key(scope: SpaceScope) -> &'static str {
    scope.as_str()
}

fn parse_str_vec(obj: &serde_json::Map<String, Value>, field: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut seen = HashSet::new();
    if let Some(arr) = obj.get(field).and_then(Value::as_array) {
        for x in arr {
            if let Some(s) = x.as_str().map(str::trim).filter(|s| !s.is_empty()) {
                if seen.insert(s.to_string()) {
                    out.push(s.to_string());
                }
            }
        }
    }
    out
}

fn extract_mode_entry(
    obj: &serde_json::Map<String, Value>,
    scope: SpaceScope,
) -> (Vec<String>, Vec<String>) {
    let std_key = collections_mode_key(scope);
    let leg_key = legacy_mode_key(scope);
    let target = obj
        .get("mode_orders")
        .and_then(Value::as_object)
        .and_then(|m| {
            m.get(std_key)
                .and_then(Value::as_object)
                .or_else(|| m.get(leg_key).and_then(Value::as_object))
                .or_else(|| {
                    if scope == SpaceScope::Regular {
                        m.get("normal").and_then(Value::as_object)
                    } else {
                        None
                    }
                })
        })
        .unwrap_or(obj);
    (parse_str_vec(target, "order"), parse_str_vec(target, "hidden"))
}

async fn load_stored_midnight_mode(pool: &sqlx::PgPool, auth: &RequestAuth) -> &'static str {
    let ev_key = personal_state_key(auth, "emby_views_settings");
    let raw = get_state(pool, &ev_key)
        .await
        .ok()
        .flatten()
        .and_then(|v| {
            v.get("midnight_mode")
                .and_then(Value::as_str)
                .map(|s| s.trim().to_ascii_lowercase())
        })
        .unwrap_or_default();
    match raw.as_str() {
        "midnight_only" | "midnight" | "only" => "midnight_only",
        "av_only" | "av" => "av_only",
        _ => "living_room",
    }
}

async fn load_assignments(pool: &sqlx::PgPool, auth: &RequestAuth) -> VlResult<HashMap<String, String>> {
    let key = personal_state_key(auth, "collection_assignments");
    let val = get_state(pool, &key).await?;
    let mut out = HashMap::new();
    if let Some(items) = val.as_ref().and_then(|v| v.get("items")).and_then(Value::as_object) {
        for (k, v) in items {
            if let Some(vs) = v.as_str() {
                if !k.trim().is_empty() && (is_valid_assignment(vs) || vs == "av") {
                    out.insert(k.trim().to_string(), vs.trim().to_string());
                }
            }
        }
    }
    Ok(out)
}

async fn save_assignment(
    pool: &sqlx::PgPool,
    auth: &RequestAuth,
    boxset_id: &str,
    container_key: &str,
) -> VlResult<HashMap<String, String>> {
    let mut map = load_assignments(pool, auth).await?;
    if container_key.is_empty() {
        map.remove(boxset_id);
    } else {
        map.insert(boxset_id.to_string(), container_key.to_string());
    }
    let key = personal_state_key(auth, "collection_assignments");
    let items_json: serde_json::Map<String, Value> = map
        .iter()
        .map(|(k, v)| (k.clone(), Value::String(v.clone())))
        .collect();
    set_state(pool, &key, &json!({ "items": items_json })).await?;
    Ok(map)
}

async fn load_original_names(pool: &sqlx::PgPool, auth: &RequestAuth) -> VlResult<HashMap<String, String>> {
    let key = personal_state_key(auth, "collection_original_names");
    let val = get_state(pool, &key).await?;
    let mut out = HashMap::new();
    if let Some(items) = val.as_ref().and_then(|v| v.get("items")).and_then(Value::as_object) {
        for (k, v) in items {
            if let Some(vs) = v.as_str() {
                if !vs.trim().is_empty() {
                    out.insert(k.clone(), vs.to_string());
                }
            }
        }
    }
    Ok(out)
}

async fn load_mode_order(
    pool: &sqlx::PgPool,
    auth: &RequestAuth,
    scope: SpaceScope,
) -> VlResult<(Vec<String>, Vec<String>)> {
    let key = personal_state_key(auth, "collections_order");
    let val = get_state(pool, &key).await?;
    let Some(obj) = val.as_ref().and_then(Value::as_object) else {
        return Ok((Vec::new(), Vec::new()));
    };
    Ok(extract_mode_entry(obj, scope))
}

async fn list_collections(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Query(q): Query<SpaceModeQuery>,
) -> VlResult<Json<Value>> {
    let auth = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let scope = SpaceScope::from_web_mode_fail_closed(q.space.as_deref().or(q.adult_mode.as_deref()));
    enforce_space_access(&auth, scope)?;

    let cols: Vec<(Uuid, Option<Uuid>, String, String, DateTime<Utc>, DateTime<Utc>)> = sqlx::query_as(
        "SELECT collection_id, owner_user_id, name, description, created_at, updated_at \
         FROM collections ORDER BY updated_at DESC, name ASC",
    )
    .fetch_all(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询 collections 失败: {e}")))?;

    let assignments = load_assignments(&st.pool, &auth).await?;
    let original_names = load_original_names(&st.pool, &auth).await?;
    let (custom_order, _) = load_mode_order(&st.pool, &auth, scope).await?;
    let mut order_idx: HashMap<String, usize> = HashMap::new();
    for (i, raw_k) in custom_order.iter().enumerate() {
        order_idx.insert(raw_k.clone(), i);
        let clean_hex = raw_k.replace('-', "");
        if clean_hex.len() == 32 {
            order_idx.insert(format!("col_{clean_hex}"), i);
        }
    }

    let kids_allowed_cols: HashSet<Uuid> = if auth.user.is_kids {
        vl_db::models::kids_allowed_collection_uuids(&auth.user.kids_policy)
            .into_iter()
            .collect()
    } else {
        HashSet::new()
    };

    let mut out = Vec::new();
    for (cid, owner_uid, name, desc, created_at, _updated_at) in cols {
        if auth.user.is_kids {
            if !kids_allowed_cols.contains(&cid) {
                continue;
            }
        } else if !owner_visible(owner_uid, &auth) {
            continue;
        }
        let cid_hex = cid.simple().to_string();
        let emby_cid = format!("col_{cid_hex}");
        let assign = assignments.get(&emby_cid).map(String::as_str).unwrap_or("");
        let is_av = is_av_collection(&name, assign);
        let is_mid = is_midnight_collection(&name, assign);

        match scope {
            SpaceScope::Av if !is_av => continue,
            SpaceScope::Midnight if !is_mid => continue,
            SpaceScope::Regular if is_av || is_mid || is_moved_collection_name(&name) => continue,
            _ => {}
        }

        // RULE-05 + 儿童模式：混合片单成员严格按空间与儿童策略过滤
        let members: Vec<(Uuid, String)> = {
            let mut mqb = sqlx::QueryBuilder::<sqlx::Postgres>::new(
                "SELECT ci.work_id, w.canonical_title \
                 FROM collection_items ci JOIN works w ON w.work_id = ci.work_id \
                 WHERE ci.collection_id = ",
            );
            mqb.push_bind(cid);
            match scope {
                SpaceScope::Av => {
                    mqb.push(" AND w.classification_state = 'av'");
                }
                SpaceScope::Midnight => {
                    mqb.push(" AND COALESCE(w.classification_state, 'normal') <> 'av' AND w.primary_category = '午夜剧场'");
                }
                SpaceScope::Regular => {
                    mqb.push(" AND COALESCE(w.classification_state, 'normal') <> 'av' AND COALESCE(w.primary_category, '') <> '午夜剧场'");
                }
            }
            if auth.user.is_kids {
                vl_db::models::push_kids_work_filter(&mut mqb, &auth.user.kids_policy);
            }
            mqb.push(" ORDER BY ci.sort_order ASC, ci.created_at ASC");
            mqb.build_query_as().fetch_all(&st.pool).await
        }
        .map_err(|e| VlError::Db(format!("查询片单成员失败: {e}")))?;

        let covers: Vec<String> = members
            .iter()
            .take(4)
            .map(|(wid, _)| work_image_url(scope, &wid.simple().to_string(), "Primary", None))
            .collect();
        let member_titles: Vec<String> = members.iter().map(|(_, t)| t.clone()).collect();
        let count = members.len() as i64;
        let eff_assign = if assign.is_empty() {
            if is_mid { "midnight" } else { "my" }
        } else {
            assign
        };
        let orig_name = original_names.get(&cid_hex).cloned().unwrap_or_default();
        let is_renamed = !orig_name.is_empty() && orig_name != name;

        out.push(json!({
            "collection_id": cid.to_string(),
            "emby_id": emby_cid,
            "name": name,
            "description": desc,
            "count": count,
            "cover_url": format!("/api/v1/collections/{cid}/cover"),
            "poster_url": format!("/api/v1/collections/{cid}/cover?variant=poster"),
            "covers": covers,
            "member_titles": member_titles,
            "created_at": created_at.to_rfc3339(),
            "assignment": eff_assign,
            "assignment_label": assignment_label(eff_assign),
            "is_midnight": is_mid,
            "original_name": orig_name,
            "is_renamed": is_renamed,
        }));
    }

    if !order_idx.is_empty() {
        out.sort_by_key(|it| {
            let eid = it.get("emby_id").and_then(Value::as_str).unwrap_or("");
            let cid = it.get("collection_id").and_then(Value::as_str).unwrap_or("");
            order_idx.get(eid).or_else(|| order_idx.get(cid)).copied().unwrap_or(999_999)
        });
    }

    Ok(Json(Value::Array(out)))
}

async fn get_collection(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(collection_id): Path<String>,
    Query(q): Query<SpaceModeQuery>,
) -> VlResult<Json<Value>> {
    let auth = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let cid = parse_uuid(&collection_id, "collection_id")?;
    let scope = SpaceScope::from_web_mode_fail_closed(q.space.as_deref().or(q.adult_mode.as_deref()));
    enforce_space_access(&auth, scope)?;

    let row_opt: Option<(Uuid, Option<Uuid>, String, String, String, DateTime<Utc>, DateTime<Utc>)> =
        sqlx::query_as(
            "SELECT collection_id, owner_user_id, name, description, kind, created_at, updated_at \
             FROM collections WHERE collection_id = $1",
        )
        .bind(cid)
        .fetch_optional(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("查询片单详情失败: {e}")))?;

    let Some((id, owner_uid, name, desc, kind, created_at, updated_at)) = row_opt else {
        return Err(VlError::NotFound("collection not found".into()));
    };
    if auth.user.is_kids {
        let allowed_cols = vl_db::models::kids_allowed_collection_uuids(&auth.user.kids_policy);
        if !allowed_cols.contains(&id) {
            return Err(VlError::NotFound("collection not found".into()));
        }
    } else if !owner_visible(owner_uid, &auth) {
        return Err(VlError::NotFound("collection not found".into()));
    }

    let items_rows: Vec<(Uuid, String, String, Option<i32>, Option<f64>, String, bool, bool)> = {
        let mut iqb = sqlx::QueryBuilder::<sqlx::Postgres>::new(
            "SELECT w.work_id, w.canonical_title, w.media_type, w.year, w.rating, \
                    w.primary_category, w.is_favorite, w.is_played \
             FROM collection_items ci JOIN works w ON w.work_id = ci.work_id \
             WHERE ci.collection_id = ",
        );
        iqb.push_bind(cid);
        match scope {
            SpaceScope::Av => {
                iqb.push(" AND w.classification_state = 'av'");
            }
            SpaceScope::Midnight => {
                iqb.push(" AND COALESCE(w.classification_state, 'normal') <> 'av' AND w.primary_category = '午夜剧场'");
            }
            SpaceScope::Regular => {
                iqb.push(" AND COALESCE(w.classification_state, 'normal') <> 'av' AND COALESCE(w.primary_category, '') <> '午夜剧场'");
            }
        }
        if auth.user.is_kids {
            vl_db::models::push_kids_work_filter(&mut iqb, &auth.user.kids_policy);
        }
        iqb.push(" ORDER BY ci.sort_order ASC, ci.created_at ASC");
        iqb.build_query_as().fetch_all(&st.pool).await
    }
    .map_err(|e| VlError::Db(format!("查询片单作品列表失败: {e}")))?;

    let items: Vec<Value> = items_rows
        .into_iter()
        .map(|(wid, title, mt, year, rating, cat, is_fav, is_played)| {
            json!({
                "work_id": wid.to_string(),
                "title": title,
                "media_type": mt,
                "year": year,
                "rating": rating,
                "primary_category": cat,
                "is_favorite": is_fav,
                "is_played": is_played,
                "poster_url": work_image_url(scope, &wid.simple().to_string(), "Primary", Some("raw=1")),
            })
        })
        .collect();

    Ok(Json(json!({
        "collection_id": id.to_string(),
        "emby_id": format!("col_{}", id.simple()),
        "name": name,
        "description": desc,
        "kind": kind,
        "count": items.len(),
        "space": scope.as_str(),
        "items": items,
        "created_at": created_at.to_rfc3339(),
        "updated_at": updated_at.to_rfc3339(),
    })))
}

#[derive(Debug, Deserialize, Default)]
struct CollectionCoverQuery {
    variant: Option<String>,
    level: Option<String>,
}

async fn get_collection_cover(
    State(st): State<WebState>,
    Path(collection_id): Path<String>,
    Query(q): Query<CollectionCoverQuery>,
) -> Response {
    let cid = match parse_uuid(&collection_id, "uuid") {
        Ok(id) => id,
        Err(e) => return e.into_response(),
    };
    let row: Result<Option<(String, String)>, _> =
        sqlx::query_as("SELECT name, description FROM collections WHERE collection_id = $1")
            .bind(cid)
            .fetch_optional(&st.pool)
            .await;
    let (name, _desc) = match row {
        Ok(Some(v)) => v,
        Ok(None) => return VlError::NotFound("collection not found".into()).into_response(),
        Err(e) => return VlError::Db(format!("读取片单封面失败: {e}")).into_response(),
    };

    let wide = !matches!(
        q.variant
            .as_deref()
            .or(q.level.as_deref())
            .unwrap_or("wide")
            .trim()
            .to_ascii_lowercase()
            .as_str(),
        "poster" | "portrait" | "secondary" | "2"
    );

    // 查片单内成员作品（含所属空间用于严格隔离取图）
    let members: Vec<(Uuid, Option<String>, Option<String>)> = sqlx::query_as(
        "SELECT w.work_id, w.classification_state, w.primary_category \
         FROM collection_items ci JOIN works w ON w.work_id = ci.work_id \
         WHERE ci.collection_id = $1 AND w.merged_into_work_id IS NULL \
         ORDER BY ci.sort_order ASC, ci.created_at ASC LIMIT 8",
    )
    .bind(cid)
    .fetch_all(&st.pool)
    .await
    .unwrap_or_default();
    let (cnt,): (i64,) =
        sqlx::query_as("SELECT count(*)::bigint FROM collection_items WHERE collection_id = $1")
            .bind(cid)
            .fetch_one(&st.pool)
            .await
            .unwrap_or((members.len() as i64,));

    let style_key = if wide { "primary" } else { "secondary" };
    let style = get_state(&st.pool, "cover_style_settings")
        .await
        .ok()
        .flatten()
        .and_then(|v| v.get(style_key).and_then(Value::as_str).map(ToOwned::to_owned))
        .filter(|s| matches!(s.as_str(), "arch" | "stack"))
        .unwrap_or_else(|| "arch".to_string());

    let sig_in = format!(
        "col_v2|{style}|{}|{}|{}|{}|{}",
        cid.simple(),
        if wide { "wide" } else { "poster" },
        name,
        cnt,
        members
            .iter()
            .take(6)
            .map(|(w, _, _)| w.simple().to_string())
            .collect::<Vec<_>>()
            .join(",")
    );
    let sig = &vl_core::security::md5_hex(sig_in.as_bytes())[..14];
    let orient = if wide { "wide" } else { "poster" };
    let cache_path = st
        .cfg
        .poster_dir
        .join("covers")
        .join(format!("rs_v2_{style}_col_{}_{orient}_{sig}.jpg", cid.simple()));

    if let Ok(cached) = tokio::fs::read(&cache_path).await {
        if cached.len() > 400 {
            let mut resp = (StatusCode::OK, cached).into_response();
            resp.headers_mut().insert(
                header::CONTENT_TYPE,
                HeaderValue::from_static("image/jpeg"),
            );
            resp.headers_mut().insert(
                header::CACHE_CONTROL,
                HeaderValue::from_static("private, max-age=86400"),
            );
            return resp;
        }
    }

    let mut poster_blobs: Vec<Vec<u8>> = Vec::with_capacity(6);
    for (wid, cstate, pcat) in &members {
        if poster_blobs.len() >= 6 {
            break;
        }
        let is_av = cstate.as_deref() == Some("av") || pcat.as_deref() == Some("AV");
        let is_mid = !is_av
            && (pcat.as_deref() == Some("午夜剧场") || cstate.as_deref() == Some("midnight"));
        let sp = if is_av {
            SpaceScope::Av
        } else if is_mid {
            SpaceScope::Midnight
        } else {
            SpaceScope::Regular
        };
        let sp_dir = sp.poster_dir(&st.cfg.poster_dir);
        let mut cands = vec![
            sp_dir.join(format!("{wid}_primary.jpg")),
            sp_dir.join(format!("{}_primary.jpg", wid.simple())),
        ];
        if !is_av {
            cands.push(st.cfg.poster_dir.join(format!("{wid}_primary.jpg")));
            cands.push(st.cfg.poster_dir.join(format!("{}_primary.jpg", wid.simple())));
        }
        for p in cands {
            if let Ok(b) = tokio::fs::read(&p).await {
                if b.len() > 400 {
                    poster_blobs.push(b);
                    break;
                }
            }
        }
    }

    let title_c = name.clone();
    let smart_key = format!("col_{}", cid.simple());
    let style_c = style.clone();
    let font_dirs = vec![st.cfg.static_dir.clone()];
    if let Ok(Some(jpeg)) = tokio::task::spawn_blocking(move || {
        vl_core::cover_art::render_collection_cover_styled(
            &title_c,
            &smart_key,
            "精选片单",
            (cnt > 0).then_some(cnt),
            &poster_blobs,
            wide,
            &style_c,
            &font_dirs,
        )
    })
    .await
    {
        vl_core::cover_art::try_atomic_write(&cache_path, &jpeg).await;
        let mut resp = (StatusCode::OK, jpeg).into_response();
        resp.headers_mut().insert(
            header::CONTENT_TYPE,
            HeaderValue::from_static("image/jpeg"),
        );
        resp.headers_mut().insert(
            header::CACHE_CONTROL,
            HeaderValue::from_static("private, max-age=86400"),
        );
        return resp;
    }

    let esc_name = name
        .replace('&', "&amp;")
        .replace('<', "&lt;")
        .replace('>', "&gt;")
        .replace('"', "&quot;");
    let svg = format!(
        r##"<svg xmlns="http://www.w3.org/2000/svg" width="800" height="450" viewBox="0 0 800 450"><defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1"><stop offset="0%" stop-color="#1e293b"/><stop offset="100%" stop-color="#0f172a"/></linearGradient></defs><rect width="800" height="450" fill="url(#g)"/><text x="50%" y="50%" dominant-baseline="middle" text-anchor="middle" fill="#e2e8f0" font-family="sans-serif" font-size="36" font-weight="600">{esc_name}</text></svg>"##
    );
    let mut resp = (StatusCode::OK, svg).into_response();
    resp.headers_mut().insert(
        header::CONTENT_TYPE,
        HeaderValue::from_static("image/svg+xml; charset=utf-8"),
    );
    resp.headers_mut().insert(
        header::CACHE_CONTROL,
        HeaderValue::from_static("public, max-age=3600"),
    );
    resp
}

async fn get_boxsets_order(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Query(q): Query<SpaceModeQuery>,
) -> VlResult<Json<Value>> {
    let auth = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let scope = SpaceScope::from_web_mode_fail_closed(q.space.as_deref().or(q.adult_mode.as_deref()));
    enforce_space_access(&auth, scope)?;

    let (order, hidden) = load_mode_order(&st.pool, &auth, scope).await?;
    let hidden_set: HashSet<String> = hidden.iter().cloned().collect();
    let cols: Vec<(Uuid, Option<Uuid>, String, i64)> = sqlx::query_as(
        "SELECT c.collection_id, c.owner_user_id, c.name, count(ci.id)::bigint \
         FROM collections c LEFT JOIN collection_items ci ON ci.collection_id = c.collection_id \
         GROUP BY c.collection_id ORDER BY c.updated_at DESC",
    )
    .fetch_all(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询片单排序列表失败: {e}")))?;

    let assignments = load_assignments(&st.pool, &auth).await?;
    let mut order_idx: HashMap<String, usize> = HashMap::new();
    for (i, k) in order.iter().enumerate() {
        order_idx.insert(k.clone(), i);
    }

    let mut items = Vec::new();
    for (cid, owner_uid, name, cnt) in cols {
        if !owner_visible(owner_uid, &auth) {
            continue;
        }
        let eid = format!("col_{}", cid.simple());
        let assign = assignments.get(&eid).map(String::as_str).unwrap_or("");
        let is_av = is_av_collection(&name, assign);
        let is_mid = is_midnight_collection(&name, assign);
        let eff_assign = if assign.is_empty() {
            if is_mid { "midnight" } else { "my" }
        } else {
            assign
        };
        match scope {
            SpaceScope::Av if !is_av => continue,
            SpaceScope::Midnight => {
                // 午夜模式下，归属「午夜剧场」的片单放在午夜剧场容器内，不重复占「我的片单」排序列表
                if !is_mid || eff_assign == "midnight" {
                    continue;
                }
            }
            SpaceScope::Regular if is_av || is_mid || is_moved_collection_name(&name) => continue,
            _ => {}
        }
        items.push(json!({
            "id": eid,
            "name": name,
            "kind": "custom",
            "count": cnt,
            "visible": !hidden_set.contains(&eid),
            "deletable": true,
        }));
    }

    // 同步纳入已启用映射的智能片单（uspl_*），与 Python `_root_boxsets_all_my` 1:1 对齐
    let smart_playlists: Vec<Value> = get_state(&st.pool, "smart_playlists")
        .await
        .ok()
        .flatten()
        .and_then(|v| v.get("items").and_then(Value::as_array).cloned())
        .unwrap_or_default();
    if !smart_playlists.is_empty() {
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
        crate::core_routes::push_space_filter(&mut qb, scope);
        let works: Vec<vl_db::models::WorkRow> = qb
            .build_query_as()
            .fetch_all(&st.pool)
            .await
            .unwrap_or_default();
        let curated_erotic_wids = if matches!(scope, SpaceScope::Midnight) {
            crate::core_routes::works::load_curated_erotic_ids(&st.pool).await
        } else {
            HashSet::new()
        };
        for sp in smart_playlists {
            if sp.get("map_to_emby").and_then(Value::as_bool) == Some(false) {
                continue;
            }
            let sp_id = sp.get("id").and_then(Value::as_str).unwrap_or("").trim();
            if sp_id.is_empty() {
                continue;
            }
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
            let eid = format!("uspl_{sp_id}");
            let assign = assignments.get(&eid).map(String::as_str).unwrap_or("");
            let eff_assign = if assign.is_empty() {
                if is_mid { "midnight" } else { "my" }
            } else {
                assign
            };
            match scope {
                SpaceScope::Av if !is_av => continue,
                SpaceScope::Midnight => {
                    if !is_mid || eff_assign == "midnight" {
                        continue;
                    }
                }
                SpaceScope::Regular if is_av || is_mid => continue,
                _ => {}
            }
            let matched = crate::core_routes::works::eval_smart_playlist_rule(
                works.clone(),
                &rule,
                &curated_erotic_wids,
            );
            items.push(json!({
                "id": eid,
                "name": sp.get("name").and_then(Value::as_str).unwrap_or(""),
                "kind": "smart_rule",
                "count": matched.len(),
                "visible": !hidden_set.contains(&eid),
                "deletable": true,
            }));
        }
    }

    if !order_idx.is_empty() {
        items.sort_by_key(|it| {
            let id = it.get("id").and_then(Value::as_str).unwrap_or("");
            order_idx.get(id).copied().unwrap_or(999_999)
        });
    }

    Ok(Json(json!({ "items": items, "hidden": hidden })))
}

async fn reorder_collections(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<CollectionsReorderReq>,
) -> VlResult<Json<Value>> {
    let auth = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let scope = SpaceScope::from_web_mode_fail_closed(
        body.space.as_deref().or(body.adult_mode.as_deref()),
    );
    enforce_space_access(&auth, scope)?;
    let mode_key = collections_mode_key(scope);

    let mut clean_order = Vec::new();
    let mut seen = HashSet::new();
    for raw in &body.order {
        let val = raw.trim();
        if !val.is_empty() && seen.insert(val.to_string()) {
            clean_order.push(val.to_string());
        }
    }

    let key = personal_state_key(&auth, "collections_order");
    let existing_root = get_state(&st.pool, &key)
        .await?
        .and_then(|v| v.as_object().cloned())
        .unwrap_or_default();

    let existing_hidden = if let Some(ref h) = body.hidden {
        let mut out = Vec::new();
        let mut hs = HashSet::new();
        for x in h {
            let t = x.trim();
            if !t.is_empty() && hs.insert(t.to_string()) {
                out.push(t.to_string());
            }
        }
        out
    } else {
        extract_mode_entry(&existing_root, scope).1
    };

    // 统一以标准三模式键 living_room / midnight_only / av_only 落库（兼容旧 regular/midnight/av 迁移）
    let mut mode_orders = serde_json::Map::new();
    for sp in SpaceScope::ALL {
        let mk = collections_mode_key(sp);
        let (ord, hid) = extract_mode_entry(&existing_root, sp);
        mode_orders.insert(mk.to_string(), json!({ "order": ord, "hidden": hid }));
    }
    mode_orders.insert(
        mode_key.to_string(),
        json!({ "order": clean_order, "hidden": existing_hidden }),
    );

    let stored_mm = load_stored_midnight_mode(&st.pool, &auth).await;
    let (top_order, top_hidden) = mode_orders
        .get(stored_mm)
        .and_then(Value::as_object)
        .map(|o| (parse_str_vec(o, "order"), parse_str_vec(o, "hidden")))
        .unwrap_or_else(|| (clean_order.clone(), existing_hidden.clone()));

    let next_val = json!({
        "order": top_order,
        "hidden": top_hidden,
        "mode_orders": Value::Object(mode_orders),
    });
    set_state(&st.pool, &key, &next_val).await?;
    st.cache.invalidate_all();

    Ok(Json(json!({
        "ok": true,
        "mode": mode_key,
        "order": clean_order,
        "hidden": existing_hidden,
    })))
}

async fn set_collection_assignment(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<CollectionAssignmentReq>,
) -> VlResult<Json<Value>> {
    let auth = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let box_id = body.boxset_id.trim();
    let ckey = body.container_key.trim();
    if !ckey.is_empty() && !is_valid_assignment(ckey) {
        return Err(VlError::BadRequest(format!("unknown container_key: {ckey}")));
    }

    let mut is_mid = false;
    if let Some(hex_part) = box_id.strip_prefix("col_") {
        let cid = parse_uuid(hex_part, "boxset_id")?;
        let row_opt: Option<(Option<Uuid>, String)> =
            sqlx::query_as("SELECT owner_user_id, name FROM collections WHERE collection_id = $1")
                .bind(cid)
                .fetch_optional(&st.pool)
                .await
                .map_err(|e| VlError::Db(format!("查询片单失败: {e}")))?;
        let Some((owner_uid, name)) = row_opt else {
            return Err(VlError::NotFound("custom collection not found".into()));
        };
        if !owner_visible(owner_uid, &auth) {
            return Err(VlError::NotFound("custom collection not found".into()));
        }
        let cur_assign = load_assignments(&st.pool, &auth).await?;
        is_mid = is_midnight_collection_name(&name)
            || cur_assign.get(box_id).map(String::as_str) == Some("midnight");
    } else if !box_id.starts_with("uspl_") {
        return Err(VlError::BadRequest("boxset_id must be a custom collection".into()));
    }

    if is_mid
        && body
            .space
            .as_deref()
            .or(body.adult_mode.as_deref())
            .map(|m| matches!(m.trim().to_ascii_lowercase().as_str(), "only" | "midnight" | "midnight_only"))
            .unwrap_or(false)
        && matches!(ckey, "chinese_movies" | "foreign_movies")
    {
        return Err(VlError::BadRequest("午夜模式下不能归属华语电影或外语电影".into()));
    }

    let items = save_assignment(&st.pool, &auth, box_id, ckey).await?;
    st.cache.invalidate_all();

    Ok(Json(json!({
        "ok": true,
        "boxset_id": box_id,
        "container_key": ckey,
        "assignment_label": assignment_label(ckey),
        "assignments": items,
    })))
}

async fn create_collection(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<CollectionCreateReq>,
) -> VlResult<Json<Value>> {
    let auth = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let name = body.name.trim();
    if name.is_empty() || name.chars().count() > 200 {
        return Err(VlError::BadRequest("片单名称长度须在 1-200 字符之间".into()));
    }
    let owner_uid: Option<Uuid> = if auth.is_super() {
        None
    } else {
        Some(auth.user.user_id)
    };
    let cid = Uuid::new_v4();
    sqlx::query(
        "INSERT INTO collections (collection_id, owner_user_id, name, description, kind, rule_json, created_at, updated_at) \
         VALUES ($1, $2, $3, $4, 'manual', '{}'::jsonb, NOW(), NOW())",
    )
    .bind(cid)
    .bind(owner_uid)
    .bind(name)
    .bind(body.description.trim())
    .execute(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("创建片单失败: {e}")))?;

    st.cache.invalidate_all();
    Ok(Json(json!({
        "collection_id": cid.to_string(),
        "name": name,
    })))
}

async fn add_work_to_collection(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(collection_id): Path<String>,
    Json(body): Json<CollectionAddWorkReq>,
) -> VlResult<Json<Value>> {
    let auth = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let cid = parse_uuid(&collection_id, "uuid")?;
    let wid = parse_uuid(&body.work_id, "uuid")?;

    let mut tx = st
        .pool
        .begin()
        .await
        .map_err(|e| VlError::Db(format!("开启添加片单作品事务失败: {e}")))?;

    let col: Option<(Option<Uuid>,)> =
        sqlx::query_as("SELECT owner_user_id FROM collections WHERE collection_id = $1")
            .bind(cid)
            .fetch_optional(&mut *tx)
            .await
            .map_err(|e| VlError::Db(format!("查询片单失败: {e}")))?;
    let Some((owner_uid,)) = col else {
        return Err(VlError::NotFound("collection or work not found".into()));
    };
    if !owner_visible(owner_uid, &auth) {
        return Err(VlError::NotFound("collection or work not found".into()));
    }

    let work_exists: Option<(Uuid,)> =
        sqlx::query_as("SELECT work_id FROM works WHERE work_id = $1")
            .bind(wid)
            .fetch_optional(&mut *tx)
            .await
            .map_err(|e| VlError::Db(format!("查询作品失败: {e}")))?;
    if work_exists.is_none() {
        return Err(VlError::NotFound("collection or work not found".into()));
    }

    sqlx::query(
        "INSERT INTO collection_items (id, collection_id, work_id, sort_order, note, created_at) \
         VALUES ($1, $2, $3, 0, '', NOW()) \
         ON CONFLICT (collection_id, work_id) DO NOTHING",
    )
    .bind(Uuid::new_v4())
    .bind(cid)
    .bind(wid)
    .execute(&mut *tx)
    .await
    .map_err(|e| VlError::Db(format!("添加片单作品失败: {e}")))?;

    sqlx::query("UPDATE collections SET updated_at = NOW() WHERE collection_id = $1")
        .bind(cid)
        .execute(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("更新片单时间戳失败: {e}")))?;

    tx.commit()
        .await
        .map_err(|e| VlError::Db(format!("提交添加片单作品事务失败: {e}")))?;

    st.cache.invalidate_all();
    Ok(Json(json!({ "ok": true })))
}

async fn remove_work_from_collection(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path((collection_id, work_id)): Path<(String, String)>,
) -> VlResult<Json<Value>> {
    let auth = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let cid = parse_uuid(&collection_id, "uuid")?;
    let wid = parse_uuid(&work_id, "uuid")?;

    let mut tx = st
        .pool
        .begin()
        .await
        .map_err(|e| VlError::Db(format!("开启移除片单作品事务失败: {e}")))?;

    let col: Option<(Option<Uuid>,)> =
        sqlx::query_as("SELECT owner_user_id FROM collections WHERE collection_id = $1")
            .bind(cid)
            .fetch_optional(&mut *tx)
            .await
            .map_err(|e| VlError::Db(format!("查询片单失败: {e}")))?;
    let Some((owner_uid,)) = col else {
        return Err(VlError::NotFound("collection not found".into()));
    };
    if !owner_visible(owner_uid, &auth) {
        return Err(VlError::NotFound("collection not found".into()));
    }

    sqlx::query("DELETE FROM collection_items WHERE collection_id = $1 AND work_id = $2")
        .bind(cid)
        .bind(wid)
        .execute(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("移除片单作品失败: {e}")))?;
    sqlx::query("UPDATE collections SET updated_at = NOW() WHERE collection_id = $1")
        .bind(cid)
        .execute(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("更新片单时间戳失败: {e}")))?;

    tx.commit()
        .await
        .map_err(|e| VlError::Db(format!("提交移除片单作品事务失败: {e}")))?;

    st.cache.invalidate_all();
    Ok(Json(json!({ "ok": true })))
}

async fn rename_collection(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(collection_id): Path<String>,
    Json(body): Json<CollectionRenameReq>,
) -> VlResult<Json<Value>> {
    let auth = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let cid = parse_uuid(&collection_id, "uuid")?;
    let new_name = body.name.trim();
    if new_name.is_empty() || new_name.chars().count() > 200 {
        return Err(VlError::BadRequest("片单名称长度须在 1-200 字符之间".into()));
    }

    let mut tx = st
        .pool
        .begin()
        .await
        .map_err(|e| VlError::Db(format!("开启片单改名事务失败: {e}")))?;

    let row_opt: Option<(Option<Uuid>, String)> =
        sqlx::query_as("SELECT owner_user_id, name FROM collections WHERE collection_id = $1 FOR UPDATE")
            .bind(cid)
            .fetch_optional(&mut *tx)
            .await
            .map_err(|e| VlError::Db(format!("查询片单失败: {e}")))?;
    let Some((owner_uid, old_name)) = row_opt else {
        return Err(VlError::NotFound("collection not found".into()));
    };
    if !owner_visible(owner_uid, &auth) {
        return Err(VlError::NotFound("collection not found".into()));
    }

    if let Some(ref desc) = body.description {
        sqlx::query(
            "UPDATE collections SET name = $2, description = $3, updated_at = NOW() WHERE collection_id = $1",
        )
        .bind(cid)
        .bind(new_name)
        .bind(desc.trim())
        .execute(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("更新片单失败: {e}")))?;
    } else {
        sqlx::query("UPDATE collections SET name = $2, updated_at = NOW() WHERE collection_id = $1")
            .bind(cid)
            .bind(new_name)
            .execute(&mut *tx)
            .await
            .map_err(|e| VlError::Db(format!("更新片单名称失败: {e}")))?;
    }

    tx.commit()
        .await
        .map_err(|e| VlError::Db(format!("提交片单改名事务失败: {e}")))?;

    let cid_hex = cid.simple().to_string();
    let mut orig_map = load_original_names(&st.pool, &auth).await?;
    if new_name != old_name && !orig_map.contains_key(&cid_hex) {
        orig_map.insert(cid_hex.clone(), old_name.clone());
        let ok_key = personal_state_key(&auth, "collection_original_names");
        let items_json: serde_json::Map<String, Value> = orig_map
            .iter()
            .map(|(k, v)| (k.clone(), Value::String(v.clone())))
            .collect();
        set_state(&st.pool, &ok_key, &json!({ "items": items_json })).await?;
    }

    // 午夜隔离保全
    if is_midnight_collection_name(&old_name) && !is_midnight_collection_name(new_name) {
        let assigns = load_assignments(&st.pool, &auth).await?;
        let eid = format!("col_{cid_hex}");
        if !assigns.contains_key(&eid) {
            let _ = save_assignment(&st.pool, &auth, &eid, "midnight").await?;
        }
    }

    let original_name = orig_map.get(&cid_hex).cloned().unwrap_or_default();
    st.cache.invalidate_all();

    Ok(Json(json!({
        "ok": true,
        "collection_id": cid.to_string(),
        "name": new_name,
        "original_name": original_name,
        "is_renamed": !original_name.is_empty() && original_name != new_name,
    })))
}

async fn delete_collection(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(collection_id): Path<String>,
) -> VlResult<Json<Value>> {
    let auth = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let cid = parse_uuid(&collection_id, "uuid")?;

    let mut tx = st
        .pool
        .begin()
        .await
        .map_err(|e| VlError::Db(format!("开启删除片单事务失败: {e}")))?;

    let row_opt: Option<(Option<Uuid>,)> =
        sqlx::query_as("SELECT owner_user_id FROM collections WHERE collection_id = $1 FOR UPDATE")
            .bind(cid)
            .fetch_optional(&mut *tx)
            .await
            .map_err(|e| VlError::Db(format!("查询片单失败: {e}")))?;
    let Some((owner_uid,)) = row_opt else {
        return Err(VlError::NotFound("collection not found".into()));
    };
    if !owner_visible(owner_uid, &auth) {
        return Err(VlError::NotFound("collection not found".into()));
    }

    sqlx::query("DELETE FROM collection_items WHERE collection_id = $1")
        .bind(cid)
        .execute(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("删除片单成员失败: {e}")))?;
    sqlx::query("DELETE FROM collections WHERE collection_id = $1")
        .bind(cid)
        .execute(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("删除片单失败: {e}")))?;

    tx.commit()
        .await
        .map_err(|e| VlError::Db(format!("提交删除片单事务失败: {e}")))?;

    let eid = format!("col_{}", cid.simple());
    let _ = save_assignment(&st.pool, &auth, &eid, "").await?;
    st.cache.invalidate_all();

    Ok(Json(json!({ "ok": true })))
}
