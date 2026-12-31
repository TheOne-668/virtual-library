use std::collections::{HashMap, HashSet};

use axum::extract::{Path, State};
use axum::http::{HeaderMap, Uri};
use axum::{Extension, Json};
use serde_json::{json, Value};
use sqlx::QueryBuilder;
use uuid::Uuid;
use vl_core::{SpaceScope, VlError, VlResult};
use vl_db::repo::app_state::get_state;

use crate::auth::require_emby_auth;
use crate::helpers::{
    det_id, json_str_vec, load_av_meta_map, load_server_id, push_space_filter, query_param_ci,
    require_space,
};
use crate::views::build_views_payload;
use crate::{EmbyState, RequestSpace};

/// `GET /Items/Counts` & `/emby/Items/Counts`
pub async fn items_counts(
    State(st): State<EmbyState>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<Json<Value>> {
    let scope = require_space(space)?;
    let _user = require_emby_auth(&st, &headers, uri.query(), Some(scope)).await?;

    let mut w_qb = QueryBuilder::new(
        "SELECT \
            COALESCE(SUM(CASE WHEN (COALESCE(w.classification_state,'normal')='av' OR lower(w.media_type)='movie') THEN 1 ELSE 0 END), 0)::bigint, \
            COALESCE(SUM(CASE WHEN (COALESCE(w.classification_state,'normal')<>'av' AND lower(w.media_type)<>'movie') THEN 1 ELSE 0 END), 0)::bigint \
         FROM works w WHERE 1=1",
    );
    push_space_filter(&mut w_qb, scope);
    let (movies, series): (i64, i64) = w_qb
        .build_query_as()
        .fetch_one(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("统计作品数失败: {e}")))?;

    let episodes: i64 = if scope == SpaceScope::Av {
        0
    } else {
        let mut e_qb = QueryBuilder::new(
            "SELECT count(e.episode_id)::bigint FROM episodes e \
             JOIN works w ON w.work_id = e.work_id WHERE COALESCE(w.classification_state,'normal') <> 'av'",
        );
        push_space_filter(&mut e_qb, scope);
        e_qb.build_query_as::<(i64,)>()
            .fetch_one(&st.pool)
            .await
            .map(|(n,)| n)
            .unwrap_or(0)
    };

    let views = build_views_payload(&st, scope).await?;
    let boxsets = views
        .get("Items")
        .and_then(|v| v.as_array())
        .map(|a| a.len() as i64)
        .unwrap_or(0);

    Ok(Json(json!({
        "MovieCount": movies,
        "SeriesCount": series,
        "EpisodeCount": episodes,
        "GameCount": 0,
        "ArtistCount": 0,
        "ProgramCount": 0,
        "GameSystemCount": 0,
        "TrailerCount": 0,
        "SongCount": 0,
        "AlbumCount": 0,
        "MusicVideoCount": 0,
        "BoxSetCount": boxsets,
        "BookCount": 0,
        "ItemCount": movies + series + episodes,
    })))
}

