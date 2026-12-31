use std::collections::{BTreeMap, HashMap, HashSet};
use std::net::SocketAddr;

use axum::extract::{ConnectInfo, Extension, Query, State};
use axum::http::HeaderMap;
use axum::routing::get;
use axum::{Json, Router};
use chrono::{DateTime, Datelike, Duration, FixedOffset, Utc};
use serde::Deserialize;
use serde_json::{json, Value};
use sqlx::{FromRow, QueryBuilder};
use uuid::Uuid;
use vl_core::{SpaceScope, VlError, VlResult, VERSION};
use vl_db::models::{SyncRunRow, WorkRow};
use vl_db::repo::app_state::get_state;

use super::{
    av_ctx_matches_leaf, av_extract_series_name_from_tags, category_top_group,
    compute_watch_queue_sets, display_av_category, enforce_space, get_avdb_public_config,
    parse_space, push_space_filter, redact_sensitive_json, region_code_label, region_decision,
    require_auth, sanitize_backup_settings, source_public_json, work_card_json, SourcePublicRow,
    AV_CATEGORY_TREE, AV_SERIES_FOLD_CATS, MIDNIGHT_SUBCATEGORIES, PRIMARY_TOP_GROUPS,
    STANDARD_CATEGORIES,
};
use crate::WebState;

pub(crate) fn routes() -> Router<WebState> {
    Router::new().route("/api/v1/dashboard", get(dashboard))
}

#[derive(Debug, Deserialize, Default)]
pub struct DashboardQuery {
    pub adult_mode: Option<String>,
    pub space: Option<String>,
}

#[derive(Debug, FromRow)]
struct SpaceStatsRow {
    total_works: i64,
    works_owned: i64,
    movies: i64,
    movies_owned: i64,
    series: i64,
    series_owned: i64,
    favorites: i64,
    played: i64,
    missing_sources: i64,
    unmatched_works: i64,
    rated: i64,
    unrated_played: i64,
    rewatch: i64,
    missing_center_total: i64,
    pending_review: i64,
}

