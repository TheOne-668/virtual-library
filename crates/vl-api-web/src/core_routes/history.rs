use axum::extract::{ConnectInfo, Extension};
use std::net::SocketAddr;
use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};

use axum::extract::{Path, Query, State};
use axum::http::HeaderMap;
use axum::routing::{get, post};
use axum::{Json, Router};
use chrono::{DateTime, Datelike, FixedOffset, Utc};
use serde::Deserialize;
use serde_json::{json, Value};
use sqlx::{FromRow, QueryBuilder};
use uuid::Uuid;
use vl_core::{SpaceScope, VlError, VlResult};
use vl_domain::work_image_url;

use super::{
    av_meta_matched_categories, category_top_group, display_av_category, enforce_space,
    favorite_intent_of, parse_space, region_code_label, require_auth,
    work_region_code, STANDARD_CATEGORIES,
};
use crate::WebState;

pub(crate) fn routes() -> Router<WebState> {
    Router::new()
        .route("/api/v1/history", get(list_history))
        .route("/api/v1/watch-queue", get(get_watch_queue))
        .route("/api/v1/works/:work_id/watch-queue", post(post_watch_queue_action))
}

/// 严格 C9 铁律：以下来源的 `last_played_at` 属于同步补录非真实观看时刻，
/// 严禁计入真实观看日期或「本月观看」，必须归入「时间未知」。
const FAKE_TIME_SOURCES: &[&str] = &["sync", "derived", "import"];

fn is_honest_timestamp(src: &str) -> bool {
    let s = src.trim().to_ascii_lowercase();
    !FAKE_TIME_SOURCES.contains(&s.as_str())
}

#[derive(Debug, Deserialize, Default)]
pub struct HistoryQuery {
    pub q: Option<String>,
    pub media_type: Option<String>,
    pub category: Option<String>,
    pub genre: Option<String>,
    pub status: Option<String>,
    pub source: Option<String>,
    pub year: Option<i32>,
    pub hide_adult: Option<bool>,
    pub adult_mode: Option<String>,
    pub space: Option<String>,
    pub page: Option<i64>,
    pub page_size: Option<i64>,
}

/// 误触阈值（1:1 对齐 Python `watch_queue.py:MIN_PROGRESS_TICKS`）：
/// 进度 <2 分钟且 <2% 不算开看。
const MIN_PROGRESS_TICKS: i64 = 120 * 10_000_000;

fn push_history_space_filter(qb: &mut QueryBuilder<'_, sqlx::Postgres>, space: SpaceScope) {
    // 1:1 对齐 Python routes.py:_build_watch_history_entries + list_watch_history：
    // 仅排除已合并与活跃墓碑；按空间隔离（常规不额外剔除 pending，确保与 Python total 完全一致）。
    qb.push(" AND w.merged_into_work_id IS NULL");
    qb.push(" AND NOT EXISTS (SELECT 1 FROM tombstones t WHERE t.work_id = w.work_id AND t.active = TRUE AND t.scope = 'work')");
    match space {
        SpaceScope::Av => {
            qb.push(" AND (COALESCE(w.classification_state, 'normal') = 'av' OR w.primary_category = 'AV')");
        }
        SpaceScope::Midnight => {
            qb.push(" AND COALESCE(w.classification_state, 'normal') <> 'av'");
            qb.push(" AND COALESCE(w.primary_category, '') <> 'AV'");
            qb.push(" AND w.primary_category = '午夜剧场'");
        }
        SpaceScope::Regular => {
            qb.push(" AND COALESCE(w.classification_state, 'normal') NOT IN ('midnight', 'av')");
            qb.push(" AND COALESCE(w.primary_category, '') NOT IN ('午夜剧场', 'AV')");
        }
    }
}

#[derive(Debug, Deserialize, Default)]
pub struct WatchQueueQuery {
    pub bucket: Option<String>,
    pub q: Option<String>,
    pub media_type: Option<String>,
    pub source: Option<String>,
    pub adult_mode: Option<String>,
    pub space: Option<String>,
    pub include_items: Option<bool>,
}

#[derive(Debug, Deserialize)]
pub struct WatchQueueActionBody {
    pub action: String,
}

#[derive(Debug, FromRow)]
struct WatchEventScalarRow {
    work_id: Uuid,
    episode_id: Option<Uuid>,
    kind: String,
    created_at: DateTime<Utc>,
    ev_source: Option<String>,
    ev_season: Option<String>,
    ev_episode: Option<String>,
}

#[derive(Debug, FromRow)]
struct WorkLightRow {
    work_id: Uuid,
    canonical_title: String,
    year: Option<i32>,
    media_type: String,
    primary_category: String,
    sub_category: Option<String>,
    genres: Value,
    origin_country: Value,
    rating: Option<f64>,
    personal_rating: Option<f64>,
    is_favorite: bool,
    favorite_intent: Option<String>,
    is_played: bool,
    rewatch_count: Option<i32>,
    playback_position_ticks: Option<i64>,
    runtime_ticks_text: Option<String>,
    personal_sync_sources: Option<Value>,
    last_played_at: Option<DateTime<Utc>>,
    last_played_source: Option<String>,
    last_seen_at: DateTime<Utc>,
}

#[derive(Debug, FromRow)]
struct PlayedEpisodeScalarRow {
    work_id: Uuid,
    season_number: i32,
    episode_number: i32,
    last_played_at: DateTime<Utc>,
    playback_position_ticks: i64,
    runtime_ticks_text: Option<String>,
}

#[derive(Debug, FromRow)]
struct HistorySourceRow {
    source_id: Uuid,
    name: String,
    config_json: Value,
    last_success_at: Option<DateTime<Utc>>,
    enabled: bool,
    scan_enabled: Option<bool>,
}

#[derive(Debug, Clone)]
struct MergedHistoryEntry {
    work_id: Uuid,
    title: String,
    year: Option<i32>,
    media_type: String,
    category: String,
    genres: Vec<String>,
    midnight_region: String,
    av_categories: Vec<String>,
    av_primary_category: String,
    season: Option<i32>,
    episode: Option<i32>,
    ep_set: BTreeSet<(i32, i32)>,
    status: &'static str,
    progress_pct: Option<i64>,
    runtime_min: Option<i64>,
    rewatch_count: i32,
    watched_at: Option<DateTime<Utc>>,
    watched_day: String,
    time_honest: bool,
    sources: Vec<String>,
    personal_rating: Option<f64>,
    rating: Option<f64>,
    is_favorite: bool,
    favorite_intent: String,
    poster_url: String,
}

fn clean_src_label(raw: &str) -> String {
    let mut s = raw.trim();
    for suf in [" · 已看完", " · 在看中"] {
        if let Some(stripped) = s.strip_suffix(suf) {
            s = stripped.trim();
        }
    }
    s.to_string()
}

fn normalize_genres(raw: &Value) -> Vec<String> {
    let Some(arr) = raw.as_array() else {
        return Vec::new();
    };
    let mut out = Vec::with_capacity(arr.len());
    for g in arr {
        let Some(s) = g.as_str().map(str::trim).filter(|s| !s.is_empty()) else {
            continue;
        };
        let mapped = match s.to_ascii_lowercase().as_str() {
            "comedy" => "喜剧",
            "drama" => "剧情",
            "reality" => "真人秀",
            "sci-fi & fantasy" => "科幻奇幻",
            "war & politics" => "战争政治",
            "action & adventure" => "动作冒险",
            "documentary" => "纪录",
            "animation" => "动画",
            "kids" => "儿童",
            "talk" => "脱口秀",
            "news" => "新闻",
            "soap" => "肥皂剧",
            "family" => "家庭",
            _ => s,
        };
        if !out.iter().any(|x| x == mapped) {
            out.push(mapped.to_string());
        }
    }
    out
}

fn calc_progress_and_runtime(rt_text: Option<&str>, pos_ticks: i64) -> (Option<i64>, Option<i64>) {
    let rt = rt_text
        .and_then(|s| s.trim().parse::<f64>().ok())
        .map(|f| f as i64)
        .unwrap_or(0);
    let pct = if rt > 0 && pos_ticks > 0 {
        Some(((pos_ticks as f64 * 100.0 / rt as f64).round() as i64).min(99))
    } else {
        None
    };
    let runtime_min = if rt > 0 {
        Some((rt as f64 / 600_000_000.0).round() as i64)
    } else {
        None
    };
    (pct, runtime_min)
}

fn source_display_name_of(name: &str, cfg: &Value) -> String {
    let custom = cfg
        .get("custom_name")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    if !custom.is_empty() {
        custom.to_string()
    } else {
        name.trim().to_string()
    }
}

fn source_progress_sync_enabled(cfg: &Value, enabled: bool, scan_enabled: Option<bool>) -> bool {
    if let Some(b) = cfg.get("progress_sync").and_then(Value::as_bool) {
        return b;
    }
    enabled && scan_enabled.unwrap_or(true)
}

fn source_priority_key(cfg: &Value, name: &str) -> (i64, String) {
    let p = cfg
        .get("provider_priority")
        .and_then(Value::as_i64)
        .unwrap_or(50);
    (p, name.to_string())
}

fn build_episode_label(eps: &[(i32, i32)]) -> Option<String> {
    if eps.is_empty() {
        return None;
    }
    let mut by_season: BTreeMap<i32, Vec<i32>> = BTreeMap::new();
    for &(sn, en) in eps {
        by_season.entry(sn).or_default().push(en);
    }
    let mut parts = Vec::new();
    for (sn, mut nums) in by_season {
        nums.sort_unstable();
        nums.dedup();
        let mut ranges = Vec::new();
        let mut start = nums[0];
        let mut prev = nums[0];
        for &n in &nums[1..] {
            if n == prev + 1 {
                prev = n;
            } else {
                ranges.push((start, prev));
                start = n;
                prev = n;
            }
        }
        ranges.push((start, prev));
        let segs: Vec<String> = ranges
            .into_iter()
            .map(|(a, b)| {
                if a == b {
                    format!("E{a}")
                } else {
                    format!("E{a}–E{b}")
                }
            })
            .collect();
        parts.push(format!("S{sn:02}{}", segs.join("、")));
    }
    let label = parts.join("；");
    if label.chars().count() > 28 {
        let first = eps[0];
        let last = eps[eps.len() - 1];
        Some(format!(
            "S{:02}E{}…S{:02}E{}",
            first.0, first.1, last.0, last.1
        ))
    } else {
        Some(label)
    }
}

fn push_unique_sources(dst: &mut Vec<String>, raw: &str) {
    let cleaned = clean_src_label(raw);
    for tok in cleaned.split(" · ") {
        let t = tok.trim();
        if !t.is_empty() && !dst.iter().any(|x| x == t) {
            dst.push(t.to_string());
        }
    }
}

