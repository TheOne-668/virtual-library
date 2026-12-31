use std::collections::{HashMap, HashSet};

use axum::extract::{Path, State};
use axum::http::{HeaderMap, Uri};
use axum::{Extension, Json};
use chrono::{DateTime, Utc};
use serde_json::{json, Value};
use sqlx::QueryBuilder;
use uuid::Uuid;
use vl_core::{SpaceScope, VlError, VlResult};

use crate::auth::require_emby_auth;
use crate::helpers::{
    apply_fields, av_cat_id, av_cat_name, av_category_aliases, av_grp, av_virtual_episode_dto,
    av_virtual_season_dto, av_virtual_series_dto, boxset_dto, cat_from_id, cat_id,
    category_collection_type, category_top_group, episode_dto, fine_view_from_id,
    fmt_emby_dt_now, json_str_vec, load_av_meta_map, load_av_virtual_series_index,
    load_local_resources_for_works, load_server_id, load_unplayed_counts_map,
    load_virtual_media_source_enabled, load_work_by_id_in_space, local_media_source_json, md5_hex,
    parse_uuid_hex, player_is_movie, player_type, push_space_filter,
    push_space_filter_allow_pending, query_param_ci, require_space, season_dto, top_group_from_id,
    view_dto, work_dto, work_image_tag, AvMetaLite, EmbyEpisodeRow,
    EmbyWorkRow, AV_CAT_PREFIX, AV_EP_PREFIX, AV_GRP_PREFIX, AV_SER_PREFIX, AV_SSEA_PREFIX,
    AV_VSER_FOLD_CATS, CAL_DAY_PREFIX, CAL_ROOT_ID, CAT_PREFIX, CN_MOVIE_SUB_PREFIX, COL_PREFIX,
    COL_ROOT_ID, DYN_PREFIX, EP_PREFIX, EPISODE_SELECT_COLS, FAV_ROOT_ID, FINE_VIEW_PREFIX,
    FOR_MOVIE_SUB_PREFIX, HISTORY_ID, MID_REGION_PREFIX, MID_TIER_PREFIX, MINE_ROOT_ID,
    PENDING_ID, RATING_ID, REWATCH_ID, SEASON_PREFIX, SMART_COL_PREFIX, SUB_GROUP_PREFIX,
    SUB_ROOT_ID, SUB_TODAY_ID, TOP_GROUP_PREFIX, TOP_REGION_PREFIX, TRACK_ROOT_ID, TV_ENT_PREFIX,
    TV_ENT_ROOT_ID, USER_SMART_PREFIX, WATCHING_ID, WATCHLIST_ID, WORK_SELECT_COLS,
};
use crate::metadata::load_fav_person_ids;
use crate::{EmbyState, RequestSpace};