/// `GET /Genres` & `/emby/Genres`
pub async fn list_genres(
    State(st): State<EmbyState>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<Json<Value>> {
    let scope = require_space(space)?;
    let _user = require_emby_auth(&st, &headers, uri.query(), Some(scope)).await?;
    let sid = load_server_id(&st.pool).await;
    let items = compute_genres(&st, scope, &sid).await?;
    let total = items.len();
    Ok(Json(json!({ "Items": items, "TotalRecordCount": total })))
}

pub async fn compute_genres(st: &EmbyState, scope: SpaceScope, sid: &str) -> VlResult<Vec<Value>> {
    let mut qb = QueryBuilder::new(
        "SELECT w.work_id, COALESCE(w.genres, '[]'::jsonb) FROM works w WHERE 1=1",
    );
    push_space_filter(&mut qb, scope);
    let rows: Vec<(Uuid, Value)> = qb
        .build_query_as()
        .fetch_all(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("查询 Genres 失败: {e}")))?;

    let mut counts: HashMap<String, i64> = HashMap::new();
    if scope == SpaceScope::Av {
        let wids: Vec<Uuid> = rows.iter().map(|(id, _)| *id).collect();
        let amap = load_av_meta_map(&st.pool, &wids).await;
        for (wid, _g) in rows {
            if let Some(am) = amap.get(&wid) {
                let mut seen = HashSet::new();
                if !am.primary_av_category.is_empty() && seen.insert(am.primary_av_category.clone())
                {
                    *counts.entry(am.primary_av_category.clone()).or_insert(0) += 1;
                }
                for vc in json_str_vec(&am.version_categories) {
                    if seen.insert(vc.clone()) {
                        *counts.entry(vc).or_insert(0) += 1;
                    }
                }
            }
        }
    } else {
        for (_wid, g) in rows {
            let mut seen = HashSet::new();
            for gs in json_str_vec(&g) {
                if seen.insert(gs.clone()) {
                    *counts.entry(gs).or_insert(0) += 1;
                }
            }
        }
    }

    let mut pairs: Vec<(String, i64)> = counts.into_iter().collect();
    pairs.sort_by(|a, b| b.1.cmp(&a.1).then_with(|| a.0.cmp(&b.0)));

    Ok(pairs
        .into_iter()
        .map(|(g, cnt)| {
            let id = det_id("genre", &g);
            json!({
                "Name": g,
                "ServerId": sid,
                "Id": id,
                "Type": "Genre",
                "ChildCount": cnt,
                "RecursiveItemCount": cnt,
                "ImageTags": { "Primary": &id[..12] },
                "PrimaryImageAspectRatio": 0.6666667,
            })
        })
        .collect())
}

/// `GET /Years` & `/emby/Years`
pub async fn list_years(
    State(st): State<EmbyState>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<Json<Value>> {
    let scope = require_space(space)?;
    let _user = require_emby_auth(&st, &headers, uri.query(), Some(scope)).await?;
    let sid = load_server_id(&st.pool).await;
    let items = compute_years(&st, scope, &sid).await?;
    let total = items.len();
    Ok(Json(json!({ "Items": items, "TotalRecordCount": total })))
}

pub async fn compute_years(st: &EmbyState, scope: SpaceScope, sid: &str) -> VlResult<Vec<Value>> {
    let mut qb = QueryBuilder::new(
        "SELECT w.year, count(*)::bigint FROM works w WHERE w.year IS NOT NULL",
    );
    push_space_filter(&mut qb, scope);
    qb.push(" GROUP BY w.year ORDER BY w.year DESC");
    let rows: Vec<(i32, i64)> = qb
        .build_query_as()
        .fetch_all(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("查询 Years 失败: {e}")))?;

    Ok(rows
        .into_iter()
        .map(|(y, cnt)| {
            let ys = y.to_string();
            let id = det_id("year", &ys);
            json!({
                "Name": ys,
                "ServerId": sid,
                "Id": id,
                "Type": "Year",
                "ChildCount": cnt,
                "RecursiveItemCount": cnt,
                "ImageTags": { "Primary": &id[..12] },
            })
        })
        .collect())
}

/// 加载当前空间的收藏人物集合（隔离 scope）。
pub async fn load_fav_person_ids(st: &EmbyState, scope: SpaceScope) -> HashSet<String> {
    let mut out = HashSet::new();
    let target_scope = scope.as_str();
    let val = get_state(&st.pool, "favorite_persons").await.ok().flatten();
    if let Some(items) = val.and_then(|v| v.get("items").and_then(|a| a.as_array()).cloned()) {
        for p in items {
            let sc = p
                .get("scope")
                .and_then(|v| v.as_str())
                .unwrap_or("regular");
            if !sc.eq_ignore_ascii_case(target_scope) {
                continue;
            }
            let pid = p
                .get("person_id")
                .and_then(|v| v.as_str())
                .map(str::to_lowercase)
                .or_else(|| {
                    p.get("name")
                        .and_then(|v| v.as_str())
                        .map(|n| det_id("person", n).to_lowercase())
                });
            if let Some(id) = pid {
                out.insert(id);
            }
        }
    }
    out
}