#[derive(Debug, FromRow)]
struct QueueWorkRow {
    work_id: Uuid,
    media_type: String,
    canonical_title: String,
    overview: String,
    year: Option<i32>,
    rating: Option<f64>,
    primary_category: String,
    classification_state: Option<String>,
    review_status: Option<String>,
    asset_status: String,
    best_quality: String,
    season_count: i32,
    episode_count: i32,
    tmdb_id: String,
    genres: Value,
    is_favorite: bool,
    is_played: bool,
    personal_rating: Option<f64>,
    rewatch_worthy: Option<bool>,
    rewatch_count: Option<i32>,
    playback_position_ticks: Option<i64>,
    last_played_at: Option<DateTime<Utc>>,
    meta_json: Value,
}

#[derive(Debug, FromRow)]
struct QueueEpRow {
    episode_id: Uuid,
    work_id: Uuid,
    season_number: i32,
    episode_number: i32,
    is_played: bool,
    playback_position_ticks: i64,
    last_played_at: Option<DateTime<Utc>>,
    premiere_date: Option<String>,
    runtime_ticks_text: Option<String>,
    progress_observed_at: Option<String>,
}

#[derive(Debug, FromRow)]
struct QueueAvMetaRow {
    work_id: Uuid,
    canonical_code: String,
    identity_track: String,
    primary_av_category: String,
    version_categories: Value,
    av_tags: Value,
    has_zh_sub: bool,
    is_playable: bool,
    actresses: Value,
    studio: String,
    release_date: String,
}

#[derive(Debug, FromRow)]
struct QueueUserWorkStateRow {
    work_id: Uuid,
    queue_manual: bool,
    queue_override: String,
    is_favorite: bool,
    favorite_intent: String,
    is_played: bool,
    playback_position_ticks: i64,
    last_played_at: Option<DateTime<Utc>>,
}

#[derive(Debug, FromRow)]
struct QueueUserEpStateRow {
    episode_id: Uuid,
    is_played: bool,
    playback_position_ticks: i64,
    last_played_at: Option<DateTime<Utc>>,
}