async fn dashboard(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Query(q): Query<DashboardQuery>,
) -> VlResult<Json<Value>> {
    let user = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let scope = parse_space(q.space.as_deref(), q.adult_mode.as_deref());
    enforce_space(&user, scope)?;
    let trusted_network =
        crate::ext::common::is_trusted_request(&st.cfg, &headers, conn.as_ref().map(|e| &e.0));

    let cache_key = format!(
        "dash:v2:{}:{}:{}",
        scope.as_str(),
        user.auth_cache_tag(),
        st.cache.epoch()
    );
    if let Some(mut hit) = st.cache.get_json(&cache_key).await {
        if let Some(obj) = hit.as_object_mut() {
            obj.insert("trusted_network".into(), json!(trusted_network));
        }
        return Ok(Json(hit));
    }

    // 1. 当前空间聚合统计（严格 C1/C7/C8/C16：单条短查询完成全部计数）
    let mut stats_qb = QueryBuilder::new(
        "SELECT \
            count(*)::bigint AS total_works, \
            count(*) FILTER (WHERE w.asset_status = 'owned')::bigint AS works_owned, \
            count(*) FILTER (WHERE lower(w.media_type) = 'movie')::bigint AS movies, \
            count(*) FILTER (WHERE lower(w.media_type) = 'movie' AND w.asset_status = 'owned')::bigint AS movies_owned, \
            count(*) FILTER (WHERE lower(w.media_type) = 'tv')::bigint AS series, \
            count(*) FILTER (WHERE lower(w.media_type) = 'tv' AND w.asset_status = 'owned')::bigint AS series_owned, \
            count(*) FILTER (WHERE w.is_favorite = TRUE)::bigint AS favorites, \
            count(*) FILTER (WHERE w.is_played = TRUE)::bigint AS played, \
            count(*) FILTER (WHERE w.asset_status <> 'owned' AND COALESCE(w.meta_json->>'provider_availability', '') = 'missing')::bigint AS missing_sources, \
            count(*) FILTER (WHERE COALESCE(w.classification_state, '') <> 'av' AND COALESCE(w.tmdb_id, '') = '' AND COALESCE(w.imdb_id, '') = '')::bigint AS unmatched_works, \
            count(*) FILTER (WHERE COALESCE(w.personal_rating, 0) > 0)::bigint AS rated, \
            count(*) FILTER (WHERE COALESCE(w.personal_rating, 0) = 0 AND w.is_played = TRUE)::bigint AS unrated_played, \
            count(*) FILTER (WHERE COALESCE(w.rewatch_worthy, FALSE) = TRUE OR COALESCE(w.personal_rating, 0) >= 9)::bigint AS rewatch, \
            count(*) FILTER (WHERE \
                (w.asset_status <> 'owned' AND COALESCE(w.meta_json->>'provider_availability', '') = 'missing') \
                OR (COALESCE(w.classification_state, '') <> 'av' AND COALESCE(w.tmdb_id, '') = '' AND COALESCE(w.imdb_id, '') = '') \
                OR EXISTS (SELECT 1 FROM resource_versions rvs WHERE rvs.work_id = w.work_id AND rvs.availability IN ('suspected_missing', 'long_missing')) \
            )::bigint AS missing_center_total, \
            0::bigint AS pending_review \
         FROM works w WHERE 1=1",
    );
    push_space_filter(&mut stats_qb, scope);
    if user.is_kids {
        vl_db::models::push_kids_work_filter(&mut stats_qb, &user.kids_policy);
    }
    let mut stats: SpaceStatsRow = stats_qb
        .build_query_as()
        .fetch_one(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("统计看板核心指标失败: {e}")))?;

    // 独立统计待审核数（1:1 对齐 Python：regular=0，midnight=非AV且pending，av=AV且pending）
    stats.pending_review = match scope {
        SpaceScope::Regular => 0,
        SpaceScope::Midnight => {
            let (cnt,): (i64,) = sqlx::query_as(
                "SELECT count(*)::bigint FROM works w \
                 WHERE w.merged_into_work_id IS NULL \
                   AND COALESCE(w.classification_state, 'normal') <> 'av' \
                   AND COALESCE(w.primary_category, '') <> 'AV' \
                   AND COALESCE(w.review_status, 'confirmed') = 'pending' \
                   AND NOT EXISTS (SELECT 1 FROM tombstones t WHERE t.work_id = w.work_id AND t.active = TRUE AND t.scope = 'work')",
            )
            .fetch_one(&st.pool)
            .await
            .map_err(|e| VlError::Db(format!("统计午夜待审数失败: {e}")))?;
            cnt
        }
        SpaceScope::Av => {
            let (cnt,): (i64,) = sqlx::query_as(
                "SELECT count(*)::bigint FROM works w \
                 WHERE w.merged_into_work_id IS NULL \
                   AND (COALESCE(w.classification_state, 'normal') = 'av' OR w.primary_category = 'AV') \
                   AND COALESCE(w.review_status, 'confirmed') = 'pending' \
                   AND NOT EXISTS (SELECT 1 FROM tombstones t WHERE t.work_id = w.work_id AND t.active = TRUE AND t.scope = 'work')",
            )
            .fetch_one(&st.pool)
            .await
            .map_err(|e| VlError::Db(format!("统计 AV 待审数失败: {e}")))?;
            cnt
        }
    };

    // 2. 剧集（含 owned / intent 拆分）与资源/失效资源计数（短查询，按当前空间 JOIN）
    let mut ep_qb = QueryBuilder::new(
        "SELECT \
            count(e.episode_id)::bigint AS total_ep, \
            count(e.episode_id) FILTER (WHERE w.asset_status = 'owned')::bigint AS owned_ep \
         FROM episodes e JOIN works w ON w.work_id = e.work_id WHERE 1=1",
    );
    push_space_filter(&mut ep_qb, scope);
    if user.is_kids {
        vl_db::models::push_kids_work_filter(&mut ep_qb, &user.kids_policy);
    }
    let (episodes_cnt, episodes_owned): (i64, i64) = ep_qb
        .build_query_as()
        .fetch_one(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("统计集数失败: {e}")))?;
    let episodes_intent = (episodes_cnt - episodes_owned).max(0);

    let mut res_qb = QueryBuilder::new(
        "SELECT \
            count(rv.resource_id)::bigint, \
            count(rv.resource_id) FILTER (WHERE rv.availability IN ('suspected_missing', 'long_missing'))::bigint \
         FROM resource_versions rv JOIN works w ON w.work_id = rv.work_id WHERE 1=1",
    );
    push_space_filter(&mut res_qb, scope);
    if user.is_kids {
        vl_db::models::push_kids_work_filter(&mut res_qb, &user.kids_policy);
    }
    let (resources_cnt, stale_cnt): (i64, i64) = res_qb
        .build_query_as()
        .fetch_one(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("统计资源数失败: {e}")))?;

    // 2b. 待观看 / 观看中派生判定（1:1 对齐 Python `services/watch_queue.py:compute_watch_queue`）
    let wq_sets = compute_watch_queue_sets(&st.pool, &user, scope).await?;
    let watchlist_cnt = wq_sets.counts.queued;
    let watching_cnt = wq_sets.counts.watching_total;

    // 提前读取 av_display_settings，供 AV 分类计数使用 hide_censored_after_cracked
    let av_display_val = get_state(&st.pool, "av_display_settings")
        .await
        .ok()
        .flatten()
        .filter(|v| v.is_object())
        .unwrap_or_else(|| {
            json!({
                "hide_censored_after_cracked": false,
                "poster_layout_mode": "smart",
                "landscape_ratio": "16:9",
                "category_overrides": {},
            })
        });
    let av_hide_censored = av_display_val
        .get("hide_censored_after_cracked")
        .and_then(Value::as_bool)
        .unwrap_or(false);

    // 3. 分类聚合计数（categories & top_categories，1:1 对齐 Python routes.py:_dashboard_uncached）
    let mut av_folded_total: Option<i64> = None;
    let (categories, top_categories, av_zh_sub_cnt, av_actress_cnt): (Vec<Value>, Vec<Value>, i64, i64) =
        if matches!(scope, SpaceScope::Av) {
            // 1:1 对齐 Python infra/av_store.py:count_av_categories(..., fold_series=True)
            // 同时计算非番号 9 分类折叠后的总作品数（v3.5.70/71 方案 A），并避免已锁定作品继续并入旧 version_categories
            let rows: Vec<(Value, String, Value, String, String, String, bool, bool)> = sqlx::query_as(
                "SELECT COALESCE(m.version_categories, '[]'::jsonb), \
                        COALESCE(m.primary_av_category, ''), \
                        COALESCE(m.av_tags, '[]'::jsonb), \
                        COALESCE(m.canonical_code, ''), \
                        COALESCE(m.studio, ''), \
                        COALESCE(m.creator_group, ''), \
                        COALESCE(m.has_zh_sub, FALSE), \
                        COALESCE(w.category_locked, FALSE) \
                 FROM works w \
                 LEFT JOIN av_work_meta m ON m.work_id = w.work_id \
                 WHERE (COALESCE(w.classification_state, 'normal') = 'av' OR COALESCE(w.primary_category, '') = 'AV') \
                   AND w.merged_into_work_id IS NULL \
                   AND COALESCE(w.review_status, 'confirmed') <> 'pending' \
                   AND NOT EXISTS (SELECT 1 FROM tombstones t WHERE t.work_id = w.work_id AND t.active = TRUE)",
            )
            .fetch_all(&st.pool)
            .await
            .map_err(|e| VlError::Db(format!("统计 AV 分类失败: {e}")))?;

            let mut leaves: Vec<&'static str> = Vec::new();
            for &(_, subs) in AV_CATEGORY_TREE {
                for &sn in subs {
                    if sn != "中文字幕" && !leaves.contains(&sn) {
                        leaves.push(sn);
                    }
                }
            }

            let mut av_counts: HashMap<String, i64> = HashMap::new();
            let mut seen_series: HashMap<String, HashSet<String>> = HashMap::new();
            let mut std_av_tot = 0i64;
            let mut bump = |bucket: &str, sname: &str| {
                if !sname.is_empty() {
                    let sb = seen_series.entry(bucket.to_string()).or_default();
                    if !sb.insert(sname.to_string()) {
                        return;
                    }
                }
                *av_counts.entry(bucket.to_string()).or_insert(0) += 1;
            };

            for (vcats, pcat, atags, code, studio, group, has_zh, cat_locked) in &rows {
                // AV 首页计数与主视图 standard_av_only 口径 1:1 一致（排除 9 类非番号）
                let disp_cat = display_av_category(pcat.as_str());
                if !AV_SERIES_FOLD_CATS.contains(&disp_cat.as_str()) {
                    std_av_tot += 1;
                }
                let mut cats: HashSet<&str> = HashSet::new();
                // 治本修复：已手动锁定且有 primary_av_category 的作品，不再并入残留旧 version_categories
                if *cat_locked && !pcat.is_empty() {
                    cats.insert(pcat.as_str());
                } else {
                    if let Some(arr) = vcats.as_array() {
                        for v in arr {
                            if let Some(s) = v.as_str() {
                                cats.insert(s);
                            }
                        }
                    }
                    if !pcat.is_empty() {
                        cats.insert(pcat.as_str());
                    }
                }
                let mut tags: HashSet<&str> = HashSet::new();
                if let Some(arr) = atags.as_array() {
                    for v in arr {
                        if let Some(s) = v.as_str() {
                            tags.insert(s);
                        }
                    }
                }
                let code_up = code.to_ascii_uppercase();
                let studio_low = studio.to_ascii_lowercase();
                let group_low = group.to_ascii_lowercase();

                let mut matched_leaves: HashSet<&'static str> = HashSet::new();
                for &leaf in &leaves {
                    if av_ctx_matches_leaf(
                        &cats,
                        &tags,
                        &code_up,
                        &studio_low,
                        &group_low,
                        pcat.as_str(),
                        *has_zh,
                        leaf,
                        av_hide_censored,
                    ) {
                        matched_leaves.insert(leaf);
                    }
                }
                let sname = av_extract_series_name_from_tags(atags, pcat.as_str());

                for &(grp, subs) in AV_CATEGORY_TREE {
                    if subs.iter().any(|&k| k != "中文字幕" && matched_leaves.contains(k)) {
                        bump(grp, &sname);
                    }
                    for &sn in subs {
                        if matched_leaves.contains(sn) {
                            bump(sn, &sname);
                        }
                    }
                }
                if *has_zh {
                    if let Some(&(_, jp_subs)) = AV_CATEGORY_TREE.iter().find(|&&(g, _)| g == "日系 AV") {
                        if jp_subs.iter().any(|&k| {
                            k != "中文字幕"
                                && av_ctx_matches_leaf(
                                    &cats,
                                    &tags,
                                    &code_up,
                                    &studio_low,
                                    &group_low,
                                    pcat.as_str(),
                                    *has_zh,
                                    k,
                                    av_hide_censored,
                                )
                        }) {
                            bump("日系 AV|zh", &sname);
                        }
                    }
                }
            }

            let top_cats: Vec<Value> = AV_CATEGORY_TREE
                .iter()
                .map(|&(grp, subs)| {
                    let kids: Vec<Value> = subs
                        .iter()
                        .map(|&sn| {
                            let scnt = if sn == "中文字幕" && grp == "日系 AV" {
                                av_counts.get("日系 AV|zh").copied().unwrap_or(0)
                            } else {
                                av_counts.get(sn).copied().unwrap_or(0)
                            };
                            json!({ "key": sn, "name": sn, "count": scnt })
                        })
                        .collect();
                    json!({
                        "name": grp,
                        "count": av_counts.get(grp).copied().unwrap_or(0),
                        "children": kids,
                    })
                })
                .collect();

            // 1:1 对齐 Python routes.py:1288：overview 的 av_zh_sub / av_actress_count
            let meta_overview_rows: Vec<(bool, Value)> = sqlx::query_as(
                "SELECT COALESCE(m.has_zh_sub, FALSE), COALESCE(m.actresses, '[]'::jsonb) \
                 FROM av_work_meta m \
                 JOIN works w ON w.work_id = m.work_id \
                 WHERE COALESCE(w.classification_state, 'normal') = 'av' \
                   AND w.merged_into_work_id IS NULL \
                   AND NOT EXISTS (SELECT 1 FROM tombstones t WHERE t.work_id = w.work_id AND t.active = TRUE AND t.scope = 'work')",
            )
            .fetch_all(&st.pool)
            .await
            .unwrap_or_default();
            let mut zh_cnt = 0i64;
            let mut actress_set: HashSet<String> = HashSet::new();
            for (has_zh, actresses) in meta_overview_rows {
                if has_zh {
                    zh_cnt += 1;
                }
                if let Some(arr) = actresses.as_array() {
                    for a in arr {
                        if let Some(s) = a.as_str().map(str::trim).filter(|s| !s.is_empty()) {
                            actress_set.insert(s.to_string());
                        }
                    }
                }
            }

            av_folded_total = Some(std_av_tot);
            // Python AV 空间 categories 仅含「观看中」「待观看」（primary_category='AV' 不在 STANDARD_CATEGORIES 中）
            let flat_cats = vec![
                json!({ "name": "观看中", "count": watching_cnt }),
                json!({ "name": "待观看", "count": watchlist_cnt }),
            ];
            (flat_cats, top_cats, zh_cnt, actress_set.len() as i64)
        } else if user.is_kids {
            // 儿童模式：严格按 7 大云端儿童分类（受 allowed_categories 门控，空分类自动隐藏）组装侧边栏与媒体库
            let allowed_set: HashSet<String> = user
                .kids_policy
                .get("allowed_categories")
                .and_then(Value::as_array)
                .map(|arr| {
                    arr.iter()
                        .filter_map(Value::as_str)
                        .map(|s| s.trim().to_string())
                        .collect()
                })
                .unwrap_or_default();
            let mut top_cats = Vec::new();
            let mut flat_cats = Vec::new();
            for &(kkey, kname, _) in vl_db::models::KIDS_CATEGORIES {
                if !allowed_set.is_empty() && !allowed_set.contains(kkey) {
                    continue;
                }
                let mut kqb = QueryBuilder::new("SELECT count(*)::bigint FROM works w WHERE 1=1");
                push_space_filter(&mut kqb, scope);
                vl_db::models::push_kids_work_filter(&mut kqb, &user.kids_policy);
                vl_db::models::push_kids_category_filter(&mut kqb, kkey, &user.kids_policy);
                let (cnt,): (i64,) = kqb
                    .build_query_as()
                    .fetch_one(&st.pool)
                    .await
                    .unwrap_or((0,));
                if cnt > 0 {
                    let mut children: Vec<Value> = Vec::new();
                    if kkey == "kids_collections" {
                        // 家长精选片单：单片单时一级直达；>=2 个非空精选片单时自动展开为二级子菜单
                        let allowed_cols = vl_db::models::kids_allowed_collection_uuids(&user.kids_policy);
                        if allowed_cols.len() >= 2 {
                            let col_rows: Vec<(Uuid, String)> = sqlx::query_as(
                                "SELECT collection_id, name FROM collections \
                                 WHERE collection_id = ANY($1) ORDER BY updated_at DESC, name ASC",
                            )
                            .bind(&allowed_cols)
                            .fetch_all(&st.pool)
                            .await
                            .unwrap_or_default();
                            let mut col_children = Vec::new();
                            for (cid, cname) in col_rows {
                                let sub_key = format!("col_{}", cid.simple());
                                let mut sqb = QueryBuilder::new("SELECT count(*)::bigint FROM works w WHERE 1=1");
                                push_space_filter(&mut sqb, scope);
                                vl_db::models::push_kids_work_filter(&mut sqb, &user.kids_policy);
                                vl_db::models::push_kids_category_filter(&mut sqb, kkey, &user.kids_policy);
                                vl_db::models::push_kids_subcategory_filter(&mut sqb, kkey, &sub_key, &user.kids_policy);
                                let (scnt,): (i64,) = sqb
                                    .build_query_as()
                                    .fetch_one(&st.pool)
                                    .await
                                    .unwrap_or((0,));
                                if scnt > 0 {
                                    col_children.push(json!({ "key": sub_key, "name": cname, "count": scnt }));
                                }
                            }
                            if col_children.len() >= 2 {
                                children = col_children;
                            }
                        }
                    } else {
                        for &(skey, sname) in vl_db::models::kids_subcategories_for(kkey) {
                            let mut sqb = QueryBuilder::new("SELECT count(*)::bigint FROM works w WHERE 1=1");
                            push_space_filter(&mut sqb, scope);
                            vl_db::models::push_kids_work_filter(&mut sqb, &user.kids_policy);
                            vl_db::models::push_kids_category_filter(&mut sqb, kkey, &user.kids_policy);
                            vl_db::models::push_kids_subcategory_filter(&mut sqb, kkey, skey, &user.kids_policy);
                            let (scnt,): (i64,) = sqb
                                .build_query_as()
                                .fetch_one(&st.pool)
                                .await
                                .unwrap_or((0,));
                            if scnt > 0 {
                                children.push(json!({ "key": skey, "name": sname, "count": scnt }));
                            }
                        }
                    }
                    top_cats.push(json!({
                        "key": kkey,
                        "name": kname,
                        "count": cnt,
                        "children": children,
                    }));
                    flat_cats.push(json!({ "key": kkey, "name": kname, "count": cnt }));
                }
            }
            (flat_cats, top_cats, 0i64, 0i64)
        } else {
            let mut cat_qb = QueryBuilder::new(
                "SELECT COALESCE(NULLIF(w.primary_category, ''), '未分类') AS cat, \
                        lower(w.media_type) AS mt, \
                        w.sub_category, \
                        COALESCE(w.category_locked, FALSE) AS category_locked, \
                        COALESCE(w.category_source, '') AS category_source, \
                        COALESCE(w.tmdb_id, '') AS tmdb_id, \
                        COALESCE(w.imdb_id, '') AS imdb_id, \
                        COALESCE(w.origin_country, '[]'::jsonb) AS origin_country, \
                        COALESCE(w.original_title, '') AS original_title, \
                        COALESCE(w.overview, '') AS overview \
                 FROM works w WHERE 1=1",
            );
            push_space_filter(&mut cat_qb, scope);
            if user.is_kids {
                vl_db::models::push_kids_work_filter(&mut cat_qb, &user.kids_policy);
            }
            let rows: Vec<(String, String, Option<String>, bool, String, String, String, Value, String, String)> =
                cat_qb
                    .build_query_as()
                    .fetch_all(&st.pool)
                    .await
                    .map_err(|e| VlError::Db(format!("统计分类失败: {e}")))?;

            let mut cat_map: HashMap<String, i64> = HashMap::new();
            let mut top_map: HashMap<&'static str, i64> = HashMap::new();
            let mut child_counts: HashMap<&'static str, HashMap<&'static str, i64>> = HashMap::new();

            for (cat, mt, sub_cat, cat_locked, cat_src, tmdb_id, imdb_id, origin, orig_title, overview) in rows {
                *cat_map.entry(cat.clone()).or_insert(0) += 1;
                let tg = category_top_group(&cat, &mt);
                *top_map.entry(tg).or_insert(0) += 1;
                let ckey: &'static str = if tg == "午夜剧场" {
                    region_code_label(region_decision(
                        sub_cat.as_deref(),
                        cat_locked,
                        &cat_src,
                        &tmdb_id,
                        &imdb_id,
                        &origin,
                        &orig_title,
                        &overview,
                        true,
                    ))
                } else if tg == "动漫" {
                    match cat.as_str() {
                        "国漫" => "国漫",
                        "日漫" => "日漫",
                        _ => "欧美动漫",
                    }
                } else if tg == "电影" && cat == "动画电影" {
                    "anim"
                } else {
                    region_decision(
                        sub_cat.as_deref(),
                        cat_locked,
                        &cat_src,
                        &tmdb_id,
                        &imdb_id,
                        &origin,
                        &orig_title,
                        &overview,
                        false,
                    )
                };
                *child_counts.entry(tg).or_default().entry(ckey).or_insert(0) += 1;
            }

            let region_defs: &[(&str, &str)] = &[
                ("cn", "大陆"),
                ("hktw", "港台"),
                ("western", "欧美"),
                ("kr", "韩国"),
                ("jp", "日本"),
                ("sea", "东南亚"),
                ("other", "其他"),
            ];
            let mut top_cats = Vec::new();
            for &g in PRIMARY_TOP_GROUPS {
                let gcnt = top_map.get(g).copied().unwrap_or(0);
                if gcnt <= 0 {
                    continue;
                }
                let cm = child_counts.get(g);
                let kids: Vec<Value> = if g == "午夜剧场" {
                    MIDNIGHT_SUBCATEGORIES
                        .iter()
                        .filter_map(|&r| {
                            let c = cm.and_then(|m| m.get(r)).copied().unwrap_or(0);
                            (c > 0).then(|| json!({ "key": r, "name": r, "count": c }))
                        })
                        .collect()
                } else if g == "动漫" {
                    ["国漫", "日漫", "欧美动漫"]
                        .iter()
                        .filter_map(|&k| {
                            let c = cm.and_then(|m| m.get(k)).copied().unwrap_or(0);
                            (c > 0).then(|| json!({ "key": k, "name": k, "count": c }))
                        })
                        .collect()
                } else {
                    let mut defs: Vec<(&str, &str)> = region_defs.to_vec();
                    if g == "电影" {
                        defs.push(("anim", "动画电影"));
                    }
                    defs.into_iter()
                        .filter_map(|(k, lb)| {
                            let c = cm.and_then(|m| m.get(k)).copied().unwrap_or(0);
                            (c > 0).then(|| json!({ "key": k, "name": lb, "count": c }))
                        })
                        .collect()
                };
                top_cats.push(json!({ "name": g, "count": gcnt, "children": kids }));
            }

            // 1:1 对齐 Python routes.py:1463-1465：前 2 项固定「观看中」「待观看」，后续仅含 STANDARD_CATEGORIES 命中项（不塞零散兜底）
            let mut cats_vec = Vec::with_capacity(STANDARD_CATEGORIES.len() + 2);
            cats_vec.push(json!({ "name": "观看中", "count": watching_cnt }));
            cats_vec.push(json!({ "name": "待观看", "count": watchlist_cnt }));
            for &std_cat in STANDARD_CATEGORIES {
                if let Some(&cnt) = cat_map.get(std_cat) {
                    cats_vec.push(json!({ "name": std_cat, "count": cnt }));
                }
            }
            (cats_vec, top_cats, 0, 0)
        };

    // 4. 最近入库作品（前 20 部，严格当前空间且仅限已入库；AV 空间同步排除 9 类非番号对齐 v3.5.77）
    let mut recent_qb = QueryBuilder::new(
        "SELECT w.work_id, w.media_type, w.canonical_title, w.original_title, w.sort_title, \
         w.year, w.overview, w.poster_path, w.backdrop_path, w.rating, w.genres, w.origin_country, \
         w.meta_json, w.tmdb_id, w.imdb_id, w.douban_id, w.identity_status, w.primary_category, \
         w.sub_category, w.category_source, w.category_locked, w.asset_status, w.best_quality, \
         w.season_count, w.episode_count, w.emby_primary_item_id, w.is_favorite, w.is_played, \
         w.playback_position_ticks, w.last_played_at, w.last_played_source, w.personal_rating, \
         w.personal_review, w.personal_tags, w.rewatch_worthy, w.rewatch_count, w.is_pinned, \
         w.classification_state, w.review_status, w.first_seen_at, w.last_seen_at, w.updated_at \
         FROM works w WHERE w.asset_status = 'owned'",
    );
    push_space_filter(&mut recent_qb, scope);
    if user.is_kids {
        vl_db::models::push_kids_work_filter(&mut recent_qb, &user.kids_policy);
    }
    if matches!(scope, SpaceScope::Av) {
        recent_qb.push(
            " AND NOT EXISTS (SELECT 1 FROM av_work_meta am \
              WHERE am.work_id = w.work_id \
                AND COALESCE(am.primary_av_category, '') IN \
                    ('成人短剧','探花约拍','网红博主','国产剧情','私拍自拍','中文主播','韩国 BJ','欧美主播','其他精选'))",
        );
    }
    recent_qb.push(" ORDER BY w.first_seen_at DESC, w.last_seen_at DESC LIMIT 20");
    let recent_rows: Vec<WorkRow> = recent_qb
        .build_query_as()
        .fetch_all(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("查询最近入库失败: {e}")))?;
    let recent_added: Vec<Value> = recent_rows
        .iter()
        .map(|w| work_card_json(w, scope))
        .collect();

    // 4b. 继续观看（home_board.continue，最多 12 部）
    let mut cont_qb = QueryBuilder::new(
        "SELECT w.work_id, w.media_type, w.canonical_title, w.original_title, w.sort_title, \
         w.year, w.overview, w.poster_path, w.backdrop_path, w.rating, w.genres, w.origin_country, \
         w.meta_json, w.tmdb_id, w.imdb_id, w.douban_id, w.identity_status, w.primary_category, \
         w.sub_category, w.category_source, w.category_locked, w.asset_status, w.best_quality, \
         w.season_count, w.episode_count, w.emby_primary_item_id, w.is_favorite, w.is_played, \
         w.playback_position_ticks, w.last_played_at, w.last_played_source, w.personal_rating, \
         w.personal_review, w.personal_tags, w.rewatch_worthy, w.rewatch_count, w.is_pinned, \
         w.classification_state, w.review_status, w.first_seen_at, w.last_seen_at, w.updated_at \
         FROM works w WHERE w.is_played = FALSE AND COALESCE(w.playback_position_ticks, 0) > 0",
    );
    push_space_filter(&mut cont_qb, scope);
    if user.is_kids {
        vl_db::models::push_kids_work_filter(&mut cont_qb, &user.kids_policy);
    }
    cont_qb.push(" ORDER BY w.last_played_at DESC NULLS LAST, w.updated_at DESC LIMIT 12");
    let cont_rows: Vec<WorkRow> = cont_qb
        .build_query_as()
        .fetch_all(&st.pool)
        .await
        .unwrap_or_default();
    let continue_items: Vec<Value> = cont_rows
        .iter()
        .map(|w| {
            let mut card = work_card_json(w, scope);
            let rt_ticks = w
                .meta_json
                .get("runtime_ticks")
                .and_then(Value::as_i64)
                .unwrap_or(0);
            let pos = w.playback_position_ticks.unwrap_or(0);
            let pct = if rt_ticks > 0 && pos > 0 {
                Some(((pos as f64 / rt_ticks as f64) * 100.0).min(99.0).round())
            } else {
                None
            };
            if let Some(obj) = card.as_object_mut() {
                obj.insert("progress_pct".into(), json!(pct));
                obj.insert("watch_bucket".into(), json!("watching"));
            }
            card
        })
        .collect();

    // 4c. 百看不厌标签聚合（rewatch_tags，1:1 对齐 Python）
    let mut rw_ten_qb = QueryBuilder::new(
        "SELECT count(*)::bigint FROM works w \
         WHERE (COALESCE(w.rewatch_worthy, FALSE) = TRUE OR COALESCE(w.personal_rating, 0) >= 9) \
           AND w.personal_rating = 10",
    );
    push_space_filter(&mut rw_ten_qb, scope);
    if user.is_kids {
        vl_db::models::push_kids_work_filter(&mut rw_ten_qb, &user.kids_policy);
    }
    let (rw_ten_cnt,): (i64,) = rw_ten_qb
        .build_query_as()
        .fetch_one(&st.pool)
        .await
        .unwrap_or((0,));

    let mut rw_tags_qb = QueryBuilder::new(
        "SELECT btrim(tg) AS name, count(*)::bigint AS cnt \
         FROM works w \
         CROSS JOIN LATERAL jsonb_array_elements_text( \
           CASE WHEN jsonb_typeof(COALESCE(w.personal_tags, '[]'::jsonb)) = 'array' \
                THEN COALESCE(w.personal_tags, '[]'::jsonb) ELSE '[]'::jsonb END \
         ) AS tg \
         WHERE (COALESCE(w.rewatch_worthy, FALSE) = TRUE OR COALESCE(w.personal_rating, 0) >= 9) \
           AND btrim(tg) <> ''",
    );
    push_space_filter(&mut rw_tags_qb, scope);
    if user.is_kids {
        vl_db::models::push_kids_work_filter(&mut rw_tags_qb, &user.kids_policy);
    }
    rw_tags_qb.push(" GROUP BY btrim(tg) ORDER BY cnt DESC, name ASC");
    let rw_tag_rows: Vec<(String, i64)> = rw_tags_qb
        .build_query_as()
        .fetch_all(&st.pool)
        .await
        .unwrap_or_default();
    let mut rewatch_tags: Vec<Value> = Vec::with_capacity(rw_tag_rows.len() + 1);
    if rw_ten_cnt > 0 {
        rewatch_tags.push(json!({ "name": "10分殿堂", "count": rw_ten_cnt }));
    }
    for (name, count) in rw_tag_rows {
        rewatch_tags.push(json!({ "name": name, "count": count }));
    }

    // 5. 各空间作品统计（单条 SQL，1:1 对齐 Python `_mode_work_conds`）
    let (reg_cnt, mid_cnt, av_cnt): (i64, i64, i64) = sqlx::query_as(
        "SELECT \
            count(*) FILTER (WHERE COALESCE(w.classification_state, 'normal') NOT IN ('midnight', 'av') \
                               AND COALESCE(w.primary_category, '') NOT IN ('午夜剧场', 'AV') \
                               AND COALESCE(w.review_status, 'confirmed') <> 'pending')::bigint, \
            count(*) FILTER (WHERE COALESCE(w.classification_state, 'normal') <> 'av' \
                               AND COALESCE(w.primary_category, '') <> 'AV' \
                               AND (COALESCE(w.classification_state, 'normal') = 'midnight' OR w.primary_category = '午夜剧场'))::bigint, \
            count(*) FILTER (WHERE COALESCE(w.classification_state, 'normal') = 'av' OR w.primary_category = 'AV')::bigint \
         FROM works w \
         WHERE w.merged_into_work_id IS NULL \
           AND NOT EXISTS (SELECT 1 FROM tombstones t WHERE t.work_id = w.work_id AND t.active = TRUE AND t.scope = 'work')",
    )
    .fetch_one(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("统计三空间作品数失败: {e}")))?;

    let mut spaces_map = serde_json::Map::new();
    for (sp, cnt) in [
        (SpaceScope::Regular, reg_cnt),
        (SpaceScope::Midnight, mid_cnt),
        (SpaceScope::Av, av_cnt),
    ] {
        if user.can_access_space(sp) {
            spaces_map.insert(
                sp.as_str().to_string(),
                json!({ "space": sp.as_str(), "adult_mode": sp.adult_mode(), "total_works": cnt }),
            );
        }
    }

    // 6. 活跃墓碑数（按空间统计，排除指纹行）
    let mut tb_qb = QueryBuilder::new(
        "SELECT count(*)::bigint FROM tombstones t \
         LEFT JOIN works w ON w.work_id = t.work_id \
         WHERE t.active = TRUE AND t.scope <> 'fingerprint'",
    );
    match scope {
        SpaceScope::Av => {
            tb_qb.push(" AND (COALESCE(w.classification_state, 'normal') = 'av' OR w.primary_category = 'AV')");
        }
        SpaceScope::Midnight => {
            tb_qb.push(" AND COALESCE(w.classification_state, 'normal') <> 'av' AND COALESCE(w.primary_category, '') <> 'AV' AND (COALESCE(w.classification_state, 'normal') = 'midnight' OR w.primary_category = '午夜剧场')");
        }
        SpaceScope::Regular => {
            tb_qb.push(" AND COALESCE(w.classification_state, 'normal') NOT IN ('midnight', 'av') AND COALESCE(w.primary_category, '') NOT IN ('午夜剧场', 'AV')");
        }
    }
    let (tombstones_cnt,): (i64,) = tb_qb
        .build_query_as()
        .fetch_one(&st.pool)
        .await
        .unwrap_or((0,));

    // 7. 订阅数（AV 空间绝不混入 MP 订阅）
    let (subs_cnt, mp_subs_total): (i64, i64) = if user.is_privileged() {
        let (mp_all,): (i64,) = sqlx::query_as(
            "SELECT count(*)::bigint FROM subscription_intents WHERE status <> 'ended'",
        )
        .fetch_one(&st.pool)
        .await
        .unwrap_or((0,));
        if matches!(scope, SpaceScope::Av) {
            let av_cnt = get_state(&st.pool, "avdb_subscriptions_cache")
                .await
                .ok()
                .flatten()
                .and_then(|v| v.get("counts").and_then(|c| c.get("active_total")).and_then(Value::as_i64))
                .unwrap_or(0);
            (av_cnt, mp_all)
        } else {
            (mp_all, mp_all)
        }
    } else {
        (0, 0)
    };

    // 8. 自定义片单 + 智能片单计数（1:1 对齐 Python routes.py：按空间、归属、owner、MOVED_COLLECTION_NAMES 严格过滤）
    let all_cols: Vec<(Uuid, Option<Uuid>, String)> = sqlx::query_as(
        "SELECT collection_id, owner_user_id, name FROM collections",
    )
    .fetch_all(&st.pool)
    .await
    .unwrap_or_default();
    let assign_state_key = match (user.role.eq_ignore_ascii_case("super_admin"), user.user_id) {
        (true, _) | (_, None) => "collection_assignments".to_string(),
        (false, Some(uid)) => format!("collection_assignments:{}", uid.simple()),
    };
    let col_assign_map: HashMap<String, String> = get_state(&st.pool, &assign_state_key)
        .await
        .ok()
        .flatten()
        .and_then(|v| {
            let src = v.get("items").and_then(Value::as_object).or_else(|| v.as_object())?;
            Some(
                src.iter()
                    .filter_map(|(k, val)| val.as_str().map(|s| (k.clone(), s.trim().to_string())))
                    .collect(),
            )
        })
        .unwrap_or_default();
    let moved_col_names = [
        "订阅中心", "收藏待看", "在看待续",
        "高分未看", "可播高分未看", "最近入库未看",
        "90 分钟内", "90分钟内", "两小时内佳片", "4K 未看", "4K未看",
    ];
    let is_super_admin = user.role.eq_ignore_ascii_case("super_admin");
    let kids_allowed_cols: HashSet<Uuid> = if user.is_kids {
        vl_db::models::kids_allowed_collection_uuids(&user.kids_policy)
            .into_iter()
            .collect()
    } else {
        HashSet::new()
    };
    let cols_cnt: i64 = all_cols
        .iter()
        .filter(|(cid, owner_uid, name)| {
            if user.is_kids {
                return kids_allowed_cols.contains(cid);
            }
            let visible = if is_super_admin {
                owner_uid.is_none()
            } else {
                user.user_id.is_some() && *owner_uid == user.user_id
            };
            if !visible {
                return false;
            }
            let assign = col_assign_map
                .get(&format!("col_{}", cid.simple()))
                .map(String::as_str)
                .unwrap_or("");
            let is_av = assign == "av" || name.starts_with("AV") || name.starts_with('🔞');
            let is_mid = !is_av
                && (assign == "midnight"
                    || name.starts_with("情色高分")
                    || name.contains("午夜")
                    || name.contains("情欲")
                    || name.contains("情色"));
            match scope {
                SpaceScope::Av => is_av,
                SpaceScope::Midnight => is_mid,
                SpaceScope::Regular => !is_av && !is_mid && !moved_col_names.contains(&name.trim()),
            }
        })
        .count() as i64;

    // 8b. 收藏人物 / 女优收藏三空间隔离计数（儿童模式屏蔽成人向收藏人物计数）
    let fav_persons_cnt: i64 = if user.is_kids {
        0
    } else {
        let fav_persons_key = match (is_super_admin, user.user_id) {
            (true, _) | (_, None) => "favorite_persons".to_string(),
            (false, Some(uid)) => format!("favorite_persons:{}", uid.simple()),
        };
        get_state(&st.pool, &fav_persons_key)
            .await
            .ok()
            .flatten()
            .and_then(|v| v.get("items").and_then(Value::as_array).cloned())
            .map(|arr| {
                arr.into_iter()
                    .filter(|item| {
                        let s = item
                            .get("scope")
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .trim()
                            .to_ascii_lowercase();
                        match scope {
                            SpaceScope::Av => s == "av",
                            SpaceScope::Midnight => s == "midnight",
                            SpaceScope::Regular => s.is_empty() || s == "regular" || s == "film" || s == "normal",
                        }
                    })
                    .count() as i64
            })
            .unwrap_or(0)
    };
    let sp_all: Vec<Value> = if user.is_kids {
        Vec::new()
    } else {
        get_state(&st.pool, "smart_playlists")
            .await
            .ok()
            .flatten()
            .and_then(|v| v.get("items").and_then(Value::as_array).cloned())
            .unwrap_or_default()
    };
    let smart_playlists: Vec<Value> = sp_all
        .into_iter()
        .filter(|sp| {
            let tg = sp
                .get("rule")
                .and_then(|r| r.get("top_group"))
                .and_then(Value::as_str)
                .unwrap_or("");
            let sp_scope = sp.get("scope").and_then(Value::as_str).unwrap_or("");
            let is_av = tg == "AV" || sp_scope.eq_ignore_ascii_case("av");
            let is_mid = !is_av
                && (tg == "午夜剧场"
                    || sp
                        .get("rule")
                        .and_then(|r| r.get("midnight_tier"))
                        .and_then(Value::as_str)
                        .map(|s| !s.is_empty())
                        .unwrap_or(false));
            match scope {
                SpaceScope::Av => is_av,
                SpaceScope::Midnight => is_mid,
                SpaceScope::Regular => !is_av && !is_mid,
            }
        })
        .collect();

    // 9. 脱敏 sources + 最近一次 sync_runs
    let source_rows: Vec<SourcePublicRow> = sqlx::query_as(
        "SELECT source_id, kind, role, default_sync_domain, name, base_url, enabled, \
                scan_enabled, playback_enabled, is_default_base, config_json, health_status, \
                last_success_at, last_error, updated_at \
         FROM sources \
         ORDER BY CASE kind WHEN 'mp' THEN 0 WHEN 'emby' THEN 1 ELSE 2 END, name ASC",
    )
    .fetch_all(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询看板媒体源失败: {e}")))?;
    let sources: Vec<Value> = source_rows
        .iter()
        .map(|s| source_public_json(s, st.cfg.sync_interval_hours))
        .collect();

    let last_run: Option<SyncRunRow> = sqlx::query_as(
        "SELECT run_id, source_id, trigger, dry_run, status, complete, started_at, finished_at, counts, error \
         FROM sync_runs ORDER BY started_at DESC LIMIT 1",
    )
    .fetch_optional(&st.pool)
    .await
    .unwrap_or(None);

    // 与 Python get_async_sync_state() 对齐：仅 privileged 返回非 mp_% 最新同步状态
    let sync_state = if user.is_privileged() {
        let non_mp_run: Option<SyncRunRow> = match last_run.as_ref() {
            Some(r) if !r.trigger.starts_with("mp_") => Some(r.clone()),
            _ => sqlx::query_as(
                "SELECT run_id, source_id, trigger, dry_run, status, complete, started_at, finished_at, counts, error \
                 FROM sync_runs WHERE COALESCE(trigger, '') NOT LIKE 'mp_%' ORDER BY started_at DESC LIMIT 1",
            )
            .fetch_optional(&st.pool)
            .await
            .unwrap_or(None),
        };
        if let Some(run) = non_mp_run {
            let running = run.status.eq_ignore_ascii_case("running");
            let mut counts_obj = run.counts.as_object().cloned().unwrap_or_default();
            if run.status.eq_ignore_ascii_case("failed") {
                let err_msg = if run.error.trim().is_empty() {
                    "同步失败".to_string()
                } else {
                    run.error.clone()
                };
                counts_obj
                    .entry("error".to_string())
                    .or_insert_with(|| json!(err_msg));
            }
            counts_obj
                .entry("status".to_string())
                .or_insert_with(|| json!(run.status));
            json!({
                "running": running,
                "source": Value::Null,
                "started_at": if running { json!(run.started_at.to_rfc3339()) } else { Value::Null },
                "finished_at": run.finished_at.map(|d| d.to_rfc3339()),
                "last_result": if running { Value::Null } else { Value::Object(counts_obj) },
                "recovered_from_db": true,
            })
        } else {
            json!({
                "running": false,
                "source": Value::Null,
                "started_at": Value::Null,
                "finished_at": Value::Null,
                "last_result": Value::Null,
            })
        }
    } else {
        json!({})
    };

    // 与 Python get_tmdb_api_key(s) 对齐：解密校验 DB tmdb_settings.api_key 或环境变量配置
    let tmdb_configured = super::works::is_tmdb_configured(&st).await;

    // 与 Python get_trakt_public_status(s) 对齐：绝不透出 client_secret / access_token / refresh_token
    let trakt = if user.is_privileged() {
        let raw = get_state(&st.pool, "trakt_settings")
            .await
            .ok()
            .flatten()
            .and_then(|v| v.as_object().cloned())
            .unwrap_or_default();
        let builtin_cid = std::env::var("VL_TRAKT_CLIENT_ID")
            .ok()
            .filter(|s| !s.trim().is_empty())
            .or_else(|| std::env::var("TRAKT_CLIENT_ID").ok())
            .unwrap_or_default();
        let builtin_sec = std::env::var("VL_TRAKT_CLIENT_SECRET")
            .ok()
            .filter(|s| !s.trim().is_empty())
            .or_else(|| std::env::var("TRAKT_CLIENT_SECRET").ok())
            .unwrap_or_default();
        let cfg_cid = raw
            .get("client_id")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        let cfg_sec = raw
            .get("client_secret")
            .and_then(Value::as_str)
            .map(|s| vl_core::vault::decrypt_value(Some(&st.cfg.secret_dir), s))
            .unwrap_or_default();
        let configured = !cfg_cid.is_empty() || !builtin_cid.trim().is_empty();
        let has_secret = !cfg_sec.trim().is_empty() || !builtin_sec.trim().is_empty();
        let credential_source = if !cfg_cid.is_empty() {
            "custom"
        } else if !builtin_cid.trim().is_empty() {
            "builtin"
        } else {
            "none"
        };
        let authorized = raw
            .get("access_token")
            .and_then(Value::as_str)
            .map(|s| !vl_core::vault::decrypt_value(Some(&st.cfg.secret_dir), s).trim().is_empty())
            .unwrap_or(false);
        let last_result = raw
            .get("last_result")
            .map(redact_sensitive_json)
            .unwrap_or(Value::Null);
        json!({
            "configured": configured,
            "has_secret": has_secret,
            "credential_source": credential_source,
            "builtin_available": !builtin_cid.trim().is_empty(),
            "authorized": authorized,
            "username": raw.get("username").and_then(Value::as_str).unwrap_or("").trim(),
            "auto_sync": raw.get("auto_sync").and_then(Value::as_bool).unwrap_or(true),
            "writeback_enabled": raw.get("writeback_enabled").and_then(Value::as_bool).unwrap_or(true),
            "sync_lists": raw.get("sync_lists").and_then(Value::as_bool).unwrap_or(false),
            "last_sync_at": raw.get("last_sync_at").cloned().unwrap_or(Value::Null),
            "last_result": last_result,
            "sync_state": { "running": false },
        })
    } else {
        json!({})
    };

    let vms_enabled = get_state(&st.pool, "virtual_media_source")
        .await
        .ok()
        .flatten()
        .and_then(|v| v.get("enabled").and_then(Value::as_bool))
        .unwrap_or(st.cfg.virtual_media_source);

    // 10. 补齐 Python 顶层兼容键：avdb_base_url / avdb_status / backup_settings / backup_files / gemini / home_board
    // 1:1 对齐 Python services/avdb_sync.py:get_avdb_public_config（读 sources WHERE kind='avdb'）
    let avdb_pub = get_avdb_public_config(&st.pool).await;
    let avdb_base_url = if matches!(scope, SpaceScope::Av) {
        avdb_pub.base_url.clone()
    } else {
        String::new()
    };
    let avdb_status = if user.is_privileged() {
        let avdb_sub_cache = get_state(&st.pool, "avdb_subscriptions_cache")
            .await
            .ok()
            .flatten()
            .unwrap_or_else(|| json!({}));
        let cnts = avdb_sub_cache.get("counts");
        let movie_count = cnts
            .and_then(|c| c.get("active_total"))
            .and_then(Value::as_i64)
            .unwrap_or(0);
        let actor_count = cnts
            .and_then(|c| c.get("actor_total"))
            .and_then(Value::as_i64)
            .unwrap_or(0);
        let warning = avdb_sub_cache
            .get("javdb_account")
            .and_then(|a| a.get("warning"))
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .unwrap_or(&avdb_pub.last_error)
            .to_string();
        json!({
            "configured": avdb_pub.configured,
            "enabled": avdb_pub.enabled,
            "health_status": avdb_pub.health_status,
            "movie_count": movie_count,
            "actor_count": actor_count,
            "warning": warning,
        })
    } else {
        json!({})
    };

    let backup_settings = if user.is_privileged() {
        let raw = get_state(&st.pool, "backup_settings")
            .await
            .ok()
            .flatten()
            .unwrap_or_else(|| json!({}));
        sanitize_backup_settings(&raw)
    } else {
        json!({})
    };

    let backup_files = if user.is_privileged() {
        list_backup_files_async(&st.cfg.backup_dir).await
    } else {
        Vec::new()
    };

    let gemini_raw = get_state(&st.pool, "gemini_settings")
        .await
        .ok()
        .flatten()
        .unwrap_or_else(|| json!({}));
    let has_stored_key = gemini_raw
        .get("api_key")
        .and_then(Value::as_str)
        .map(|s| !s.trim().is_empty())
        .unwrap_or(false);
    let has_env_key = std::env::var("VL_GEMINI_API_KEY")
        .map(|s| !s.trim().is_empty())
        .unwrap_or(false);
    let gemini_configured = has_stored_key || has_env_key;
    let gemini_enabled = gemini_raw
        .get("enabled")
        .and_then(Value::as_bool)
        .unwrap_or(true);
    let gemini_model = gemini_raw
        .get("model")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(ToOwned::to_owned)
        .or_else(|| {
            std::env::var("VL_GEMINI_MODEL")
                .ok()
                .map(|s| s.trim().to_string())
                .filter(|s| !s.is_empty())
        })
        .unwrap_or_default();
    let any_ai_ready = crate::ext::ai_providers::any_ai_provider_ready(&st.pool).await;
    let gemini = json!({
        "configured": gemini_configured || any_ai_ready,
        "enabled": gemini_enabled || any_ai_ready,
        "ready": (gemini_configured && gemini_enabled) || any_ai_ready,
        "model": gemini_model,
    });

    // 11. 组装 home_board（真实空间口径统计 + 趋势 + 媒体库封面 + 最近入库 + 继续播放）
    let cst = FixedOffset::east_opt(8 * 3600).expect("valid cst offset");
    let today_cst = Utc::now().with_timezone(&cst).date_naive();
    let cover_prefix = match scope {
        SpaceScope::Av => "AV",
        SpaceScope::Midnight => "midnight",
        SpaceScope::Regular => "regular",
    };
    let cover_style = get_state(&st.pool, "cover_style_settings")
        .await
        .ok()
        .flatten()
        .and_then(|v| v.get("primary").and_then(Value::as_str).map(ToOwned::to_owned))
        .unwrap_or_else(|| "arch".to_string());

    let libraries: Vec<Value> = if matches!(scope, SpaceScope::Av) {
        top_categories
            .iter()
            .enumerate()
            .filter_map(|(idx, tc)| {
                let name = tc.get("name").and_then(Value::as_str).unwrap_or("");
                let count = tc.get("count").and_then(Value::as_i64).unwrap_or(0);
                if count <= 0 {
                    return None;
                }
                let cover_id = format!("av_grp_{idx:02}");
                Some(json!({
                    "name": name,
                    "category": name,
                    "count": count,
                    "cover_id": cover_id,
                    "poster_url": format!("/AV/emby/Items/{cover_id}/Images/Backdrop?level=primary&v=rs2-{cover_style}-{count}"),
                    "has_custom": false,
                    "cover_source": "generated",
                }))
            })
            .collect()
    } else if user.is_kids {
        top_categories
            .iter()
            .filter_map(|tc| {
                let name = tc.get("name").and_then(Value::as_str).unwrap_or("");
                let count = tc.get("count").and_then(Value::as_i64).unwrap_or(0);
                let cover_id = tc.get("key").and_then(Value::as_str).unwrap_or("");
                if count <= 0 || cover_id.is_empty() {
                    return None;
                }
                Some(json!({
                    "name": name,
                    "category": name,
                    "count": count,
                    "cover_id": cover_id,
                    "poster_url": format!("/regular/emby/Items/{cover_id}/Images/Backdrop?level=primary&v=rs2-{cover_style}-{count}"),
                    "has_custom": false,
                    "cover_source": "generated",
                }))
            })
            .collect()
    } else {
        top_categories
            .iter()
            .filter_map(|tc| {
                let name = tc.get("name").and_then(Value::as_str).unwrap_or("");
                let count = tc.get("count").and_then(Value::as_i64).unwrap_or(0);
                let cover_id = if name == "午夜剧场" {
                    let idx = STANDARD_CATEGORIES.iter().position(|&x| x == "午夜剧场")?;
                    format!("cat_{idx:02}")
                } else {
                    let idx = PRIMARY_TOP_GROUPS.iter().position(|&x| x == name)?;
                    format!("top_{idx:02}")
                };
                Some(json!({
                    "name": name,
                    "count": count,
                    "cover_id": cover_id,
                    "poster_url": format!("/{cover_prefix}/emby/Items/{cover_id}/Images/Backdrop?level=primary&v=rs2-{cover_style}-{count}"),
                    "has_custom": false,
                    "cover_source": "generated",
                }))
            })
            .collect()
    };

    // 播放趋势：单条 SQL 按 CST 日期聚合 watch_events（过去 366 天）
    let mut trend_qb = QueryBuilder::new(
        "SELECT (we.created_at AT TIME ZONE 'Asia/Shanghai')::date AS d, \
                count(DISTINCT we.work_id)::bigint AS cnt \
         FROM watch_events we JOIN works w ON w.work_id = we.work_id \
         WHERE we.kind IN ('trakt_watched', 'played') \
           AND we.created_at >= NOW() - INTERVAL '370 days'",
    );
    push_space_filter(&mut trend_qb, scope);
    if user.is_kids {
        vl_db::models::push_kids_work_filter(&mut trend_qb, &user.kids_policy);
    }
    if !user.is_admin() {
        if let Some(uid) = user.user_id {
            trend_qb.push(" AND we.user_id = ").push_bind(uid);
        }
    }
    trend_qb.push(" GROUP BY d");
    let trend_rows: Vec<(chrono::NaiveDate, i64)> = trend_qb
        .build_query_as()
        .fetch_all(&st.pool)
        .await
        .unwrap_or_default();

    let mut day_map: BTreeMap<chrono::NaiveDate, i64> = BTreeMap::new();
    for (d, c) in &trend_rows {
        *day_map.entry(*d).or_insert(0) += *c;
    }
    let trend_30d: Vec<Value> = (0..30)
        .rev()
        .map(|i| {
            let d = today_cst - Duration::days(i);
            let v = day_map.get(&d).copied().unwrap_or(0);
            json!({ "label": d.format("%m-%d").to_string(), "value": v })
        })
        .collect();
    let monday = today_cst - Duration::days(today_cst.weekday().num_days_from_monday() as i64);
    let trend_12w: Vec<Value> = (0..12)
        .rev()
        .map(|i| {
            let start = monday - Duration::weeks(i);
            let end = start + Duration::days(6);
            let v: i64 = day_map
                .range(start..=end)
                .map(|(_, c)| *c)
                .sum();
            json!({ "label": start.format("%m-%d").to_string(), "value": v })
        })
        .collect();
    let mut month_keys: Vec<(i32, u32)> = Vec::with_capacity(12);
    let (mut yy, mut mm) = (today_cst.year(), today_cst.month());
    for _ in 0..12 {
        month_keys.push((yy, mm));
        if mm == 1 {
            mm = 12;
            yy -= 1;
        } else {
            mm -= 1;
        }
    }
    month_keys.reverse();
    let mut month_buckets: HashMap<(i32, u32), i64> = HashMap::new();
    for (d, c) in &day_map {
        *month_buckets.entry((d.year(), d.month())).or_insert(0) += *c;
    }
    let trend_12m: Vec<Value> = month_keys
        .into_iter()
        .map(|(y, m)| {
            let v = month_buckets.get(&(y, m)).copied().unwrap_or(0);
            json!({ "label": format!("{y}-{m:02}"), "value": v })
        })
        .collect();

    let mut play_qb = QueryBuilder::new(
        "SELECT count(*)::bigint FROM watch_events we JOIN works w ON w.work_id = we.work_id \
         WHERE we.kind IN ('trakt_watched', 'played')",
    );
    push_space_filter(&mut play_qb, scope);
    if user.is_kids {
        vl_db::models::push_kids_work_filter(&mut play_qb, &user.kids_policy);
    }
    if !user.is_admin() {
        if let Some(uid) = user.user_id {
            play_qb.push(" AND we.user_id = ").push_bind(uid);
        }
    }
    let (play_ev_cnt,): (i64,) = play_qb
        .build_query_as()
        .fetch_one(&st.pool)
        .await
        .unwrap_or((0,));
    let play_count = play_ev_cnt.max(stats.played);

    let target_domain = if matches!(scope, SpaceScope::Av) { "av" } else { "film" };
    let base_name = source_rows
        .iter()
        .find(|s| {
            s.kind == "emby"
                && s.enabled
                && s.role.as_deref() == Some("owned_media")
                && s.default_sync_domain.as_deref() == Some(target_domain)
        })
        .or_else(|| {
            if matches!(scope, SpaceScope::Av) {
                None
            } else {
                source_rows.iter().find(|s| s.kind == "emby")
            }
        })
        .map(|s| {
            s.config_json
                .get("custom_name")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|x| !x.is_empty())
                .unwrap_or(s.name.as_str())
                .to_string()
        })
        .unwrap_or_default();

    let mode_label = match scope {
        SpaceScope::Av => "AV 模式",
        SpaceScope::Midnight => "午夜模式",
        SpaceScope::Regular => "常规模式",
    };
    let board_note = if matches!(scope, SpaceScope::Av) {
        format!(
            "作品主数只数 AV 独立基本盘已入库【{}】，与常规/午夜物理隔离；观看历史仅统计 AV 域 Emby 与本地事件（绝不接入 Trakt）。",
            if base_name.is_empty() { "AV 基本盘" } else { &base_name }
        )
    } else {
        format!(
            "电影/剧集/总集数主数只数已入库【{}】，意向作品单列；观看历史为融合口径（Trakt + Emby + 本地事件）。",
            if base_name.is_empty() { "基本盘" } else { &base_name }
        )
    };
    let hb_recent: Vec<Value> = recent_added
        .iter()
        .filter(|w| w.get("in_library").and_then(Value::as_bool) == Some(true))
        .take(12)
        .cloned()
        .collect();
    let home_board = json!({
        "scope": "virtual",
        "scope_label": "虚拟服口径",
        "mode": scope.adult_mode(),
        "mode_label": mode_label,
        "date": today_cst.format("%Y-%m-%d").to_string(),
        "note": board_note,
        "overview": {
            "movies": stats.movies_owned,
            "movies_intent": (stats.movies - stats.movies_owned).max(0),
            "movies_total": stats.movies,
            "series": stats.series_owned,
            "series_intent": (stats.series - stats.series_owned).max(0),
            "series_total": stats.series,
            "episodes": episodes_owned,
            "episodes_intent": episodes_intent,
            "episodes_total": episodes_cnt,
            "av_owned": stats.works_owned,
            "av_intent": (stats.total_works - stats.works_owned).max(0),
            "av_zh_sub": av_zh_sub_cnt,
            "av_actress_count": av_actress_cnt,
            "play_count": play_count,
            "active_audience": if play_count > 0 { 1 } else { 0 },
            "duration_hours": 0,
        },
        "libraries": libraries,
        "recent": hb_recent,
        "continue": continue_items,
        "trends": {
            "30d": trend_30d,
            "12w": trend_12w,
            "12m": trend_12m,
        },
        "ranking": if play_count > 0 {
            json!([{ "name": st.cfg.emby_username, "play_count": play_count, "duration_hours": 0 }])
        } else {
            json!([])
        },
    });

    let missing_center_total = stats.missing_center_total;

    let display_total_works = av_folded_total.unwrap_or(stats.total_works);
    let payload = json!({
        "version": VERSION,
        "runtime": "rust",
        "space": scope.as_str(),
        "adult_mode": scope.adult_mode(),
        "trusted_network": trusted_network,
        "tmdb_configured": tmdb_configured,
        "trakt": trakt,
        "sync_state": sync_state,
        "total_works": display_total_works,
        "mp_subscriptions_total": mp_subs_total,
        "av_display": av_display_val,
        "avdb_base_url": avdb_base_url,
        "avdb_status": avdb_status,
        "backup_files": backup_files,
        "backup_settings": backup_settings,
        "gemini": gemini,
        "home_board": home_board,
        "rewatch_tags": rewatch_tags,
        "emby_mount": {
            "server_name": st.cfg.emby_server_name,
            "username": st.cfg.emby_username,
            "virtual_media_source": vms_enabled,
        },
        "totals": {
            "works": display_total_works,
            "works_owned": stats.works_owned,
            "works_intent": (stats.total_works - stats.works_owned).max(0),
            "movies": stats.movies,
            "movies_owned": stats.movies_owned,
            "movies_intent": (stats.movies - stats.movies_owned).max(0),
            "series": stats.series,
            "series_owned": stats.series_owned,
            "series_intent": (stats.series - stats.series_owned).max(0),
            "episodes": episodes_cnt,
            "resources": resources_cnt,
            "favorites": stats.favorites,
            "watchlist": watchlist_cnt,
            "watching": watching_cnt,
            "caught_up": wq_sets.counts.caught_up,
            "watch_queue": wq_sets.counts.to_json(),
            "played": stats.played,
            "subscriptions": subs_cnt,
            "rewatch": stats.rewatch,
            "rated": stats.rated,
            "unrated_played": stats.unrated_played,
            "tombstones": tombstones_cnt,
            "stale_resources": stale_cnt,
            "missing_sources": stats.missing_sources,
            "unmatched_works": stats.unmatched_works,
            "missing_center_total": missing_center_total,
            "collections": cols_cnt + smart_playlists.len() as i64,
            "favorite_persons": fav_persons_cnt,
            "pending_review": stats.pending_review,
        },
        "spaces": spaces_map,
        "categories": categories,
        "top_categories": top_categories,
        "smart_playlists": smart_playlists,
        "recent_added": recent_added,
        "sources": sources,
        "last_run": last_run.map(|r| json!({
            "run_id": r.run_id,
            "source_id": r.source_id,
            "trigger": r.trigger,
            "status": r.status,
            "complete": r.complete,
            "started_at": r.started_at.to_rfc3339(),
            "finished_at": r.finished_at.map(|d| d.to_rfc3339()),
            "counts": r.counts,
            "error": r.error,
        })),
    });

    st.cache.set_json(cache_key, payload.clone()).await;
    Ok(Json(payload))
}