/// `GET /Users/{user_id}/Items` & `/emby/Users/{user_id}/Items`
pub async fn list_items_for_user(
    st: State<EmbyState>,
    Path(_user_id): Path<String>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<Json<Value>> {
    list_items(st, headers, uri, space).await
}

/// `GET /Items` & `/emby/Items`
pub async fn list_items(
    State(st): State<EmbyState>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<Json<Value>> {
    let scope = require_space(space)?;
    let user = require_emby_auth(&st, &headers, uri.query(), Some(scope)).await?;
    let kids_policy = user.is_kids.then_some(&user.kids_policy);
    let q = uri.query();

    let sid = load_server_id(&st.pool).await;
    let vms = load_virtual_media_source_enabled(&st.pool, &st.cfg).await;
    let fields = query_param_ci(q, "Fields");
    let ids_raw = query_param_ci(q, "Ids").unwrap_or_default();
    let parent_id = query_param_ci(q, "ParentId").unwrap_or_default();
    let include_types = query_param_ci(q, "IncludeItemTypes").unwrap_or_default();
    let search_term = query_param_ci(q, "SearchTerm").unwrap_or_default();
    let filters = query_param_ci(q, "Filters").unwrap_or_default();
    let genres_f = query_param_ci(q, "Genres").unwrap_or_default();
    let studios_f = query_param_ci(q, "Studios").unwrap_or_default();
    let years_f = query_param_ci(q, "Years").unwrap_or_default();
    let tags_f = query_param_ci(q, "Tags").unwrap_or_default();
    let person_q = query_param_ci(q, "Person").unwrap_or_default();
    let is_fav_q = query_param_ci(q, "IsFavorite")
        .map(|s| s.eq_ignore_ascii_case("true") || s == "1");
    let is_played_q = query_param_ci(q, "IsPlayed")
        .map(|s| s.eq_ignore_ascii_case("true") || s == "1");
    let has_tmdb_q = query_param_ci(q, "HasTmdbId")
        .map(|s| s.eq_ignore_ascii_case("true") || s == "1");
    let sort_by = query_param_ci(q, "SortBy").unwrap_or_else(|| "DateCreated".into());
    let sort_order = query_param_ci(q, "SortOrder").unwrap_or_else(|| "Descending".into());
    let start_index = query_param_ci(q, "StartIndex")
        .and_then(|s| s.parse::<i64>().ok())
        .unwrap_or(0)
        .max(0);
    let limit = query_param_ci(q, "Limit")
        .and_then(|s| s.parse::<i64>().ok())
        .unwrap_or(50)
        .clamp(0, 1000);

    // 0. 精确按 Ids 批量查询
    if !ids_raw.trim().is_empty() {
        let mut out = Vec::new();
        for raw_id in ids_raw.split(',').map(str::trim).filter(|s| !s.is_empty()) {
            if let Some(ep_hex) = raw_id.strip_prefix(EP_PREFIX) {
                if let Some(eid) = parse_uuid_hex(ep_hex) {
                    if let Some((w, ep)) = load_episode_with_work(&st, scope, eid).await? {
                        if let Some(kp) = kids_policy {
                            if !vl_db::models::work_allowed_for_kids_db(
                                &st.pool,
                                &w.primary_category,
                                w.classification_state.as_deref().unwrap_or("normal"),
                                &w.genres,
                                &w.meta_json,
                                w.work_id,
                                &w.media_type,
                                &w.tmdb_id,
                                kp,
                            )
                            .await
                            {
                                continue;
                            }
                        }
                        out.push(episode_dto(&w, &ep, &sid, scope, None));
                    }
                }
            } else if let Some(wid) = parse_uuid_hex(raw_id) {
                if let Some(w) = load_work_by_id_in_space(&st.pool, scope, wid, true).await? {
                    if let Some(kp) = kids_policy {
                        if !vl_db::models::work_allowed_for_kids_db(
                            &st.pool,
                            &w.primary_category,
                            w.classification_state.as_deref().unwrap_or("normal"),
                            &w.genres,
                            &w.meta_json,
                            w.work_id,
                            &w.media_type,
                            &w.tmdb_id,
                            kp,
                        )
                        .await
                        {
                            continue;
                        }
                    }
                    let av_map = load_av_meta_map(&st.pool, &[w.work_id]).await;
                    let unp_map = if !player_is_movie(&w) {
                        load_unplayed_counts_map(&st.pool, &[w.work_id]).await
                    } else {
                        HashMap::new()
                    };
                    let ms = if vms && player_is_movie(&w) {
                        let rmap = load_local_resources_for_works(&st.pool, &[w.work_id]).await;
                        let rt = w.meta_json.get("runtime_ticks").and_then(|v| v.as_i64()).unwrap_or(0);
                        rmap.get(&w.work_id).map(|l| {
                            l.iter()
                                .map(|rv| local_media_source_json(raw_id, rv, rt, scope))
                                .collect()
                        })
                    } else {
                        None
                    };
                    out.push(work_dto(
                        &w,
                        &sid,
                        scope,
                        unp_map.get(&w.work_id).copied(),
                        ms,
                        av_map.get(&w.work_id),
                    ));
                }
            }
        }
        let total = out.len();
        return Ok(Json(json!({
            "Items": apply_fields(out, fields.as_deref()),
            "TotalRecordCount": total,
            "StartIndex": 0,
        })));
    }

    // 0.5 合集根容器 -> BoxSet 列表（同步应用子片单排序、显隐与自定义改名）
    let inc_low = include_types.trim().to_ascii_lowercase();
    if parent_id == COL_ROOT_ID || (parent_id.is_empty() && matches!(inc_low.as_str(), "boxset" | "playlist")) {
        let (dn_map, sub_map) = load_scope_views_maps(&st.pool, scope).await;
        let mut items = load_collection_boxsets(&st, scope, &sid, kids_policy).await?;
        items = apply_sublist_view_prefs(items, "my", &dn_map, &sub_map);
        if inc_low == "playlist" {
            for it in &mut items {
                if let Some(o) = it.as_object_mut() {
                    o.insert("Type".into(), Value::String("Playlist".into()));
                }
            }
        }
        let total = items.len();
        return Ok(Json(json!({
            "Items": items,
            "TotalRecordCount": total,
            "StartIndex": 0,
        })));
    }

    if parent_id == TRACK_ROOT_ID {
        let (dn_map, sub_map) = load_scope_views_maps(&st.pool, scope).await;
        let raw = vec![
            boxset_dto(WATCHLIST_ID, "待观看", 0, &sid, TRACK_ROOT_ID, "待观看队列", None, "secondary"),
            boxset_dto(WATCHING_ID, "观看中", 0, &sid, TRACK_ROOT_ID, "断点在看", None, "secondary"),
            boxset_dto(HISTORY_ID, "观看历史", 0, &sid, TRACK_ROOT_ID, "最近观看记录", None, "secondary"),
        ];
        let items = apply_sublist_view_prefs(raw, "track", &dn_map, &sub_map);
        return Ok(Json(json!({ "Items": items, "TotalRecordCount": items.len(), "StartIndex": 0 })));
    }
    if parent_id == MINE_ROOT_ID {
        let (dn_map, sub_map) = load_scope_views_maps(&st.pool, scope).await;
        let raw = vec![
            boxset_dto(FAV_ROOT_ID, "我的收藏", 0, &sid, MINE_ROOT_ID, "收藏作品", None, "secondary"),
            boxset_dto(REWATCH_ID, "百看不厌", 0, &sid, MINE_ROOT_ID, "9分及以上与值得重刷", None, "secondary"),
            boxset_dto(RATING_ID, "评分中心", 0, &sid, MINE_ROOT_ID, "我的评分作品", None, "secondary"),
        ];
        let items = apply_sublist_view_prefs(raw, "mine", &dn_map, &sub_map);
        return Ok(Json(json!({ "Items": items, "TotalRecordCount": items.len(), "StartIndex": 0 })));
    }

    // AV 一级分类组 -> 二级 BoxSet 子分类
    if let Some((gname, kids)) = av_grp(&parent_id) {
        if scope != SpaceScope::Av {
            return Ok(Json(json!({ "Items": [], "TotalRecordCount": 0, "StartIndex": 0 })));
        }
        let wants_only_media = !inc_low.is_empty()
            && (inc_low.contains("movie") || inc_low.contains("series") || inc_low.contains("video"))
            && !(inc_low.contains("boxset") || inc_low.contains("folder"));
        if !wants_only_media {
            let av_rows: Vec<(String, i64)> = sqlx::query_as(
                "SELECT COALESCE(am.primary_av_category, ''), count(*)::bigint \
                 FROM works w JOIN av_work_meta am ON am.work_id = w.work_id \
                 WHERE w.classification_state = 'av' AND w.merged_into_work_id IS NULL \
                   AND COALESCE(w.review_status, 'confirmed') <> 'pending' \
                   AND NOT EXISTS (SELECT 1 FROM tombstones t WHERE t.work_id = w.work_id AND t.active = TRUE AND t.scope = 'work') \
                 GROUP BY 1",
            )
            .fetch_all(&st.pool)
            .await
            .unwrap_or_default();
            let mut cmap: HashMap<String, i64> = HashMap::new();
            for (c, n) in av_rows {
                *cmap.entry(c).or_insert(0) += n;
            }
            let stored_views = vl_db::repo::app_state::get_state(&st.pool, "emby_views_settings")
                .await
                .ok()
                .flatten();
            let av_dn = stored_views
                .as_ref()
                .and_then(|v| v.get("mode_mappings"))
                .and_then(|m| m.get("av_only"))
                .and_then(|a| a.get("display_names"))
                .and_then(Value::as_object);
            let av_scfg = stored_views
                .as_ref()
                .and_then(|v| v.get("mode_mappings"))
                .and_then(|m| m.get("av_only"))
                .and_then(|a| a.get("sublist_settings"))
                .and_then(|s| s.get(&parent_id));
            let hidden_set: HashSet<String> = av_scfg
                .and_then(|s| s.get("hidden"))
                .and_then(Value::as_array)
                .map(|arr| arr.iter().filter_map(Value::as_str).map(ToOwned::to_owned).collect())
                .unwrap_or_default();
            let order_rank: HashMap<String, usize> = av_scfg
                .and_then(|s| s.get("order"))
                .and_then(Value::as_array)
                .map(|arr| {
                    arr.iter()
                        .filter_map(Value::as_str)
                        .enumerate()
                        .map(|(i, s)| (s.to_string(), i))
                        .collect()
                })
                .unwrap_or_default();
            let mut ranked_items: Vec<(usize, usize, Value)> = Vec::new();
            for (kidx, kname) in kids.iter().enumerate() {
                let Some(cid) = av_cat_id(kname) else { continue };
                if hidden_set.contains(&cid) {
                    continue;
                }
                let cnt: i64 = if *kname == "中文字幕" {
                    sqlx::query_as::<_, (i64,)>(
                        "SELECT count(*)::bigint FROM works w JOIN av_work_meta am ON am.work_id = w.work_id \
                         WHERE w.classification_state = 'av' AND am.has_zh_sub = TRUE \
                           AND w.merged_into_work_id IS NULL AND COALESCE(w.review_status, 'confirmed') <> 'pending'",
                    )
                    .fetch_one(&st.pool)
                    .await
                    .map(|(n,)| n)
                    .unwrap_or(0)
                } else {
                    let aliases = av_category_aliases(kname);
                    if aliases.is_empty() {
                        cmap.get(*kname).copied().unwrap_or(0)
                    } else {
                        aliases.iter().map(|a| cmap.get(*a).copied().unwrap_or(0)).sum()
                    }
                };
                if cnt > 0 {
                    let disp_name = av_dn
                        .and_then(|m| m.get(&cid))
                        .and_then(Value::as_str)
                        .map(str::trim)
                        .filter(|s| !s.is_empty())
                        .unwrap_or(kname);
                    let rk = order_rank.get(&cid).copied().unwrap_or(99);
                    ranked_items.push((
                        rk,
                        kidx,
                        boxset_dto(
                            &cid,
                            disp_name,
                            cnt,
                            &sid,
                            &parent_id,
                            &format!("{gname} · {disp_name}"),
                            None,
                            "secondary",
                        ),
                    ));
                }
            }
            ranked_items.sort_by(|a, b| a.0.cmp(&b.0).then_with(|| a.1.cmp(&b.1)));
            let items: Vec<Value> = ranked_items.into_iter().map(|(_, _, v)| v).collect();
            let total = items.len();
            return Ok(Json(json!({ "Items": items, "TotalRecordCount": total, "StartIndex": 0 })));
        }
    }

    // 2. 通过 ParentId 查季/集（含 AV 虚拟剧集）
    if parent_id.starts_with(AV_SER_PREFIX) {
        return show_seasons(State(st), Path(parent_id), headers, uri, Some(Extension(RequestSpace(scope)))).await;
    }
    if let Some(sh) = parent_id.strip_prefix(AV_SSEA_PREFIX) {
        return show_episodes(
            State(st),
            Path(format!("{AV_SER_PREFIX}{sh}")),
            headers,
            uri,
            Some(Extension(RequestSpace(scope))),
        )
        .await;
    }
    if let Some(rest) = parent_id.strip_prefix(SEASON_PREFIX) {
        if let Some((wid_s, snum_s)) = rest.rsplit_once('_') {
            if let Ok(snum) = snum_s.parse::<i32>() {
                return show_episodes_filtered(st, scope, wid_s, Some(snum)).await;
            }
            return show_episodes(
                State(st),
                Path(wid_s.to_string()),
                headers,
                uri,
                Some(Extension(RequestSpace(scope))),
            )
            .await;
        }
    }
    if !parent_id.is_empty() && !is_virtual_container_id(&parent_id) && parse_uuid_hex(&parent_id).is_some() {
        return show_seasons(State(st), Path(parent_id), headers, uri, Some(Extension(RequestSpace(scope)))).await;
    }

    // 3. 纯 Episode 列表请求
    let inc_set: HashSet<&str> = include_types
        .split(',')
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .collect();
    if inc_set.iter().any(|t| t.eq_ignore_ascii_case("episode"))
        && !inc_set.iter().any(|t| t.eq_ignore_ascii_case("movie") || t.eq_ignore_ascii_case("series"))
    {
        if scope == SpaceScope::Av {
            return Ok(Json(json!({ "Items": [], "TotalRecordCount": 0, "StartIndex": start_index })));
        }
        let mut eqb = QueryBuilder::new(format!(
            "SELECT {EPISODE_SELECT_COLS} FROM episodes e JOIN works w ON w.work_id = e.work_id \
             WHERE COALESCE(w.classification_state, 'normal') <> 'av'"
        ));
        push_space_filter(&mut eqb, scope);
        if !search_term.trim().is_empty() {
            let pat = format!("%{}%", search_term.trim());
            eqb.push(" AND (e.title ILIKE ").push_bind(pat.clone())
                .push(" OR w.canonical_title ILIKE ").push_bind(pat).push(")");
        }
        eqb.push(" ORDER BY e.first_seen_at DESC, e.episode_id ASC LIMIT ")
            .push_bind(limit)
            .push(" OFFSET ")
            .push_bind(start_index);
        let eps: Vec<EmbyEpisodeRow> = eqb.build_query_as().fetch_all(&st.pool).await.unwrap_or_default();
        let mut items = Vec::with_capacity(eps.len());
        for ep in eps {
            if let Some(w) = load_work_by_id_in_space(&st.pool, scope, ep.work_id, false).await? {
                items.push(episode_dto(&w, &ep, &sid, scope, None));
            }
        }
        let total = items.len() as i64;
        return Ok(Json(json!({
            "Items": apply_fields(items, fields.as_deref()),
            "TotalRecordCount": total,
            "StartIndex": start_index,
        })));
    }

    // 4. 常规作品查询（支持 Filters / ParentId / SearchTerm / Genres / Studios / Years / Tags / SortBy / SortOrder）
    let flt_set: HashSet<String> = filters
        .split(',')
        .map(|s| s.trim().to_ascii_lowercase())
        .filter(|s| !s.is_empty())
        .collect();
    let eff_fav = if flt_set.contains("isfavorite") {
        Some(true)
    } else {
        is_fav_q
    };
    let eff_played = if flt_set.contains("isplayed") {
        Some(true)
    } else if flt_set.contains("isunplayed") {
        Some(false)
    } else {
        is_played_q
    };

    let (rows, total) = query_works_in_space(
        &st,
        scope,
        kids_policy,
        &parent_id,
        &include_types,
        &search_term,
        eff_fav,
        eff_played,
        has_tmdb_q,
        &genres_f,
        &studios_f,
        &years_f,
        &tags_f,
        &person_q,
        &sort_by,
        &sort_order,
        start_index,
        limit,
        false,
    )
    .await?;

    // v3.5.72：9 个非番号 AV 分类在目录列表页把同系列 >= 2 部合成为虚拟 Series
    let use_av_vser_fold = scope == SpaceScope::Av
        && av_cat_name(&parent_id)
            .map(|c| AV_VSER_FOLD_CATS.contains(&c))
            .unwrap_or(false)
        && search_term.trim().is_empty()
        && eff_fav.is_none()
        && eff_played.is_none();

    let mut items = if use_av_vser_fold && !rows.is_empty() {
        let (by_hash, by_work) = load_av_virtual_series_index(&st.pool).await;
        let mut seen_sh: HashSet<String> = HashSet::new();
        let mut out = Vec::new();
        let wids: Vec<Uuid> = rows.iter().map(|w| w.work_id).collect();
        let av_map = load_av_meta_map(&st.pool, &wids).await;
        for w in rows {
            if let Some((sh, _, _, _, _)) = by_work.get(&w.work_id) {
                if seen_sh.insert(sh.clone()) {
                    if let Some(entry) = by_hash.get(sh) {
                        out.push(av_virtual_series_dto(&sid, entry));
                    }
                }
            } else {
                out.push(work_dto(&w, &sid, scope, None, None, av_map.get(&w.work_id)));
            }
        }
        out
    } else {
        let wids: Vec<Uuid> = rows.iter().map(|w| w.work_id).collect();
        let tv_ids: Vec<Uuid> = rows
            .iter()
            .filter(|w| !player_is_movie(w))
            .map(|w| w.work_id)
            .collect();
        let unp_map = load_unplayed_counts_map(&st.pool, &tv_ids).await;
        let av_map = if scope == SpaceScope::Av {
            load_av_meta_map(&st.pool, &wids).await
        } else {
            HashMap::new()
        };
        let res_map = if vms {
            load_local_resources_for_works(&st.pool, &wids).await
        } else {
            HashMap::new()
        };
        rows.iter()
            .map(|w| {
                let ms = if vms && player_is_movie(w) {
                    let rt = w.meta_json.get("runtime_ticks").and_then(|v| v.as_i64()).unwrap_or(0);
                    res_map.get(&w.work_id).map(|l| {
                        l.iter()
                            .map(|rv| local_media_source_json(&w.work_id.simple().to_string(), rv, rt, scope))
                            .collect()
                    })
                } else {
                    None
                };
                work_dto(
                    w,
                    &sid,
                    scope,
                    unp_map.get(&w.work_id).copied(),
                    ms,
                    av_map.get(&w.work_id),
                )
            })
            .collect()
    };

    // C26 容器定画幅（含 9 大定死横版分类）：Web / Emby 虚拟服 / Vela 100% 统一
    if scope == SpaceScope::Av && !items.is_empty() {
        let container_cat = av_cat_name(&parent_id)
            .or_else(|| av_grp(&parent_id).map(|(g, _)| g))
            .unwrap_or("");
        let av_cfg = vl_db::repo::app_state::get_state(&st.pool, "av_display_settings")
            .await
            .ok()
            .flatten()
            .unwrap_or_else(|| json!({}));
        let mode = av_cfg
            .get("poster_layout_mode")
            .and_then(Value::as_str)
            .unwrap_or("smart");
        let lratio = av_cfg
            .get("landscape_ratio")
            .and_then(Value::as_str)
            .unwrap_or("16:9");
        let ov = av_cfg
            .get("category_overrides")
            .and_then(|m| m.get(container_cat))
            .and_then(Value::as_str);
        let (_, ratio_f, tag_suf) =
            vl_domain::resolve_av_container_aspect(mode, lratio, ov, container_cat);
        for dto in &mut items {
            if let Some(obj) = dto.as_object_mut() {
                obj.insert("PrimaryImageAspectRatio".into(), json!(ratio_f));
                if let Some(tags) = obj.get_mut("ImageTags").and_then(Value::as_object_mut) {
                    if let Some(p) = tags.get("Primary").and_then(Value::as_str).map(ToOwned::to_owned) {
                        let base = p
                            .trim_end_matches("_avl169")
                            .trim_end_matches("_avl32")
                            .trim_end_matches("_avp23");
                        tags.insert("Primary".into(), json!(format!("{base}_{tag_suf}")));
                    }
                }
            }
        }
    }

    Ok(Json(json!({
        "Items": apply_fields(items, fields.as_deref()),
        "TotalRecordCount": total,
        "StartIndex": start_index,
    })))
}

/// `GET /Playlists/{playlist_id}/Items` & `/emby/Playlists/{playlist_id}/Items`
pub async fn playlist_items(
    State(st): State<EmbyState>,
    Path(playlist_id): Path<String>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<Json<Value>> {
    let scope = require_space(space)?;
    let user = require_emby_auth(&st, &headers, uri.query(), Some(scope)).await?;
    let kids_policy = user.is_kids.then_some(&user.kids_policy);
    let sid = load_server_id(&st.pool).await;
    let q = uri.query();
    let fields = query_param_ci(q, "Fields");
    let start = query_param_ci(q, "StartIndex")
        .and_then(|s| s.parse::<i64>().ok())
        .unwrap_or(0)
        .max(0);
    let limit = query_param_ci(q, "Limit")
        .and_then(|s| s.parse::<i64>().ok())
        .unwrap_or(100)
        .clamp(0, 1000);
    let (rows, total) = query_works_in_space(
        &st, scope, kids_policy, &playlist_id, "", "", None, None, None, "", "", "", "", "",
        "DateCreated", "Descending", start, limit, false,
    )
    .await?;
    let items = build_work_dtos(&st, scope, &sid, &rows).await;
    Ok(Json(json!({
        "Items": apply_fields(items, fields.as_deref()),
        "TotalRecordCount": total,
        "StartIndex": start,
    })))
}

/// `GET /Users/{user_id}/Items/Latest` & `/emby/Users/{user_id}/Items/Latest`
pub async fn latest_items(
    State(st): State<EmbyState>,
    Path(_user_id): Path<String>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<Json<Value>> {
    let scope = require_space(space)?;
    let user = require_emby_auth(&st, &headers, uri.query(), Some(scope)).await?;
    let kids_policy = user.is_kids.then_some(&user.kids_policy);
    let q = uri.query();
    let parent_id = query_param_ci(q, "ParentId").unwrap_or_default();
    if scope == SpaceScope::Av && parent_id == PENDING_ID {
        return Ok(Json(json!([])));
    }
    let include_types = query_param_ci(q, "IncludeItemTypes").unwrap_or_default();
    let fields = query_param_ci(q, "Fields");
    let limit = query_param_ci(q, "Limit")
        .and_then(|s| s.parse::<i64>().ok())
        .unwrap_or(20)
        .clamp(1, 1000);
    let sid = load_server_id(&st.pool).await;
    let (rows, _) = query_works_in_space(
        &st,
        scope,
        kids_policy,
        &parent_id,
        &include_types,
        "",
        None,
        None,
        None,
        "",
        "",
        "",
        "",
        "",
        "DateLastContentAdded",
        "Descending",
        0,
        limit,
        true,
    )
    .await?;
    let items = build_work_dtos(&st, scope, &sid, &rows).await;
    Ok(Json(Value::Array(apply_fields(items, fields.as_deref()))))
}

/// `GET /Users/{user_id}/Items/Resume` & `/emby/Users/{user_id}/Items/Resume`
pub async fn resume_items(
    State(st): State<EmbyState>,
    Path(_user_id): Path<String>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<Json<Value>> {
    let scope = require_space(space)?;
    let user = require_emby_auth(&st, &headers, uri.query(), Some(scope)).await?;
    let kids_policy = user.is_kids.then_some(&user.kids_policy);
    let q = uri.query();
    let fields = query_param_ci(q, "Fields");
    let start = query_param_ci(q, "StartIndex")
        .and_then(|s| s.parse::<usize>().ok())
        .unwrap_or(0);
    let lim = query_param_ci(q, "Limit")
        .and_then(|s| s.parse::<usize>().ok())
        .unwrap_or(20)
        .clamp(1, 1000);
    let sid = load_server_id(&st.pool).await;

    let mut mqb = QueryBuilder::new(format!(
        "SELECT {WORK_SELECT_COLS} FROM works w \
         WHERE (COALESCE(w.classification_state,'normal')='av' OR lower(w.media_type)='movie') \
           AND COALESCE(w.playback_position_ticks, 0) > 0"
    ));
    push_space_filter(&mut mqb, scope);
    if let Some(kp) = kids_policy {
        vl_db::models::push_kids_work_filter(&mut mqb, kp);
    }
    mqb.push(" ORDER BY w.last_played_at DESC NULLS LAST LIMIT 500");
    let movies: Vec<EmbyWorkRow> = mqb.build_query_as().fetch_all(&st.pool).await.unwrap_or_default();

    let mut combined: Vec<(Option<DateTime<Utc>>, Value)> = Vec::new();
    let movie_dtos = build_work_dtos(&st, scope, &sid, &movies).await;
    for (m, dto) in movies.into_iter().zip(movie_dtos.into_iter()) {
        combined.push((m.last_played_at, dto));
    }

    if scope != SpaceScope::Av {
        let mut eqb = QueryBuilder::new(format!(
            "SELECT {EPISODE_SELECT_COLS} FROM episodes e \
             JOIN works w ON w.work_id = e.work_id \
             WHERE COALESCE(e.playback_position_ticks, 0) > 0 \
               AND COALESCE(w.classification_state,'normal') <> 'av'"
        ));
        push_space_filter(&mut eqb, scope);
        if let Some(kp) = kids_policy {
            vl_db::models::push_kids_work_filter(&mut eqb, kp);
        }
        eqb.push(" ORDER BY e.last_played_at DESC NULLS LAST LIMIT 500");
        let eps: Vec<EmbyEpisodeRow> = eqb.build_query_as().fetch_all(&st.pool).await.unwrap_or_default();
        // M2 一剧一条硬聚合：每个 work_id 仅取 1 个代表集
        let mut best_by_work: HashMap<Uuid, EmbyEpisodeRow> = HashMap::new();
        for ep in eps {
            best_by_work.entry(ep.work_id).or_insert(ep);
        }
        for (wid, ep) in best_by_work {
            if let Some(w) = load_work_by_id_in_space(&st.pool, scope, wid, false).await? {
                combined.push((ep.last_played_at, episode_dto(&w, &ep, &sid, scope, None)));
            }
        }
    }

    combined.sort_by(|a, b| match (b.0, a.0) {
        (Some(tb), Some(ta)) => tb.cmp(&ta),
        (Some(_), None) => std::cmp::Ordering::Greater,
        (None, Some(_)) => std::cmp::Ordering::Less,
        (None, None) => std::cmp::Ordering::Equal,
    });
    let total = combined.len();
    let page: Vec<Value> = combined
        .into_iter()
        .skip(start)
        .take(lim)
        .map(|(_, v)| v)
        .collect();

    Ok(Json(json!({
        "Items": apply_fields(page, fields.as_deref()),
        "TotalRecordCount": total,
        "StartIndex": start,
    })))
}

/// `GET /Shows/NextUp` & `/emby/Shows/NextUp`
pub async fn shows_next_up(
    State(st): State<EmbyState>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<Json<Value>> {
    let scope = require_space(space)?;
    let user = require_emby_auth(&st, &headers, uri.query(), Some(scope)).await?;
    let kids_policy = user.is_kids.then_some(&user.kids_policy);
    if scope == SpaceScope::Av {
        return Ok(Json(json!({ "Items": [], "TotalRecordCount": 0 })));
    }
    let lim = query_param_ci(uri.query(), "Limit")
        .and_then(|s| s.parse::<usize>().ok())
        .unwrap_or(20)
        .clamp(1, 50);
    let sid = load_server_id(&st.pool).await;

    let mut cqb = QueryBuilder::new(
        "SELECT e.work_id, max(e.last_played_at) AS lp \
         FROM episodes e JOIN works w ON w.work_id = e.work_id \
         WHERE COALESCE(e.is_played, FALSE) = TRUE \
           AND lower(w.media_type) <> 'movie' \
           AND COALESCE(w.classification_state,'normal') <> 'av'",
    );
    push_space_filter(&mut cqb, scope);
    if let Some(kp) = kids_policy {
        vl_db::models::push_kids_work_filter(&mut cqb, kp);
    }
    cqb.push(" GROUP BY e.work_id ORDER BY lp DESC NULLS LAST LIMIT ")
        .push_bind((lim * 4).max(200) as i64);
    let played_works: Vec<(Uuid, Option<DateTime<Utc>>)> =
        cqb.build_query_as().fetch_all(&st.pool).await.unwrap_or_default();

    let mut items = Vec::new();
    for (wid, _) in played_works {
        let next_ep: Option<EmbyEpisodeRow> = sqlx::query_as(&format!(
            "SELECT {EPISODE_SELECT_COLS} FROM episodes e \
             WHERE e.work_id = $1 AND e.season_number > 0 AND COALESCE(e.is_played, FALSE) = FALSE \
             ORDER BY e.season_number ASC, e.episode_number ASC LIMIT 1"
        ))
        .bind(wid)
        .fetch_optional(&st.pool)
        .await
        .unwrap_or(None);
        if let Some(ep) = next_ep {
            if let Some(w) = load_work_by_id_in_space(&st.pool, scope, wid, false).await? {
                items.push(episode_dto(&w, &ep, &sid, scope, None));
                if items.len() >= lim {
                    break;
                }
            }
        }
    }
    let total = items.len();
    Ok(Json(json!({ "Items": items, "TotalRecordCount": total })))
}

/// `GET /Search/Hints` & `/emby/Search/Hints`
pub async fn search_hints(
    State(st): State<EmbyState>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<Json<Value>> {
    let scope = require_space(space)?;
    let user = require_emby_auth(&st, &headers, uri.query(), Some(scope)).await?;
    let q = uri.query();
    let term = query_param_ci(q, "SearchTerm").unwrap_or_default().trim().to_string();
    if term.is_empty() {
        return Ok(Json(json!({ "SearchHints": [], "TotalRecordCount": 0 })));
    }
    let parent_id = query_param_ci(q, "ParentId").unwrap_or_default();
    let lim = query_param_ci(q, "Limit")
        .and_then(|s| s.parse::<i64>().ok())
        .unwrap_or(25)
        .clamp(1, 50);

    let (rows, total) = query_works_in_space(
        &st, scope, user.is_kids.then_some(&user.kids_policy), &parent_id, "", &term, None, None, None, "", "", "", "", "",
        "DateCreated", "Descending", 0, lim, false,
    )
    .await?;
    let hints: Vec<Value> = rows
        .iter()
        .map(|w| {
            let id = w.work_id.simple().to_string();
            json!({
                "ItemId": id,
                "Id": id,
                "Name": w.canonical_title,
                "ProductionYear": w.year,
                "PrimaryImageTag": work_image_tag(w),
                "Type": player_type(w),
                "MediaType": if player_is_movie(w) { Value::String("Video".into()) } else { Value::Null },
            })
        })
        .collect();
    Ok(Json(json!({
        "SearchHints": hints,
        "TotalRecordCount": total,
    })))
}

/// `GET /Users/{user_id}/Items/{item_id}` & `/emby/...`
pub async fn get_item_detail_for_user(
    st: State<EmbyState>,
    Path((_user_id, item_id)): Path<(String, String)>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<Json<Value>> {
    get_item_detail(st, Path(item_id), headers, uri, space).await
}

/// `GET /Items/{item_id}` & `/emby/Items/{item_id}`
pub async fn get_item_detail(
    State(st): State<EmbyState>,
    Path(item_id): Path<String>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<Json<Value>> {
    let scope = require_space(space)?;
    let user = require_emby_auth(&st, &headers, uri.query(), Some(scope)).await?;
    let kids_policy = user.is_kids.then_some(&user.kids_policy);
    let sid = load_server_id(&st.pool).await;
    let vms = load_virtual_media_source_enabled(&st.pool, &st.cfg).await;

    // 空间门禁
    if scope == SpaceScope::Regular
        && (item_id == cat_id("午夜剧场")
            || item_id.starts_with(MID_REGION_PREFIX)
            || item_id.starts_with(MID_TIER_PREFIX))
    {
        return Err(VlError::NotFound("item not found".into()));
    }
    if av_grp(&item_id).is_some() || av_cat_name(&item_id).is_some() {
        if scope != SpaceScope::Av {
            return Err(VlError::NotFound("item not found".into()));
        }
        let (dn_map, _) = load_scope_views_maps(&st.pool, scope).await;
        let orig_name = av_grp(&item_id)
            .map(|(g, _)| g)
            .or_else(|| av_cat_name(&item_id))
            .unwrap_or("AV");
        let name = dn_map
            .get(&item_id)
            .or_else(|| dn_map.get(orig_name))
            .map(String::as_str)
            .unwrap_or(orig_name);
        let ctype = if av_grp(&item_id).is_some() {
            "boxsets"
        } else {
            "movies"
        };
        return Ok(Json(view_dto(name, 0, &sid, &item_id, ctype, "primary")));
    }

    // 儿童模式 7 大云端分类详情
    if let Some((kkey, kname, _)) = vl_db::models::kids_category_meta(&item_id) {
        if scope != SpaceScope::Regular {
            return Err(VlError::NotFound("item not found".into()));
        }
        let ctype = match kkey {
            "kids_movies" => "movies",
            "kids_series" => "tvshows",
            _ => "mixed",
        };
        return Ok(Json(view_dto(kname, 0, &sid, kkey, ctype, "primary")));
    }

    // 虚拟根容器详情
    let root_meta = match item_id.as_str() {
        TRACK_ROOT_ID => Some(("追看", "boxsets")),
        MINE_ROOT_ID => Some(("我的", "boxsets")),
        COL_ROOT_ID => Some(("自定义片单", "boxsets")),
        SUB_ROOT_ID => Some(("订阅中心", if scope == SpaceScope::Regular { "boxsets" } else { "mixed" })),
        PENDING_ID => Some(("待审核", "mixed")),
        WATCHLIST_ID => Some(("待观看", "mixed")),
        WATCHING_ID => Some(("观看中", "mixed")),
        REWATCH_ID => Some(("百看不厌", "mixed")),
        FAV_ROOT_ID => Some(("我的收藏", "mixed")),
        HISTORY_ID => Some(("观看历史", "mixed")),
        RATING_ID => Some(("评分中心", "mixed")),
        _ => None,
    };
    if let Some((orig_nm, ct)) = root_meta {
        let (dn_map, _) = load_scope_views_maps(&st.pool, scope).await;
        let nm = dn_map
            .get(&item_id)
            .or_else(|| dn_map.get(orig_nm))
            .map(String::as_str)
            .unwrap_or(orig_nm);
        return Ok(Json(view_dto(nm, 0, &sid, &item_id, ct, "primary")));
    }

    if let Some(fv_name) = fine_view_from_id(&item_id) {
        return Ok(Json(view_dto(fv_name, 0, &sid, &item_id, category_collection_type(fv_name), "primary")));
    }
    if let Some(tg_name) = top_group_from_id(&item_id) {
        return Ok(Json(view_dto(tg_name, 0, &sid, &item_id, category_collection_type(tg_name), "primary")));
    }
    if let Some(cat_name) = cat_from_id(&item_id) {
        return Ok(Json(view_dto(cat_name, 0, &sid, &item_id, category_collection_type(cat_name), "primary")));
    }

    // 片单 col_{uuid}
    if let Some(cid_hex) = item_id.strip_prefix(COL_PREFIX) {
        if let Some(cid) = parse_uuid_hex(cid_hex) {
            let row: Option<(Uuid, String, String, Option<DateTime<Utc>>)> = sqlx::query_as(
                "SELECT collection_id, name, COALESCE(description, ''), created_at \
                 FROM collections WHERE collection_id = $1",
            )
            .bind(cid)
            .fetch_optional(&st.pool)
            .await
            .unwrap_or(None);
            if let Some((_, name, desc, created)) = row {
                let cnt: i64 = sqlx::query_as::<_, (i64,)>(
                    "SELECT count(*)::bigint FROM collection_items WHERE collection_id = $1",
                )
                .bind(cid)
                .fetch_one(&st.pool)
                .await
                .map(|(n,)| n)
                .unwrap_or(0);
                return Ok(Json(boxset_dto(
                    &item_id, &name, cnt, &sid, COL_ROOT_ID, &desc, created, "secondary",
                )));
            }
        }
        return Err(VlError::NotFound("collection not found".into()));
    }

    // AV 虚拟剧集详情
    if let Some(sh) = item_id.strip_prefix(AV_SER_PREFIX) {
        if scope != SpaceScope::Av {
            return Err(VlError::NotFound("item not found".into()));
        }
        let (by_hash, _) = load_av_virtual_series_index(&st.pool).await;
        let entry = by_hash
            .get(sh)
            .ok_or_else(|| VlError::NotFound("series not found".into()))?;
        return Ok(Json(av_virtual_series_dto(&sid, entry)));
    }
    if let Some(sh) = item_id.strip_prefix(AV_SSEA_PREFIX) {
        if scope != SpaceScope::Av {
            return Err(VlError::NotFound("item not found".into()));
        }
        let (by_hash, _) = load_av_virtual_series_index(&st.pool).await;
        let entry = by_hash
            .get(sh)
            .ok_or_else(|| VlError::NotFound("season not found".into()))?;
        return Ok(Json(av_virtual_season_dto(&sid, entry)));
    }
    if let Some(whex) = item_id.strip_prefix(AV_EP_PREFIX) {
        if scope != SpaceScope::Av {
            return Err(VlError::NotFound("item not found".into()));
        }
        let wid = parse_uuid_hex(whex).ok_or_else(|| VlError::NotFound("episode not found".into()))?;
        let w = load_work_by_id_in_space(&st.pool, scope, wid, true)
            .await?
            .ok_or_else(|| VlError::NotFound("episode not found".into()))?;
        let (by_hash, by_work) = load_av_virtual_series_index(&st.pool).await;
        if let Some((sh, _, _, ep_num, _)) = by_work.get(&wid) {
            if let Some(entry) = by_hash.get(sh) {
                return Ok(Json(av_virtual_episode_dto(&sid, entry, &w, *ep_num, None)));
            }
        }
        return Ok(Json(work_dto(&w, &sid, scope, None, None, None)));
    }

    // 季详情 s_{work_hex}_{num}
    if let Some(rest) = item_id.strip_prefix(SEASON_PREFIX) {
        if let Some((wid_s, snum_s)) = rest.rsplit_once('_') {
            if let (Some(wid), Ok(snum)) = (parse_uuid_hex(wid_s), snum_s.parse::<i32>()) {
                if let Some(w) = load_work_by_id_in_space(&st.pool, scope, wid, true).await? {
                    let (cnt, unp): (i64, i64) = sqlx::query_as(
                        "SELECT count(*)::bigint, \
                                COALESCE(SUM(CASE WHEN COALESCE(is_played, FALSE) = FALSE THEN 1 ELSE 0 END), 0)::bigint \
                         FROM episodes WHERE work_id = $1 AND season_number = $2",
                    )
                    .bind(wid)
                    .bind(snum)
                    .fetch_one(&st.pool)
                    .await
                    .unwrap_or((0, 0));
                    return Ok(Json(season_dto(&w, snum, cnt, unp, &sid, scope)));
                }
            }
        }
        return Err(VlError::NotFound("season not found".into()));
    }

    // 单集详情 ep_{ep_hex}
    if let Some(ep_hex) = item_id.strip_prefix(EP_PREFIX) {
        let eid = parse_uuid_hex(ep_hex).ok_or_else(|| VlError::NotFound("episode not found".into()))?;
        let (w, ep) = load_episode_with_work(&st, scope, eid)
            .await?
            .ok_or_else(|| VlError::NotFound("episode not found".into()))?;
        if let Some(kp) = kids_policy {
            if !vl_db::models::work_allowed_for_kids_db(
                &st.pool,
                &w.primary_category,
                w.classification_state.as_deref().unwrap_or("normal"),
                &w.genres,
                &w.meta_json,
                w.work_id,
                &w.media_type,
                &w.tmdb_id,
                kp,
            )
            .await
            {
                return Err(VlError::Forbidden("儿童模式已拦截该作品".into()));
            }
        }
        return Ok(Json(episode_dto(&w, &ep, &sid, scope, None)));
    }

    // 作品详情 UUID
    if let Some(wid) = parse_uuid_hex(&item_id) {
        if let Some(w) = load_work_by_id_in_space(&st.pool, scope, wid, true).await? {
            if let Some(kp) = kids_policy {
                if !vl_db::models::work_allowed_for_kids_db(
                    &st.pool,
                    &w.primary_category,
                    w.classification_state.as_deref().unwrap_or("normal"),
                    &w.genres,
                    &w.meta_json,
                    w.work_id,
                    &w.media_type,
                    &w.tmdb_id,
                    kp,
                )
                .await
                {
                    return Err(VlError::Forbidden("儿童模式已拦截该作品".into()));
                }
            }
            let av_map = if scope == SpaceScope::Av {
                load_av_meta_map(&st.pool, &[wid]).await
            } else {
                HashMap::new()
            };
            let unp_map = if !player_is_movie(&w) {
                load_unplayed_counts_map(&st.pool, &[wid]).await
            } else {
                HashMap::new()
            };
            let ms = if vms && player_is_movie(&w) {
                let rmap = load_local_resources_for_works(&st.pool, &[wid]).await;
                let rt = w.meta_json.get("runtime_ticks").and_then(|v| v.as_i64()).unwrap_or(0);
                rmap.get(&wid).map(|l| {
                    l.iter()
                        .map(|rv| local_media_source_json(&wid.simple().to_string(), rv, rt, scope))
                        .collect()
                })
            } else {
                None
            };
            return Ok(Json(work_dto(
                &w,
                &sid,
                scope,
                unp_map.get(&wid).copied(),
                ms,
                av_map.get(&wid),
            )));
        }
    }

    // 人物确定性 ID 兜底
    let fav_ids = load_fav_person_ids(&st, scope).await;
    if item_id.len() == 32 && item_id.chars().all(|c| c.is_ascii_hexdigit()) && fav_ids.contains(&item_id.to_lowercase()) {
        return Ok(Json(json!({
            "Name": "收藏人物",
            "ServerId": sid,
            "Id": item_id,
            "Type": "Person",
            "UserData": { "IsFavorite": true, "Played": false, "Key": item_id },
        })));
    }

    Err(VlError::NotFound("item not found".into()))
}

/// `GET /Shows/{series_id}/Seasons` & `/emby/Shows/{series_id}/Seasons`
pub async fn show_seasons(
    State(st): State<EmbyState>,
    Path(series_id): Path<String>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<Json<Value>> {
    let scope = require_space(space)?;
    let _user = require_emby_auth(&st, &headers, uri.query(), Some(scope)).await?;
    let sid = load_server_id(&st.pool).await;

    if let Some(sh) = series_id.strip_prefix(AV_SER_PREFIX) {
        if scope != SpaceScope::Av {
            return Err(VlError::NotFound("series not found".into()));
        }
        let (by_hash, _) = load_av_virtual_series_index(&st.pool).await;
        let entry = by_hash
            .get(sh)
            .ok_or_else(|| VlError::NotFound("series not found".into()))?;
        return Ok(Json(json!({
            "Items": [av_virtual_season_dto(&sid, entry)],
            "TotalRecordCount": 1,
            "StartIndex": 0,
        })));
    }

    let Some(wid) = parse_uuid_hex(&series_id) else {
        return Ok(Json(json!({ "Items": [], "TotalRecordCount": 0 })));
    };
    let w = load_work_by_id_in_space(&st.pool, scope, wid, true)
        .await?
        .ok_or_else(|| VlError::NotFound("series not found".into()))?;

    let rows: Vec<(i32, i64, i64)> = sqlx::query_as(
        "SELECT season_number, count(*)::bigint, \
                COALESCE(SUM(CASE WHEN COALESCE(is_played, FALSE) = FALSE THEN 1 ELSE 0 END), 0)::bigint \
         FROM episodes WHERE work_id = $1 GROUP BY season_number ORDER BY season_number ASC",
    )
    .bind(wid)
    .fetch_all(&st.pool)
    .await
    .unwrap_or_default();

    let items: Vec<Value> = rows
        .into_iter()
        .map(|(sn, cnt, unp)| season_dto(&w, sn, cnt, unp, &sid, scope))
        .collect();
    let total = items.len();
    Ok(Json(json!({ "Items": items, "TotalRecordCount": total })))
}

/// `GET /Shows/{series_id}/Episodes` & `/emby/Shows/{series_id}/Episodes`
pub async fn show_episodes(
    State(st): State<EmbyState>,
    Path(series_id): Path<String>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<Json<Value>> {
    let scope = require_space(space)?;
    let _user = require_emby_auth(&st, &headers, uri.query(), Some(scope)).await?;
    let sid = load_server_id(&st.pool).await;
    let q = uri.query();
    let season_id = query_param_ci(q, "SeasonId").unwrap_or_default();
    let season_param = query_param_ci(q, "Season").and_then(|s| s.parse::<i32>().ok());

    if series_id.starts_with(AV_SER_PREFIX) || season_id.starts_with(AV_SSEA_PREFIX) {
        if scope != SpaceScope::Av {
            return Err(VlError::NotFound("series not found".into()));
        }
        let sh = series_id
            .strip_prefix(AV_SER_PREFIX)
            .or_else(|| season_id.strip_prefix(AV_SSEA_PREFIX))
            .unwrap_or("");
        let (by_hash, _) = load_av_virtual_series_index(&st.pool).await;
        let entry = by_hash
            .get(sh)
            .ok_or_else(|| VlError::NotFound("series not found".into()))?;
        let items: Vec<Value> = entry
            .works
            .iter()
            .enumerate()
            .map(|(i, mw)| av_virtual_episode_dto(&sid, entry, mw, i + 1, None))
            .collect();
        let total = items.len();
        return Ok(Json(json!({ "Items": items, "TotalRecordCount": total, "StartIndex": 0 })));
    }

    let target_season = season_param.or_else(|| {
        season_id
            .strip_prefix(SEASON_PREFIX)
            .and_then(|r| r.rsplit_once('_'))
            .and_then(|(_, sn)| sn.parse::<i32>().ok())
    });

    show_episodes_filtered(st, scope, &series_id, target_season).await
}

async fn show_episodes_filtered(
    st: EmbyState,
    scope: SpaceScope,
    series_id: &str,
    target_season: Option<i32>,
) -> VlResult<Json<Value>> {
    let sid = load_server_id(&st.pool).await;
    let Some(wid) = parse_uuid_hex(series_id) else {
        return Ok(Json(json!({ "Items": [], "TotalRecordCount": 0 })));
    };
    let w = load_work_by_id_in_space(&st.pool, scope, wid, true)
        .await?
        .ok_or_else(|| VlError::NotFound("series not found".into()))?;

    let mut eqb = QueryBuilder::new(format!(
        "SELECT {EPISODE_SELECT_COLS} FROM episodes e WHERE e.work_id = "
    ));
    eqb.push_bind(wid);
    if let Some(sn) = target_season {
        eqb.push(" AND e.season_number = ").push_bind(sn);
    }
    eqb.push(" ORDER BY e.season_number ASC, e.episode_number ASC");

    let eps: Vec<EmbyEpisodeRow> = eqb.build_query_as().fetch_all(&st.pool).await.unwrap_or_default();
    let items: Vec<Value> = eps
        .iter()
        .map(|ep| episode_dto(&w, ep, &sid, scope, None))
        .collect();
    let total = items.len();
    Ok(Json(json!({ "Items": items, "TotalRecordCount": total })))
}

/// `GET /Items/{item_id}/Similar` & `/emby/Items/{item_id}/Similar`
pub async fn similar_items(
    State(st): State<EmbyState>,
    Path(item_id): Path<String>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<Json<Value>> {
    let scope = require_space(space)?;
    let user = require_emby_auth(&st, &headers, uri.query(), Some(scope)).await?;
    let kids_policy = user.is_kids.then_some(&user.kids_policy);
    let Some(wid) = parse_uuid_hex(&item_id) else {
        return Ok(Json(json!({ "Items": [], "TotalRecordCount": 0 })));
    };
    let limit = query_param_ci(uri.query(), "Limit")
        .and_then(|s| s.parse::<usize>().ok())
        .unwrap_or(12)
        .clamp(1, 100);
    let fields = query_param_ci(uri.query(), "Fields");
    let sid = load_server_id(&st.pool).await;

    let Some(src) = load_work_by_id_in_space(&st.pool, scope, wid, true).await? else {
        return Ok(Json(json!({ "Items": [], "TotalRecordCount": 0 })));
    };
    if let Some(kp) = kids_policy {
        if !vl_db::models::work_allowed_for_kids_db(
            &st.pool,
            &src.primary_category,
            src.classification_state.as_deref().unwrap_or("normal"),
            &src.genres,
            &src.meta_json,
            src.work_id,
            &src.media_type,
            &src.tmdb_id,
            kp,
        )
        .await
        {
            return Ok(Json(json!({ "Items": [], "TotalRecordCount": 0 })));
        }
    }

    let mut qb = QueryBuilder::new(format!(
        "SELECT {WORK_SELECT_COLS} FROM works w \
         WHERE w.work_id <> "
    ));
    qb.push_bind(wid);
    qb.push(" AND COALESCE(w.is_played, FALSE) = FALSE AND w.primary_category = ");
    qb.push_bind(src.primary_category.clone());
    push_space_filter(&mut qb, scope);
    if let Some(kp) = kids_policy {
        vl_db::models::push_kids_work_filter(&mut qb, kp);
    }
    qb.push(" ORDER BY w.rating DESC NULLS LAST, w.last_seen_at DESC LIMIT 200");
    let cands: Vec<EmbyWorkRow> = qb.build_query_as().fetch_all(&st.pool).await.unwrap_or_default();

    let src_genres: HashSet<String> = json_str_vec(&src.genres).into_iter().collect();
    let day_salt = Utc::now().format("%Y-%m-%d").to_string();
    let mut scored: Vec<(f64, EmbyWorkRow)> = cands
        .into_iter()
        .map(|c| {
            let mut s = 0.0;
            if c.media_type == src.media_type {
                s += 30.0;
            }
            let cg: HashSet<String> = json_str_vec(&c.genres).into_iter().collect();
            let shared = src_genres.intersection(&cg).count();
            s += (shared.min(4) as f64) * 12.0;
            if let (Some(sy), Some(cy)) = (src.year, c.year) {
                s += (10.0 - ((sy - cy).abs() as f64) / 2.0).max(0.0);
            }
            s += c.rating.unwrap_or(0.0) * 0.8;
            let jitter_h = md5_hex(format!("{}:{}:{day_salt}", src.work_id.simple(), c.work_id.simple()).as_bytes());
            let jn = u32::from_str_radix(&jitter_h[..6], 16).unwrap_or(0) % 1000;
            s += (jn as f64) / 1000.0 * 6.0;
            (s, c)
        })
        .collect();
    scored.sort_by(|a, b| b.0.partial_cmp(&a.0).unwrap_or(std::cmp::Ordering::Equal));
    let picked: Vec<EmbyWorkRow> = scored.into_iter().take(limit).map(|(_, w)| w).collect();
    let items = build_work_dtos(&st, scope, &sid, &picked).await;
    let total = items.len();
    Ok(Json(json!({
        "Items": apply_fields(items, fields.as_deref()),
        "TotalRecordCount": total,
    })))
}

async fn load_episode_with_work(
    st: &EmbyState,
    scope: SpaceScope,
    episode_id: Uuid,
) -> VlResult<Option<(EmbyWorkRow, EmbyEpisodeRow)>> {
    let ep: Option<EmbyEpisodeRow> = sqlx::query_as(&format!(
        "SELECT {EPISODE_SELECT_COLS} FROM episodes e WHERE e.episode_id = $1"
    ))
    .bind(episode_id)
    .fetch_optional(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询单集失败: {e}")))?;
    let Some(ep) = ep else {
        return Ok(None);
    };
    let Some(w) = load_work_by_id_in_space(&st.pool, scope, ep.work_id, true).await? else {
        return Ok(None);
    };
    Ok(Some((w, ep)))
}

async fn load_collection_boxsets(
    st: &EmbyState,
    scope: SpaceScope,
    sid: &str,
    kids_policy: Option<&Value>,
) -> VlResult<Vec<Value>> {
    let allowed_kids_cols: Option<HashSet<Uuid>> = kids_policy.map(|kp| {
        vl_db::models::kids_allowed_collection_uuids(kp)
            .into_iter()
            .collect()
    });
    let rows: Vec<(Uuid, String, String, Option<DateTime<Utc>>)> = sqlx::query_as(
        "SELECT collection_id, name, COALESCE(description, ''), created_at \
         FROM collections ORDER BY updated_at DESC, name ASC",
    )
    .fetch_all(&st.pool)
    .await
    .unwrap_or_default();
    let _ = scope;
    let counts: HashMap<Uuid, i64> = if let Some(kp) = kids_policy {
        let mut cqb = QueryBuilder::new(
            "SELECT ci.collection_id, count(*)::bigint \
             FROM collection_items ci JOIN works w ON w.work_id = ci.work_id WHERE 1=1",
        );
        push_space_filter(&mut cqb, SpaceScope::Regular);
        vl_db::models::push_kids_work_filter(&mut cqb, kp);
        cqb.push(" GROUP BY ci.collection_id");
        cqb.build_query_as::<(Uuid, i64)>()
            .fetch_all(&st.pool)
            .await
            .unwrap_or_default()
            .into_iter()
            .collect()
    } else {
        sqlx::query_as::<_, (Uuid, i64)>(
            "SELECT collection_id, count(*)::bigint FROM collection_items GROUP BY collection_id",
        )
        .fetch_all(&st.pool)
        .await
        .unwrap_or_default()
        .into_iter()
        .collect()
    };
    Ok(rows
        .into_iter()
        .filter(|(cid, _, _, _)| {
            allowed_kids_cols
                .as_ref()
                .map(|set| set.contains(cid))
                .unwrap_or(true)
        })
        .map(|(cid, name, desc, created)| {
            let cnt = counts.get(&cid).copied().unwrap_or(0);
            boxset_dto(
                &format!("{COL_PREFIX}{}", cid.simple()),
                &name,
                cnt,
                sid,
                COL_ROOT_ID,
                &desc,
                created,
                "secondary",
            )
        })
        .collect())
}

async fn build_work_dtos(
    st: &EmbyState,
    scope: SpaceScope,
    sid: &str,
    rows: &[EmbyWorkRow],
) -> Vec<Value> {
    if rows.is_empty() {
        return Vec::new();
    }
    let wids: Vec<Uuid> = rows.iter().map(|w| w.work_id).collect();
    let tv_ids: Vec<Uuid> = rows
        .iter()
        .filter(|w| !player_is_movie(w))
        .map(|w| w.work_id)
        .collect();
    let unp_map = load_unplayed_counts_map(&st.pool, &tv_ids).await;
    let av_map: HashMap<Uuid, AvMetaLite> = if scope == SpaceScope::Av {
        load_av_meta_map(&st.pool, &wids).await
    } else {
        HashMap::new()
    };
    rows.iter()
        .map(|w| {
            work_dto(
                w,
                sid,
                scope,
                unp_map.get(&w.work_id).copied(),
                None,
                av_map.get(&w.work_id),
            )
        })
        .collect()
}

#[allow(clippy::too_many_arguments)]
async fn query_works_in_space(
    st: &EmbyState,
    scope: SpaceScope,
    kids_policy: Option<&Value>,
    parent_id: &str,
    include_types: &str,
    search_term: &str,
    is_favorite: Option<bool>,
    is_played: Option<bool>,
    has_tmdb: Option<bool>,
    genres_filter: &str,
    studios_filter: &str,
    years_filter: &str,
    tags_filter: &str,
    _person_q: &str,
    sort_by: &str,
    sort_order: &str,
    start_index: i64,
    limit: i64,
    no_pin: bool,
) -> VlResult<(Vec<EmbyWorkRow>, i64)> {
    let allow_pending = parent_id == PENDING_ID;
    let where_base = |qb: &mut QueryBuilder<'_, sqlx::Postgres>| {
        if allow_pending {
            push_space_filter_allow_pending(qb, scope);
            qb.push(" AND w.review_status = 'pending'");
        } else {
            push_space_filter(qb, scope);
        }
        if let Some(kp) = kids_policy {
            vl_db::models::push_kids_work_filter(qb, kp);
        }

        // ParentId 过滤
        if !parent_id.is_empty() {
            if let Some((kkey, _, _)) = vl_db::models::kids_category_meta(parent_id) {
                if scope != SpaceScope::Regular {
                    qb.push(" AND FALSE");
                } else {
                    let default_kp = vl_db::models::default_kids_policy();
                    let kp_ref = kids_policy.unwrap_or(&default_kp);
                    if kids_policy.is_none() {
                        vl_db::models::push_kids_work_filter(qb, kp_ref);
                    }
                    vl_db::models::push_kids_category_filter(qb, kkey, kp_ref);
                }
            } else if parent_id == FAV_ROOT_ID {
                qb.push(" AND COALESCE(w.is_favorite, FALSE) = TRUE");
            } else if parent_id == HISTORY_ID {
                qb.push(" AND w.last_played_at IS NOT NULL");
            } else if parent_id == RATING_ID {
                qb.push(" AND w.personal_rating IS NOT NULL");
            } else if parent_id == REWATCH_ID {
                qb.push(" AND (COALESCE(w.rewatch_worthy, FALSE) = TRUE OR w.personal_rating >= 9)");
            } else if parent_id == WATCHING_ID {
                qb.push(" AND COALESCE(w.playback_position_ticks, 0) > 0");
            } else if parent_id == WATCHLIST_ID {
                qb.push(" AND COALESCE(w.is_played, FALSE) = FALSE AND COALESCE(w.is_favorite, FALSE) = TRUE");
            } else if let Some(cid_hex) = parent_id.strip_prefix(COL_PREFIX) {
                if let Some(cid) = parse_uuid_hex(cid_hex) {
                    qb.push(" AND EXISTS (SELECT 1 FROM collection_items ci WHERE ci.collection_id = ")
                        .push_bind(cid)
                        .push(" AND ci.work_id = w.work_id)");
                } else {
                    qb.push(" AND FALSE");
                }
            } else if let Some(cname) = av_cat_name(parent_id) {
                if scope != SpaceScope::Av {
                    qb.push(" AND FALSE");
                } else if cname == "中文字幕" {
                    qb.push(" AND EXISTS (SELECT 1 FROM av_work_meta am WHERE am.work_id = w.work_id AND am.has_zh_sub = TRUE)");
                } else {
                    let aliases = av_category_aliases(cname);
                    let list: Vec<String> = if aliases.is_empty() {
                        vec![cname.to_string()]
                    } else {
                        aliases.iter().map(|s| s.to_string()).collect()
                    };
                    qb.push(" AND EXISTS (SELECT 1 FROM av_work_meta am WHERE am.work_id = w.work_id AND am.primary_av_category = ANY(")
                        .push_bind(list)
                        .push("))");
                }
            } else if let Some((_, kids)) = av_grp(parent_id) {
                if scope != SpaceScope::Av {
                    qb.push(" AND FALSE");
                } else {
                    let mut list = Vec::new();
                    for k in kids {
                        if *k == "中文字幕" {
                            continue;
                        }
                        let al = av_category_aliases(k);
                        if al.is_empty() {
                            list.push((*k).to_string());
                        } else {
                            for a in al {
                                list.push((*a).to_string());
                            }
                        }
                    }
                    qb.push(" AND EXISTS (SELECT 1 FROM av_work_meta am WHERE am.work_id = w.work_id AND am.primary_av_category = ANY(")
                        .push_bind(list)
                        .push("))");
                }
            } else if let Some(fv_name) = fine_view_from_id(parent_id) {
                let cats: Vec<String> = match fv_name {
                    "外语电影" => vec!["欧美电影", "日韩电影", "其他电影"].into_iter().map(String::from).collect(),
                    "欧美剧" => vec!["欧美剧", "其他剧集"].into_iter().map(String::from).collect(),
                    "日漫" => vec!["日漫", "欧美动漫"].into_iter().map(String::from).collect(),
                    other => vec![other.to_string()],
                };
                qb.push(" AND w.primary_category = ANY(").push_bind(cats).push(")");
            } else if let Some(tg_name) = top_group_from_id(parent_id) {
                match tg_name {
                    "电影" => {
                        qb.push(" AND (w.primary_category IN ('华语电影','日韩电影','欧美电影','动画电影','其他电影') OR (w.primary_category = '儿童片' AND lower(w.media_type) = 'movie'))");
                    }
                    "动漫" => {
                        qb.push(" AND (w.primary_category IN ('国漫','日漫','欧美动漫') OR (w.primary_category = '儿童片' AND lower(w.media_type) <> 'movie'))");
                    }
                    _ => {
                        let cats: Vec<String> = crate::helpers::STANDARD_CATEGORIES
                            .iter()
                            .filter(|c| category_top_group(c, "movie") == tg_name || category_top_group(c, "tv") == tg_name)
                            .map(|c| (*c).to_string())
                            .collect();
                        qb.push(" AND w.primary_category = ANY(").push_bind(cats).push(")");
                    }
                }
            } else if let Some(cat_name) = cat_from_id(parent_id) {
                qb.push(" AND w.primary_category = ").push_bind(cat_name.to_string());
            } else if matches!(parent_id, TRACK_ROOT_ID | MINE_ROOT_ID | COL_ROOT_ID | SUB_ROOT_ID | TV_ENT_ROOT_ID | CAL_ROOT_ID | SUB_TODAY_ID) {
                // 返回空间内所有有效作品（子集视图由上级处理）
            } else if parent_id.starts_with(DYN_PREFIX) || parent_id.starts_with(SMART_COL_PREFIX) || parent_id.starts_with(USER_SMART_PREFIX) {
                // 动态/智能场景占位：安全回退空间内过滤
            } else if parse_uuid_hex(parent_id).is_none() {
                // 未知非 UUID ParentId 恒空（v3.5.23 白名单）
                qb.push(" AND FALSE");
            }
        }

        if !include_types.trim().is_empty() {
            let low = include_types.to_ascii_lowercase();
            let want_movie = low.contains("movie");
            let want_series = low.contains("series");
            if want_movie && !want_series {
                qb.push(" AND (COALESCE(w.classification_state,'normal')='av' OR lower(w.media_type)='movie')");
            } else if want_series && !want_movie {
                qb.push(" AND (COALESCE(w.classification_state,'normal')<>'av' AND lower(w.media_type)<>'movie')");
            }
        }

        if !search_term.trim().is_empty() {
            let pat = format!("%{}%", search_term.trim());
            qb.push(" AND (w.canonical_title ILIKE ").push_bind(pat.clone())
                .push(" OR w.original_title ILIKE ").push_bind(pat).push(")");
        }
        if let Some(fav) = is_favorite {
            qb.push(" AND COALESCE(w.is_favorite, FALSE) = ").push_bind(fav);
        }
        if let Some(pl) = is_played {
            qb.push(" AND COALESCE(w.is_played, FALSE) = ").push_bind(pl);
        }
        if let Some(ht) = has_tmdb {
            if scope == SpaceScope::Av && ht {
                // AV 域永不返回 TMDB 匹配候选（C2）
                qb.push(" AND FALSE");
            } else if ht {
                qb.push(" AND COALESCE(w.tmdb_id, '') <> ''");
            } else {
                qb.push(" AND COALESCE(w.tmdb_id, '') = ''");
            }
        }
        // v3.5.49 / v3.5.71 / v3.5.77 AV 首页 Latest & 最近入库纯净门禁（1:1 对齐 Python router.py）：
        // 根目录 Latest 及 SenPlayer/Vidora「最近入库」（无 ParentId、无搜索筛选、按入库时间倒序）
        // 只返回有正规番号的真人 AV；带具体 av_grp parent_id 时排除待审核、误挂 TMDB 与 0 字节目录空壳。
        let primary_sort_low = sort_by
            .split(',')
            .next()
            .unwrap_or("DateCreated")
            .trim()
            .to_ascii_lowercase();
        let has_extra_filters = !genres_filter.trim().is_empty()
            || !studios_filter.trim().is_empty()
            || !tags_filter.trim().is_empty()
            || !years_filter.trim().is_empty()
            || !_person_q.trim().is_empty();
        let apply_av_latest_gate = scope == SpaceScope::Av
            && has_tmdb != Some(true)
            && ((no_pin && (parent_id.is_empty() || av_grp(parent_id).is_some()))
                || (parent_id.is_empty()
                    && search_term.trim().is_empty()
                    && is_favorite.is_none()
                    && is_played.is_none()
                    && !has_extra_filters
                    && matches!(
                        primary_sort_low.as_str(),
                        "datecreated" | "datelastcontentadded" | "premieredate"
                    )));
        if apply_av_latest_gate {
            qb.push(" AND COALESCE(w.review_status, 'confirmed') <> 'pending'");
            qb.push(" AND COALESCE(w.tmdb_id, '') = ''");
            qb.push(
                " AND EXISTS (SELECT 1 FROM resource_versions rv \
                  WHERE rv.work_id = w.work_id AND rv.size_bytes > 0 AND rv.availability = 'current')",
            );
            qb.push(
                " AND EXISTS (SELECT 1 FROM av_work_meta am \
                  WHERE am.work_id = w.work_id \
                    AND COALESCE(am.is_playable, FALSE) = TRUE \
                    AND COALESCE(am.primary_av_category, '') NOT IN ('2D 里番', '3D 动漫', '私拍合集', 'AV未分类（待复核）')",
            );
            if parent_id.is_empty() {
                qb.push(
                    " AND COALESCE(am.canonical_code, '') <> '' \
                      AND COALESCE(am.canonical_code, '') NOT LIKE 'EPISODIC:%' \
                      AND COALESCE(am.primary_av_category, '') NOT IN ( \
                        '成人短剧', '探花约拍', '网红博主', '国产剧情', '私拍自拍', \
                        '中文主播', '韩国 BJ', '欧美主播', '其他精选', '院线三级', 'AV院线三级' \
                      )",
                );
            }
            qb.push(")");
        }
        if !genres_filter.trim().is_empty() {
            let gs: Vec<String> = genres_filter.split('|').flat_map(|s| s.split(',')).map(str::trim).filter(|s| !s.is_empty()).map(String::from).collect();
            if !gs.is_empty() {
                if scope == SpaceScope::Av {
                    qb.push(" AND EXISTS (SELECT 1 FROM av_work_meta am WHERE am.work_id = w.work_id AND am.primary_av_category = ANY(").push_bind(gs).push("))");
                } else {
                    qb.push(" AND w.genres ?| ").push_bind(gs);
                }
            }
        }
        if !years_filter.trim().is_empty() {
            let ys: Vec<i32> = years_filter.split(',').filter_map(|s| s.trim().parse().ok()).collect();
            if !ys.is_empty() {
                qb.push(" AND w.year = ANY(").push_bind(ys).push(")");
            }
        }
        if !tags_filter.trim().is_empty() {
            let ts: Vec<String> = tags_filter.split('|').flat_map(|s| s.split(',')).map(str::trim).filter(|s| !s.is_empty()).map(String::from).collect();
            if !ts.is_empty() {
                qb.push(" AND (w.intake_tags ?| ").push_bind(ts.clone())
                    .push(" OR w.personal_tags ?| ").push_bind(ts).push(")");
            }
        }
        if !studios_filter.trim().is_empty() {
            let st_list: Vec<String> = studios_filter.split('|').flat_map(|s| s.split(',')).map(str::trim).filter(|s| !s.is_empty()).map(String::from).collect();
            if !st_list.is_empty() && scope == SpaceScope::Av {
                qb.push(" AND EXISTS (SELECT 1 FROM av_work_meta am WHERE am.work_id = w.work_id AND am.studio = ANY(").push_bind(st_list).push("))");
            }
        }
    };

    let mut count_qb = QueryBuilder::new("SELECT count(*)::bigint FROM works w WHERE 1=1");
    where_base(&mut count_qb);
    let (total,): (i64,) = count_qb
        .build_query_as()
        .fetch_one(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("统计作品总数失败: {e}")))?;

    if limit == 0 {
        return Ok((Vec::new(), total));
    }

    let mut data_qb = QueryBuilder::new(format!("SELECT {WORK_SELECT_COLS} FROM works w WHERE 1=1"));
    where_base(&mut data_qb);

    let is_asc = sort_order.to_ascii_lowercase().starts_with("asc");
    let dir = if is_asc { "ASC" } else { "DESC" };
    let primary_sort = sort_by.split(',').next().unwrap_or("DateCreated").trim().to_ascii_lowercase();
    let pin_prefix = if no_pin { "" } else { "COALESCE(w.is_pinned, FALSE) DESC, " };
    let order_expr = match primary_sort.as_str() {
        "sortname" | "name" => format!("{pin_prefix}w.canonical_title {dir}"),
        "productionyear" | "premieredate" => format!("{pin_prefix}w.year {dir} NULLS LAST, w.canonical_title ASC"),
        "communityrating" => format!("{pin_prefix}w.rating {dir} NULLS LAST"),
        "dateplayed" | "lastplayeddate" => format!("{pin_prefix}w.last_played_at {dir} NULLS LAST"),
        "random" => "random()".into(),
        "datelastcontentadded" => format!("{pin_prefix}GREATEST(w.first_seen_at, w.last_seen_at) {dir}"),
        _ => format!("{pin_prefix}COALESCE(w.created_at, w.first_seen_at) {dir}"),
    };
    data_qb
        .push(" ORDER BY ")
        .push(order_expr)
        .push(", w.work_id DESC LIMIT ")
        .push_bind(limit)
        .push(" OFFSET ")
        .push_bind(start_index);

    let rows: Vec<EmbyWorkRow> = data_qb
        .build_query_as()
        .fetch_all(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("查询作品列表失败: {e}")))?;

    Ok((rows, total))
}

fn is_virtual_container_id(id: &str) -> bool {
    id.starts_with(CAT_PREFIX)
        || id.starts_with(COL_PREFIX)
        || id.starts_with(SMART_COL_PREFIX)
        || id.starts_with(DYN_PREFIX)
        || id.starts_with(SUB_GROUP_PREFIX)
        || id.starts_with(MID_REGION_PREFIX)
        || id.starts_with(MID_TIER_PREFIX)
        || id.starts_with(USER_SMART_PREFIX)
        || id.starts_with(TV_ENT_PREFIX)
        || id.starts_with(FINE_VIEW_PREFIX)
        || id.starts_with(CN_MOVIE_SUB_PREFIX)
        || id.starts_with(FOR_MOVIE_SUB_PREFIX)
        || id.starts_with(TOP_GROUP_PREFIX)
        || id.starts_with(TOP_REGION_PREFIX)
        || id.starts_with(AV_GRP_PREFIX)
        || id.starts_with(AV_CAT_PREFIX)
        || id.starts_with(AV_SER_PREFIX)
        || id.starts_with(AV_SSEA_PREFIX)
        || id.starts_with(AV_EP_PREFIX)
        || id.starts_with(CAL_DAY_PREFIX)
        || id.starts_with("kids_")
        || matches!(
            id,
            FAV_ROOT_ID
                | HISTORY_ID
                | REWATCH_ID
                | TRACK_ROOT_ID
                | MINE_ROOT_ID
                | RATING_ID
                | COL_ROOT_ID
                | SUB_ROOT_ID
                | CAL_ROOT_ID
                | SUB_TODAY_ID
                | TV_ENT_ROOT_ID
                | WATCHLIST_ID
                | WATCHING_ID
                | PENDING_ID
        )
}

async fn load_scope_views_maps(
    pool: &sqlx::PgPool,
    scope: SpaceScope,
) -> (HashMap<String, String>, HashMap<String, Value>) {
    let mut dn_map = HashMap::new();
    let mut sub_map = HashMap::new();
    let Ok(Some(views_val)) = vl_db::repo::app_state::get_state(pool, "emby_views_settings").await else {
        return (dn_map, sub_map);
    };
    let mode_key = match scope {
        SpaceScope::Av => "av_only",
        SpaceScope::Midnight => "midnight_only",
        SpaceScope::Regular => "living_room",
    };
    let mode_node = views_val
        .get("mode_mappings")
        .and_then(|m| m.get(mode_key))
        .unwrap_or(&views_val);
    if let Some(obj) = mode_node.get("display_names").and_then(Value::as_object) {
        for (k, v) in obj {
            if let Some(s) = v.as_str().map(str::trim).filter(|s| !s.is_empty()) {
                dn_map.insert(k.clone(), s.to_string());
            }
        }
    }
    if let Some(obj) = mode_node.get("sublist_settings").and_then(Value::as_object) {
        for (k, v) in obj {
            sub_map.insert(k.clone(), v.clone());
        }
    }
    (dn_map, sub_map)
}

fn apply_sublist_view_prefs(
    items: Vec<Value>,
    container_key: &str,
    dn_map: &HashMap<String, String>,
    sub_map: &HashMap<String, Value>,
) -> Vec<Value> {
    let scfg = sub_map.get(container_key);
    let hidden: HashSet<String> = scfg
        .and_then(|s| s.get("hidden"))
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(Value::as_str)
                .map(ToOwned::to_owned)
                .collect()
        })
        .unwrap_or_default();
    let order_rank: HashMap<String, usize> = scfg
        .and_then(|s| s.get("order"))
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(Value::as_str)
                .enumerate()
                .map(|(i, s)| (s.to_string(), i))
                .collect()
        })
        .unwrap_or_default();

    let mut ranked: Vec<(usize, usize, Value)> = Vec::with_capacity(items.len());
    for (idx, mut it) in items.into_iter().enumerate() {
        let id = it
            .get("Id")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        if !id.is_empty() && hidden.contains(&id) {
            continue;
        }
        if let Some(custom) = dn_map.get(&id) {
            if let Some(obj) = it.as_object_mut() {
                obj.insert("Name".into(), Value::String(custom.clone()));
            }
        }
        let rk = order_rank.get(&id).copied().unwrap_or(999);
        ranked.push((rk, idx, it));
    }
    ranked.sort_by(|a, b| a.0.cmp(&b.0).then_with(|| a.1.cmp(&b.1)));
    ranked.into_iter().map(|(_, _, v)| v).collect()
}

#[allow(dead_code)]
fn _unused_fmt() -> String {
    fmt_emby_dt_now(Utc::now())
}