async fn list_history(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Query(q): Query<HistoryQuery>,
) -> VlResult<Json<Value>> {
    let user = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let mut scope = parse_space(q.space.as_deref(), q.adult_mode.as_deref());
    if q.hide_adult == Some(true) && matches!(scope, SpaceScope::Midnight) {
        scope = SpaceScope::Regular;
    }
    enforce_space(&user, scope)?;

    let page = q.page.unwrap_or(1).max(1);
    let page_size = q.page_size.unwrap_or(40).clamp(1, 120);
    let cst = FixedOffset::east_opt(8 * 3600).expect("valid cst offset");

    // 0. 读取 Emby 源元数据用于来源归属与排序（1 次小表查询）
    let src_rows: Vec<HistorySourceRow> = sqlx::query_as(
        "SELECT source_id, name, COALESCE(config_json, '{}'::jsonb) AS config_json, \
                last_success_at, enabled, scan_enabled \
         FROM sources \
         WHERE kind IN ('emby', 'emby_favorites', 'emby_provider')",
    )
    .fetch_all(&st.pool)
    .await
    .unwrap_or_default();

    let mut enabled_src_names: HashSet<String> = HashSet::new();
    let mut src_by_id: HashMap<Uuid, (String, (i64, String))> = HashMap::new();
    let mut emby_meta: HashMap<String, (bool, Option<DateTime<Utc>>, (i64, String))> = HashMap::new();
    let mut sorted_srcs: Vec<&HistorySourceRow> = src_rows.iter().collect();
    sorted_srcs.sort_by_key(|r| source_priority_key(&r.config_json, &r.name));
    let mut order_by_name: HashMap<String, usize> = HashMap::new();
    for (idx, r) in sorted_srcs.iter().enumerate() {
        let disp = source_display_name_of(&r.name, &r.config_json);
        enabled_src_names.insert(r.name.clone());
        if !disp.is_empty() {
            enabled_src_names.insert(disp.clone());
            order_by_name.entry(disp.clone()).or_insert(idx);
        }
        order_by_name.entry(r.name.clone()).or_insert(idx);
        let sk = source_priority_key(&r.config_json, &r.name);
        src_by_id.insert(r.source_id, (disp.clone(), sk.clone()));
        if !disp.is_empty() && disp != "Emby" {
            let lbl = format!("Emby({disp})");
            let sync_en = source_progress_sync_enabled(&r.config_json, r.enabled, r.scan_enabled);
            let entry = emby_meta.entry(lbl).or_insert((false, None, sk.clone()));
            entry.0 = entry.0 || sync_en;
            if let Some(ts) = r.last_success_at {
                if entry.1.map(|prev| ts > prev).unwrap_or(true) {
                    entry.1 = Some(ts);
                }
            }
            if sk < entry.2 {
                entry.2 = sk;
            }
        }
    }

    // 读取缓存的未过滤空间融合条目（避免翻页/切换筛选反复查库）
    let cache_key = format!(
        "hist:v2:{}:{}:{}",
        scope.as_str(),
        user.auth_cache_tag(),
        st.cache.epoch()
    );
    let entries: Vec<Value> = if let Some(Value::Array(cached)) = st.cache.get_json(&cache_key).await {
        cached
    } else {
        // 1. 并发执行所有独立查询（合并 personal_sync_sources 到 works 单次扫描；
        //    移除 watch_events / episodes 上昂贵的 JOIN works + 相关墓碑子查询，改为内存 by_id 过滤）
        let mut wk_qb = QueryBuilder::new(
            "SELECT w.work_id, w.canonical_title, w.year, w.media_type, w.primary_category, \
                    w.sub_category, \
                    COALESCE(w.genres, '[]'::jsonb) AS genres, \
                    COALESCE(w.origin_country, '[]'::jsonb) AS origin_country, \
                    w.rating, w.personal_rating, w.is_favorite, \
                    w.meta_json->>'favorite_intent' AS favorite_intent, \
                    w.is_played, w.rewatch_count, w.playback_position_ticks, \
                    w.meta_json->>'runtime_ticks' AS runtime_ticks_text, \
                    CASE WHEN w.meta_json ? 'personal_sync_sources' \
                         THEN w.meta_json->'personal_sync_sources' ELSE NULL END AS personal_sync_sources, \
                    w.last_played_at, w.last_played_source, w.last_seen_at \
             FROM works w WHERE 1=1",
        );
        push_history_space_filter(&mut wk_qb, scope);
        if user.is_kids {
            vl_db::models::push_kids_work_filter(&mut wk_qb, &user.kids_policy);
        }
        // 与 Python 一致：非 AV 空间过滤无 TMDB 且无 IMDb 作品
        if !matches!(scope, SpaceScope::Av) {
            wk_qb.push(" AND (btrim(COALESCE(w.tmdb_id, '')) <> '' OR btrim(COALESCE(w.imdb_id, '')) <> '')");
        }

        let emby_src_ids: Vec<Uuid> = src_by_id.keys().copied().collect();
        let mut ev_qb = QueryBuilder::new(
            "SELECT we.work_id, we.episode_id, we.kind, we.created_at, \
                    we.detail->>'source' AS ev_source, \
                    we.detail->>'season' AS ev_season, \
                    we.detail->>'episode' AS ev_episode \
             FROM watch_events we \
             WHERE we.kind IN ('trakt_watched', 'played')",
        );
        if user.is_admin() {
            ev_qb.push(" AND we.user_id IS NULL");
        } else if let Some(uid) = user.user_id {
            ev_qb.push(" AND we.user_id = ").push_bind(uid);
        }
        ev_qb.push(" ORDER BY we.created_at DESC LIMIT 60000");

        let is_av_scope = matches!(scope, SpaceScope::Av);
        let works_fut = wk_qb.build_query_as::<WorkLightRow>().fetch_all(&st.pool);
        let rv_fut = async {
            if emby_src_ids.is_empty() {
                Vec::<(Uuid, Uuid)>::new()
            } else {
                sqlx::query_as(
                    "SELECT DISTINCT work_id, source_id FROM resource_versions \
                     WHERE work_id IS NOT NULL AND source_id = ANY($1)",
                )
                .bind(&emby_src_ids)
                .fetch_all(&st.pool)
                .await
                .unwrap_or_default()
            }
        };
        let intake_fut = async {
            sqlx::query_as::<_, (Uuid, String)>(
                "SELECT work_id, label FROM intake_records \
                 WHERE intake_kind IN ('emby_history', 'emby_favorite')",
            )
            .fetch_all(&st.pool)
            .await
            .unwrap_or_default()
        };
        let av_fut = async {
            if is_av_scope {
                sqlx::query_as::<_, (Uuid, String, Value, bool)>(
                    "SELECT work_id, COALESCE(primary_av_category, ''), \
                            COALESCE(version_categories, '[]'::jsonb), COALESCE(has_zh_sub, FALSE) \
                     FROM av_work_meta",
                )
                .fetch_all(&st.pool)
                .await
                .unwrap_or_default()
            } else {
                Vec::new()
            }
        };
        let ev_fut = ev_qb.build_query_as::<WatchEventScalarRow>().fetch_all(&st.pool);
        let ep_fut = async {
            sqlx::query_as::<_, PlayedEpisodeScalarRow>(
                "SELECT ep.work_id, ep.season_number, ep.episode_number, ep.last_played_at, \
                        ep.playback_position_ticks, ep.meta_json->>'runtime_ticks' AS runtime_ticks_text \
                 FROM episodes ep \
                 WHERE ep.is_played = TRUE AND ep.last_played_at IS NOT NULL \
                 ORDER BY ep.last_played_at DESC LIMIT 20000",
            )
            .fetch_all(&st.pool)
            .await
            .unwrap_or_default()
        };

        let (all_works_res, rv_rows, intake_rows, av_rows, events_res, played_eps) =
            tokio::join!(works_fut, rv_fut, intake_fut, av_fut, ev_fut, ep_fut);
        let all_works =
            all_works_res.map_err(|e| VlError::Db(format!("查询历史作品元数据失败: {e}")))?;
        let events =
            events_res.map_err(|e| VlError::Db(format!("查询观看事件失败: {e}")))?;

        let by_id: HashMap<Uuid, &WorkLightRow> = all_works.iter().map(|w| (w.work_id, w)).collect();

        // 2. 构建作品→Emby 服名归属（personal_sync_sources > resource_versions > intake_records）
        let mut rv_cands: HashMap<Uuid, (String, (i64, String))> = HashMap::new();
        for (wid, sid) in rv_rows {
            if !by_id.contains_key(&wid) {
                continue;
            }
            if let Some((sname, sk)) = src_by_id.get(&sid) {
                if !sname.is_empty() && sname != "Emby" {
                    let replace = rv_cands
                        .get(&wid)
                        .map(|(_, prev_sk)| sk < prev_sk)
                        .unwrap_or(true);
                    if replace {
                        rv_cands.insert(wid, (sname.clone(), sk.clone()));
                    }
                }
            }
        }

        let mut personal_by_work: HashMap<Uuid, Vec<String>> = HashMap::new();
        for w in &all_works {
            let Some(obj) = w.personal_sync_sources.as_ref().and_then(Value::as_object) else {
                continue;
            };
            let mut names: Vec<String> = obj
                .iter()
                .filter(|(n, rec)| {
                    rec.get("played").and_then(Value::as_bool) == Some(true)
                        && enabled_src_names.contains(n.as_str())
                })
                .map(|(n, _)| n.clone())
                .collect();
            if !names.is_empty() {
                names.sort_by_key(|n| order_by_name.get(n).copied().unwrap_or(999));
                personal_by_work.insert(w.work_id, names);
            }
        }

        let mut intake_by_work: HashMap<Uuid, Vec<String>> = HashMap::new();
        for (wid, label) in intake_rows {
            if !by_id.contains_key(&wid) {
                continue;
            }
            if let Some(nm) = label.trim().strip_suffix(" 收藏/历史").map(str::trim) {
                if !nm.is_empty() && enabled_src_names.contains(nm) {
                    let list = intake_by_work.entry(wid).or_default();
                    if !list.iter().any(|x| x == nm) {
                        list.push(nm.to_string());
                    }
                }
            }
        }
        for list in intake_by_work.values_mut() {
            list.sort_by_key(|n| order_by_name.get(n).copied().unwrap_or(999));
        }

        let emby_src_label = |wid: Uuid| -> String {
            if let Some(names) = personal_by_work.get(&wid) {
                return names
                    .iter()
                    .map(|n| format!("Emby({n})"))
                    .collect::<Vec<_>>()
                    .join(" · ");
            }
            if let Some((sname, _)) = rv_cands.get(&wid) {
                return format!("Emby({sname})");
            }
            if let Some(inames) = intake_by_work.get(&wid) {
                return inames
                    .iter()
                    .map(|n| format!("Emby({n})"))
                    .collect::<Vec<_>>()
                    .join(" · ");
            }
            String::new()
        };

        // AV 细分类集合预加载
        let av_cat_map: HashMap<Uuid, (Vec<String>, String)> = av_rows
            .into_iter()
            .map(|(wid, pcat, vcats, has_zh)| {
                let mut set: Vec<String> = av_meta_matched_categories(&pcat, &vcats, has_zh)
                    .into_iter()
                    .filter(|k| k != "日系 AV|zh")
                    .collect();
                set.sort();
                (wid, (set, display_av_category(&pcat)))
            })
            .collect();

        // 仅对缺 season/episode 且有 episode_id 的少量事件回查 episodes（1:1 对齐 Python）
        let need_eids: Vec<Uuid> = {
            let mut set = HashSet::new();
            for ev in &events {
                if !by_id.contains_key(&ev.work_id) {
                    continue;
                }
                let has_s = ev.ev_season.as_deref().and_then(|s| s.trim().parse::<i32>().ok()).is_some();
                let has_e = ev.ev_episode.as_deref().and_then(|s| s.trim().parse::<i32>().ok()).is_some();
                if let Some(eid) = ev.episode_id {
                    if !has_s || !has_e {
                        set.insert(eid);
                    }
                }
            }
            set.into_iter().collect()
        };
        let ep_cache: HashMap<Uuid, (i32, i32)> = if need_eids.is_empty() {
            HashMap::new()
        } else {
            sqlx::query_as::<_, (Uuid, i32, i32)>(
                "SELECT episode_id, season_number, episode_number FROM episodes WHERE episode_id = ANY($1)",
            )
            .bind(&need_eids)
            .fetch_all(&st.pool)
            .await
            .unwrap_or_default()
            .into_iter()
            .map(|(eid, sn, en)| (eid, (sn, en)))
            .collect()
        };

        // 3. 三源融合（1:1 对齐 Python _build_watch_history_entries）
        let mut merged: HashMap<(Uuid, String), MergedHistoryEntry> = HashMap::new();
        let mut dated_work_ids: HashSet<Uuid> = HashSet::new();

        let make_entry = |w: &WorkLightRow, day_key: String, dt: Option<DateTime<Utc>>, honest: bool, status: &'static str, pct: Option<i64>, rt_min: Option<i64>, season: Option<i32>, episode: Option<i32>, src_raw: &str| -> MergedHistoryEntry {
            let hex_id = w.work_id.simple().to_string();
            let cat = if matches!(scope, SpaceScope::Av) {
                "AV".to_string()
            } else {
                w.primary_category.clone()
            };
            let fav_intent = if !w.is_favorite {
                String::new()
            } else if matches!(scope, SpaceScope::Av) {
                "loved".to_string()
            } else if w.favorite_intent.as_deref() == Some("want") {
                "want".to_string()
            } else {
                "loved".to_string()
            };
            let midnight_region = if !matches!(scope, SpaceScope::Av) && w.primary_category == "午夜剧场" {
                region_code_label(work_region_code(w.sub_category.as_deref(), &w.origin_country, true)).to_string()
            } else {
                String::new()
            };
            let (av_categories, av_primary_category) = av_cat_map
                .get(&w.work_id)
                .cloned()
                .unwrap_or_default();
            let mut ep_set = BTreeSet::new();
            if let (Some(sn), Some(en)) = (season, episode) {
                ep_set.insert((sn, en));
            }
            let mut sources = Vec::new();
            push_unique_sources(&mut sources, src_raw);
            MergedHistoryEntry {
                work_id: w.work_id,
                title: w.canonical_title.clone(),
                year: w.year,
                media_type: w.media_type.clone(),
                category: cat,
                genres: normalize_genres(&w.genres),
                midnight_region,
                av_categories,
                av_primary_category,
                season,
                episode,
                ep_set,
                status,
                progress_pct: pct,
                runtime_min: rt_min,
                rewatch_count: w.rewatch_count.unwrap_or(0),
                watched_at: dt,
                watched_day: day_key,
                time_honest: honest,
                sources,
                personal_rating: w.personal_rating,
                rating: w.rating,
                is_favorite: w.is_favorite,
                favorite_intent: fav_intent,
                poster_url: work_image_url(scope, &hex_id, "Primary", Some("raw=1")),
            }
        };

        let upsert = |merged: &mut HashMap<(Uuid, String), MergedHistoryEntry>,
                      w: &WorkLightRow,
                      day_key: String,
                      dt: Option<DateTime<Utc>>,
                      honest: bool,
                      status: &'static str,
                      pct: Option<i64>,
                      rt_min: Option<i64>,
                      season: Option<i32>,
                      episode: Option<i32>,
                      src_raw: &str| {
            let key = (w.work_id, day_key.clone());
            if let Some(ex) = merged.get_mut(&key) {
                let mut is_new_ep = false;
                if let (Some(sn), Some(en)) = (season, episode) {
                    is_new_ep = ex.ep_set.insert((sn, en));
                    if dt >= ex.watched_at {
                        ex.season = Some(sn);
                        ex.episode = Some(en);
                    }
                }
                if dt > ex.watched_at {
                    ex.watched_at = dt;
                    ex.time_honest = honest;
                }
                if status == "在看中" {
                    ex.status = "在看中";
                    if pct.is_some() {
                        ex.progress_pct = pct;
                    }
                } else if status == "已看完" && ex.status != "在看中" {
                    ex.status = "已看完";
                    ex.progress_pct = None;
                }
                if is_new_ep {
                    if let Some(rm) = rt_min {
                        ex.runtime_min = Some(ex.runtime_min.unwrap_or(0) + rm);
                    }
                } else if ex.runtime_min.is_none() && rt_min.is_some() {
                    ex.runtime_min = rt_min;
                }
                push_unique_sources(&mut ex.sources, src_raw);
            } else {
                merged.insert(
                    key,
                    make_entry(w, day_key, dt, honest, status, pct, rt_min, season, episode, src_raw),
                );
            }
        };

        // 源 1：watch_events（trakt_watched + played，已在上面并发拉取）
        for ev in events {
            let Some(w) = by_id.get(&ev.work_id) else {
                continue;
            };
            let src_raw = ev
                .ev_source
                .as_deref()
                .filter(|s| !s.trim().is_empty())
                .unwrap_or(if ev.kind == "trakt_watched" {
                    "Trakt"
                } else {
                    "Vidora/本地"
                });
            let mut snum = ev
                .ev_season
                .as_deref()
                .and_then(|s| s.trim().parse::<i32>().ok());
            let mut enum_v = ev
                .ev_episode
                .as_deref()
                .and_then(|s| s.trim().parse::<i32>().ok());
            if let Some(eid) = ev.episode_id {
                if snum.is_none() || enum_v.is_none() {
                    if let Some(&(sn, en)) = ep_cache.get(&eid) {
                        if snum.is_none() {
                            snum = Some(sn);
                        }
                        if enum_v.is_none() {
                            enum_v = Some(en);
                        }
                    }
                }
            }
            let day_key = ev.created_at.with_timezone(&cst).format("%Y-%m-%d").to_string();
            dated_work_ids.insert(w.work_id);
            let (_pct, rt_min) = calc_progress_and_runtime(w.runtime_ticks_text.as_deref(), w.playback_position_ticks.unwrap_or(0));
            upsert(
                &mut merged,
                w,
                day_key,
                Some(ev.created_at),
                true,
                "已看完",
                None,
                rt_min,
                snum,
                enum_v,
                src_raw,
            );
        }

        // 源 2：works 表上已有观看痕迹的作品（诚实时间轴：sync/derived/import 归入 unknown）
        let mut played_works: Vec<&WorkLightRow> = all_works
            .iter()
            .filter(|w| w.last_played_at.is_some() || w.is_played || w.playback_position_ticks.unwrap_or(0) > 0)
            .collect();
        played_works.sort_by(|a, b| {
            b.last_played_at
                .cmp(&a.last_played_at)
                .then_with(|| b.last_seen_at.cmp(&a.last_seen_at))
        });
        for w in played_works {
            let lp_src = w.last_played_source.as_deref().unwrap_or("");
            let has_real_dt = w.last_played_at.is_some() && is_honest_timestamp(lp_src);
            if !has_real_dt && dated_work_ids.contains(&w.work_id) {
                continue;
            }
            let real_dt = if has_real_dt { w.last_played_at } else { None };
            let day_key = match real_dt {
                Some(dt) => dt.with_timezone(&cst).format("%Y-%m-%d").to_string(),
                None => String::new(),
            };
            let emby_lbl = emby_src_label(w.work_id);
            let status = if w.is_played { "已看完" } else { "在看中" };
            let (pct, rt_min) = calc_progress_and_runtime(w.runtime_ticks_text.as_deref(), w.playback_position_ticks.unwrap_or(0));
            upsert(&mut merged, w, day_key, real_dt, has_real_dt, status, if w.is_played { None } else { pct }, rt_min, None, None, &emby_lbl);
        }

        // 源 3：episodes 表上已看完且有观看时间的剧集（已在上面并发拉取）
        for ep in played_eps {
            let Some(w) = by_id.get(&ep.work_id) else {
                continue;
            };
            let day_key = ep.last_played_at.with_timezone(&cst).format("%Y-%m-%d").to_string();
            let emby_lbl = emby_src_label(w.work_id);
            let (_pct, rt_min) = calc_progress_and_runtime(ep.runtime_ticks_text.as_deref(), ep.playback_position_ticks);
            upsert(
                &mut merged,
                w,
                day_key,
                Some(ep.last_played_at),
                true,
                "已看完",
                None,
                rt_min,
                Some(ep.season_number),
                Some(ep.episode_number),
                &emby_lbl,
            );
        }

        // 序列化为标准 JSON 条目（按 watched_at 倒序）
        let mut list: Vec<MergedHistoryEntry> = merged.into_values().collect();
        list.sort_by(|a, b| {
            let ta = a.watched_at.map(|d| d.to_rfc3339()).unwrap_or_default();
            let tb = b.watched_at.map(|d| d.to_rfc3339()).unwrap_or_default();
            tb.cmp(&ta)
        });

        let built: Vec<Value> = list
            .into_iter()
            .map(|e| {
                let eps: Vec<(i32, i32)> = e.ep_set.into_iter().collect();
                let ep_label = build_episode_label(&eps);
                let (season_out, episode_out) = if let Some(last) = eps.last() {
                    (Some(last.0), Some(last.1))
                } else {
                    (e.season, e.episode)
                };
                let src_str = if e.sources.is_empty() {
                    "来源未知".to_string()
                } else {
                    e.sources.join(" · ")
                };
                let hex_id = e.work_id.simple().to_string();
                let ep_json: Vec<Value> = eps
                    .iter()
                    .map(|(sn, en)| json!({ "season": sn, "episode": en }))
                    .collect();
                json!({
                    "work_id": e.work_id.to_string(),
                    "emby_id": hex_id,
                    "title": e.title,
                    "year": e.year,
                    "media_type": e.media_type,
                    "category": e.category,
                    "genres": e.genres,
                    "midnight_region": e.midnight_region,
                    "av_categories": e.av_categories,
                    "av_primary_category": e.av_primary_category,
                    "season": season_out,
                    "episode": episode_out,
                    "episodes": ep_json,
                    "episode_count": eps.len(),
                    "episode_label": ep_label,
                    "status": e.status,
                    "progress_pct": e.progress_pct,
                    "runtime_min": e.runtime_min,
                    "rewatch_count": e.rewatch_count,
                    "watched_at": e.watched_at.map(|d| d.to_rfc3339()),
                    "watched_day": if e.watched_day.is_empty() { "unknown".to_string() } else { e.watched_day },
                    "time_honest": e.time_honest,
                    "source": src_str,
                    "personal_rating": e.personal_rating,
                    "rating": e.rating,
                    "is_favorite": e.is_favorite,
                    "favorite_intent": e.favorite_intent,
                    "poster_url": e.poster_url,
                })
            })
            .collect();

        st.cache.set_json(cache_key, Value::Array(built.clone())).await;
        built
    };

    // 过滤（严格对齐 Python _match(use_type, use_source)）
    let kw = q.q.as_deref().map(|s| s.trim().to_ascii_lowercase()).unwrap_or_default();
    let mt_want = q.media_type.as_deref().map(str::trim).unwrap_or("");
    let cat_want = q.category.as_deref().map(str::trim).unwrap_or("");
    let genre_want = q.genre.as_deref().map(|s| s.trim().to_ascii_lowercase()).unwrap_or_default();
    let st_want = q.status.as_deref().map(str::trim).unwrap_or("");
    let src_want = q.source.as_deref().map(|s| s.trim().to_ascii_lowercase()).unwrap_or_default();
    let yr_want = q.year.filter(|&y| y > 0);

    let matches_entry = |it: &Value, use_type: bool, use_source: bool| -> bool {
        if !kw.is_empty() {
            let t = it.get("title").and_then(Value::as_str).unwrap_or("").to_ascii_lowercase();
            if !t.contains(&kw) {
                return false;
            }
        }
        if st_want == "watching" && it.get("status").and_then(Value::as_str) != Some("在看中") {
            return false;
        }
        if st_want == "finished" && it.get("status").and_then(Value::as_str) != Some("已看完") {
            return false;
        }
        if st_want == "unrated" && it.get("personal_rating").map(|v| !v.is_null()).unwrap_or(false) {
            return false;
        }
        if use_source && !src_want.is_empty() {
            let s = it.get("source").and_then(Value::as_str).unwrap_or("").to_ascii_lowercase();
            if !s.contains(&src_want) {
                return false;
            }
        }
        if let Some(y) = yr_want {
            let wd = it.get("watched_at").and_then(Value::as_str).unwrap_or("");
            if !wd.starts_with(&y.to_string()) {
                return false;
            }
        }
        if use_type {
            if matches!(mt_want, "movie" | "tv")
                && it.get("media_type").and_then(Value::as_str) != Some(mt_want)
            {
                return false;
            }
            if !cat_want.is_empty() {
                let it_cat = it.get("category").and_then(Value::as_str).unwrap_or("");
                let it_mt = it.get("media_type").and_then(Value::as_str).unwrap_or("");
                if matches!(scope, SpaceScope::Av) {
                    if cat_want != "AV" {
                        let ok = it
                            .get("av_categories")
                            .and_then(Value::as_array)
                            .map(|arr| arr.iter().any(|x| x.as_str() == Some(cat_want)))
                            .unwrap_or(false);
                        if !ok {
                            return false;
                        }
                    }
                } else if matches!(scope, SpaceScope::Midnight) {
                    match cat_want {
                        "movie" | "电影" if it_mt != "movie" => return false,
                        "tv" | "电视剧" if it_mt != "tv" => return false,
                        "午夜剧场" | "movie" | "电影" | "tv" | "电视剧" => {}
                        _ if it.get("midnight_region").and_then(Value::as_str) != Some(cat_want) => {
                            return false;
                        }
                        _ => {}
                    }
                } else {
                    let norm_cat = match cat_want {
                        "movie" => "电影",
                        "tv" => "电视剧",
                        "anime" => "动漫",
                        "variety" => "综艺",
                        "doc" => "纪录片",
                        "kids" => "儿童片",
                        "concert" => "演唱会",
                        other => other,
                    };
                    if matches!(norm_cat, "电影" | "电视剧" | "动漫" | "综艺" | "纪录片" | "儿童片" | "演唱会") {
                        if category_top_group(it_cat, it_mt) != norm_cat {
                            return false;
                        }
                    } else if it_cat != norm_cat {
                        return false;
                    }
                }
            }
            if !genre_want.is_empty() {
                let ok = it
                    .get("genres")
                    .and_then(Value::as_array)
                    .map(|arr| {
                        arr.iter()
                            .filter_map(Value::as_str)
                            .any(|g| g.to_ascii_lowercase() == genre_want)
                    })
                    .unwrap_or(false);
                if !ok {
                    return false;
                }
            }
        }
        true
    };

    let mut filtered: Vec<&Value> = entries
        .iter()
        .filter(|it| matches_entry(it, true, true))
        .collect();
    let facet_base: Vec<&Value> = entries
        .iter()
        .filter(|it| matches_entry(it, false, true))
        .collect();
    let src_base: Vec<&Value> = entries
        .iter()
        .filter(|it| matches_entry(it, false, false))
        .collect();

    // 真实时间倒序排列，「时间未知」（None）排末尾
    filtered.sort_by(|a, b| {
        let ta = a.get("watched_at").and_then(Value::as_str).unwrap_or("");
        let tb = b.get("watched_at").and_then(Value::as_str).unwrap_or("");
        tb.cmp(ta)
    });

    // 构建 facets
    let mut cat_counts: HashMap<String, i64> = HashMap::new();
    let mut cat_group_counts: HashMap<String, i64> = HashMap::new();
    let mut genre_counts: HashMap<String, i64> = HashMap::new();
    let mut media_movie = 0i64;
    let mut media_tv = 0i64;

    for it in &facet_base {
        let mt = it.get("media_type").and_then(Value::as_str).unwrap_or("");
        if mt == "movie" {
            media_movie += 1;
        } else if mt == "tv" {
            media_tv += 1;
        }
        let cat = it.get("category").and_then(Value::as_str).unwrap_or("");
        if !cat.is_empty() {
            *cat_counts.entry(cat.to_string()).or_insert(0) += 1;
        }
        if matches!(scope, SpaceScope::Av) {
            if let Some(arr) = it.get("av_categories").and_then(Value::as_array) {
                for ac in arr.iter().filter_map(Value::as_str) {
                    *cat_group_counts.entry(ac.to_string()).or_insert(0) += 1;
                }
            }
        } else if matches!(scope, SpaceScope::Midnight) {
            *cat_group_counts.entry("午夜剧场".to_string()).or_insert(0) += 1;
            if mt == "movie" || mt == "tv" {
                *cat_group_counts.entry(mt.to_string()).or_insert(0) += 1;
            }
            let mr = it.get("midnight_region").and_then(Value::as_str).filter(|s| !s.is_empty()).unwrap_or("其他");
            *cat_group_counts.entry(mr.to_string()).or_insert(0) += 1;
        } else {
            if !cat.is_empty() {
                *cat_group_counts.entry(cat.to_string()).or_insert(0) += 1;
            }
            let tg = category_top_group(cat, mt);
            *cat_group_counts.entry(tg.to_string()).or_insert(0) += 1;
        }
        if let Some(arr) = it.get("genres").and_then(Value::as_array) {
            for g in arr.iter().filter_map(Value::as_str) {
                *genre_counts.entry(g.to_string()).or_insert(0) += 1;
            }
        }
    }

    let mut src_counts: HashMap<String, i64> = HashMap::new();
    for it in &src_base {
        let s = it.get("source").and_then(Value::as_str).unwrap_or("");
        for tok in s.split(" · ") {
            let t = tok.trim();
            if !t.is_empty() {
                *src_counts.entry(t.to_string()).or_insert(0) += 1;
            }
        }
    }
    let mut enabled_labels: Vec<(&String, &(bool, Option<DateTime<Utc>>, (i64, String)))> = emby_meta
        .iter()
        .filter(|(_, m)| m.0)
        .collect();
    enabled_labels.sort_by_key(|(_, m)| &m.2);
    let mut disabled_labels: Vec<(&String, &(bool, Option<DateTime<Utc>>, (i64, String)))> = emby_meta
        .iter()
        .filter(|(_, m)| !m.0)
        .collect();
    disabled_labels.sort_by(|a, b| {
        a.1 .1
            .is_none()
            .cmp(&b.1 .1.is_none())
            .then_with(|| b.1 .1.cmp(&a.1 .1))
            .then_with(|| a.1 .2.cmp(&b.1 .2))
    });
    let mut ordered_src: Vec<String> = vec!["Trakt".to_string(), "Vidora/本地".to_string()];
    ordered_src.extend(enabled_labels.into_iter().map(|(k, _)| k.clone()));
    ordered_src.extend(disabled_labels.into_iter().map(|(k, _)| k.clone()));

    let mut source_facets = Vec::new();
    let ordered_set: HashSet<&str> = ordered_src.iter().map(String::as_str).collect();
    for n in &ordered_src {
        let Some(&c) = src_counts.get(n) else { continue };
        let mut obj = json!({ "name": n, "count": c });
        if let Some((sync_en, last_ts, _)) = emby_meta.get(n) {
            if let Some(m) = obj.as_object_mut() {
                m.insert("sync_enabled".into(), json!(*sync_en));
                m.insert("last_success_at".into(), json!(last_ts.map(|d| d.to_rfc3339())));
            }
        }
        source_facets.push(obj);
    }
    let mut extra_srcs: Vec<(String, i64)> = src_counts
        .iter()
        .filter(|(k, _)| !ordered_set.contains(k.as_str()) && k.as_str() != "来源未知")
        .map(|(k, v)| (k.clone(), *v))
        .collect();
    extra_srcs.sort_by(|a, b| b.1.cmp(&a.1).then_with(|| a.0.cmp(&b.0)));
    for (n, c) in extra_srcs {
        source_facets.push(json!({ "name": n, "count": c }));
    }
    if let Some(&c) = src_counts.get("来源未知") {
        source_facets.push(json!({ "name": "来源未知", "count": c }));
    }

    let std_set: HashSet<&str> = STANDARD_CATEGORIES.iter().copied().collect();
    let mut cat_facets: Vec<Value> = STANDARD_CATEGORIES
        .iter()
        .filter_map(|&c| cat_counts.get(c).map(|&n| json!({ "name": c, "count": n })))
        .collect();
    let mut extra_cats: Vec<(String, i64)> = cat_counts
        .into_iter()
        .filter(|(k, _)| !std_set.contains(k.as_str()))
        .collect();
    extra_cats.sort_by(|a, b| b.1.cmp(&a.1));
    for (c, n) in extra_cats {
        cat_facets.push(json!({ "name": c, "count": n }));
    }

    let mut genre_vec: Vec<(String, i64)> = genre_counts.into_iter().collect();
    genre_vec.sort_by(|a, b| b.1.cmp(&a.1).then_with(|| a.0.cmp(&b.0)));
    let genre_facets: Vec<Value> = genre_vec
        .into_iter()
        .map(|(g, n)| json!({ "name": g, "count": n }))
        .collect();

    // 构建 stats（严格对齐 Python：day_counts 键为 YYYY-M-D 无前导零，空日期为 "none"）
    let now_cn = Utc::now().with_timezone(&cst);
    let ym_cn = now_cn.format("%Y-%m").to_string();
    let mut day_counts: HashMap<String, i64> = HashMap::new();
    let mut this_month_cnt = 0i64;
    let mut work_ids_set: HashSet<&str> = HashSet::new();
    let mut unrated_work_ids: HashSet<&str> = HashSet::new();
    let mut movies_cnt = 0i64;
    let mut tv_cnt = 0i64;

    for fi in &filtered {
        let wid = fi.get("work_id").and_then(Value::as_str).unwrap_or("");
        if !wid.is_empty() {
            work_ids_set.insert(wid);
            if fi.get("personal_rating").map(Value::is_null).unwrap_or(true) {
                unrated_work_ids.insert(wid);
            }
        }
        match fi.get("media_type").and_then(Value::as_str) {
            Some("movie") => movies_cnt += 1,
            Some("tv") => tv_cnt += 1,
            _ => {}
        }
        match fi.get("watched_at").and_then(Value::as_str).filter(|s| !s.is_empty()) {
            Some(raw_w) => {
                if let Ok(dt) = DateTime::parse_from_rfc3339(raw_w) {
                    let dt_cn = dt.with_timezone(&cst);
                    let dk = format!("{}-{}-{}", dt_cn.year(), dt_cn.month(), dt_cn.day());
                    *day_counts.entry(dk).or_insert(0) += 1;
                    if dt_cn.format("%Y-%m").to_string() == ym_cn {
                        this_month_cnt += 1;
                    }
                } else {
                    *day_counts.entry("none".to_string()).or_insert(0) += 1;
                }
            }
            None => {
                *day_counts.entry("none".to_string()).or_insert(0) += 1;
            }
        }
    }

    let mut years_set: BTreeSet<String> = BTreeSet::new();
    for it in &entries {
        if let Some(wd) = it.get("watched_at").and_then(Value::as_str) {
            if wd.len() >= 4 {
                years_set.insert(wd[..4].to_string());
            }
        }
    }
    let years: Vec<String> = years_set.into_iter().rev().collect();

    let total = filtered.len() as i64;
    let start = ((page - 1) * page_size) as usize;
    let items: Vec<Value> = filtered
        .into_iter()
        .skip(start)
        .take(page_size as usize)
        .cloned()
        .collect();

    let stats = json!({
        "total": total,
        "works": work_ids_set.len() as i64,
        "movies": movies_cnt,
        "tv": tv_cnt,
        "unrated": unrated_work_ids.len() as i64,
        "this_month": this_month_cnt,
        "day_counts": day_counts,
        "years": years,
        "facets": {
            "sources": source_facets,
            "media": [
                { "name": "movie", "count": media_movie },
                { "name": "tv", "count": media_tv },
            ],
            "categories": cat_facets,
            "category_counts": cat_group_counts,
            "genres": genre_facets,
        },
    });

    Ok(Json(json!({
        "space": scope.as_str(),
        "adult_mode": scope.adult_mode(),
        "page": page,
        "page_size": page_size,
        "total": total,
        "items": items,
        "stats": stats,
    })))
}