/// 扫描当前空间演职员聚合表 `(pid -> (name, role, ptype, count))`。
async fn aggregate_persons(
    st: &EmbyState,
    scope: SpaceScope,
) -> VlResult<HashMap<String, (String, String, String, i64)>> {
    let mut qb = QueryBuilder::new(
        "SELECT w.work_id, COALESCE(w.meta_json, '{}'::jsonb) FROM works w WHERE 1=1",
    );
    push_space_filter(&mut qb, scope);
    let rows: Vec<(Uuid, Value)> = qb
        .build_query_as()
        .fetch_all(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("查询 Persons 失败: {e}")))?;

    let av_map = if scope == SpaceScope::Av {
        let wids: Vec<Uuid> = rows.iter().map(|(id, _)| *id).collect();
        load_av_meta_map(&st.pool, &wids).await
    } else {
        HashMap::new()
    };

    let mut out: HashMap<String, (String, String, String, i64)> = HashMap::new();
    for (wid, meta) in rows {
        let mut seen_work = HashSet::new();
        for key in ["people", "av_people"] {
            if let Some(arr) = meta.get(key).and_then(|v| v.as_array()) {
                for p in arr {
                    let name = p
                        .get("Name")
                        .or_else(|| p.get("name"))
                        .and_then(|v| v.as_str())
                        .unwrap_or("")
                        .trim();
                    if name.is_empty() {
                        continue;
                    }
                    let pid = det_id("person", name);
                    if !seen_work.insert(pid.clone()) {
                        continue;
                    }
                    let ptype = p
                        .get("Type")
                        .or_else(|| p.get("type"))
                        .and_then(|v| v.as_str())
                        .unwrap_or("Actor")
                        .to_string();
                    let role = p
                        .get("Role")
                        .or_else(|| p.get("role"))
                        .and_then(|v| v.as_str())
                        .unwrap_or(if ptype.eq_ignore_ascii_case("Director") {
                            "导演"
                        } else {
                            "演员"
                        })
                        .to_string();
                    out.entry(pid)
                        .and_modify(|e| e.3 += 1)
                        .or_insert_with(|| (name.to_string(), role, ptype, 1));
                }
            }
        }
        if let Some(am) = av_map.get(&wid) {
            for act in json_str_vec(&am.actresses) {
                let pid = det_id("person", &act);
                if seen_work.insert(pid.clone()) {
                    out.entry(pid)
                        .and_modify(|e| e.3 += 1)
                        .or_insert_with(|| (act, "女优".into(), "Actor".into(), 1));
                }
            }
        }
    }
    Ok(out)
}