/// 扫描 `backup_dir` 下的备份文件（匹配 `vl-assets-*.jsonl` / `vl-full-*.jsonl*` 及历史 `*.jsonl`），按修改时间倒序。
async fn list_backup_files_async(backup_dir: &std::path::Path) -> Vec<Value> {
    let mut rd = match tokio::fs::read_dir(backup_dir).await {
        Ok(r) => r,
        Err(_) => return Vec::new(),
    };
    let mut entries: Vec<(std::time::SystemTime, Value)> = Vec::new();
    while let Ok(Some(entry)) = rd.next_entry().await {
        let name = entry.file_name().to_string_lossy().to_string();
        let matched = name.ends_with(".jsonl")
            || (name.starts_with("vl-full-") && name.contains(".jsonl"));
        if !matched {
            continue;
        }
        let meta = match entry.metadata().await {
            Ok(m) if m.is_file() => m,
            _ => continue,
        };
        let modified = meta.modified().unwrap_or(std::time::UNIX_EPOCH);
        let modified_at = DateTime::<Utc>::from(modified).to_rfc3339();
        let is_full = name.starts_with("vl-full-");
        let is_legacy = !name.starts_with("vl-assets-") && !is_full;
        let encrypted = name.ends_with(".enc");
        entries.push((
            modified,
            json!({
                "name": name,
                "size_bytes": meta.len() as i64,
                "modified_at": modified_at,
                "is_legacy": is_legacy,
                "kind": if is_full { "full" } else { "portable" },
                "encrypted": encrypted,
            }),
        ));
    }
    entries.sort_by(|a, b| b.0.cmp(&a.0));
    entries.into_iter().map(|(_, v)| v).collect()
}