fn json_i64(val: &Value, key: &str) -> i64 {
    match val.get(key) {
        Some(Value::Number(n)) => n.as_i64().or_else(|| n.as_f64().map(|f| f as i64)).unwrap_or(0),
        Some(Value::String(s)) => s.trim().parse::<f64>().map(|f| f as i64).unwrap_or(0),
        _ => 0,
    }
}

fn progress_started(ticks: i64, runtime_ticks: i64) -> bool {
    if ticks <= 0 {
        return false;
    }
    if ticks >= MIN_PROGRESS_TICKS {
        return true;
    }
    runtime_ticks > 0 && (ticks as f64 / runtime_ticks as f64) >= 0.02
}

fn parse_rfc3339_utc(raw: Option<&str>) -> Option<DateTime<Utc>> {
    let s = raw?.trim();
    if s.is_empty() {
        return None;
    }
    DateTime::parse_from_rfc3339(s)
        .ok()
        .map(|d| d.with_timezone(&Utc))
}

fn push_unique_source(dst: &mut Vec<String>, src: &'static str) {
    if !dst.iter().any(|s| s == src) {
        dst.push(src.to_string());
    }
}

fn wq_source_label(src: &str) -> &'static str {
    match src {
        "subscription" => "订阅",
        "favorite" => "收藏",
        "external_favorite" => "外部收藏",
        "want" => "想看",
        "manual" => "手动加入",
        "started" => "已开看",
        _ => "其他",
    }
}