/// `GET /Persons` & `/emby/Persons`
pub async fn list_persons(
    State(st): State<EmbyState>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<Json<Value>> {
    let scope = require_space(space)?;
    let _user = require_emby_auth(&st, &headers, uri.query(), Some(scope)).await?;
    let sid = load_server_id(&st.pool).await;
    let q = query_param_ci(uri.query(), "SearchTerm")
        .unwrap_or_default()
        .trim()
        .to_lowercase();
    let filters = query_param_ci(uri.query(), "Filters").unwrap_or_default();
    let is_fav_q = query_param_ci(uri.query(), "IsFavorite")
        .map(|s| s.eq_ignore_ascii_case("true") || s == "1");
    let want_fav = is_fav_q == Some(true)
        || filters
            .split(',')
            .any(|f| f.trim().eq_ignore_ascii_case("isfavorite"));
    let ptypes: HashSet<String> = query_param_ci(uri.query(), "PersonTypes")
        .unwrap_or_default()
        .split(',')
        .map(|s| s.trim().to_lowercase())
        .filter(|s| !s.is_empty())
        .collect();
    let start = query_param_ci(uri.query(), "StartIndex")
        .and_then(|s| s.parse::<usize>().ok())
        .unwrap_or(0);
    let limit = query_param_ci(uri.query(), "Limit")
        .and_then(|s| s.parse::<usize>().ok())
        .unwrap_or(0);

    let fav_ids = load_fav_person_ids(&st, scope).await;
    let agg = aggregate_persons(&st, scope).await?;

    let mut rows: Vec<(String, String, String, i64, bool)> = Vec::new();
    for (pid, (name, role, ptype, cnt)) in agg {
        let is_fav = fav_ids.contains(&pid.to_lowercase());
        if want_fav && !is_fav {
            continue;
        }
        if is_fav_q == Some(false) && is_fav {
            continue;
        }
        if !q.is_empty() && !name.to_lowercase().contains(&q) {
            continue;
        }
        if !ptypes.is_empty() && !ptypes.contains(&ptype.to_lowercase()) {
            continue;
        }
        rows.push((pid, name, role, cnt, is_fav));
    }
    rows.sort_by(|a, b| b.3.cmp(&a.3).then_with(|| a.1.cmp(&b.1)));
    let total = rows.len();
    let max_take = if limit > 0 { limit } else { 5000 };
    let items: Vec<Value> = rows
        .into_iter()
        .skip(start)
        .take(max_take)
        .map(|(pid, name, role, cnt, is_fav)| {
            json!({
                "Name": name,
                "ServerId": sid,
                "Id": pid,
                "Type": "Person",
                "Role": role,
                "ChildCount": cnt,
                "RecursiveItemCount": cnt,
                "PrimaryImageAspectRatio": 0.6666667,
                "ImageTags": { "Primary": &pid[..12] },
                "UserData": {
                    "IsFavorite": is_fav,
                    "PlaybackPositionTicks": 0,
                    "PlayCount": 0,
                    "Played": false,
                    "Key": pid,
                }
            })
        })
        .collect();

    Ok(Json(json!({
        "Items": items,
        "TotalRecordCount": total,
        "StartIndex": start,
    })))
}

/// `GET /Persons/{person_name}` & `/emby/Persons/{person_name}`
pub async fn get_person_by_name(
    State(st): State<EmbyState>,
    Path(person_name): Path<String>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<Json<Value>> {
    let scope = require_space(space)?;
    let _user = require_emby_auth(&st, &headers, uri.query(), Some(scope)).await?;
    let sid = load_server_id(&st.pool).await;
    let target = det_id("person", person_name.trim());
    let agg = aggregate_persons(&st, scope).await?;
    let fav_ids = load_fav_person_ids(&st, scope).await;
    if let Some((name, role, _ptype, cnt)) = agg.get(&target) {
        let is_fav = fav_ids.contains(&target.to_lowercase());
        return Ok(Json(json!({
            "Name": name,
            "ServerId": sid,
            "Id": target,
            "Type": "Person",
            "Role": role,
            "ChildCount": cnt,
            "RecursiveItemCount": cnt,
            "PrimaryImageAspectRatio": 0.6666667,
            "ImageTags": { "Primary": &target[..12] },
            "UserData": {
                "IsFavorite": is_fav,
                "PlaybackPositionTicks": 0,
                "PlayCount": 0,
                "Played": false,
                "Key": target,
            }
        })));
    }
    Err(VlError::NotFound("person not found".into()))
}

async fn list_named_entities(
    st: &EmbyState,
    scope: SpaceScope,
    typ: &str,
    search: &str,
    start: usize,
    limit: usize,
) -> VlResult<(Vec<Value>, usize)> {
    let sid = load_server_id(&st.pool).await;
    let q = search.trim().to_lowercase();
    let mut counts: HashMap<String, i64> = HashMap::new();

    if typ == "Studio" {
        let mut qb = QueryBuilder::new(
            "SELECT w.work_id, COALESCE(w.meta_json->'studios', '[]'::jsonb) FROM works w WHERE 1=1",
        );
        push_space_filter(&mut qb, scope);
        let rows: Vec<(Uuid, Value)> = qb
            .build_query_as()
            .fetch_all(&st.pool)
            .await
            .map_err(|e| VlError::Db(format!("查询 Studios 失败: {e}")))?;
        let av_map = if scope == SpaceScope::Av {
            let wids: Vec<Uuid> = rows.iter().map(|(id, _)| *id).collect();
            load_av_meta_map(&st.pool, &wids).await
        } else {
            HashMap::new()
        };
        for (wid, sjson) in rows {
            let mut seen = HashSet::new();
            if let Some(arr) = sjson.as_array() {
                for x in arr {
                    let nm = x
                        .get("Name")
                        .and_then(|v| v.as_str())
                        .or_else(|| x.as_str())
                        .unwrap_or("")
                        .trim();
                    if !nm.is_empty() && seen.insert(nm.to_lowercase()) {
                        if q.is_empty() || nm.to_lowercase().contains(&q) {
                            *counts.entry(nm.to_string()).or_insert(0) += 1;
                        }
                    }
                }
            }
            if let Some(am) = av_map.get(&wid) {
                let nm = am.studio.trim();
                if !nm.is_empty() && seen.insert(nm.to_lowercase()) {
                    if q.is_empty() || nm.to_lowercase().contains(&q) {
                        *counts.entry(nm.to_string()).or_insert(0) += 1;
                    }
                }
            }
        }
    } else {
        let mut qb = QueryBuilder::new(
            "SELECT w.work_id, COALESCE(w.intake_tags, '[]'::jsonb), COALESCE(w.personal_tags, '[]'::jsonb) \
             FROM works w WHERE 1=1",
        );
        push_space_filter(&mut qb, scope);
        let rows: Vec<(Uuid, Value, Value)> = qb
            .build_query_as()
            .fetch_all(&st.pool)
            .await
            .map_err(|e| VlError::Db(format!("查询 Tags 失败: {e}")))?;
        let av_map = if scope == SpaceScope::Av {
            let wids: Vec<Uuid> = rows.iter().map(|(id, _, _)| *id).collect();
            load_av_meta_map(&st.pool, &wids).await
        } else {
            HashMap::new()
        };
        for (wid, it, pt) in rows {
            let mut seen = HashSet::new();
            for nm in json_str_vec(&it).into_iter().chain(json_str_vec(&pt)) {
                if seen.insert(nm.clone()) && (q.is_empty() || nm.to_lowercase().contains(&q)) {
                    *counts.entry(nm).or_insert(0) += 1;
                }
            }
            if let Some(am) = av_map.get(&wid) {
                for nm in json_str_vec(&am.av_tags) {
                    if seen.insert(nm.clone()) && (q.is_empty() || nm.to_lowercase().contains(&q))
                    {
                        *counts.entry(nm).or_insert(0) += 1;
                    }
                }
            }
        }
    }

    let prefix = if typ == "Studio" { "studio" } else { "tag" };
    let mut pairs: Vec<(String, i64)> = counts.into_iter().collect();
    pairs.sort_by(|a, b| b.1.cmp(&a.1).then_with(|| a.0.cmp(&b.0)));
    let total = pairs.len();
    let max_take = if limit > 0 { limit } else { total };
    let items: Vec<Value> = pairs
        .into_iter()
        .skip(start)
        .take(max_take)
        .map(|(nm, cnt)| {
            let eid = det_id(prefix, &nm);
            json!({
                "Name": nm,
                "ServerId": sid,
                "Id": eid,
                "Type": typ,
                "ChildCount": cnt,
                "RecursiveItemCount": cnt,
                "ImageTags": { "Primary": &eid[..12] },
                "PrimaryImageAspectRatio": 0.6666667,
                "UserData": { "IsFavorite": false, "Played": false, "Key": eid },
            })
        })
        .collect();
    Ok((items, total))
}

/// `GET /Studios` & `/emby/Studios`
pub async fn list_studios(
    State(st): State<EmbyState>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<Json<Value>> {
    let scope = require_space(space)?;
    let _user = require_emby_auth(&st, &headers, uri.query(), Some(scope)).await?;
    let q = query_param_ci(uri.query(), "SearchTerm").unwrap_or_default();
    let start = query_param_ci(uri.query(), "StartIndex")
        .and_then(|s| s.parse::<usize>().ok())
        .unwrap_or(0);
    let limit = query_param_ci(uri.query(), "Limit")
        .and_then(|s| s.parse::<usize>().ok())
        .unwrap_or(0);
    let (items, total) = list_named_entities(&st, scope, "Studio", &q, start, limit).await?;
    Ok(Json(json!({
        "Items": items,
        "TotalRecordCount": total,
        "StartIndex": start,
    })))
}

/// `GET /Tags` & `/emby/Tags`
pub async fn list_tags(
    State(st): State<EmbyState>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<Json<Value>> {
    let scope = require_space(space)?;
    let _user = require_emby_auth(&st, &headers, uri.query(), Some(scope)).await?;
    let q = query_param_ci(uri.query(), "SearchTerm").unwrap_or_default();
    let start = query_param_ci(uri.query(), "StartIndex")
        .and_then(|s| s.parse::<usize>().ok())
        .unwrap_or(0);
    let limit = query_param_ci(uri.query(), "Limit")
        .and_then(|s| s.parse::<usize>().ok())
        .unwrap_or(0);
    let (items, total) = list_named_entities(&st, scope, "Tag", &q, start, limit).await?;
    Ok(Json(json!({
        "Items": items,
        "TotalRecordCount": total,
        "StartIndex": start,
    })))
}

/// `GET /Items/Filters` & `/Items/Filters2` (+ `/emby/...`)
pub async fn items_filters(
    State(st): State<EmbyState>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<Json<Value>> {
    let scope = require_space(space)?;
    let _user = require_emby_auth(&st, &headers, uri.query(), Some(scope)).await?;
    let sid = load_server_id(&st.pool).await;
    let genres: Vec<String> = compute_genres(&st, scope, &sid)
        .await?
        .into_iter()
        .filter_map(|v| v.get("Name").and_then(|x| x.as_str()).map(ToOwned::to_owned))
        .collect();
    let years: Vec<i32> = compute_years(&st, scope, &sid)
        .await?
        .into_iter()
        .filter_map(|v| v.get("Name").and_then(|x| x.as_str()).and_then(|s| s.parse().ok()))
        .collect();
    let (tag_vals, _) = list_named_entities(&st, scope, "Tag", "", 0, 0).await?;
    let tags: Vec<String> = tag_vals
        .into_iter()
        .filter_map(|v| v.get("Name").and_then(|x| x.as_str()).map(ToOwned::to_owned))
        .collect();

    let mut r_qb = QueryBuilder::new(
        "SELECT COALESCE(w.meta_json->>'official_rating', ''), count(*)::bigint \
         FROM works w WHERE COALESCE(w.meta_json->>'official_rating', '') <> ''",
    );
    push_space_filter(&mut r_qb, scope);
    r_qb.push(" GROUP BY 1 ORDER BY 2 DESC");
    let ratings: Vec<String> = r_qb
        .build_query_as::<(String, i64)>()
        .fetch_all(&st.pool)
        .await
        .unwrap_or_default()
        .into_iter()
        .map(|(r, _)| r)
        .collect();

    Ok(Json(json!({
        "Genres": genres,
        "Tags": tags,
        "OfficialRatings": ratings,
        "Years": years,
    })))
}