fn wq_bucket_label(b: &str) -> &'static str {
    match b {
        "queued" => "待观看",
        "watching" => "观看中",
        "caught_up" => "等待更新",
        "finished" => "已看完",
        "dismissed" => "已移出",
        "snoozed" => "已搁置",
        _ => "未追踪",
    }
}

fn wq_group_label(g: &str) -> &'static str {
    match g {
        "ready" => "可立即看",
        "not_in_library" => "缺源",
        "paused" => "已暂停订阅",
        "new" => "有新集",
        "continue" => "继续看",
        "waiting" => "等待更新",
        "stale" => "久未看",
        _ => "",
    }
}

async fn get_watch_queue(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Query(q): Query<WatchQueueQuery>,
) -> VlResult<Json<Value>> {
    let user = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let scope = parse_space(q.space.as_deref(), q.adult_mode.as_deref());
    enforce_space(&user, scope)?;

    let bucket = q.bucket.as_deref().unwrap_or("queued");
    if !matches!(bucket, "queued" | "watching") {
        return Err(VlError::BadRequest("bucket 仅支持 queued 或 watching".into()));
    }

    let is_admin = user.is_admin();
    let uid_opt = user.user_id;
    let is_av_scope = matches!(scope, SpaceScope::Av);

    // 1:1 对齐 Python services/watch_queue.py：并发拉取 works / episodes / 可播证据 / 订阅 / intake_records
    let mut wk_qb = QueryBuilder::new(
        "SELECT w.work_id, w.media_type, w.canonical_title, w.overview, w.year, w.rating, \
                w.primary_category, w.classification_state, w.review_status, w.asset_status, \
                w.best_quality, w.season_count, w.episode_count, w.tmdb_id, \
                COALESCE(w.genres, '[]'::jsonb) AS genres, \
                w.is_favorite, w.is_played, w.personal_rating, w.rewatch_worthy, \
                w.rewatch_count, w.playback_position_ticks, w.last_played_at, \
                COALESCE(w.meta_json, '{}'::jsonb) AS meta_json \
         FROM works w \
         WHERE w.merged_into_work_id IS NULL \
           AND NOT EXISTS (SELECT 1 FROM tombstones t WHERE t.work_id = w.work_id AND t.active = TRUE AND t.scope = 'work')",
    );
    match scope {
        SpaceScope::Av => {
            wk_qb.push(" AND (COALESCE(w.classification_state, 'normal') = 'av' OR w.primary_category = 'AV')");
        }
        SpaceScope::Midnight => {
            wk_qb.push(" AND COALESCE(w.classification_state, 'normal') <> 'av'");
            wk_qb.push(" AND COALESCE(w.primary_category, '') <> 'AV'");
            wk_qb.push(" AND (COALESCE(w.classification_state, 'normal') = 'midnight' OR w.primary_category = '午夜剧场')");
        }
        SpaceScope::Regular => {
            // 常规模式需保留午夜条目以便判断 manual 显式加入例外（非 manual 午夜与 pending 在下方过滤）
            wk_qb.push(" AND COALESCE(w.classification_state, 'normal') <> 'av'");
            wk_qb.push(" AND COALESCE(w.primary_category, '') <> 'AV'");
        }
    }
    if user.is_kids {
        vl_db::models::push_kids_work_filter(&mut wk_qb, &user.kids_policy);
    }

    let works_fut = wk_qb.build_query_as::<QueueWorkRow>().fetch_all(&st.pool);
    let eps_fut = async {
        sqlx::query_as::<_, QueueEpRow>(
            "SELECT episode_id, work_id, season_number, episode_number, is_played, \
                    COALESCE(playback_position_ticks, 0)::bigint AS playback_position_ticks, \
                    last_played_at, \
                    meta_json->>'premiere_date' AS premiere_date, \
                    meta_json->>'runtime_ticks' AS runtime_ticks_text, \
                    meta_json->>'progress_observed_at' AS progress_observed_at \
             FROM episodes \
             WHERE season_number >= 1",
        )
        .fetch_all(&st.pool)
        .await
        .unwrap_or_default()
    };
    let ep_res_fut = async {
        sqlx::query_as::<_, (Uuid,)>(
            "SELECT DISTINCT rel.episode_id \
             FROM resource_episode_links rel \
             JOIN resource_versions rv ON rv.resource_id = rel.resource_id \
             WHERE rv.availability = 'current'",
        )
        .fetch_all(&st.pool)
        .await
        .unwrap_or_default()
    };
    let playable_fut = async {
        sqlx::query_as::<_, (Uuid,)>(
            "SELECT DISTINCT work_id FROM resource_versions \
             WHERE availability = 'current' AND work_id IS NOT NULL",
        )
        .fetch_all(&st.pool)
        .await
        .unwrap_or_default()
    };
    let subs_fut = async {
        if !is_admin {
            return Vec::<(Uuid, String, Option<String>)>::new();
        }
        sqlx::query_as(
            "SELECT work_id, status, detail->>'state_label' AS state_label \
             FROM subscription_intents \
             WHERE work_id IS NOT NULL AND status IN ('active', 'paused')",
        )
        .fetch_all(&st.pool)
        .await
        .unwrap_or_default()
    };
    let intake_fut = async {
        if !is_admin {
            return Vec::<(Uuid, String, String, String)>::new();
        }
        sqlx::query_as(
            "SELECT work_id, COALESCE(intake_kind, ''), COALESCE(intake_key, ''), COALESCE(label, '') \
             FROM intake_records \
             WHERE work_id IS NOT NULL AND ( \
                 intake_kind IN ('watch_queue', 'trakt_watchlist') \
                 OR label LIKE '%想看%' \
                 OR label ILIKE '%watchlist%' \
             )",
        )
        .fetch_all(&st.pool)
        .await
        .unwrap_or_default()
    };
    let ws_fut = async {
        sqlx::query_as::<_, (Uuid, String)>(
            "SELECT work_id, COALESCE(status, '') FROM watch_state",
        )
        .fetch_all(&st.pool)
        .await
        .unwrap_or_default()
    };
    let uws_fut = async {
        if is_admin {
            return Vec::<QueueUserWorkStateRow>::new();
        }
        let Some(uid) = uid_opt else {
            return Vec::new();
        };
        sqlx::query_as(
            "SELECT work_id, COALESCE(queue_manual, FALSE) AS queue_manual, \
                    COALESCE(queue_override, '') AS queue_override, \
                    COALESCE(is_favorite, FALSE) AS is_favorite, \
                    COALESCE(favorite_intent, '') AS favorite_intent, \
                    COALESCE(is_played, FALSE) AS is_played, \
                    COALESCE(playback_position_ticks, 0)::bigint AS playback_position_ticks, \
                    last_played_at \
             FROM user_work_state WHERE user_id = $1",
        )
        .bind(uid)
        .fetch_all(&st.pool)
        .await
        .unwrap_or_default()
    };
    let ues_fut = async {
        if is_admin {
            return Vec::<QueueUserEpStateRow>::new();
        }
        let Some(uid) = uid_opt else {
            return Vec::new();
        };
        sqlx::query_as(
            "SELECT episode_id, COALESCE(is_played, FALSE) AS is_played, \
                    COALESCE(playback_position_ticks, 0)::bigint AS playback_position_ticks, \
                    last_played_at \
             FROM user_episode_state WHERE user_id = $1",
        )
        .bind(uid)
        .fetch_all(&st.pool)
        .await
        .unwrap_or_default()
    };
    let av_meta_fut = async {
        if !is_av_scope {
            return Vec::<QueueAvMetaRow>::new();
        }
        sqlx::query_as(
            "SELECT work_id, COALESCE(canonical_code, '') AS canonical_code, \
                    COALESCE(identity_track, 'strict_code') AS identity_track, \
                    COALESCE(primary_av_category, '日本有码') AS primary_av_category, \
                    COALESCE(version_categories, '[]'::jsonb) AS version_categories, \
                    COALESCE(av_tags, '[]'::jsonb) AS av_tags, \
                    COALESCE(has_zh_sub, FALSE) AS has_zh_sub, \
                    COALESCE(is_playable, FALSE) AS is_playable, \
                    COALESCE(actresses, '[]'::jsonb) AS actresses, \
                    COALESCE(studio, '') AS studio, \
                    COALESCE(release_date, '') AS release_date \
             FROM av_work_meta",
        )
        .fetch_all(&st.pool)
        .await
        .unwrap_or_default()
    };

    let (
        works_res,
        mut all_eps,
        ep_res_rows,
        playable_rows,
        sub_rows,
        intake_rows,
        ws_rows,
        uws_rows,
        ues_rows,
        av_meta_rows,
    ) = tokio::join!(
        works_fut,
        eps_fut,
        ep_res_fut,
        playable_fut,
        subs_fut,
        intake_fut,
        ws_fut,
        uws_fut,
        ues_fut,
        av_meta_fut
    );
    let works = works_res.map_err(|e| VlError::Db(format!("查询观看队列失败: {e}")))?;

    let ep_resource_ids: HashSet<Uuid> = ep_res_rows.into_iter().map(|(id,)| id).collect();
    let playable_works: HashSet<Uuid> = playable_rows.into_iter().map(|(id,)| id).collect();
    let ws_status_map: HashMap<Uuid, String> = ws_rows.into_iter().collect();

    let mut subs: HashMap<Uuid, (String, String)> = HashMap::new();
    for (wid, status, state_label) in sub_rows {
        subs.insert(wid, (status, state_label.unwrap_or_default()));
    }

    let mut sources_by_work: HashMap<Uuid, Vec<String>> = HashMap::new();
    let mut overrides: HashMap<Uuid, String> = HashMap::new();
    for (wid, kind, key, label) in intake_rows {
        if kind == "watch_queue" {
            if key == "manual" {
                push_unique_source(sources_by_work.entry(wid).or_default(), "manual");
            } else if key == "dismissed" || key == "snoozed" {
                // dismissed 优先于 snoozed
                if overrides.get(&wid).map(String::as_str) != Some("dismissed") {
                    overrides.insert(wid, key);
                }
            }
            continue;
        }
        if kind == "trakt_watchlist"
            || label.contains("想看")
            || label.to_ascii_lowercase().contains("watchlist")
        {
            push_unique_source(sources_by_work.entry(wid).or_default(), "want");
        }
    }

    let mut uws_map: HashMap<Uuid, QueueUserWorkStateRow> = HashMap::new();
    for uws in uws_rows {
        if uws.queue_manual {
            push_unique_source(sources_by_work.entry(uws.work_id).or_default(), "manual");
        }
        if uws.queue_override == "dismissed" || uws.queue_override == "snoozed" {
            overrides.insert(uws.work_id, uws.queue_override.clone());
        }
        if uws.is_favorite && uws.favorite_intent.trim().eq_ignore_ascii_case("want") {
            push_unique_source(sources_by_work.entry(uws.work_id).or_default(), "want");
        }
        uws_map.insert(uws.work_id, uws);
    }

    if !ues_rows.is_empty() {
        let ues_map: HashMap<Uuid, QueueUserEpStateRow> = ues_rows
            .into_iter()
            .map(|r| (r.episode_id, r))
            .collect();
        for ep in &mut all_eps {
            if let Some(u) = ues_map.get(&ep.episode_id) {
                ep.is_played = u.is_played;
                ep.playback_position_ticks = u.playback_position_ticks;
                ep.last_played_at = u.last_played_at;
            }
        }
    }

    let mut eps_by_work: HashMap<Uuid, Vec<QueueEpRow>> = HashMap::new();
    for ep in all_eps {
        eps_by_work.entry(ep.work_id).or_default().push(ep);
    }
    for list in eps_by_work.values_mut() {
        list.sort_by_key(|e| (e.season_number, e.episode_number));
    }

    let av_meta_map: HashMap<Uuid, QueueAvMetaRow> = av_meta_rows
        .into_iter()
        .map(|m| (m.work_id, m))
        .collect();

    let cst = FixedOffset::east_opt(8 * 3600).expect("valid cst offset");
    let now_utc = Utc::now();
    let today = now_utc.with_timezone(&cst).date_naive();
    let today_s = today.format("%Y-%m-%d").to_string();
    let week_ago_s = (today - chrono::Duration::days(7)).format("%Y-%m-%d").to_string();

    let mut cnt_queued = 0i64;
    let mut cnt_watching = 0i64;
    let mut cnt_caught_up = 0i64;
    let mut cnt_finished = 0i64;
    let mut cnt_dismissed = 0i64;
    let mut cnt_snoozed = 0i64;
    let mut q_ready = 0i64;
    let mut q_missing = 0i64;
    let mut q_paused = 0i64;
    let mut w_new = 0i64;
    let mut w_continue = 0i64;
    let mut w_waiting = 0i64;
    let mut w_stale = 0i64;
    let mut by_source: HashMap<String, i64> = HashMap::new();

    let mt_want = q.media_type.as_deref().map(str::trim).unwrap_or("");
    let src_want = q.source.as_deref().map(str::trim).unwrap_or("");
    let ql = q.q.as_deref().map(|s| s.trim().to_ascii_lowercase()).unwrap_or_default();

    let mut collected_items: Vec<(usize, i64, f64, String, Value)> = Vec::new();

    for w in works {
        let is_av = w.classification_state.as_deref() == Some("av") || w.primary_category == "AV";
        let is_midnight = !is_av
            && (w.classification_state.as_deref() == Some("midnight")
                || w.primary_category == "午夜剧场");
        let is_pending = w.review_status.as_deref() == Some("pending");

        let (eff_fav, eff_intent, eff_played, eff_pos, eff_last_played) = match uws_map.get(&w.work_id) {
            Some(u) => (
                u.is_favorite,
                u.favorite_intent.trim().to_ascii_lowercase(),
                u.is_played,
                u.playback_position_ticks,
                u.last_played_at,
            ),
            None => (
                w.is_favorite,
                favorite_intent_of(w.is_favorite, &w.meta_json, scope).to_string(),
                w.is_played,
                w.playback_position_ticks.unwrap_or(0),
                w.last_played_at,
            ),
        };

        let mut sources = sources_by_work.remove(&w.work_id).unwrap_or_default();
        let sub_entry = subs.get(&w.work_id);
        let sub_status = sub_entry.map(|(s, _)| s.as_str()).unwrap_or("");
        let sub_state_label = sub_entry.map(|(_, l)| l.as_str()).unwrap_or("");
        if sub_entry.is_some() {
            sources.retain(|s| s != "subscription");
            sources.insert(0, "subscription".to_string());
        }
        let explicit_ws = w
            .meta_json
            .get("watch_status")
            .and_then(Value::as_str)
            .map(|s| s.trim().to_ascii_lowercase())
            .filter(|s| !s.is_empty())
            .or_else(|| ws_status_map.get(&w.work_id).map(|s| s.trim().to_ascii_lowercase()))
            .unwrap_or_default();
        let meta_q_manual = w
            .meta_json
            .get("queue_manual")
            .and_then(Value::as_bool)
            .unwrap_or(false);
        let meta_q_override = w
            .meta_json
            .get("queue_override")
            .and_then(Value::as_str)
            .unwrap_or("");
        if !meta_q_override.is_empty() && !overrides.contains_key(&w.work_id) {
            overrides.insert(w.work_id, meta_q_override.to_string());
        }
        // P1 解耦：不再由 is_favorite 倒推待观看，仅认显式 want / queue_manual / 追更订阅
        if explicit_ws == "want" || meta_q_manual {
            push_unique_source(&mut sources, "want");
        }

        let eps = eps_by_work.remove(&w.work_id).unwrap_or_default();
        let main_playable = playable_works.contains(&w.work_id)
            || eps.iter().any(|e| ep_resource_ids.contains(&e.episode_id));
        let ext_playable = w
            .meta_json
            .get("provider_availability")
            .and_then(Value::as_str)
            == Some("available");
        let any_playable = main_playable || ext_playable;
        let tracked = !sources.is_empty();

        let runtime = json_i64(&w.meta_json, "runtime_ticks");
        let known_aired_total = json_i64(&w.meta_json, "trakt_aired_episodes")
            .max(json_i64(&w.meta_json, "tmdb_aired_episodes")) as usize;

        let premiere_of = |e: &QueueEpRow| -> String {
            e.premiere_date
                .as_deref()
                .map(|s| s.chars().take(10).collect::<String>())
                .unwrap_or_default()
        };
        let is_aired = |e: &QueueEpRow| -> bool {
            if ep_resource_ids.contains(&e.episode_id) {
                return true;
            }
            let pd = premiere_of(e);
            pd.is_empty() || pd <= today_s
        };

        let mut aired_eps: Vec<&QueueEpRow> = Vec::new();
        let mut unaired_eps: Vec<&QueueEpRow> = Vec::new();
        let mut played_eps: Vec<&QueueEpRow> = Vec::new();
        let mut progress_eps: Vec<&QueueEpRow> = Vec::new();
        let mut remaining_eps: Vec<&QueueEpRow> = Vec::new();

        for e in &eps {
            let aired = is_aired(e);
            if aired {
                aired_eps.push(e);
                if !e.is_played {
                    remaining_eps.push(e);
                }
            } else {
                unaired_eps.push(e);
            }
            if e.is_played {
                played_eps.push(e);
            } else {
                let ep_rt = e
                    .runtime_ticks_text
                    .as_deref()
                    .and_then(|s| s.trim().parse::<f64>().ok())
                    .map(|f| f as i64)
                    .unwrap_or(0);
                if progress_started(e.playback_position_ticks, ep_rt) {
                    progress_eps.push(e);
                }
            }
        }

        let is_movie = w.media_type.eq_ignore_ascii_case("movie");
        let (started, finished) = if is_movie {
            let st_flag = eff_played || progress_started(eff_pos, runtime);
            let fin_flag = eff_played || (runtime > 0 && (eff_pos as f64 / runtime as f64) >= 0.9);
            (st_flag, fin_flag)
        } else {
            let mut st_flag =
                !played_eps.is_empty() || !progress_eps.is_empty() || progress_started(eff_pos, runtime);
            if eps.is_empty() && eff_played {
                st_flag = true;
            }
            let has_unreg_aired = known_aired_total > 0 && played_eps.len() < known_aired_total;
            let mut fin_flag = false;
            if st_flag
                && !eps.is_empty()
                && remaining_eps.is_empty()
                && progress_eps.is_empty()
                && !has_unreg_aired
            {
                fin_flag = true;
            }
            if st_flag && eps.is_empty() && eff_played && !has_unreg_aired {
                fin_flag = true;
            }
            (st_flag, fin_flag)
        };

        let override_str = overrides.get(&w.work_id).map(String::as_str).unwrap_or("");
        let (mut item_bucket, reason) = if override_str == "dismissed" {
            ("dismissed", "人工移出，同步不自动加回")
        } else if override_str == "snoozed" {
            ("snoozed", "人工搁置")
        } else if explicit_ws == "watching" && !finished {
            ("watching", "手动标记观看中")
        } else if !started {
            if explicit_ws == "none" {
                ("none", "未标记")
            } else if tracked {
                ("queued", "已标记想看且未开看")
            } else {
                ("none", "未追踪且未开看")
            }
        } else if finished {
            if !is_movie && (!unaired_eps.is_empty() || sub_status == "active") {
                ("caught_up", "已追平已播集，等待更新")
            } else {
                ("finished", "已看完")
            }
        } else {
            ("watching", "已开看未看完")
        };

        // last_played_at（含 progress_observed_at）
        let mut last_played = eff_last_played;
        if let Some(obs) = parse_rfc3339_utc(
            w.meta_json
                .get("progress_observed_at")
                .and_then(Value::as_str),
        ) {
            if last_played.map(|p| obs > p).unwrap_or(true) {
                last_played = Some(obs);
            }
        }
        for e in &eps {
            if let Some(lp) = e.last_played_at {
                if last_played.map(|p| lp > p).unwrap_or(true) {
                    last_played = Some(lp);
                }
            }
            if let Some(obs) = parse_rfc3339_utc(e.progress_observed_at.as_deref()) {
                if last_played.map(|p| obs > p).unwrap_or(true) {
                    last_played = Some(obs);
                }
            }
        }

        let mut group = match item_bucket {
            "queued" => {
                if sub_status == "paused" {
                    "paused"
                } else if !any_playable {
                    "not_in_library"
                } else {
                    "ready"
                }
            }
            "caught_up" => "waiting",
            "watching" => {
                let has_new = aired_eps.iter().any(|e| {
                    if e.is_played || !ep_resource_ids.contains(&e.episode_id) {
                        return false;
                    }
                    let pd = premiere_of(e);
                    !pd.is_empty() && pd >= week_ago_s && pd <= today_s
                });
                if has_new {
                    "new"
                } else if last_played
                    .map(|lp| (now_utc - lp).num_days() > 90)
                    .unwrap_or(false)
                {
                    "stale"
                } else {
                    "continue"
                }
            }
            _ => "",
        };

        if (item_bucket == "watching" || item_bucket == "caught_up") && sources.is_empty() {
            sources.push("started".to_string());
        }

        // filter_watch_queue_by_mode：1:1 对齐 Python
        let mut eff_reason = reason;
        match scope {
            SpaceScope::Av => {
                if !is_av {
                    continue;
                }
            }
            SpaceScope::Midnight => {
                if !is_midnight || is_av {
                    continue;
                }
            }
            SpaceScope::Regular => {
                if is_av {
                    continue;
                }
                if is_pending || (is_midnight && !sources.iter().any(|s| s == "manual")) {
                    item_bucket = "none";
                    group = "";
                    eff_reason = "常规模式隐藏午夜剧场/待审核";
                }
            }
        }

        // 统计全量 queue_counts
        match item_bucket {
            "queued" => {
                cnt_queued += 1;
                match group {
                    "ready" => q_ready += 1,
                    "not_in_library" => q_missing += 1,
                    "paused" => q_paused += 1,
                    _ => {}
                }
            }
            "watching" => {
                cnt_watching += 1;
                match group {
                    "new" => w_new += 1,
                    "continue" => w_continue += 1,
                    "waiting" => w_waiting += 1,
                    "stale" => w_stale += 1,
                    _ => {}
                }
            }
            "caught_up" => {
                cnt_caught_up += 1;
                if group == "waiting" {
                    w_waiting += 1;
                }
            }
            "finished" => cnt_finished += 1,
            "dismissed" => cnt_dismissed += 1,
            "snoozed" => cnt_snoozed += 1,
            _ => {}
        }
        if matches!(item_bucket, "queued" | "watching" | "caught_up") {
            for s in &sources {
                *by_source.entry(s.clone()).or_insert(0) += 1;
            }
        }

        // 仅构建目标 bucket 的卡片
        let in_target = if bucket == "watching" {
            item_bucket == "watching" || item_bucket == "caught_up"
        } else {
            item_bucket == bucket
        };
        if !in_target {
            continue;
        }
        if matches!(mt_want, "movie" | "tv") && w.media_type != mt_want {
            continue;
        }
        if !src_want.is_empty() && !sources.iter().any(|s| s == src_want) {
            continue;
        }
        if !ql.is_empty() && !w.canonical_title.to_ascii_lowercase().contains(&ql) {
            continue;
        }

        let current_ep = progress_eps.last().copied();
        let last_watched_ep = played_eps.last().copied();
        let ep_out_fn = |e: &QueueEpRow| -> Value {
            let pd = premiere_of(e);
            json!({
                "season": e.season_number,
                "episode": e.episode_number,
                "label": format!("S{:02}E{:02}", e.season_number, e.episode_number),
                "has_resource": ep_resource_ids.contains(&e.episode_id),
                "premiere_date": if pd.is_empty() { Value::Null } else { Value::String(pd) },
                "is_played": e.is_played,
            })
        };
        let next_ep_json: Value = if let Some(lw) = last_watched_ep {
            let lw_key = (lw.season_number, lw.episode_number);
            if let Some(e) = remaining_eps
                .iter()
                .find(|e| (e.season_number, e.episode_number) > lw_key)
            {
                ep_out_fn(e)
            } else if let Some(e) = unaired_eps
                .iter()
                .find(|e| (e.season_number, e.episode_number) > lw_key)
                .or_else(|| unaired_eps.first())
            {
                ep_out_fn(e)
            } else if known_aired_total > 0 && played_eps.len() < known_aired_total {
                json!({
                    "season": lw.season_number,
                    "episode": lw.episode_number + 1,
                    "label": format!("S{:02}E{:02}", lw.season_number, lw.episode_number + 1),
                    "has_resource": ext_playable,
                    "premiere_date": Value::Null,
                    "is_played": false,
                })
            } else if let Some(e) = remaining_eps.first() {
                ep_out_fn(e)
            } else {
                Value::Null
            }
        } else if let Some(e) = remaining_eps.first().or_else(|| unaired_eps.first()) {
            ep_out_fn(e)
        } else {
            Value::Null
        };

        let eff_aired_total = if is_movie {
            0
        } else {
            aired_eps.len().max(known_aired_total)
        };
        let pct = if is_movie {
            if runtime > 0 && eff_pos > 0 && !finished {
                (((eff_pos as f64 * 100.0 / runtime as f64).min(99.0)) * 10.0).round() / 10.0
            } else if finished {
                100.0
            } else {
                0.0
            }
        } else if eff_aired_total > 0 {
            (((played_eps.len() as f64 * 100.0 / eff_aired_total as f64).min(100.0)) * 10.0).round()
                / 10.0
        } else {
            0.0
        };

        let watch_label = if item_bucket == "watching" && !is_movie {
            if let Some(lw) = last_watched_ep {
                format!("观看中 · 看到 S{:02}E{:02}", lw.season_number, lw.episode_number)
            } else {
                wq_bucket_label(item_bucket).to_string()
            }
        } else if item_bucket == "watching" && is_movie && pct > 0.0 {
            format!("观看中 · {:.0}%", pct)
        } else {
            wq_bucket_label(item_bucket).to_string()
        };

        let src_labels: Vec<&str> = sources.iter().map(|s| wq_source_label(s)).collect();
        let is_finished = finished && !(!is_movie && (!unaired_eps.is_empty() || sub_status == "active"));

        let am_opt = av_meta_map.get(&w.work_id);
        let category_out = if let Some(am) = am_opt {
            display_av_category(&am.primary_av_category)
        } else {
            w.primary_category.clone()
        };
        let av_meta_json = match am_opt {
            Some(am) => {
                let vcats: Vec<String> = am
                    .version_categories
                    .as_array()
                    .map(|arr| {
                        arr.iter()
                            .filter_map(Value::as_str)
                            .map(display_av_category)
                            .collect()
                    })
                    .unwrap_or_default();
                json!({
                    "canonical_code": am.canonical_code,
                    "identity_track": am.identity_track,
                    "primary_av_category": display_av_category(&am.primary_av_category),
                    "version_categories": vcats,
                    "av_tags": am.av_tags,
                    "has_zh_sub": am.has_zh_sub,
                    "is_playable": am.is_playable,
                    "actresses": am.actresses,
                    "studio": am.studio,
                    "release_date": am.release_date,
                })
            }
            None => Value::Null,
        };

        let hex_id = w.work_id.simple().to_string();
        let rel_date: String = w
            .meta_json
            .get("premiere_date")
            .and_then(Value::as_str)
            .map(|s| s.chars().take(10).collect())
            .unwrap_or_default();
        let g_order: usize = if bucket == "queued" {
            match group {
                "ready" => 0,
                "not_in_library" => 1,
                "paused" => 2,
                _ => 9,
            }
        } else {
            match group {
                "new" => 0,
                "continue" => 1,
                "waiting" => 2,
                "stale" => 3,
                _ => 9,
            }
        };
        let sub_rank: i64 = if bucket == "queued" {
            if sources.iter().any(|s| s == "subscription") {
                0
            } else {
                1
            }
        } else {
            -last_played.map(|d| d.timestamp()).unwrap_or(0)
        };
        let neg_rating = -w.rating.unwrap_or(0.0);
        let sort_title = w.canonical_title.clone();

        let item = json!({
            "work_id": w.work_id,
            "emby_id": hex_id,
            "media_type": w.media_type,
            "title": w.canonical_title,
            "overview": w.overview.chars().take(140).collect::<String>(),
            "year": w.year,
            "rating": w.rating,
            "category": category_out,
            "av_meta": av_meta_json,
            "asset_status": w.asset_status,
            "in_library": w.asset_status == "owned",
            "best_quality": w.best_quality,
            "season_count": w.season_count,
            "episode_count": w.episode_count,
            "tmdb_id": w.tmdb_id,
            "is_favorite": eff_fav,
            "favorite_intent": eff_intent,
            "is_played": eff_played,
            "is_finished": false,
            "watch_status": match item_bucket {
                "watching" => "watching",
                "queued" => "want",
                "finished" | "caught_up" => "watched",
                _ => "none",
            },
            "personal_rating": w.personal_rating,
            "rewatch_worthy": w.rewatch_worthy.unwrap_or(false),
            "rewatch_count": w.rewatch_count.unwrap_or(0),
            "release_date": rel_date,
            "genres": w.genres,
            "poster_url": work_image_url(scope, &hex_id, "Primary", Some("raw=1")),
            "backdrop_url": work_image_url(scope, &hex_id, "Backdrop", None),
            "watch": {
                "bucket": item_bucket,
                "is_midnight": is_midnight,
                "is_av": is_av,
                "is_pending": is_pending,
                "bucket_label": wq_bucket_label(item_bucket),
                "watch_label": watch_label,
                "group": group,
                "group_label": wq_group_label(group),
                "reason": eff_reason,
                "sources": sources,
                "source_labels": src_labels,
                "tracked": tracked,
                "started": started,
                "playable": any_playable,
                "in_library": main_playable,
                "external_playable": ext_playable,
                "playable_source": if any_playable { "pool" } else { "none" },
                "subscription_status": sub_status,
                "subscription_state_label": sub_state_label,
                "ep_registered": eps.len(),
                "ep_aired": eff_aired_total,
                "ep_played": played_eps.len(),
                "ep_remaining": remaining_eps.len().max(eff_aired_total.saturating_sub(played_eps.len())),
                "ep_unaired": unaired_eps.len(),
                "next_episode": next_ep_json,
                "current_episode": current_ep.map(&ep_out_fn).unwrap_or(Value::Null),
                "last_watched_episode": last_watched_ep.map(&ep_out_fn).unwrap_or(Value::Null),
                "progress_pct": pct,
                "has_new": group == "new",
                "is_finished": is_finished,
                "last_played_at": last_played.map(|d| d.to_rfc3339()),
                "override": override_str,
            },
        });

        collected_items.push((g_order, sub_rank, neg_rating, sort_title, item));
    }

    collected_items.sort_by(|a, b| {
        a.0.cmp(&b.0)
            .then_with(|| a.1.cmp(&b.1))
            .then_with(|| a.2.partial_cmp(&b.2).unwrap_or(std::cmp::Ordering::Equal))
            .then_with(|| a.3.cmp(&b.3))
    });

    let group_order: &[&str] = if bucket == "queued" {
        &["ready", "not_in_library", "paused"]
    } else {
        &["new", "continue", "waiting", "stale"]
    };
    let total = collected_items.len();
    let flat_all: Vec<Value> = collected_items.into_iter().map(|(_, _, _, _, v)| v).collect();

    let mut groups: Vec<Value> = Vec::new();
    for &gkey in group_order {
        let gl: Vec<Value> = flat_all
            .iter()
            .filter(|x| {
                x.get("watch")
                    .and_then(|w| w.get("group"))
                    .and_then(Value::as_str)
                    == Some(gkey)
            })
            .cloned()
            .collect();
        if !gl.is_empty() {
            groups.push(json!({
                "group": gkey,
                "label": wq_group_label(gkey),
                "count": gl.len(),
                "items": gl,
            }));
        }
    }

    let counts = json!({
        "queued": cnt_queued,
        "watching": cnt_watching,
        "caught_up": cnt_caught_up,
        "finished": cnt_finished,
        "dismissed": cnt_dismissed,
        "snoozed": cnt_snoozed,
        "queued_groups": {
            "ready": q_ready,
            "not_in_library": q_missing,
            "paused": q_paused,
        },
        "watching_groups": {
            "new": w_new,
            "continue": w_continue,
            "waiting": w_waiting,
            "stale": w_stale,
        },
        "by_source": by_source,
        "watching_total": cnt_watching + cnt_caught_up,
    });

    let mut out = json!({
        "space": scope.as_str(),
        "bucket": bucket,
        "total": total,
        "counts": counts,
        "groups": groups,
    });
    if q.include_items == Some(true) {
        out.as_object_mut()
            .expect("json object")
            .insert("items".into(), Value::Array(flat_all));
    }
    Ok(Json(out))
}

async fn post_watch_queue_action(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(work_id): Path<Uuid>,
    Json(body): Json<WatchQueueActionBody>,
) -> VlResult<Json<Value>> {
    let user = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let action = body.action.trim();
    let (queue_manual, queue_override, next_ws) = match action {
        "add" | "enqueue" | "join" => (true, "", Some("want")),
        "remove" | "dismiss" => (false, "dismissed", Some("none")),
        "snooze" | "pause" => (false, "snoozed", None),
        "restore" | "resume" => (true, "", Some("want")),
        _ => {
            return Err(VlError::BadRequest(
                "action 仅支持 add|join|remove|dismiss|snooze|restore".into(),
            ))
        }
    };

    let meta_opt: Option<Value> = sqlx::query_scalar(
        "SELECT meta_json FROM works WHERE work_id = $1 AND merged_into_work_id IS NULL",
    )
    .bind(work_id)
    .fetch_optional(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询作品失败: {e}")))?;

    let mut meta = meta_opt
        .ok_or_else(|| VlError::NotFound("作品不存在".into()))?
        .as_object()
        .cloned()
        .unwrap_or_default();

    if user.is_admin() {
        meta.insert("queue_manual".into(), json!(queue_manual));
        if queue_override.is_empty() {
            meta.remove("queue_override");
        } else {
            meta.insert("queue_override".into(), json!(queue_override));
        }
        if let Some(ws) = next_ws {
            meta.insert("watch_status".into(), json!(ws));
            let _ = sqlx::query(
                "INSERT INTO watch_state (work_id, status, progress_seconds, updated_at) \
                 VALUES ($1, $2, 0, NOW()) \
                 ON CONFLICT (work_id) DO UPDATE SET status = EXCLUDED.status, updated_at = NOW()",
            )
            .bind(work_id)
            .bind(ws)
            .execute(&st.pool)
            .await;
        }
        sqlx::query("UPDATE works SET meta_json = $2, updated_at = NOW() WHERE work_id = $1")
            .bind(work_id)
            .bind(Value::Object(meta))
            .execute(&st.pool)
            .await
            .map_err(|e| VlError::Db(format!("更新追看队列失败: {e}")))?;
    } else if let Some(uid) = user.user_id {
        sqlx::query(
            "INSERT INTO user_work_state (user_id, work_id, queue_manual, queue_override, updated_at) \
             VALUES ($1, $2, $3, $4, NOW()) \
             ON CONFLICT (user_id, work_id) DO UPDATE SET \
               queue_manual = EXCLUDED.queue_manual, \
               queue_override = EXCLUDED.queue_override, \
               updated_at = NOW()",
        )
        .bind(uid)
        .bind(work_id)
        .bind(queue_manual)
        .bind(queue_override)
        .execute(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("更新用户追看队列失败: {e}")))?;
    }

    st.cache.invalidate_all();
    Ok(Json(json!({
        "ok": true,
        "work_id": work_id,
        "action": action,
        "queue_manual": queue_manual,
        "queue_override": queue_override,
    })))
}
