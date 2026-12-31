use axum::extract::{ConnectInfo, Extension};
use std::net::SocketAddr;
use std::collections::{HashMap, HashSet};
use std::sync::atomic::{AtomicBool, Ordering};

use axum::extract::{Path, Query, State};
use axum::http::HeaderMap;
use axum::routing::{delete, get, patch, post, put};
use axum::{Json, Router};
use chrono::{DateTime, FixedOffset, Utc};
use serde::{Deserialize, Deserializer};
use serde_json::{json, Value};
use sqlx::{FromRow, QueryBuilder};
use uuid::Uuid;
use vl_connectors::http::build_direct_client;
use vl_core::security::validate_upstream_url;
use vl_core::{SpaceScope, VlError, VlResult};
use vl_db::models::{AvWorkMetaRow, WorkRow};
use vl_db::repo::app_state::{get_state, set_state};
use vl_db::PgPool;
use vl_domain::{rating_pyramid_flags, work_image_url};

use super::{
    av_ctx_matches_leaf, av_extract_series_name_from_tags, av_meta_matched_categories,
    category_lock_kind, category_lock_label, category_top_group, compute_watch_queue_sets,
    decode_filename, derive_watch_status, display_av_category, enforce_space, favorite_intent_of,
    get_avdb_public_config, is_av_work, is_valid_av_category, is_work_missing_source, parse_space,
    parse_space_with_headers, push_space_filter, region_code_label, region_decision, require_admin,
    require_auth, resolve_source_token, work_card_json, work_provider_playable_info,
    work_source_label, work_space_of, AV_CATEGORY_TREE, AV_SERIES_FOLD_CATS,
    MIDNIGHT_SUBCATEGORIES, STANDARD_CATEGORIES,
};
use crate::WebState;

static TMDB_ENRICH_RUNNING: AtomicBool = AtomicBool::new(false);
const ENRICH_STATE_KEY: &str = "tmdb_enrich_state";
const WQ_MIN_PROGRESS_TICKS: i64 = 30 * 10_000_000;

pub(crate) fn routes() -> Router<WebState> {
    Router::new()
        .route("/api/v1/works", get(list_works))
        .route("/api/v1/works/batch", post(batch_works_action))
        .route("/api/v1/works/enrich-tmdb", post(run_tmdb_enrich))
        .route("/api/v1/works/enrich-tmdb/status", get(tmdb_enrich_status))
        .route(
            "/api/v1/works/probe-providers-batch",
            post(probe_works_providers_batch),
        )
        .route("/api/v1/works/:work_id", get(get_work_detail))
        .route("/api/v1/works/:work_id/favorite", post(toggle_favorite))
        .route("/api/v1/works/:work_id/played", post(toggle_played))
        .route(
            "/api/v1/works/:work_id/watch-status",
            put(set_watch_status).post(set_watch_status),
        )
        .route("/api/v1/works/:work_id/quick-rate", post(quick_rate_work))
        .route("/api/v1/works/:work_id/review", patch(update_review))
        .route("/api/v1/works/:work_id/category", patch(update_category))
        .route("/api/v1/works/:work_id/metadata", patch(patch_metadata))
        .route(
            "/api/v1/works/:work_id/midnight-tier",
            post(set_work_midnight_tier),
        )
        .route(
            "/api/v1/works/:work_id/tombstone",
            post(create_work_tombstone),
        )
        .route(
            "/api/v1/works/:work_id/mp-subscribe",
            post(push_work_mp_subscribe).delete(cancel_work_mp_subscribe),
        )
        .route("/api/v1/works/:work_id/streams", get(get_work_streams))
        .route(
            "/api/v1/works/:work_id/streams/preferred",
            post(set_work_preferred_stream),
        )
        .route(
            "/api/v1/works/:work_id/streams/backup",
            post(add_work_backup_stream),
        )
        .route(
            "/api/v1/works/:work_id/streams/backup/:stream_id",
            delete(delete_work_backup_stream),
        )
        .route(
            "/api/v1/works/:work_id/tmdb-candidates",
            get(get_tmdb_candidates),
        )
        .route("/api/v1/works/:work_id/bind-tmdb", post(bind_work_tmdb))
        .route("/api/v1/works/:work_id/merge-into", post(merge_work_into))
        .route("/api/v1/av/reclassify", post(reclassify_av_library))
        .route("/api/v1/search/external", get(search_external_catalog))
}

// ============================================================================
// 容错反序列化辅助（空字符串、字符串数字、布尔别名均不报 422）
// ============================================================================

fn de_opt_i64<'de, D>(deserializer: D) -> Result<Option<i64>, D::Error>
where
    D: Deserializer<'de>,
{
    let val = Option::<Value>::deserialize(deserializer)?;
    Ok(match val {
        None | Some(Value::Null) => None,
        Some(Value::Number(n)) => n.as_i64().or_else(|| n.as_f64().map(|f| f as i64)),
        Some(Value::String(s)) => {
            let t = s.trim();
            if t.is_empty() {
                None
            } else {
                t.parse::<i64>()
                    .ok()
                    .or_else(|| t.parse::<f64>().ok().map(|f| f as i64))
            }
        }
        _ => None,
    })
}

fn de_opt_i32<'de, D>(deserializer: D) -> Result<Option<i32>, D::Error>
where
    D: Deserializer<'de>,
{
    Ok(de_opt_i64(deserializer)?.map(|n| n as i32))
}

fn de_opt_f64<'de, D>(deserializer: D) -> Result<Option<f64>, D::Error>
where
    D: Deserializer<'de>,
{
    let val = Option::<Value>::deserialize(deserializer)?;
    Ok(match val {
        None | Some(Value::Null) => None,
        Some(Value::Number(n)) => n.as_f64(),
        Some(Value::String(s)) => {
            let t = s.trim();
            if t.is_empty() {
                None
            } else {
                t.parse::<f64>().ok()
            }
        }
        _ => None,
    })
}

fn de_opt_bool<'de, D>(deserializer: D) -> Result<Option<bool>, D::Error>
where
    D: Deserializer<'de>,
{
    let val = Option::<Value>::deserialize(deserializer)?;
    Ok(match val {
        None | Some(Value::Null) => None,
        Some(Value::Bool(b)) => Some(b),
        Some(Value::Number(n)) => Some(n.as_i64().unwrap_or(0) != 0),
        Some(Value::String(s)) => match s.trim().to_ascii_lowercase().as_str() {
            "" => None,
            "1" | "true" | "yes" | "on" => Some(true),
            "0" | "false" | "no" | "off" => Some(false),
            _ => None,
        },
        _ => None,
    })
}

fn de_opt_uuid<'de, D>(deserializer: D) -> Result<Option<Uuid>, D::Error>
where
    D: Deserializer<'de>,
{
    let val = Option::<Value>::deserialize(deserializer)?;
    Ok(match val {
        Some(Value::String(s)) => {
            let t = s.trim();
            if t.is_empty() {
                None
            } else {
                Uuid::parse_str(t).ok()
            }
        }
        _ => None,
    })
}

fn de_string_or_num<'de, D>(deserializer: D) -> Result<String, D::Error>
where
    D: Deserializer<'de>,
{
    let val = Option::<Value>::deserialize(deserializer)?;
    Ok(match val {
        None | Some(Value::Null) => String::new(),
        Some(Value::String(s)) => s,
        Some(Value::Number(n)) => n.to_string(),
        Some(other) => other.to_string(),
    })
}

fn de_opt_string_or_num<'de, D>(deserializer: D) -> Result<Option<String>, D::Error>
where
    D: Deserializer<'de>,
{
    let val = Option::<Value>::deserialize(deserializer)?;
    Ok(match val {
        None | Some(Value::Null) => None,
        Some(Value::String(s)) => Some(s),
        Some(Value::Number(n)) => Some(n.to_string()),
        Some(other) => Some(other.to_string()),
    })
}

// ============================================================================
// 请求结构体（全部 #[serde(default)] + alias，杜绝 422）
// ============================================================================

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
pub struct WorksListQuery {
    #[serde(deserialize_with = "de_opt_i64")]
    pub page: Option<i64>,
    #[serde(deserialize_with = "de_opt_i64")]
    pub page_size: Option<i64>,
    pub q: Option<String>,
    pub media_type: Option<String>,
    pub primary_category: Option<String>,
    pub category: Option<String>,
    pub sub_group: Option<String>,
    pub cat_filter: Option<String>,
    pub sub_category: Option<String>,
    #[serde(deserialize_with = "de_opt_i32")]
    pub year: Option<i32>,
    pub decade: Option<String>,
    #[serde(deserialize_with = "de_opt_bool")]
    pub is_favorite: Option<bool>,
    #[serde(deserialize_with = "de_opt_bool")]
    pub favorite_only: Option<bool>,
    #[serde(deserialize_with = "de_opt_bool")]
    pub is_played: Option<bool>,
    pub played_filter: Option<String>,
    #[serde(deserialize_with = "de_opt_bool")]
    pub pinned_only: Option<bool>,
    #[serde(deserialize_with = "de_opt_bool")]
    pub rewatch_only: Option<bool>,
    #[serde(deserialize_with = "de_opt_bool")]
    pub only_4k: Option<bool>,
    #[serde(deserialize_with = "de_opt_bool")]
    pub only_zh_sub: Option<bool>,
    #[serde(deserialize_with = "de_opt_bool")]
    pub stale_only: Option<bool>,
    #[serde(deserialize_with = "de_opt_f64")]
    pub min_rating: Option<f64>,
    #[serde(deserialize_with = "de_opt_i32")]
    pub min_personal_rating: Option<i32>,
    #[serde(deserialize_with = "de_opt_i32")]
    pub min_rewatch: Option<i32>,
    pub personal_tag: Option<String>,
    #[serde(deserialize_with = "de_opt_uuid")]
    pub collection_id: Option<Uuid>,
    pub smart_playlist_id: Option<String>,
    pub person_name: Option<String>,
    pub region: Option<String>,
    pub kids_category: Option<String>,
    pub kids_sub: Option<String>,
    pub midnight_tier: Option<String>,
    pub midnight_region: Option<String>,
    pub quality_tier: Option<String>,
    #[serde(deserialize_with = "de_opt_bool")]
    pub only_anim: Option<bool>,
    #[serde(deserialize_with = "de_opt_bool")]
    pub exclude_anim: Option<bool>,
    #[serde(deserialize_with = "de_opt_bool")]
    pub hide_adult: Option<bool>,
    #[serde(deserialize_with = "de_opt_bool")]
    pub standard_av_only: Option<bool>,
    #[serde(deserialize_with = "de_opt_bool")]
    pub group_series: Option<bool>,
    pub sort_by: Option<String>,
    pub sort_order: Option<String>,
    pub adult_mode: Option<String>,
    pub space: Option<String>,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
pub struct SpaceOnlyQuery {
    pub adult_mode: Option<String>,
    pub space: Option<String>,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
pub struct FlagToggleBody {
    pub value: bool,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
pub struct QuickRateBody {
    #[serde(deserialize_with = "de_opt_i32")]
    pub personal_rating: Option<i32>,
    #[serde(deserialize_with = "de_opt_bool")]
    pub rewatch_worthy: Option<bool>,
    pub personal_note: Option<String>,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
pub struct ReviewBody {
    #[serde(deserialize_with = "de_opt_i32")]
    pub personal_rating: Option<i32>,
    #[serde(deserialize_with = "de_opt_bool")]
    pub rewatch_worthy: Option<bool>,
    #[serde(deserialize_with = "de_opt_i32")]
    pub rewatch_count: Option<i32>,
    pub personal_tags: Option<Vec<String>>,
    pub personal_note: Option<String>,
    pub personal_review: Option<String>,
    #[serde(deserialize_with = "de_opt_bool")]
    pub is_pinned: Option<bool>,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
pub struct CategoryBody {
    #[serde(alias = "category")]
    pub primary_category: String,
    pub sub_category: Option<String>,
    #[serde(deserialize_with = "de_opt_bool")]
    pub locked: Option<bool>,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
pub struct MetadataPatchBody {
    #[serde(alias = "canonical_title")]
    pub title: Option<String>,
    pub original_title: Option<String>,
    #[serde(deserialize_with = "de_opt_i32")]
    pub year: Option<i32>,
    pub media_type: Option<String>,
    #[serde(deserialize_with = "de_opt_string_or_num")]
    pub tmdb_id: Option<String>,
    pub imdb_id: Option<String>,
    pub overview: Option<String>,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
pub struct MidnightTierBody {
    #[serde(alias = "midnight_tier")]
    pub tier: String,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
pub struct TombstoneCreateBody {
    pub reason: Option<String>,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
pub struct MpSubscribeBody {
    #[serde(deserialize_with = "de_opt_i32")]
    pub season: Option<i32>,
    pub adult_mode: Option<String>,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
pub struct StreamsQuery {
    #[serde(deserialize_with = "de_opt_bool")]
    pub refresh: Option<bool>,
    pub episode_id: Option<String>,
    #[serde(deserialize_with = "de_opt_bool")]
    pub include_all: Option<bool>,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
pub struct PreferredStreamBody {
    #[serde(alias = "media_source_id")]
    pub stream_key: String,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
pub struct CustomBackupLineBody {
    pub label: String,
    pub url: String,
    pub quality: String,
    pub source_id: String,
    pub remote_item_id: String,
    pub remote_media_source_id: String,
    pub container: String,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
pub struct TmdbCandidatesQuery {
    pub q: Option<String>,
    #[serde(deserialize_with = "de_opt_i32")]
    pub year: Option<i32>,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
pub struct BindTmdbBody {
    #[serde(deserialize_with = "de_string_or_num")]
    pub tmdb_id: String,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
pub struct MergeIntoBody {
    #[serde(alias = "target_work_id")]
    pub into_work_id: String,
    pub confirm_same_work: bool,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
pub struct BatchWorksActionBody {
    pub work_ids: Vec<String>,
    pub action: String,
    #[serde(alias = "primary_category")]
    pub category: Option<String>,
    pub collection_id: Option<String>,
    pub reason: Option<String>,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
pub struct BatchProviderProbeBody {
    pub work_ids: Vec<String>,
    pub force_refresh: bool,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
pub struct AvReclassifyQuery {
    #[serde(deserialize_with = "de_opt_bool")]
    pub clean_empty_shells: Option<bool>,
}

// ============================================================================
// 内部数据库投影行
// ============================================================================

#[derive(Debug, FromRow)]
struct EpisodeDetailRow {
    episode_id: Uuid,
    season_number: i32,
    episode_number: i32,
    title: String,
    overview: String,
    meta_json: Value,
    best_quality: String,
    is_played: bool,
    playback_position_ticks: i64,
    last_played_at: Option<DateTime<Utc>>,
    last_played_source: Option<String>,
}

#[derive(Debug, FromRow)]
struct ResourceDetailRow {
    resource_id: Uuid,
    source_id: Uuid,
    source_name: String,
    emby_item_id: String,
    media_source_id: String,
    file_name: String,
    container: String,
    size_bytes: i64,
    bitrate: i64,
    width: i32,
    height: i32,
    video_codec: String,
    dynamic_range: String,
    source_type: String,
    censor_edition: Option<String>,
    zh_sub_type: Option<String>,
    availability: String,
    missing_streak: i32,
    last_seen_at: DateTime<Utc>,
}

#[derive(Debug, FromRow)]
struct ExternalIdRow {
    id: Uuid,
    provider: String,
    provider_scope: String,
    external_id: String,
    source_key: String,
    is_primary: bool,
    confidence: f64,
}

#[derive(Debug, FromRow)]
struct WqLiteWorkRow {
    work_id: Uuid,
    media_type: String,
    primary_category: String,
    classification_state: Option<String>,
    review_status: Option<String>,
    is_favorite: bool,
    is_played: bool,
    playback_position_ticks: Option<i64>,
    meta_json: Value,
}

#[derive(Debug, FromRow)]
struct WqLiteEpRow {
    episode_id: Uuid,
    work_id: Uuid,
    is_played: bool,
    playback_position_ticks: i64,
    runtime_ticks_text: Option<String>,
}

#[derive(Debug, FromRow)]
struct WqLiteUserWorkRow {
    work_id: Uuid,
    queue_manual: bool,
    queue_override: String,
    is_favorite: bool,
    favorite_intent: String,
    is_played: bool,
    playback_position_ticks: i64,
}

#[derive(Debug, FromRow)]
struct WqLiteUserEpRow {
    episode_id: Uuid,
    is_played: bool,
    playback_position_ticks: i64,
}

// ============================================================================
// 通用纯逻辑辅助（地区、年代、画质、午夜分级、智能片单、AV 分类与系列排序）
// ============================================================================

fn normalize_region_code(raw: &str) -> String {
    let t = raw.trim();
    match t {
        "大陆" => "cn".into(),
        "港台" => "hktw".into(),
        "欧美" => "western".into(),
        "韩国" => "kr".into(),
        "日本" => "jp".into(),
        "东南亚" => "sea".into(),
        "其他" => "other".into(),
        _ => {
            let low = t.to_ascii_lowercase();
            if low == "west" {
                "western".into()
            } else {
                low
            }
        }
    }
}

fn work_region_decision_code(w: &WorkRow, midnight: bool) -> &'static str {
    region_decision(
        w.sub_category.as_deref(),
        w.category_locked,
        &w.category_source,
        &w.tmdb_id,
        &w.imdb_id,
        &w.origin_country,
        &w.original_title,
        &w.overview,
        midnight,
    )
}

fn work_matches_decade(year: Option<i32>, decade: &str) -> bool {
    let d = decade.trim();
    if d.is_empty() {
        return true;
    }
    let Some(y) = year else {
        return false;
    };
    match d {
        "2020s" => y >= 2020,
        "2010s" => (2010..=2019).contains(&y),
        "2000s" => (2000..=2009).contains(&y),
        "1990s" | "90s" => (1990..=1999).contains(&y),
        "classic" => y < 1990,
        other => {
            if let Ok(start) = other.trim_end_matches('s').parse::<i32>() {
                y >= start && y < start + 10
            } else {
                true
            }
        }
    }
}

fn midnight_quality_tier(w: &WorkRow, curated_high_wids: &HashSet<Uuid>) -> &'static str {
    if let Some(manual) = w
        .meta_json
        .get("midnight_tier")
        .and_then(Value::as_str)
        .map(|s| s.trim().to_ascii_lowercase())
    {
        if manual == "art" {
            return "art";
        }
        if manual == "adult" {
            return "adult";
        }
    }
    if curated_high_wids.contains(&w.work_id) {
        return "art";
    }
    if w.personal_rating.unwrap_or(0.0) >= 8.0 {
        return "art";
    }
    let rating = w.rating.unwrap_or(0.0);
    let votes = w
        .meta_json
        .get("tmdb_vote_count")
        .or_else(|| w.meta_json.get("vote_count"))
        .and_then(Value::as_i64)
        .unwrap_or(0);
    if rating >= 6.8 && votes >= 100 {
        return "art";
    }
    "adult"
}

fn work_matches_quality_tier(w: &WorkRow, qt: &str) -> bool {
    if qt.is_empty() {
        return true;
    }
    let p_bq = w
        .meta_json
        .get("provider_best_quality")
        .and_then(Value::as_str)
        .unwrap_or("");
    let bq = format!("{} {}", w.best_quality, p_bq).to_ascii_uppercase();
    let is_4k = bq.contains("2160") || bq.contains("4K");
    let is_hdr = bq.contains("DV")
        || bq.contains("DOLBY")
        || bq.contains("HDR")
        || bq.contains("HLG");
    let is_1080 = bq.contains("1080");
    match qt {
        "4k" => is_4k,
        "hdr_dv" => is_hdr,
        "1080p" => !is_4k && is_1080,
        "low_res" => !is_4k,
        _ => true,
    }
}

fn is_anim_category(primary_category: &str) -> bool {
    matches!(
        primary_category,
        "动画电影" | "国漫" | "日漫" | "欧美动漫"
    )
}

fn is_loved_favorite_row(w: &WorkRow, _scope: SpaceScope) -> bool {
    w.is_favorite
}

fn work_is_playable(w: &WorkRow) -> bool {
    if w.asset_status == "owned" {
        return true;
    }
    if w.meta_json
        .get("provider_availability")
        .and_then(Value::as_str)
        == Some("available")
    {
        return true;
    }
    if let Some(cache) = w
        .meta_json
        .get("provider_streams_cache")
        .and_then(Value::as_object)
    {
        for entry in cache.values() {
            if entry
                .get("streams")
                .and_then(Value::as_array)
                .map(|a| !a.is_empty())
                .unwrap_or(false)
            {
                return true;
            }
        }
    }
    false
}

fn work_runtime_min(w: &WorkRow) -> Option<i64> {
    let ticks = w
        .meta_json
        .get("runtime_ticks")
        .and_then(|v| v.as_i64().or_else(|| v.as_f64().map(|f| f as i64)))
        .unwrap_or(0);
    if ticks > 0 {
        return Some(((ticks as f64) / 600_000_000.0).round().max(1.0) as i64);
    }
    let rt_min = w
        .meta_json
        .get("runtime_minutes")
        .or_else(|| w.meta_json.get("runtime"))
        .and_then(|v| v.as_i64().or_else(|| v.as_f64().map(|f| f as i64)))
        .unwrap_or(0);
    if rt_min > 0 {
        Some(rt_min)
    } else {
        None
    }
}

fn added_timestamp(w: &WorkRow) -> DateTime<Utc> {
    let parsed_dc = w
        .meta_json
        .get("date_created")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| s.len() >= 10)
        .and_then(|s| {
            DateTime::parse_from_rfc3339(s)
                .ok()
                .map(|d| d.with_timezone(&Utc))
                .or_else(|| {
                    chrono::NaiveDate::parse_from_str(&s[..10], "%Y-%m-%d")
                        .ok()
                        .and_then(|d| d.and_hms_opt(0, 0, 0))
                        .map(|ndt| DateTime::<Utc>::from_naive_utc_and_offset(ndt, Utc))
                })
        });
    match parsed_dc {
        Some(dc) if dc > w.first_seen_at => dc,
        _ => w.first_seen_at,
    }
}

fn av_work_matches_category(w: &WorkRow, am_opt: Option<&AvWorkMetaRow>, want: &str) -> bool {
    let target = want.trim();
    if target.is_empty() || target == "AV" {
        return true;
    }
    let Some(am) = am_opt else {
        return w.primary_category == target;
    };
    let empty_vc = json!([]);
    let pcat = am.primary_av_category.trim();
    let eff_vc = if w.category_locked && !pcat.is_empty() {
        &empty_vc
    } else {
        &am.version_categories
    };
    let matched = av_meta_matched_categories(pcat, eff_vc, am.has_zh_sub);
    if matched.contains(target) {
        return true;
    }
    if target == "中文字幕" {
        return am.has_zh_sub && matched.contains("日系 AV");
    }
    // 进一步走 av_ctx_matches_leaf 兜底精确规则（如 6 大类映射到子叶或素人/主播判定）
    let mut cats_set: HashSet<&str> = HashSet::new();
    if !pcat.is_empty() {
        cats_set.insert(pcat);
    }
    if !(w.category_locked && !pcat.is_empty()) {
        if let Some(arr) = am.version_categories.as_array() {
            for v in arr {
                if let Some(s) = v.as_str().map(str::trim).filter(|s| !s.is_empty()) {
                    cats_set.insert(s);
                }
            }
        }
    }
    let mut tags_set: HashSet<&str> = HashSet::new();
    if let Some(arr) = am.av_tags.as_array() {
        for v in arr {
            if let Some(s) = v.as_str().map(str::trim).filter(|s| !s.is_empty()) {
                tags_set.insert(s);
            }
        }
    }
    let code_up = am.canonical_code.trim().to_ascii_uppercase();
    let studio_low = am.studio.trim().to_ascii_lowercase();
    let group_low = am.creator_group.trim().to_ascii_lowercase();

    for &(grp, subs) in AV_CATEGORY_TREE {
        if target == grp {
            return subs.iter().any(|&leaf| {
                if leaf == "中文字幕" {
                    return false;
                }
                av_ctx_matches_leaf(
                    &cats_set,
                    &tags_set,
                    &code_up,
                    &studio_low,
                    &group_low,
                    pcat,
                    am.has_zh_sub,
                    leaf,
                    false,
                )
            });
        }
    }
    av_ctx_matches_leaf(
        &cats_set,
        &tags_set,
        &code_up,
        &studio_low,
        &group_low,
        pcat,
        am.has_zh_sub,
        target,
        false,
    )
}

fn work_in_sub_group(w: &WorkRow, sg: &str) -> bool {
    let cat = w.primary_category.as_str();
    let is_mid =
        cat == "午夜剧场" || w.classification_state.as_deref() == Some("midnight");
    match sg {
        "movie" => {
            matches!(
                cat,
                "华语电影" | "日韩电影" | "欧美电影" | "动画电影" | "其他电影"
            ) || (cat == "儿童片" && w.media_type.eq_ignore_ascii_case("movie"))
                || (is_mid && w.media_type.eq_ignore_ascii_case("movie"))
        }
        "tv" => {
            matches!(cat, "国产剧" | "日韩剧" | "欧美剧" | "其他剧集")
                || (is_mid && w.media_type.eq_ignore_ascii_case("tv"))
        }
        "anime" => {
            matches!(cat, "国漫" | "日漫" | "欧美动漫")
                || (cat == "儿童片" && !w.media_type.eq_ignore_ascii_case("movie"))
        }
        "variety" => cat == "综艺",
        "doc" => cat == "纪录片",
        "kids" => cat == "儿童片",
        "concert" => cat == "演唱会",
        "midnight" => cat == "午夜剧场",
        "doc_variety" => matches!(cat, "纪录片" | "综艺" | "演唱会"),
        _ => true,
    }
}

fn work_matches_cat_filter(
    w: &WorkRow,
    cf: &str,
    scope: SpaceScope,
    av_map: &HashMap<Uuid, AvWorkMetaRow>,
) -> bool {
    let want = cf.trim();
    if want.is_empty() {
        return true;
    }
    if matches!(scope, SpaceScope::Av) {
        return av_work_matches_category(w, av_map.get(&w.work_id), want);
    }
    if matches!(scope, SpaceScope::Midnight) {
        return match want {
            "午夜剧场" => true,
            "movie" | "电影" => w.media_type.eq_ignore_ascii_case("movie"),
            "tv" | "电视剧" => w.media_type.eq_ignore_ascii_case("tv"),
            _ => {
                let lbl = region_code_label(work_region_decision_code(w, true));
                lbl == want || w.sub_category.as_deref().unwrap_or("") == want
            }
        };
    }
    let norm = match want {
        "movie" => "电影",
        "tv" => "电视剧",
        "anime" => "动漫",
        "variety" => "综艺",
        "doc" => "纪录片",
        "kids" => "儿童片",
        "concert" => "演唱会",
        other => other,
    };
    match norm {
        "电影" => {
            matches!(
                w.primary_category.as_str(),
                "华语电影" | "欧美电影" | "日韩电影" | "动画电影" | "其他电影"
            ) || (w.primary_category == "儿童片" && w.media_type.eq_ignore_ascii_case("movie"))
        }
        "电视剧" => matches!(
            w.primary_category.as_str(),
            "欧美剧" | "日韩剧" | "国产剧" | "其他剧集"
        ),
        "动漫" => {
            matches!(w.primary_category.as_str(), "国漫" | "日漫" | "欧美动漫")
                || (w.primary_category == "儿童片" && !w.media_type.eq_ignore_ascii_case("movie"))
        }
        "综艺" | "纪录片" | "儿童片" | "演唱会" => w.primary_category == norm,
        _ => w.primary_category == norm,
    }
}

fn work_matches_person(
    w: &WorkRow,
    pn_low: &str,
    scope: SpaceScope,
    av_map: &HashMap<Uuid, AvWorkMetaRow>,
) -> bool {
    if pn_low.is_empty() {
        return true;
    }
    if let Some(arr) = w.meta_json.get("people").and_then(Value::as_array) {
        for p in arr {
            if let Some(nm) = p
                .get("Name")
                .or_else(|| p.get("name"))
                .and_then(Value::as_str)
            {
                let low = nm.trim().to_lowercase();
                if low == pn_low || low.contains(pn_low) {
                    return true;
                }
            }
        }
    }
    if matches!(scope, SpaceScope::Av) {
        if let Some(am) = av_map.get(&w.work_id) {
            if let Some(arr) = am.actresses.as_array() {
                for a in arr {
                    if let Some(s) = a.as_str() {
                        let low = s.trim().to_lowercase();
                        if low == pn_low || low.contains(pn_low) {
                            return true;
                        }
                    }
                }
            }
            let st_low = am.studio.trim().to_lowercase();
            if !st_low.is_empty() && (st_low == pn_low || st_low.contains(pn_low)) {
                return true;
            }
            let cg_low = am.creator_group.trim().to_lowercase();
            if !cg_low.is_empty() && (cg_low == pn_low || cg_low.contains(pn_low)) {
                return true;
            }
        }
        if let Some(arr) = w.meta_json.get("av_people").and_then(Value::as_array) {
            for p in arr {
                if let Some(nm) = p
                    .get("name")
                    .or_else(|| p.get("Name"))
                    .and_then(Value::as_str)
                {
                    let low = nm.trim().to_lowercase();
                    if low == pn_low || low.contains(pn_low) {
                        return true;
                    }
                }
            }
        }
    }
    false
}

/// 从 `WorkRow` 与可选 `AvWorkMetaRow` 提取有效 AV 系列名（对齐 Python `_extract_av_series_name`）。
fn extract_av_series_name(w: &WorkRow, am: Option<&AvWorkMetaRow>) -> String {
    if let Some(m) = am {
        let sn = av_extract_series_name_from_tags(&m.av_tags, &m.primary_av_category);
        if !sn.is_empty() {
            return sn;
        }
        if !AV_SERIES_FOLD_CATS.contains(&m.primary_av_category.trim()) {
            return String::new();
        }
    }
    // 兜底检查 meta_json.raw_tags
    let Some(raw_tags) = w.meta_json.get("raw_tags") else {
        return String::new();
    };
    let mut pcat = am
        .map(|m| m.primary_av_category.trim().to_string())
        .unwrap_or_default();
    if pcat.is_empty() {
        if let Some(arr) = raw_tags.as_array() {
            for t in arr {
                if let Some(s) = t.as_str().map(str::trim) {
                    if let Some(rest) = s.strip_prefix("VL分类:") {
                        pcat = rest.trim().to_string();
                        break;
                    }
                }
            }
        }
    }
    av_extract_series_name_from_tags(raw_tags, &pcat)
}

fn extract_yyyymmdd_from_title(title: &str) -> String {
    let bytes = title.as_bytes();
    if bytes.len() < 8 {
        return String::new();
    }
    for i in 0..=bytes.len() - 8 {
        let sl = &bytes[i..i + 8];
        if sl.iter().all(|b| b.is_ascii_digit())
            && sl[0] == b'2'
            && sl[1] == b'0'
        {
            let mm = (sl[4] - b'0') * 10 + (sl[5] - b'0');
            let dd = (sl[6] - b'0') * 10 + (sl[7] - b'0');
            if (1..=12).contains(&mm) && (1..=31).contains(&dd) {
                let y = std::str::from_utf8(&sl[0..4]).unwrap_or("");
                let m = std::str::from_utf8(&sl[4..6]).unwrap_or("");
                let d = std::str::from_utf8(&sl[6..8]).unwrap_or("");
                return format!("{y}-{m}-{d}");
            }
        }
    }
    String::new()
}

fn natural_sort_tokens(s: &str) -> Vec<(u8, i64, String)> {
    let mut out = Vec::new();
    let mut chars = s.chars().peekable();
    while let Some(&c) = chars.peek() {
        if c.is_ascii_digit() {
            let mut num = String::new();
            while let Some(&d) = chars.peek() {
                if d.is_ascii_digit() {
                    num.push(d);
                    chars.next();
                } else {
                    break;
                }
            }
            out.push((0, num.parse::<i64>().unwrap_or(0), String::new()));
        } else {
            let mut txt = String::new();
            while let Some(&ch) = chars.peek() {
                if !ch.is_ascii_digit() {
                    txt.push(ch.to_ascii_lowercase());
                    chars.next();
                } else {
                    break;
                }
            }
            out.push((1, 0, txt));
        }
    }
    out
}

fn av_series_date_key(w: &WorkRow, am: Option<&AvWorkMetaRow>) -> String {
    if let Some(m) = am {
        let rd = m.release_date.trim();
        if !rd.is_empty() {
            return rd.chars().take(10).collect();
        }
    }
    if let Some(pd) = w
        .meta_json
        .get("premiere_date")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        return pd.chars().take(10).collect();
    }
    let from_t = extract_yyyymmdd_from_title(&w.canonical_title);
    if !from_t.is_empty() {
        return from_t;
    }
    if let Some(y) = w.year {
        return format!("{y}-01-01");
    }
    String::new()
}

fn sort_av_series_members(
    members: &mut [WorkRow],
    meta_map: &HashMap<Uuid, AvWorkMetaRow>,
) {
    members.sort_by(|a, b| {
        let da = av_series_date_key(a, meta_map.get(&a.work_id));
        let db = av_series_date_key(b, meta_map.get(&b.work_id));
        let ka = (
            if da.is_empty() { 1u8 } else { 0u8 },
            da,
            natural_sort_tokens(&a.canonical_title),
        );
        let kb = (
            if db.is_empty() { 1u8 } else { 0u8 },
            db,
            natural_sort_tokens(&b.canonical_title),
        );
        ka.cmp(&kb)
    });
}

/// 计算当前空间下「待观看（queued）」集合（1:1 对齐 Python `watch_queue.py` 中 `item_bucket == "queued"` 逻辑）。
async fn compute_queued_work_ids(
    pool: &PgPool,
    user: &super::CurrentUser,
    scope: SpaceScope,
) -> VlResult<HashSet<Uuid>> {
    let is_admin = user.is_admin();
    let uid_opt = user.user_id;
    let is_av_scope = matches!(scope, SpaceScope::Av);

    let mut wk_qb = QueryBuilder::new(
        "SELECT w.work_id, w.media_type, w.primary_category, w.classification_state, \
                w.review_status, w.is_favorite, w.is_played, w.playback_position_ticks, \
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
            wk_qb.push(" AND COALESCE(w.classification_state, 'normal') <> 'av'");
            wk_qb.push(" AND COALESCE(w.primary_category, '') <> 'AV'");
        }
    }

    let works_fut = wk_qb.build_query_as::<WqLiteWorkRow>().fetch_all(pool);
    let eps_fut = async {
        if is_av_scope {
            return Vec::<WqLiteEpRow>::new();
        }
        sqlx::query_as::<_, WqLiteEpRow>(
            "SELECT episode_id, work_id, is_played, \
                    COALESCE(playback_position_ticks, 0)::bigint AS playback_position_ticks, \
                    meta_json->>'runtime_ticks' AS runtime_ticks_text \
             FROM episodes WHERE season_number >= 1",
        )
        .fetch_all(pool)
        .await
        .unwrap_or_default()
    };
    let subs_fut = async {
        if !is_admin || is_av_scope {
            return Vec::<(Uuid,)>::new();
        }
        sqlx::query_as(
            "SELECT DISTINCT work_id FROM subscription_intents \
             WHERE work_id IS NOT NULL AND status IN ('active', 'paused')",
        )
        .fetch_all(pool)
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
        .fetch_all(pool)
        .await
        .unwrap_or_default()
    };
    let ws_fut = async {
        sqlx::query_as::<_, (Uuid, String)>(
            "SELECT work_id, COALESCE(status, '') FROM watch_state",
        )
        .fetch_all(pool)
        .await
        .unwrap_or_default()
    };
    let uws_fut = async {
        if is_admin {
            return Vec::<WqLiteUserWorkRow>::new();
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
                    COALESCE(playback_position_ticks, 0)::bigint AS playback_position_ticks \
             FROM user_work_state WHERE user_id = $1",
        )
        .bind(uid)
        .fetch_all(pool)
        .await
        .unwrap_or_default()
    };
    let ues_fut = async {
        if is_admin || is_av_scope {
            return Vec::<WqLiteUserEpRow>::new();
        }
        let Some(uid) = uid_opt else {
            return Vec::new();
        };
        sqlx::query_as(
            "SELECT episode_id, COALESCE(is_played, FALSE) AS is_played, \
                    COALESCE(playback_position_ticks, 0)::bigint AS playback_position_ticks \
             FROM user_episode_state WHERE user_id = $1",
        )
        .bind(uid)
        .fetch_all(pool)
        .await
        .unwrap_or_default()
    };

    let (works_res, mut all_eps, sub_rows, intake_rows, ws_rows, uws_rows, ues_rows) =
        tokio::join!(works_fut, eps_fut, subs_fut, intake_fut, ws_fut, uws_fut, ues_fut);
    let works = works_res.map_err(|e| VlError::Db(format!("计算待观看集合失败: {e}")))?;

    let sub_set: HashSet<Uuid> = sub_rows.into_iter().map(|(id,)| id).collect();
    let ws_status_map: HashMap<Uuid, String> = ws_rows.into_iter().collect();
    let mut manual_set: HashSet<Uuid> = HashSet::new();
    let mut tracked_set: HashSet<Uuid> = HashSet::new();
    let mut override_set: HashSet<Uuid> = HashSet::new();

    for (wid, kind, key, label) in intake_rows {
        if kind == "watch_queue" {
            if key == "manual" {
                manual_set.insert(wid);
                tracked_set.insert(wid);
            } else if key == "dismissed" || key == "snoozed" {
                override_set.insert(wid);
            }
        } else if kind == "trakt_watchlist"
            || label.contains("想看")
            || label.to_ascii_lowercase().contains("watchlist")
        {
            tracked_set.insert(wid);
        }
    }

    let mut uws_map: HashMap<Uuid, WqLiteUserWorkRow> = HashMap::new();
    for uws in uws_rows {
        if uws.queue_manual {
            manual_set.insert(uws.work_id);
            tracked_set.insert(uws.work_id);
        }
        if uws.queue_override == "dismissed" || uws.queue_override == "snoozed" {
            override_set.insert(uws.work_id);
        }
        uws_map.insert(uws.work_id, uws);
    }

    if !ues_rows.is_empty() {
        let ues_map: HashMap<Uuid, WqLiteUserEpRow> =
            ues_rows.into_iter().map(|r| (r.episode_id, r)).collect();
        for ep in &mut all_eps {
            if let Some(u) = ues_map.get(&ep.episode_id) {
                ep.is_played = u.is_played;
                ep.playback_position_ticks = u.playback_position_ticks;
            }
        }
    }

    let progress_started = |ticks: i64, runtime_ticks: i64| -> bool {
        if ticks <= 0 {
            return false;
        }
        if ticks >= WQ_MIN_PROGRESS_TICKS {
            return true;
        }
        runtime_ticks > 0 && (ticks as f64 / runtime_ticks as f64) >= 0.02
    };

    let mut started_tv_works: HashSet<Uuid> = HashSet::new();
    let mut has_eps_works: HashSet<Uuid> = HashSet::new();
    for ep in &all_eps {
        has_eps_works.insert(ep.work_id);
        if ep.is_played {
            started_tv_works.insert(ep.work_id);
            continue;
        }
        let ep_rt = ep
            .runtime_ticks_text
            .as_deref()
            .and_then(|s| s.trim().parse::<f64>().ok())
            .map(|f| f as i64)
            .unwrap_or(0);
        if progress_started(ep.playback_position_ticks, ep_rt) {
            started_tv_works.insert(ep.work_id);
        }
    }

    let mut queued = HashSet::new();
    for w in works {
        if override_set.contains(&w.work_id) {
            continue;
        }
        let is_av =
            w.classification_state.as_deref() == Some("av") || w.primary_category == "AV";
        let is_midnight = !is_av
            && (w.classification_state.as_deref() == Some("midnight")
                || w.primary_category == "午夜剧场");
        let is_pending = w.review_status.as_deref() == Some("pending");

        match scope {
            SpaceScope::Av if !is_av => continue,
            SpaceScope::Midnight if !is_midnight || is_av => continue,
            SpaceScope::Regular => {
                if is_av || is_pending || (is_midnight && !manual_set.contains(&w.work_id)) {
                    continue;
                }
            }
            _ => {}
        }

        let (_eff_fav, eff_played, eff_pos) = match uws_map.get(&w.work_id) {
            Some(u) => (u.is_favorite, u.is_played, u.playback_position_ticks),
            None => (
                w.is_favorite,
                w.is_played,
                w.playback_position_ticks.unwrap_or(0),
            ),
        };
        let meta_override = w
            .meta_json
            .get("queue_override")
            .and_then(Value::as_str)
            .unwrap_or("");
        if meta_override == "dismissed" || meta_override == "snoozed" {
            continue;
        }
        let explicit_ws = w
            .meta_json
            .get("watch_status")
            .and_then(Value::as_str)
            .map(|s| s.trim().to_ascii_lowercase())
            .filter(|s| !s.is_empty())
            .or_else(|| ws_status_map.get(&w.work_id).map(|s| s.trim().to_ascii_lowercase()))
            .unwrap_or_default();
        if explicit_ws == "none" || explicit_ws == "watching" || explicit_ws == "watched" {
            continue;
        }
        let meta_manual = w
            .meta_json
            .get("queue_manual")
            .and_then(Value::as_bool)
            .unwrap_or(false);
        let tracked = tracked_set.contains(&w.work_id)
            || sub_set.contains(&w.work_id)
            || explicit_ws == "want"
            || meta_manual;
        if !tracked {
            continue;
        }
        let runtime = w
            .meta_json
            .get("runtime_ticks")
            .and_then(|v| v.as_i64().or_else(|| v.as_f64().map(|f| f as i64)))
            .unwrap_or(0);
        let started = if w.media_type.eq_ignore_ascii_case("movie") {
            eff_played || progress_started(eff_pos, runtime)
        } else {
            started_tv_works.contains(&w.work_id)
                || progress_started(eff_pos, runtime)
                || (!has_eps_works.contains(&w.work_id) && eff_played)
        };
        if !started {
            queued.insert(w.work_id);
        }
    }
    Ok(queued)
}

/// 智能规则片单求值器（1:1 对齐 Python `services/smart_playlists.py:eval_smart_playlist_works`）。
pub(crate) fn eval_smart_playlist_rule(
    rows: Vec<WorkRow>,
    rule: &Value,
    curated_erotic_wids: &HashSet<Uuid>,
) -> Vec<WorkRow> {
    let top_group = rule
        .get("top_group")
        .or_else(|| rule.get("category"))
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    let region_want = rule
        .get("region")
        .and_then(Value::as_str)
        .map(normalize_region_code)
        .unwrap_or_default();
    let decade = rule
        .get("decade")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    let year_min = rule
        .get("year_min")
        .and_then(|v| v.as_i64().or_else(|| v.as_str().and_then(|s| s.parse().ok())))
        .filter(|&y| y > 0)
        .map(|y| y as i32);
    let year_max = rule
        .get("year_max")
        .and_then(|v| v.as_i64().or_else(|| v.as_str().and_then(|s| s.parse().ok())))
        .filter(|&y| y > 0)
        .map(|y| y as i32);
    let watched_status = rule
        .get("watched_status")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    let only_4k = rule.get("only_4k").and_then(Value::as_bool).unwrap_or(false);
    let qt_raw = rule
        .get("quality_tier")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_ascii_lowercase();
    let qt = if !qt_raw.is_empty() {
        qt_raw
    } else if only_4k {
        "4k".to_string()
    } else {
        String::new()
    };
    let only_playable = rule
        .get("only_playable")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let only_anim = rule
        .get("only_anim")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let only_favorite = rule
        .get("only_favorite")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let only_rewatch = rule
        .get("only_rewatch")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let min_rating = rule
        .get("min_rating")
        .and_then(|v| v.as_f64().or_else(|| v.as_str().and_then(|s| s.parse().ok())))
        .unwrap_or(0.0);
    let min_personal_rating = rule
        .get("min_personal_rating")
        .and_then(|v| v.as_f64().or_else(|| v.as_str().and_then(|s| s.parse().ok())))
        .unwrap_or(0.0);
    let min_diff_vs_public = rule
        .get("min_diff_vs_public")
        .and_then(|v| v.as_f64().or_else(|| v.as_str().and_then(|s| s.parse().ok())));
    let max_runtime_min = rule
        .get("max_runtime_min")
        .and_then(|v| v.as_i64().or_else(|| v.as_str().and_then(|s| s.parse().ok())))
        .filter(|&n| n > 0);
    let min_days_since_played = rule
        .get("min_days_since_played")
        .and_then(|v| v.as_i64().or_else(|| v.as_str().and_then(|s| s.parse().ok())))
        .filter(|&n| n > 0);
    let midnight_tier_want = rule
        .get("midnight_tier")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_ascii_lowercase();
    let allow_midnight = top_group == "午夜剧场" || !midnight_tier_want.is_empty();
    let sort_by = rule
        .get("sort_by")
        .and_then(Value::as_str)
        .unwrap_or("rating")
        .trim();
    let limit = rule
        .get("limit")
        .and_then(|v| v.as_i64().or_else(|| v.as_str().and_then(|s| s.parse().ok())))
        .unwrap_or(0)
        .clamp(0, 500) as usize;

    let now = Utc::now();
    let mut out: Vec<WorkRow> = Vec::new();
    for w in rows {
        if is_av_work(w.classification_state.as_deref(), &w.primary_category)
            || w.review_status.as_deref() == Some("pending")
        {
            continue;
        }
        let is_mid = w.classification_state.as_deref() == Some("midnight")
            || w.primary_category == "午夜剧场";
        if !allow_midnight && is_mid {
            continue;
        }
        if !top_group.is_empty()
            && category_top_group(&w.primary_category, &w.media_type) != top_group
        {
            continue;
        }
        if !region_want.is_empty()
            && work_region_decision_code(&w, is_mid) != region_want.as_str()
        {
            continue;
        }
        if year_min.is_some() || year_max.is_some() {
            let Some(y) = w.year else { continue };
            if let Some(lo) = year_min {
                if y < lo {
                    continue;
                }
            }
            if let Some(hi) = year_max {
                if y > hi {
                    continue;
                }
            }
        } else if !decade.is_empty() && !work_matches_decade(w.year, decade) {
            continue;
        }
        match watched_status {
            "unwatched" => {
                if w.is_played || w.playback_position_ticks.unwrap_or(0) > 0 {
                    continue;
                }
            }
            "watched" => {
                if !w.is_played {
                    continue;
                }
            }
            "watching" => {
                if w.is_played || w.playback_position_ticks.unwrap_or(0) <= 0 {
                    continue;
                }
            }
            _ => {}
        }
        if !qt.is_empty() && !work_matches_quality_tier(&w, &qt) {
            continue;
        }
        if only_playable && !work_is_playable(&w) {
            continue;
        }
        if only_anim && !is_anim_category(&w.primary_category) {
            continue;
        }
        if only_favorite {
            let ws = work_space_of(w.classification_state.as_deref(), &w.primary_category);
            if !is_loved_favorite_row(&w, ws) {
                continue;
            }
        }
        if only_rewatch
            && !(w.rewatch_worthy.unwrap_or(false) || w.personal_rating.unwrap_or(0.0) >= 9.0)
        {
            continue;
        }
        if min_rating > 0.0 && w.rating.unwrap_or(0.0) < min_rating {
            continue;
        }
        let pr = w.personal_rating.unwrap_or(0.0);
        if min_personal_rating > 0.0 && pr < min_personal_rating {
            continue;
        }
        if let Some(min_diff) = min_diff_vs_public {
            let Some(pub_r) = w.rating else { continue };
            if pr <= 0.0 || pub_r <= 0.0 || (pr - pub_r) < min_diff {
                continue;
            }
        }
        if let Some(max_rt) = max_runtime_min {
            match work_runtime_min(&w) {
                Some(rt) if rt <= max_rt => {}
                _ => continue,
            }
        }
        if let Some(days) = min_days_since_played {
            if let Some(lp) = w.last_played_at {
                if (now - lp) < chrono::Duration::days(days) {
                    continue;
                }
            }
        }
        if !midnight_tier_want.is_empty() {
            if !is_mid {
                continue;
            }
            if midnight_quality_tier(&w, curated_erotic_wids) != midnight_tier_want.as_str() {
                continue;
            }
        }
        out.push(w);
    }

    match sort_by {
        "my_rating" | "personal_rating" => {
            out.sort_by(|a, b| {
                b.personal_rating
                    .unwrap_or(-1.0)
                    .total_cmp(&a.personal_rating.unwrap_or(-1.0))
                    .then_with(|| b.rating.unwrap_or(-1.0).total_cmp(&a.rating.unwrap_or(-1.0)))
                    .then_with(|| b.year.unwrap_or(0).cmp(&a.year.unwrap_or(0)))
            });
        }
        "year" => {
            out.sort_by(|a, b| {
                b.year
                    .unwrap_or(0)
                    .cmp(&a.year.unwrap_or(0))
                    .then_with(|| b.rating.unwrap_or(-1.0).total_cmp(&a.rating.unwrap_or(-1.0)))
            });
        }
        "recent" => {
            out.sort_by(|a, b| b.last_seen_at.cmp(&a.last_seen_at));
        }
        "runtime" => {
            out.sort_by(|a, b| {
                work_runtime_min(a)
                    .unwrap_or(9999)
                    .cmp(&work_runtime_min(b).unwrap_or(9999))
                    .then_with(|| b.rating.unwrap_or(-1.0).total_cmp(&a.rating.unwrap_or(-1.0)))
            });
        }
        "diff" => {
            out.sort_by(|a, b| {
                let da = a.personal_rating.unwrap_or(0.0) - a.rating.unwrap_or(0.0);
                let db = b.personal_rating.unwrap_or(0.0) - b.rating.unwrap_or(0.0);
                db.total_cmp(&da).then_with(|| {
                    b.personal_rating
                        .unwrap_or(-1.0)
                        .total_cmp(&a.personal_rating.unwrap_or(-1.0))
                })
            });
        }
        "stale_played" => {
            out.sort_by(|a, b| a.last_played_at.cmp(&b.last_played_at));
        }
        "random" => {
            let seed = Utc::now().timestamp_nanos_opt().unwrap_or(1) as u64;
            out.sort_by_key(|w| {
                let b = w.work_id.as_bytes();
                let v = u64::from_le_bytes([b[0], b[1], b[2], b[3], b[4], b[5], b[6], b[7]]);
                v.wrapping_mul(6364136223846793005).wrapping_add(seed)
            });
        }
        _ => {
            // rating 默认排序
            out.sort_by(|a, b| {
                b.rating
                    .unwrap_or(-1.0)
                    .total_cmp(&a.rating.unwrap_or(-1.0))
                    .then_with(|| {
                        b.personal_rating
                            .unwrap_or(-1.0)
                            .total_cmp(&a.personal_rating.unwrap_or(-1.0))
                    })
                    .then_with(|| b.year.unwrap_or(0).cmp(&a.year.unwrap_or(0)))
            });
        }
    }

    if limit > 0 && out.len() > limit {
        out.truncate(limit);
    }
    out
}

pub(crate) async fn load_curated_erotic_ids(pool: &PgPool) -> HashSet<Uuid> {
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

/// 解析 TMDB API Key（优先环境变量，再解密 `app_state.tmdb_settings.api_key`）。
pub(crate) async fn resolve_tmdb_api_key(st: &WebState) -> Option<String> {
    let env_k = st.cfg.tmdb_api_key.trim();
    if !env_k.is_empty() {
        return Some(env_k.to_string());
    }
    let db_val = get_state(&st.pool, "tmdb_settings").await.ok().flatten()?;
    let raw = db_val.get("api_key").and_then(Value::as_str)?.trim();
    if raw.is_empty() {
        return None;
    }
    let dec = vl_core::vault::decrypt_value(Some(&st.cfg.secret_dir), raw);
    let trimmed = dec.trim();
    if trimmed.is_empty() {
        None
    } else {
        Some(trimmed.to_string())
    }
}

pub(crate) async fn is_tmdb_configured(st: &WebState) -> bool {
    resolve_tmdb_api_key(st).await.is_some()
}

fn clean_match_title(raw: &str) -> String {
    let mut s = raw.trim().to_string();
    // 移除形如 (2024) / （2024） / (高清修复) 等括号注释
    let mut out = String::with_capacity(s.len());
    let chars: Vec<char> = s.chars().collect();
    let mut i = 0;
    while i < chars.len() {
        if chars[i] == '(' || chars[i] == '（' {
            let close = if chars[i] == '(' { ')' } else { '）' };
            if let Some(j) = chars[i + 1..].iter().position(|&c| c == close) {
                let inner: String = chars[i + 1..i + 1 + j].iter().collect();
                let it = inner.trim();
                let is_year = it.len() == 4
                    && it.chars().all(|c| c.is_ascii_digit())
                    && (it.starts_with("19") || it.starts_with("20"));
                let is_noise = ["更清晰", "高清", "修复", "未删减", "完整版"]
                    .iter()
                    .any(|k| it.contains(k));
                if is_year || is_noise {
                    out.push(' ');
                    i = i + 1 + j + 1;
                    continue;
                }
            }
        }
        out.push(chars[i]);
        i += 1;
    }
    // 折叠空白并修剪尾部标点
    s = out.split_whitespace().collect::<Vec<_>>().join(" ");
    s.trim_matches(|c: char| c == ' ' || c == '-' || c == '_' || c == '·')
        .to_string()
}

fn extract_year_from_text(text: &str) -> Option<i32> {
    let bytes = text.as_bytes();
    if bytes.len() < 4 {
        return None;
    }
    for i in 0..=bytes.len() - 4 {
        let sl = &bytes[i..i + 4];
        if sl.iter().all(|b| b.is_ascii_digit())
            && ((sl[0] == b'1' && sl[1] == b'9') || (sl[0] == b'2' && sl[1] == b'0'))
        {
            if let Ok(y) = std::str::from_utf8(sl).unwrap_or("").parse::<i32>() {
                if (1900..=2099).contains(&y) {
                    return Some(y);
                }
            }
        }
    }
    None
}

fn build_identity_fingerprint(w: &WorkRow, av_meta: Option<&AvWorkMetaRow>) -> String {
    if is_av_work(w.classification_state.as_deref(), &w.primary_category) {
        if let Some(code) = av_meta
            .map(|m| m.canonical_code.trim())
            .filter(|s| !s.is_empty())
        {
            return format!("av:code:{}", code.to_ascii_uppercase());
        }
        return format!("av:title:{}", w.canonical_title.trim().to_lowercase());
    }
    let mt = w.media_type.trim().to_ascii_lowercase();
    if !w.tmdb_id.trim().is_empty() {
        return format!("tmdb:{}:{}", mt, w.tmdb_id.trim());
    }
    if !w.imdb_id.trim().is_empty() {
        return format!("imdb:{}", w.imdb_id.trim().to_ascii_lowercase());
    }
    format!(
        "title:{}:{}:{}",
        mt,
        w.canonical_title.trim().to_lowercase(),
        w.year.unwrap_or(0)
    )
}

// ============================================================================
// 1. 作品列表：GET /api/v1/works（1:1 对齐 Python _list_works_uncached）
// ============================================================================

async fn list_works(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Query(q): Query<WorksListQuery>,
) -> VlResult<Json<Value>> {
    let user = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let scope = parse_space(q.space.as_deref(), q.adult_mode.as_deref());
    enforce_space(&user, scope)?;

    let page = q.page.unwrap_or(1).max(1);
    let page_size = q.page_size.unwrap_or(48).clamp(1, 200);
    let offset = (page - 1) * page_size;

    let cat_raw = q
        .primary_category
        .as_deref()
        .or(q.category.as_deref())
        .map(str::trim)
        .filter(|s| !s.is_empty());

    // 加载智能片单规则（如有）
    let mut sp_rule_active: Option<Value> = None;
    if let Some(sp_id) = q
        .smart_playlist_id
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        let items: Vec<Value> = get_state(&st.pool, "smart_playlists")
            .await?
            .and_then(|v| v.get("items").and_then(Value::as_array).cloned())
            .unwrap_or_default();
        if let Some(sp) = items
            .into_iter()
            .find(|x| x.get("id").and_then(Value::as_str) == Some(sp_id))
        {
            if let Some(rule) = sp.get("rule").filter(|v| v.is_object()) {
                sp_rule_active = Some(rule.clone());
            }
        }
    }

    // 计算观看队列集合（watching_total_ids & 仅在 category=="待观看" 时算 queued_ids）
    let wq_sets = compute_watch_queue_sets(&st.pool, &user, scope).await?;
    let watching_ids: HashSet<Uuid> = wq_sets.watching_total_ids;
    let queued_ids: Option<HashSet<Uuid>> = if cat_raw == Some("待观看") {
        Some(compute_queued_work_ids(&st.pool, &user, scope).await?)
    } else {
        None
    };

    // 若常规空间查「待审核」，强制返回 0 条（红线：常规纯净绝不暴露待审核）
    if cat_raw == Some("待审核") && matches!(scope, SpaceScope::Regular) {
        return Ok(Json(empty_works_list_response(scope, page, page_size)));
    }

    // 片单内排序映射
    let mut col_order_map: HashMap<Uuid, usize> = HashMap::new();
    if let Some(cid) = q.collection_id {
        let c_rows: Vec<(Uuid,)> = sqlx::query_as(
            "SELECT work_id FROM collection_items WHERE collection_id = $1 \
             ORDER BY sort_order ASC, created_at ASC",
        )
        .bind(cid)
        .fetch_all(&st.pool)
        .await
        .unwrap_or_default();
        for (idx, (wid,)) in c_rows.into_iter().enumerate() {
            col_order_map.insert(wid, idx);
        }
    }

    // 构建 SQL 基础查询（空间硬隔离 + 高选择度可下推条件）
    let mut qb = QueryBuilder::new(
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
    // 午夜空间查询「待审核」时展示所有非 AV 待审灰区（不要求已落入午夜剧场），对齐 Python 口径
    if cat_raw == Some("待审核") && matches!(scope, SpaceScope::Midnight) {
        qb.push(" AND w.merged_into_work_id IS NULL");
        qb.push(" AND NOT EXISTS (SELECT 1 FROM tombstones t WHERE t.work_id = w.work_id AND t.active = TRUE AND t.scope = 'work')");
        qb.push(" AND COALESCE(w.classification_state, 'normal') <> 'av'");
        qb.push(" AND COALESCE(w.primary_category, '') <> 'AV'");
    } else {
        push_space_filter(&mut qb, scope);
    }
    if q.hide_adult == Some(true) && !matches!(scope, SpaceScope::Av) {
        qb.push(" AND COALESCE(w.classification_state, 'normal') NOT IN ('midnight', 'av')");
        qb.push(" AND COALESCE(w.primary_category, '') NOT IN ('午夜剧场', 'AV')");
    }
    // P3 儿童模式强隔离（与 /regular/emby 共用同一套 Fail-Closed 过滤规则；支持一级 + 二级精准筛选）
    let mut kids_cat_handled_as_cat = false;
    if user.is_kids {
        vl_db::models::push_kids_work_filter(&mut qb, &user.kids_policy);
        let explicit_kcat = q
            .kids_category
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty());
        let mut active_kcat: Option<&str> = None;
        if let Some(kc) = explicit_kcat {
            vl_db::models::push_kids_category_filter(&mut qb, kc, &user.kids_policy);
            active_kcat = Some(kc);
        } else if let Some(cat) = cat_raw {
            if let Some((kkey, _, _)) = vl_db::models::kids_category_meta(cat) {
                vl_db::models::push_kids_category_filter(&mut qb, kkey, &user.kids_policy);
                kids_cat_handled_as_cat = true;
                active_kcat = Some(kkey);
            }
        }
        if let Some(ksub) = q.kids_sub.as_deref().map(str::trim).filter(|s| !s.is_empty()) {
            let eff_kcat = active_kcat.unwrap_or("");
            vl_db::models::push_kids_subcategory_filter(&mut qb, eff_kcat, ksub, &user.kids_policy);
        }
    }

    if let Some(mt) = q
        .media_type
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        qb.push(" AND lower(w.media_type) = lower(")
            .push_bind(mt.to_string())
            .push(")");
    }

    // 虚拟分类 & 常规/午夜 category SQL 下推（AV 分类在加载 av_work_meta 后精确过滤）
    let mut av_cat_filter_mem: Option<String> = None;
    if let Some(cat) = cat_raw.filter(|_| !kids_cat_handled_as_cat) {
        match cat {
            "百看不厌" => {
                qb.push(" AND (COALESCE(w.rewatch_worthy, FALSE) = TRUE OR COALESCE(w.personal_rating, 0) >= 9)");
            }
            "观看中" => {
                if watching_ids.is_empty() {
                    qb.push(" AND FALSE");
                } else {
                    let ids: Vec<Uuid> = watching_ids.iter().copied().collect();
                    qb.push(" AND w.work_id = ANY(").push_bind(ids).push(")");
                }
            }
            "待观看" => {
                let ids: Vec<Uuid> = queued_ids
                    .as_ref()
                    .map(|s| s.iter().copied().collect())
                    .unwrap_or_default();
                if ids.is_empty() {
                    qb.push(" AND FALSE");
                } else {
                    qb.push(" AND w.work_id = ANY(").push_bind(ids).push(")");
                }
            }
            "待审核" => {
                qb.push(" AND COALESCE(w.review_status, 'confirmed') = 'pending'");
            }
            "影视收藏" => {
                qb.push(" AND w.is_favorite = TRUE AND (COALESCE(w.classification_state, '') = 'av' OR COALESCE(w.meta_json->>'favorite_intent', '') <> 'want')");
            }
            _ if matches!(scope, SpaceScope::Av) => {
                if cat != "AV" {
                    av_cat_filter_mem = Some(cat.to_string());
                }
            }
            "电影" => {
                qb.push(" AND (w.primary_category IN ('华语电影', '欧美电影', '日韩电影', '动画电影', '其他电影') OR (w.primary_category = '儿童片' AND lower(w.media_type) = 'movie'))");
            }
            "电视剧" => {
                qb.push(" AND w.primary_category IN ('欧美剧', '日韩剧', '国产剧', '其他剧集')");
            }
            "动漫" => {
                qb.push(" AND (w.primary_category IN ('国漫', '日漫', '欧美动漫') OR (w.primary_category = '儿童片' AND lower(w.media_type) <> 'movie'))");
            }
            "午夜剧场" => {
                // 空间过滤已约束；若是常规空间兜底则匹配午夜剧场
                qb.push(" AND w.primary_category = '午夜剧场'");
            }
            other => {
                qb.push(" AND w.primary_category = ")
                    .push_bind(other.to_string());
            }
        }
    }

    if let Some(sub) = q
        .sub_category
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        qb.push(" AND w.sub_category = ")
            .push_bind(sub.to_string());
    }
    if let Some(yr) = q.year {
        if yr < 0 {
            qb.push(" AND COALESCE(w.year, 9999) <= ")
                .push_bind(yr.abs());
        } else if yr > 0 {
            qb.push(" AND w.year = ").push_bind(yr);
        }
    }
    if q.pinned_only == Some(true) {
        qb.push(" AND COALESCE(w.is_pinned, FALSE) = TRUE");
    }
    if q.rewatch_only == Some(true) {
        qb.push(" AND (COALESCE(w.rewatch_worthy, FALSE) = TRUE OR COALESCE(w.personal_rating, 0) >= 9)");
    }
    if let Some(mr) = q.min_rating.filter(|&v| v > 0.0) {
        qb.push(" AND COALESCE(w.rating, 0) >= ").push_bind(mr);
    }
    if let Some(mpr) = q.min_personal_rating.filter(|&v| v > 0) {
        qb.push(" AND COALESCE(w.personal_rating, 0) >= ")
            .push_bind(mpr as f64);
    }
    if let Some(mrw) = q.min_rewatch.filter(|&v| v > 0) {
        qb.push(" AND COALESCE(w.rewatch_count, 0) >= ")
            .push_bind(mrw);
    }
    if q.only_anim == Some(true) {
        qb.push(" AND w.primary_category IN ('动画电影', '国漫', '日漫', '欧美动漫')");
    } else if q.exclude_anim == Some(true) {
        qb.push(" AND w.primary_category <> '动画电影'");
    }
    if let Some(pt) = q
        .personal_tag
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        if pt == "10分殿堂" {
            qb.push(" AND COALESCE(w.personal_rating, 0) >= 10");
        } else {
            qb.push(" AND COALESCE(w.personal_tags, '[]'::jsonb) ? ")
                .push_bind(pt.to_string());
        }
    }
    if let Some(cid) = q.collection_id {
        qb.push(" AND EXISTS (SELECT 1 FROM collection_items ci WHERE ci.work_id = w.work_id AND ci.collection_id = ")
            .push_bind(cid)
            .push(")");
    }
    if q.only_zh_sub == Some(true) && matches!(scope, SpaceScope::Av) {
        qb.push(" AND EXISTS (SELECT 1 FROM av_work_meta avz WHERE avz.work_id = w.work_id AND avz.has_zh_sub = TRUE)");
    }
    if let Some(kw) = q.q.as_deref().map(str::trim).filter(|s| !s.is_empty()) {
        let pat = format!("%{kw}%");
        qb.push(" AND (w.canonical_title ILIKE ")
            .push_bind(pat.clone())
            .push(" OR w.original_title ILIKE ")
            .push_bind(pat.clone())
            .push(" OR w.tmdb_id ILIKE ")
            .push_bind(pat.clone())
            .push(" OR w.imdb_id ILIKE ")
            .push_bind(pat.clone());
        if matches!(scope, SpaceScope::Av) {
            qb.push(" OR EXISTS (SELECT 1 FROM av_work_meta avq WHERE avq.work_id = w.work_id AND (avq.canonical_code ILIKE ")
                .push_bind(pat.clone())
                .push(" OR avq.studio ILIKE ")
                .push_bind(pat.clone())
                .push(" OR avq.primary_av_category ILIKE ")
                .push_bind(pat.clone())
                .push(" OR avq.actresses::text ILIKE ")
                .push_bind(pat.clone())
                .push(" OR avq.av_tags::text ILIKE ")
                .push_bind(pat)
                .push("))");
        }
        qb.push(")");
    }

    let mut base_rows: Vec<WorkRow> = qb
        .build_query_as()
        .fetch_all(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("查询作品列表失败: {e}")))?;

    // 批量加载 AV 扩展元数据、疑似失联集合、午夜情色高分集合
    let av_map: HashMap<Uuid, AvWorkMetaRow> =
        if matches!(scope, SpaceScope::Av) && !base_rows.is_empty() {
            let ids: Vec<Uuid> = base_rows.iter().map(|r| r.work_id).collect();
            let av_rows: Vec<AvWorkMetaRow> = sqlx::query_as(
                "SELECT work_id, identity_track, canonical_code, actresses, studio, series_name, \
                        release_date, is_episodic, creator_group, duration_seconds, \
                        primary_av_category, version_categories, has_zh_sub, is_playable, \
                        av_tags, updated_at \
                 FROM av_work_meta WHERE work_id = ANY($1)",
            )
            .bind(&ids)
            .fetch_all(&st.pool)
            .await
            .unwrap_or_default();
            av_rows.into_iter().map(|m| (m.work_id, m)).collect()
        } else {
            HashMap::new()
        };

    let need_curated_erotic = matches!(scope, SpaceScope::Midnight)
        || q.midnight_tier
            .as_deref()
            .map(|s| !s.trim().is_empty())
            .unwrap_or(false)
        || sp_rule_active
            .as_ref()
            .and_then(|r| r.get("midnight_tier").and_then(Value::as_str))
            .map(|s| !s.trim().is_empty())
            .unwrap_or(false);
    let curated_erotic_wids = if need_curated_erotic {
        load_curated_erotic_ids(&st.pool).await
    } else {
        HashSet::new()
    };

    let stale_ids: HashSet<Uuid> = if !base_rows.is_empty() {
        let rows: Vec<(Uuid,)> = sqlx::query_as(
            "SELECT DISTINCT work_id FROM resource_versions \
             WHERE work_id IS NOT NULL AND availability IN ('suspected_missing', 'long_missing')",
        )
        .fetch_all(&st.pool)
        .await
        .unwrap_or_default();
        rows.into_iter().map(|(id,)| id).collect()
    } else {
        HashSet::new()
    };

    // 应用内存精确筛选（AV 分类树、smart_playlist_id、decade、region、midnight_region、midnight_tier、quality_tier、person_name）
    if let Some(ref av_cat) = av_cat_filter_mem {
        base_rows.retain(|w| av_work_matches_category(w, av_map.get(&w.work_id), av_cat));
    }
    if let Some(ref rule) = sp_rule_active {
        base_rows = eval_smart_playlist_rule(base_rows, rule, &curated_erotic_wids);
    }
    if let Some(dec) = q
        .decade
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        base_rows.retain(|w| work_matches_decade(w.year, dec));
    }
    let region_raw = q.region.as_deref().map(str::trim).unwrap_or("");
    let is_region_recent = region_raw.eq_ignore_ascii_case("recent");
    if !region_raw.is_empty() && !is_region_recent {
        let rg = normalize_region_code(region_raw);
        let is_mid_scope = matches!(scope, SpaceScope::Midnight);
        base_rows.retain(|w| work_region_decision_code(w, is_mid_scope) == rg.as_str());
    }
    if let Some(mr) = q
        .midnight_region
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        let mr_code = normalize_region_code(mr);
        base_rows.retain(|w| {
            let code = work_region_decision_code(w, true);
            region_code_label(code) == mr || code == mr_code.as_str()
        });
    }
    if let Some(mt_want) = q
        .midnight_tier
        .as_deref()
        .map(|s| s.trim().to_ascii_lowercase())
        .filter(|s| matches!(s.as_str(), "art" | "adult"))
    {
        base_rows.retain(|w| midnight_quality_tier(w, &curated_erotic_wids) == mt_want.as_str());
    }
    let qt = q
        .quality_tier
        .as_deref()
        .map(|s| s.trim().to_ascii_lowercase())
        .filter(|s| !s.is_empty())
        .or_else(|| if q.only_4k == Some(true) { Some("4k".into()) } else { None })
        .unwrap_or_default();
    if !qt.is_empty() {
        base_rows.retain(|w| work_matches_quality_tier(w, &qt));
    }
    if let Some(pn) = q
        .person_name
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        let pn_low = pn.to_lowercase();
        base_rows.retain(|w| work_matches_person(w, &pn_low, scope, &av_map));
    }

    // 状态匹配闭包（复用于交叉计数与终局筛选）
    let status_matches = |w: &WorkRow| -> bool {
        if q.is_favorite == Some(true) || q.favorite_only == Some(true) {
            if !is_loved_favorite_row(w, scope) {
                return false;
            }
        } else if q.is_favorite == Some(false) && w.is_favorite {
            return false;
        }
        if let Some(played) = q.is_played {
            if w.is_played != played {
                return false;
            }
        } else if let Some(pf) = q.played_filter.as_deref().map(str::trim) {
            match pf {
                "played" | "watched" => {
                    if !w.is_played {
                        return false;
                    }
                }
                "unplayed" | "unwatched" => {
                    if w.is_played {
                        return false;
                    }
                }
                "watching" => {
                    if !watching_ids.contains(&w.work_id) {
                        return false;
                    }
                }
                "unrated_played" => {
                    if !w.is_played || w.personal_rating.is_some() {
                        return false;
                    }
                }
                "no_source" => {
                    if !is_work_missing_source(&w.asset_status, &w.meta_json) {
                        return false;
                    }
                }
                _ => {}
            }
        }
        if q.stale_only == Some(true) && !stale_ids.contains(&w.work_id) {
            return false;
        }
        true
    };

    // 1) _sg_rows / _cf_rows：用于 status_counts（含 sub_group & cat_filter，不含 status）
    let sg_want = q.sub_group.as_deref().map(str::trim).unwrap_or("");
    let cf_want = q.cat_filter.as_deref().map(str::trim).unwrap_or("");

    let mut sc_all: i64 = 0;
    let mut sc_fav: i64 = 0;
    let mut sc_played: i64 = 0;
    let mut sc_unplayed: i64 = 0;
    let mut sc_watching: i64 = 0;
    let mut sc_unrated_played: i64 = 0;
    let mut sc_no_source: i64 = 0;
    let mut sc_stale: i64 = 0;

    // 2) _st_rows：用于 sub_group_counts & category_counts（含 status，不含 sub_group & cat_filter）
    let mut sg_counts: HashMap<&'static str, i64> = HashMap::new();
    for k in ["movie", "tv", "anime", "variety", "doc", "concert", "midnight"] {
        sg_counts.insert(k, 0);
    }
    let mut category_counts: HashMap<String, i64> = HashMap::new();
    let top_to_sg: &[(&str, &str)] = &[
        ("电影", "movie"),
        ("电视剧", "tv"),
        ("动漫", "anime"),
        ("综艺", "variety"),
        ("纪录片", "doc"),
        ("演唱会", "concert"),
    ];
    if matches!(scope, SpaceScope::Av) {
        for &(grp, subs) in AV_CATEGORY_TREE {
            category_counts.insert(grp.to_string(), 0);
            for &sn in subs {
                category_counts.insert(sn.to_string(), 0);
            }
        }
    } else if matches!(scope, SpaceScope::Regular) {
        for &(tg, sg) in top_to_sg {
            category_counts.insert(tg.to_string(), 0);
            category_counts.insert(sg.to_string(), 0);
        }
    } else if matches!(scope, SpaceScope::Midnight) {
        category_counts.insert("午夜剧场".to_string(), 0);
        category_counts.insert("movie".to_string(), 0);
        category_counts.insert("tv".to_string(), 0);
        for &rg in MIDNIGHT_SUBCATEGORIES {
            category_counts.insert(rg.to_string(), 0);
        }
    }

    let empty_vc = json!([]);
    let mut final_rows: Vec<WorkRow> = Vec::with_capacity(base_rows.len());

    for w in base_rows {
        let in_sg_cf = (sg_want.is_empty() || work_in_sub_group(&w, sg_want))
            && (cf_want.is_empty() || work_matches_cat_filter(&w, cf_want, scope, &av_map));
        let in_st = status_matches(&w);

        if in_sg_cf {
            sc_all += 1;
            if is_loved_favorite_row(&w, scope) {
                sc_fav += 1;
            }
            if w.is_played {
                sc_played += 1;
                if w.personal_rating.is_none() {
                    sc_unrated_played += 1;
                }
            } else {
                sc_unplayed += 1;
            }
            if watching_ids.contains(&w.work_id) {
                sc_watching += 1;
            }
            if is_work_missing_source(&w.asset_status, &w.meta_json) {
                sc_no_source += 1;
            }
            if stale_ids.contains(&w.work_id) {
                sc_stale += 1;
            }
        }

        if in_st {
            if matches!(scope, SpaceScope::Av) {
                if let Some(m) = av_map.get(&w.work_id) {
                    let pcat = m.primary_av_category.trim();
                    let eff_vc = if w.category_locked && !pcat.is_empty() {
                        &empty_vc
                    } else {
                        &m.version_categories
                    };
                    for k in av_meta_matched_categories(pcat, eff_vc, m.has_zh_sub) {
                        if k != "日系 AV|zh" {
                            *category_counts.entry(k).or_insert(0) += 1;
                        }
                    }
                }
            } else {
                for &k in &["movie", "tv", "anime", "variety", "doc", "kids", "concert", "midnight"] {
                    if work_in_sub_group(&w, k) {
                        *sg_counts.entry(k).or_insert(0) += 1;
                    }
                }
                if matches!(scope, SpaceScope::Midnight) {
                    *category_counts.entry("午夜剧场".to_string()).or_insert(0) += 1;
                    if w.media_type.eq_ignore_ascii_case("movie") {
                        *category_counts.entry("movie".to_string()).or_insert(0) += 1;
                    } else if w.media_type.eq_ignore_ascii_case("tv") {
                        *category_counts.entry("tv".to_string()).or_insert(0) += 1;
                    }
                    let mreg = region_code_label(work_region_decision_code(&w, true));
                    *category_counts.entry(mreg.to_string()).or_insert(0) += 1;
                } else {
                    let cat_name = if w.primary_category.trim().is_empty() {
                        "未分类"
                    } else {
                        w.primary_category.as_str()
                    };
                    *category_counts.entry(cat_name.to_string()).or_insert(0) += 1;
                    let tg = category_top_group(cat_name, &w.media_type);
                    *category_counts.entry(tg.to_string()).or_insert(0) += 1;
                    for &(t, sg) in top_to_sg {
                        if t == tg {
                            *category_counts.entry(sg.to_string()).or_insert(0) += 1;
                            break;
                        }
                    }
                }
            }
        }

        if in_sg_cf && in_st {
            final_rows.push(w);
        }
    }

    let status_counts = json!({
        "all": sc_all,
        "fav": sc_fav,
        "played": sc_played,
        "unplayed": sc_unplayed,
        "watching": sc_watching,
        "unrated_played": sc_unrated_played,
        "no_source": sc_no_source,
        "stale": sc_stale,
    });
    let mut sub_group_counts = serde_json::Map::new();
    for (k, v) in sg_counts {
        sub_group_counts.insert(k.to_string(), json!(v));
    }

    // 排序（对齐 Python：置顶优先 + 支持全部 sort_by；若智能片单生效且未显式指定排序则保留智能片单顺序）
    let is_asc = q
        .sort_order
        .as_deref()
        .map(|s| s.eq_ignore_ascii_case("asc"))
        .unwrap_or(false);
    let use_pin = cat_raw.is_some();
    let explicit_sort = q
        .sort_by
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty());
    let sort_by = explicit_sort.unwrap_or("recent");

    let pin_rank = |w: &WorkRow| -> u8 {
        if use_pin && w.is_pinned.unwrap_or(false) {
            0
        } else {
            1
        }
    };

    let should_sort = !(sp_rule_active.is_some() && explicit_sort.is_none());
    if should_sort {
        match sort_by {
            "collection" if !col_order_map.is_empty() => {
                final_rows.sort_by(|a, b| {
                    let oa = col_order_map.get(&a.work_id).copied().unwrap_or(usize::MAX);
                    let ob = col_order_map.get(&b.work_id).copied().unwrap_or(usize::MAX);
                    if is_asc { ob.cmp(&oa) } else { oa.cmp(&ob) }
                });
            }
            "random" => {
                let seed = Utc::now().timestamp_nanos_opt().unwrap_or(1) as u64;
                final_rows.sort_by_key(|w| {
                    let b = w.work_id.as_bytes();
                    let v = u64::from_le_bytes([b[0], b[1], b[2], b[3], b[4], b[5], b[6], b[7]]);
                    v.wrapping_mul(6364136223846793005).wrapping_add(seed)
                });
            }
            "title" => {
                final_rows.sort_by(|a, b| {
                    let ta = if a.sort_title.trim().is_empty() {
                        a.canonical_title.as_str()
                    } else {
                        a.sort_title.as_str()
                    };
                    let tb = if b.sort_title.trim().is_empty() {
                        b.canonical_title.as_str()
                    } else {
                        b.sort_title.as_str()
                    };
                    let ord = if is_asc { ta.cmp(tb) } else { tb.cmp(ta) };
                    pin_rank(a).cmp(&pin_rank(b)).then(ord)
                });
            }
            "year" => {
                final_rows.sort_by(|a, b| {
                    let ord = match (a.year, b.year) {
                        (Some(ya), Some(yb)) => if is_asc { ya.cmp(&yb) } else { yb.cmp(&ya) },
                        (Some(_), None) => std::cmp::Ordering::Less,
                        (None, Some(_)) => std::cmp::Ordering::Greater,
                        (None, None) => std::cmp::Ordering::Equal,
                    };
                    pin_rank(a)
                        .cmp(&pin_rank(b))
                        .then(ord)
                        .then_with(|| b.rating.unwrap_or(-1.0).total_cmp(&a.rating.unwrap_or(-1.0)))
                });
            }
            "featured" => {
                final_rows.sort_by(|a, b| {
                    let ord = match (a.year, b.year) {
                        (Some(ya), Some(yb)) => if is_asc { ya.cmp(&yb) } else { yb.cmp(&ya) },
                        (Some(_), None) => std::cmp::Ordering::Less,
                        (None, Some(_)) => std::cmp::Ordering::Greater,
                        (None, None) => std::cmp::Ordering::Equal,
                    };
                    pin_rank(a)
                        .cmp(&pin_rank(b))
                        .then(ord)
                        .then_with(|| b.rating.unwrap_or(-1.0).total_cmp(&a.rating.unwrap_or(-1.0)))
                        .then_with(|| b.last_seen_at.cmp(&a.last_seen_at))
                });
            }
            "rating" => {
                final_rows.sort_by(|a, b| {
                    let ord = match (a.rating, b.rating) {
                        (Some(ra), Some(rb)) => if is_asc { ra.total_cmp(&rb) } else { rb.total_cmp(&ra) },
                        (Some(_), None) => std::cmp::Ordering::Less,
                        (None, Some(_)) => std::cmp::Ordering::Greater,
                        (None, None) => std::cmp::Ordering::Equal,
                    };
                    pin_rank(a)
                        .cmp(&pin_rank(b))
                        .then(ord)
                        .then_with(|| b.last_seen_at.cmp(&a.last_seen_at))
                });
            }
            "personal_rating" | "my_rating" => {
                final_rows.sort_by(|a, b| {
                    let ord = match (a.personal_rating, b.personal_rating) {
                        (Some(ra), Some(rb)) => if is_asc { ra.total_cmp(&rb) } else { rb.total_cmp(&ra) },
                        (Some(_), None) => std::cmp::Ordering::Less,
                        (None, Some(_)) => std::cmp::Ordering::Greater,
                        (None, None) => std::cmp::Ordering::Equal,
                    };
                    pin_rank(a)
                        .cmp(&pin_rank(b))
                        .then(ord)
                        .then_with(|| {
                            b.rewatch_count
                                .unwrap_or(0)
                                .cmp(&a.rewatch_count.unwrap_or(0))
                        })
                        .then_with(|| b.rating.unwrap_or(-1.0).total_cmp(&a.rating.unwrap_or(-1.0)))
                });
            }
            "rewatch" => {
                final_rows.sort_by(|a, b| {
                    let ra = a.rewatch_count.unwrap_or(0);
                    let rb = b.rewatch_count.unwrap_or(0);
                    let ord = if is_asc { ra.cmp(&rb) } else { rb.cmp(&ra) };
                    pin_rank(a)
                        .cmp(&pin_rank(b))
                        .then(ord)
                        .then_with(|| {
                            b.personal_rating
                                .unwrap_or(-1.0)
                                .total_cmp(&a.personal_rating.unwrap_or(-1.0))
                        })
                });
            }
            "nostalgia" => {
                final_rows.sort_by(|a, b| {
                    pin_rank(a)
                        .cmp(&pin_rank(b))
                        .then_with(|| a.last_played_at.cmp(&b.last_played_at))
                        .then_with(|| {
                            b.personal_rating
                                .unwrap_or(-1.0)
                                .total_cmp(&a.personal_rating.unwrap_or(-1.0))
                        })
                });
            }
            "last_played" | "played" => {
                final_rows.sort_by(|a, b| {
                    let ord = match (a.last_played_at, b.last_played_at) {
                        (Some(ta), Some(tb)) => if is_asc { ta.cmp(&tb) } else { tb.cmp(&ta) },
                        (Some(_), None) => std::cmp::Ordering::Less,
                        (None, Some(_)) => std::cmp::Ordering::Greater,
                        (None, None) => std::cmp::Ordering::Equal,
                    };
                    pin_rank(a)
                        .cmp(&pin_rank(b))
                        .then(ord)
                        .then_with(|| b.last_seen_at.cmp(&a.last_seen_at))
                });
            }
            "added" | "first_seen" => {
                final_rows.sort_by(|a, b| {
                    let ta = added_timestamp(a);
                    let tb = added_timestamp(b);
                    let ord = if is_asc { ta.cmp(&tb) } else { tb.cmp(&ta) };
                    pin_rank(a).cmp(&pin_rank(b)).then(ord)
                });
            }
            _ => {
                // recent 或 region=recent：优先真实入库时间，兼容 last_seen_at
                final_rows.sort_by(|a, b| {
                    let ta = added_timestamp(a);
                    let tb = added_timestamp(b);
                    let ord = if is_asc && !is_region_recent {
                        ta.cmp(&tb)
                    } else {
                        tb.cmp(&ta)
                    };
                    pin_rank(a)
                        .cmp(&pin_rank(b))
                        .then(ord)
                        .then_with(|| b.last_seen_at.cmp(&a.last_seen_at))
                });
            }
        }
    }

    // AV 非番号筛选与同系列折叠（保留并增强）
    let group_series = matches!(scope, SpaceScope::Av) && q.group_series.unwrap_or(false);
    let standard_av_only = matches!(scope, SpaceScope::Av) && q.standard_av_only.unwrap_or(false);
    let mut series_group_info: HashMap<Uuid, (String, i64, i64, Vec<String>)> = HashMap::new();

    if standard_av_only {
        final_rows.retain(|w| {
            let Some(m) = av_map.get(&w.work_id) else {
                return true;
            };
            !AV_SERIES_FOLD_CATS.contains(&display_av_category(&m.primary_av_category).as_str())
        });
    }
    if group_series && !final_rows.is_empty() {
        let mut buckets: HashMap<String, Vec<usize>> = HashMap::new();
        let mut row_snames: Vec<String> = Vec::with_capacity(final_rows.len());
        for (idx, w) in final_rows.iter().enumerate() {
            let sn = extract_av_series_name(w, av_map.get(&w.work_id));
            if !sn.is_empty() {
                buckets.entry(sn.clone()).or_default().push(idx);
            }
            row_snames.push(sn);
        }
        let mut seen_ser: HashSet<String> = HashSet::new();
        let mut folded: Vec<WorkRow> = Vec::with_capacity(final_rows.len());
        for (idx, w) in final_rows.iter().enumerate() {
            let sn = &row_snames[idx];
            if !sn.is_empty() {
                if let Some(member_idxs) = buckets.get(sn) {
                    if member_idxs.len() >= 2 {
                        if !seen_ser.insert(sn.clone()) {
                            continue;
                        }
                        let played_cnt = member_idxs
                            .iter()
                            .filter(|&&mi| final_rows[mi].is_played)
                            .count() as i64;
                        let mut members_sorted: Vec<WorkRow> =
                            member_idxs.iter().map(|&mi| final_rows[mi].clone()).collect();
                        sort_av_series_members(&mut members_sorted, &av_map);
                        let work_ids: Vec<String> = members_sorted
                            .iter()
                            .map(|m| m.work_id.to_string())
                            .collect();
                        series_group_info.insert(
                            w.work_id,
                            (sn.clone(), member_idxs.len() as i64, played_cnt, work_ids),
                        );
                    }
                }
            }
            folded.push(w.clone());
        }
        final_rows = folded;
    }

    let total = final_rows.len() as i64;
    let start = (offset as usize).min(final_rows.len());
    let end = (start + page_size as usize).min(final_rows.len());
    let page_rows = &final_rows[start..end];

    // 批量查当前页订阅状态 + personal_note / intake_tags
    let page_ids: Vec<Uuid> = page_rows.iter().map(|r| r.work_id).collect();
    let mp_sub_wids: HashSet<Uuid> = if !page_ids.is_empty() && !matches!(scope, SpaceScope::Av) {
        let rows: Vec<(Uuid,)> = sqlx::query_as(
            "SELECT DISTINCT work_id FROM subscription_intents \
             WHERE work_id = ANY($1) AND status <> 'ended'",
        )
        .bind(&page_ids)
        .fetch_all(&st.pool)
        .await
        .unwrap_or_default();
        rows.into_iter().map(|(id,)| id).collect()
    } else {
        HashSet::new()
    };
    let extra_meta_map: HashMap<Uuid, (String, Value)> = if !page_ids.is_empty() {
        let rows: Vec<(Uuid, String, Value)> = sqlx::query_as(
            "SELECT work_id, COALESCE(personal_note, ''), COALESCE(intake_tags, '[]'::jsonb) \
             FROM works WHERE work_id = ANY($1)",
        )
        .bind(&page_ids)
        .fetch_all(&st.pool)
        .await
        .unwrap_or_default();
        rows.into_iter()
            .map(|(wid, note, tags)| (wid, (note, tags)))
            .collect()
    } else {
        HashMap::new()
    };

    let items: Vec<Value> = page_rows
        .iter()
        .map(|w| {
            let mut card = work_card_json(w, scope);
            let (prov_playable, prov_cnt, prov_srcs) = work_provider_playable_info(&w.meta_json);
            let rt = w
                .meta_json
                .get("runtime_ticks")
                .and_then(|v| v.as_i64().or_else(|| v.as_f64().map(|f| f as i64)))
                .unwrap_or(0);
            let pos = w.playback_position_ticks.unwrap_or(0);
            let pct = if w.is_played {
                100.0
            } else if rt > 0 && pos > 0 {
                ((pos as f64 * 100.0 / rt as f64).min(99.0) * 10.0).round() / 10.0
            } else {
                0.0
            };

            if let Some(obj) = card.as_object_mut() {
                obj.insert(
                    "top_group".into(),
                    json!(category_top_group(&w.primary_category, &w.media_type)),
                );
                obj.insert(
                    "midnight_tier".into(),
                    json!(if w.primary_category == "午夜剧场"
                        || w.classification_state.as_deref() == Some("midnight")
                    {
                        midnight_quality_tier(w, &curated_erotic_wids)
                    } else {
                        ""
                    }),
                );
                obj.insert(
                    "review_status".into(),
                    json!(w.review_status.as_deref().unwrap_or("confirmed")),
                );
                obj.insert("source_label".into(), json!(work_source_label(&w.asset_status)));
                obj.insert("provider_playable".into(), json!(prov_playable));
                obj.insert("provider_line_count".into(), json!(prov_cnt));
                obj.insert("provider_sources".into(), json!(prov_srcs));
                obj.insert(
                    "provider_availability".into(),
                    json!(w
                        .meta_json
                        .get("provider_availability")
                        .and_then(Value::as_str)
                        .unwrap_or("")),
                );
                obj.insert(
                    "provider_best_quality".into(),
                    json!(w
                        .meta_json
                        .get("provider_best_quality")
                        .and_then(Value::as_str)
                        .unwrap_or("")),
                );
                let is_fin = wq_sets.finished_ids.contains(&w.work_id);
                let is_watch = watching_ids.contains(&w.work_id);
                let is_q = queued_ids
                    .as_ref()
                    .map(|s| s.contains(&w.work_id))
                    .unwrap_or(false);
                let ws_str = derive_watch_status(
                    w.is_played || is_fin,
                    pos,
                    &w.meta_json,
                    is_watch,
                    is_q || mp_sub_wids.contains(&w.work_id),
                );
                let w_bucket = match ws_str {
                    "watched" => "finished",
                    "watching" => "watching",
                    "want" => "queued",
                    _ => "none",
                };
                let (pnote, itags) = extra_meta_map
                    .get(&w.work_id)
                    .cloned()
                    .unwrap_or_else(|| (String::new(), json!([])));
                obj.insert("is_subscribed".into(), json!(mp_sub_wids.contains(&w.work_id)));
                obj.insert("progress_pct".into(), json!(pct));
                obj.insert("is_finished".into(), json!(is_fin));
                obj.insert("watch_status".into(), json!(ws_str));
                obj.insert("personal_note".into(), json!(pnote));
                obj.insert("intake_tags".into(), itags);
                obj.insert(
                    "watch".into(),
                    json!({
                        "bucket": w_bucket,
                        "is_finished": is_fin,
                        "is_watching": is_watch || ws_str == "watching",
                    }),
                );
            }

            let mut fallback_sn = String::new();
            if let Some(m) = av_map.get(&w.work_id) {
                fallback_sn = extract_av_series_name(w, Some(m));
                let av_people = w
                    .meta_json
                    .get("av_people")
                    .and_then(Value::as_array)
                    .cloned()
                    .filter(|a| !a.is_empty())
                    .unwrap_or_else(|| {
                        m.actresses
                            .as_array()
                            .map(|arr| {
                                arr.iter()
                                    .filter_map(Value::as_str)
                                    .filter(|s| !s.trim().is_empty())
                                    .map(|s| json!({ "name": s, "role": "女优" }))
                                    .collect()
                            })
                            .unwrap_or_default()
                    });
                if let Some(obj) = card.as_object_mut() {
                    obj.insert("category".into(), json!(display_av_category(&m.primary_av_category)));
                    obj.insert(
                        "av_meta".into(),
                        json!({
                            "canonical_code": m.canonical_code,
                            "identity_track": m.identity_track,
                            "primary_av_category": display_av_category(&m.primary_av_category),
                            "version_categories": m.version_categories,
                            "av_tags": m.av_tags,
                            "has_zh_sub": m.has_zh_sub,
                            "is_playable": m.is_playable,
                            "actresses": m.actresses,
                            "people": av_people,
                            "studio": m.studio,
                            "series_name": m.series_name,
                            "release_date": m.release_date,
                            "duration_seconds": m.duration_seconds,
                        }),
                    );
                }
            }
            if matches!(scope, SpaceScope::Av) {
                if let Some(obj) = card.as_object_mut() {
                    if let Some((sn, cnt, played, wids)) = series_group_info.get(&w.work_id) {
                        obj.insert("av_series_name".into(), json!(sn));
                        obj.insert("av_series_count".into(), json!(cnt));
                        obj.insert("av_series_played".into(), json!(played));
                        obj.insert("av_series_work_ids".into(), json!(wids));
                    } else {
                        obj.insert("av_series_name".into(), json!(fallback_sn));
                        obj.insert("av_series_count".into(), json!(0));
                        obj.insert("av_series_played".into(), json!(0));
                        obj.insert("av_series_work_ids".into(), json!([]));
                    }
                }
            }
            card
        })
        .collect();

    Ok(Json(json!({
        "space": scope.as_str(),
        "adult_mode": scope.adult_mode(),
        "page": page,
        "page_size": page_size,
        "total": total,
        "items": items,
        "sub_group_counts": Value::Object(sub_group_counts),
        "category_counts": category_counts,
        "status_counts": status_counts,
    })))
}

fn empty_works_list_response(scope: SpaceScope, page: i64, page_size: i64) -> Value {
    json!({
        "space": scope.as_str(),
        "adult_mode": scope.adult_mode(),
        "page": page,
        "page_size": page_size,
        "total": 0,
        "items": [],
        "sub_group_counts": {
            "movie": 0, "tv": 0, "anime": 0, "variety": 0,
            "doc": 0, "kids": 0, "concert": 0, "midnight": 0
        },
        "category_counts": {},
        "status_counts": {
            "all": 0, "fav": 0, "played": 0, "unplayed": 0,
            "watching": 0, "unrated_played": 0, "no_source": 0, "stale": 0
        },
    })
}

// ============================================================================
// 2. 作品详情：GET /api/v1/works/:work_id（先查真实空间再鉴权 + av_series 选集）
// ============================================================================

async fn get_work_detail(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(work_id): Path<Uuid>,
    Query(q): Query<SpaceOnlyQuery>,
) -> VlResult<Json<Value>> {
    let user = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;

    // 先凭 work_id 查出作品（排除已合并和活跃 work 墓碑），再按真实空间做权限校验
    let w: WorkRow = sqlx::query_as(
        "SELECT w.work_id, w.media_type, w.canonical_title, w.original_title, w.sort_title, \
         w.year, w.overview, w.poster_path, w.backdrop_path, w.rating, w.genres, w.origin_country, \
         w.meta_json, w.tmdb_id, w.imdb_id, w.douban_id, w.identity_status, w.primary_category, \
         w.sub_category, w.category_source, w.category_locked, w.asset_status, w.best_quality, \
         w.season_count, w.episode_count, w.emby_primary_item_id, w.is_favorite, w.is_played, \
         w.playback_position_ticks, w.last_played_at, w.last_played_source, w.personal_rating, \
         w.personal_review, w.personal_tags, w.rewatch_worthy, w.rewatch_count, w.is_pinned, \
         w.classification_state, w.review_status, w.first_seen_at, w.last_seen_at, w.updated_at \
         FROM works w \
         WHERE w.work_id = $1 \
           AND w.merged_into_work_id IS NULL \
           AND NOT EXISTS (SELECT 1 FROM tombstones t WHERE t.work_id = w.work_id AND t.active = TRUE AND t.scope = 'work')",
    )
    .bind(work_id)
    .fetch_optional(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询作品详情失败: {e}")))?
    .ok_or_else(|| VlError::NotFound("作品不存在或已移入墓碑".into()))?;

    let work_scope = work_space_of(w.classification_state.as_deref(), &w.primary_category);
    enforce_space(&user, work_scope)?;
    if user.is_kids
        && !vl_db::models::work_allowed_for_kids_db(
            &st.pool,
            &w.primary_category,
            w.classification_state.as_deref().unwrap_or("normal"),
            &w.genres,
            &w.meta_json,
            w.work_id,
            &w.media_type,
            &w.tmdb_id,
            &user.kids_policy,
        )
        .await
    {
        return Err(VlError::Forbidden("儿童模式已拦截该作品".into()));
    }

    // 若调用方显式指定 space / adult_mode，则校验与作品真实空间一致
    let has_explicit_space = q
        .space
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .is_some()
        || q.adult_mode
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .is_some();
    if has_explicit_space {
        let req_scope = parse_space(q.space.as_deref(), q.adult_mode.as_deref());
        if req_scope != work_scope {
            return Err(VlError::NotFound("作品不属于请求指定的空间".into()));
        }
    }

    let is_av = matches!(work_scope, SpaceScope::Av);
    let is_midnight = matches!(work_scope, SpaceScope::Midnight);

    let episodes: Vec<EpisodeDetailRow> = sqlx::query_as(
        "SELECT episode_id, season_number, episode_number, title, overview, meta_json, \
                best_quality, is_played, playback_position_ticks, last_played_at, last_played_source \
         FROM episodes WHERE work_id = $1 \
         ORDER BY season_number ASC, episode_number ASC",
    )
    .bind(work_id)
    .fetch_all(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询剧集列表失败: {e}")))?;

    let resources: Vec<ResourceDetailRow> = sqlx::query_as(
        "SELECT rv.resource_id, rv.source_id, s.name AS source_name, rv.emby_item_id, \
                COALESCE(rv.media_source_id, '') AS media_source_id, \
                rv.file_name, rv.container, rv.size_bytes, rv.bitrate, rv.width, rv.height, \
                rv.video_codec, rv.dynamic_range, rv.source_type, rv.censor_edition, \
                rv.zh_sub_type, rv.availability, rv.missing_streak, rv.last_seen_at \
         FROM resource_versions rv \
         JOIN sources s ON s.source_id = rv.source_id \
         WHERE rv.work_id = $1 \
         ORDER BY rv.availability = 'current' DESC, rv.height DESC, rv.size_bytes DESC",
    )
    .bind(work_id)
    .fetch_all(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询资源版本失败: {e}")))?;

    let ext_ids: Vec<ExternalIdRow> = sqlx::query_as(
        "SELECT id, provider, provider_scope, external_id, source_key, is_primary, confidence \
         FROM external_ids WHERE work_id = $1 ORDER BY is_primary DESC, provider ASC",
    )
    .bind(work_id)
    .fetch_all(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询外部 ID 失败: {e}")))?;

    let av_meta: Option<AvWorkMetaRow> = if is_av {
        sqlx::query_as(
            "SELECT work_id, identity_track, canonical_code, actresses, studio, series_name, \
                    release_date, is_episodic, creator_group, duration_seconds, \
                    primary_av_category, version_categories, has_zh_sub, is_playable, \
                    av_tags, updated_at \
             FROM av_work_meta WHERE work_id = $1",
        )
        .bind(work_id)
        .fetch_optional(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("查询 AV 扩展元数据失败: {e}")))?
    } else {
        None
    };

    let (personal_note, intake_tags): (String, Value) = sqlx::query_as(
        "SELECT COALESCE(personal_note, ''), COALESCE(intake_tags, '[]'::jsonb) \
         FROM works WHERE work_id = $1",
    )
    .bind(work_id)
    .fetch_optional(&st.pool)
    .await
    .unwrap_or(None)
    .unwrap_or_else(|| (String::new(), json!([])));

    let subscription: Value = if user.is_privileged() {
        let sub_row: Option<(String, Value)> = sqlx::query_as(
            "SELECT status, COALESCE(detail, '{}'::jsonb) FROM subscription_intents \
             WHERE work_id = $1 ORDER BY last_seen_at DESC LIMIT 1",
        )
        .bind(work_id)
        .fetch_optional(&st.pool)
        .await
        .unwrap_or(None);
        match sub_row {
            Some((status, detail)) => {
                let mut map = detail.as_object().cloned().unwrap_or_default();
                map.insert("status".into(), json!(status));
                Value::Object(map)
            }
            None => Value::Null,
        }
    } else {
        Value::Null
    };

    let avdb_base_url = if is_av {
        get_avdb_public_config(&st.pool).await.base_url
    } else {
        String::new()
    };

    // 构建 AV 同系列选集（成员 >= 2 时返回对象，否则 null）
    let mut av_series_payload: Value = Value::Null;
    if is_av {
        if let Some(ref am) = av_meta {
            let ser_name = extract_av_series_name(&w, Some(am));
            if !ser_name.is_empty() {
                let tag_key = format!("系列:{ser_name}");
                let mut cand_works: Vec<WorkRow> = sqlx::query_as(
                    "SELECT w.work_id, w.media_type, w.canonical_title, w.original_title, w.sort_title, \
                     w.year, w.overview, w.poster_path, w.backdrop_path, w.rating, w.genres, w.origin_country, \
                     w.meta_json, w.tmdb_id, w.imdb_id, w.douban_id, w.identity_status, w.primary_category, \
                     w.sub_category, w.category_source, w.category_locked, w.asset_status, w.best_quality, \
                     w.season_count, w.episode_count, w.emby_primary_item_id, w.is_favorite, w.is_played, \
                     w.playback_position_ticks, w.last_played_at, w.last_played_source, w.personal_rating, \
                     w.personal_review, w.personal_tags, w.rewatch_worthy, w.rewatch_count, w.is_pinned, \
                     w.classification_state, w.review_status, w.first_seen_at, w.last_seen_at, w.updated_at \
                     FROM works w \
                     LEFT JOIN av_work_meta m ON m.work_id = w.work_id \
                     WHERE w.merged_into_work_id IS NULL \
                       AND NOT EXISTS (SELECT 1 FROM tombstones t WHERE t.work_id = w.work_id AND t.active = TRUE AND t.scope = 'work') \
                       AND (COALESCE(w.classification_state, 'normal') = 'av' OR w.primary_category = 'AV') \
                       AND (COALESCE(m.av_tags, '[]'::jsonb) ? $1 OR COALESCE(w.meta_json->'raw_tags', '[]'::jsonb) ? $1)",
                )
                .bind(&tag_key)
                .fetch_all(&st.pool)
                .await
                .unwrap_or_default();

                if cand_works.len() >= 2 {
                    let cids: Vec<Uuid> = cand_works.iter().map(|x| x.work_id).collect();
                    let ser_am_rows: Vec<AvWorkMetaRow> = sqlx::query_as(
                        "SELECT work_id, identity_track, canonical_code, actresses, studio, series_name, \
                                release_date, is_episodic, creator_group, duration_seconds, \
                                primary_av_category, version_categories, has_zh_sub, is_playable, \
                                av_tags, updated_at \
                         FROM av_work_meta WHERE work_id = ANY($1)",
                    )
                    .bind(&cids)
                    .fetch_all(&st.pool)
                    .await
                    .unwrap_or_default();
                    let ser_am_map: HashMap<Uuid, AvWorkMetaRow> =
                        ser_am_rows.into_iter().map(|m| (m.work_id, m)).collect();

                    cand_works.retain(|mw| {
                        extract_av_series_name(mw, ser_am_map.get(&mw.work_id)) == ser_name
                    });
                    if cand_works.len() >= 2 {
                        sort_av_series_members(&mut cand_works, &ser_am_map);
                        let mut played_count = 0usize;
                        let ser_eps: Vec<Value> = cand_works
                            .iter()
                            .enumerate()
                            .map(|(idx, mw)| {
                                if mw.is_played {
                                    played_count += 1;
                                }
                                let mrt = mw
                                    .meta_json
                                    .get("runtime_ticks")
                                    .and_then(|v| v.as_i64().or_else(|| v.as_f64().map(|f| f as i64)))
                                    .unwrap_or(0);
                                let mpos = mw.playback_position_ticks.unwrap_or(0);
                                let mpct = if mw.is_played {
                                    100.0
                                } else if mrt > 0 && mpos > 0 {
                                    ((mpos as f64 * 100.0 / mrt as f64).min(99.0) * 10.0).round()
                                        / 10.0
                                } else {
                                    0.0
                                };
                                let dur = ser_am_map
                                    .get(&mw.work_id)
                                    .map(|m| m.duration_seconds)
                                    .unwrap_or(0);
                                let mhex = mw.work_id.simple().to_string();
                                json!({
                                    "work_id": mw.work_id.to_string(),
                                    "episode_num": idx + 1,
                                    "title": mw.canonical_title,
                                    "poster_url": work_image_url(SpaceScope::Av, &mhex, "Primary", Some("raw=1")),
                                    "is_played": mw.is_played,
                                    "is_favorite": mw.is_favorite,
                                    "progress_pct": mpct,
                                    "duration_seconds": dur,
                                    "is_current": mw.work_id == w.work_id,
                                })
                            })
                            .collect();
                        av_series_payload = json!({
                            "name": ser_name,
                            "total": ser_eps.len(),
                            "played_count": played_count,
                            "episodes": ser_eps,
                        });
                    }
                }
            }
        }
    }

    let curated_erotic_wids = if is_midnight {
        load_curated_erotic_ids(&st.pool).await
    } else {
        HashSet::new()
    };

    let hex_id = w.work_id.simple().to_string();
    let cst = FixedOffset::east_opt(8 * 3600).expect("valid cst");
    let today_s = Utc::now().with_timezone(&cst).format("%Y-%m-%d").to_string();
    let episodes_out: Vec<Value> = episodes
        .into_iter()
        .map(|e| {
            let prem = e
                .meta_json
                .get("premiere_date")
                .and_then(Value::as_str)
                .map(|s| s.chars().take(10).collect::<String>())
                .filter(|s| !s.is_empty());
            let air_status = match prem.as_deref() {
                Some(p) if p > today_s.as_str() => "unaired",
                Some(_) => "aired",
                None => "unknown",
            };
            json!({
                "episode_id": e.episode_id,
                "season": e.season_number,
                "episode": e.episode_number,
                "title": e.title,
                "overview": e.overview,
                "best_quality": e.best_quality,
                "is_played": e.is_played,
                "playback_position_ticks": e.playback_position_ticks,
                "last_played_at": e.last_played_at.map(|d| d.to_rfc3339()),
                "last_played_source": e.last_played_source.unwrap_or_default(),
                "premiere_date": prem,
                "air_status": air_status,
            })
        })
        .collect();

    let resources_out: Vec<Value> = resources
        .into_iter()
        .map(|r| {
            json!({
                "resource_id": r.resource_id,
                "source_id": r.source_id,
                "source_name": r.source_name,
                "emby_item_id": r.emby_item_id,
                "file_name": decode_filename(&r.file_name),
                "container": r.container,
                "size_bytes": r.size_bytes,
                "bitrate": r.bitrate,
                "width": r.width,
                "height": r.height,
                "video_codec": r.video_codec,
                "dynamic_range": r.dynamic_range,
                "source_type": r.source_type,
                "censor_edition": r.censor_edition.unwrap_or_else(|| "unknown".into()),
                "zh_sub_type": r.zh_sub_type.unwrap_or_else(|| "unknown".into()),
                "availability": r.availability,
                "missing_streak": r.missing_streak,
                "last_seen_at": r.last_seen_at.to_rfc3339(),
            })
        })
        .collect();

    let ext_out: Vec<Value> = ext_ids
        .into_iter()
        .map(|x| {
            json!({
                "id": x.id,
                "provider": x.provider,
                "provider_scope": x.provider_scope,
                "external_id": x.external_id,
                "source_key": x.source_key,
                "is_primary": x.is_primary,
                "confidence": x.confidence,
            })
        })
        .collect();

    let av_json = av_meta.as_ref().map(|m| {
        let av_people = w
            .meta_json
            .get("av_people")
            .and_then(Value::as_array)
            .cloned()
            .filter(|a| !a.is_empty())
            .unwrap_or_else(|| {
                m.actresses
                    .as_array()
                    .map(|arr| {
                        arr.iter()
                            .filter_map(Value::as_str)
                            .filter(|s| !s.trim().is_empty())
                            .map(|s| json!({ "name": s, "role": "女优" }))
                            .collect()
                    })
                    .unwrap_or_default()
            });
        json!({
            "work_id": m.work_id,
            "identity_track": m.identity_track,
            "canonical_code": m.canonical_code,
            "actresses": m.actresses,
            "people": av_people,
            "studio": m.studio,
            "series_name": m.series_name,
            "release_date": m.release_date,
            "is_episodic": m.is_episodic,
            "creator_group": m.creator_group,
            "duration_seconds": m.duration_seconds,
            "primary_av_category": display_av_category(&m.primary_av_category),
            "version_categories": m.version_categories,
            "has_zh_sub": m.has_zh_sub,
            "is_playable": m.is_playable,
            "av_tags": m.av_tags,
            "updated_at": m.updated_at.to_rfc3339(),
        })
    });

    let fav_intent = favorite_intent_of(w.is_favorite, &w.meta_json, work_scope);
    let (prov_playable, prov_cnt, prov_srcs) = work_provider_playable_info(&w.meta_json);
    let sub_cat_display = if w.category_locked && w.category_source == "manual" {
        w.sub_category
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(ToOwned::to_owned)
            .unwrap_or_else(|| region_code_label(work_region_decision_code(&w, is_midnight)).into())
    } else {
        region_code_label(work_region_decision_code(&w, is_midnight)).into()
    };

    let backdrop_urls: Vec<String> = w
        .meta_json
        .get("backdrop_urls")
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(Value::as_str)
                .map(ToOwned::to_owned)
                .collect()
        })
        .unwrap_or_default();

    let db_ws_status: String = sqlx::query_scalar(
        "SELECT COALESCE(status, '') FROM watch_state WHERE work_id = $1",
    )
    .bind(work_id)
    .fetch_optional(&st.pool)
    .await
    .unwrap_or(None)
    .unwrap_or_default();

    let mut eff_meta = w.meta_json.clone();
    if !db_ws_status.is_empty()
        && eff_meta
            .get("watch_status")
            .and_then(Value::as_str)
            .unwrap_or("")
            .is_empty()
    {
        if let Some(m) = eff_meta.as_object_mut() {
            m.insert("watch_status".into(), json!(db_ws_status));
        }
    }
    let sub_is_active = subscription
        .get("status")
        .and_then(Value::as_str)
        .map(|s| matches!(s, "active" | "paused"))
        .unwrap_or(false);
    let detail_watch_status = derive_watch_status(
        w.is_played,
        w.playback_position_ticks.unwrap_or(0),
        &eff_meta,
        false,
        sub_is_active,
    );
    let q_override = eff_meta
        .get("queue_override")
        .and_then(Value::as_str)
        .unwrap_or("");
    let detail_bucket = if q_override == "dismissed" || q_override == "snoozed" {
        q_override
    } else {
        match detail_watch_status {
            "watched" => "finished",
            "watching" => "watching",
            "want" => "queued",
            _ => "none",
        }
    };
    let watch_compat = json!({
        "bucket": detail_bucket,
        "watch_status": detail_watch_status,
        "is_finished": detail_watch_status == "watched",
        "is_watching": detail_watch_status == "watching",
    });

    Ok(Json(json!({
        "work_id": w.work_id,
        "emby_id": hex_id,
        "space": work_scope.as_str(),
        "is_av": is_av,
        "classification_state": w.classification_state.as_deref().unwrap_or("normal"),
        "review_status": w.review_status.as_deref().unwrap_or("confirmed"),
        "media_type": w.media_type,
        "title": w.canonical_title,
        "original_title": w.original_title,
        "year": w.year,
        "overview": w.overview,
        "rating": w.rating,
        "genres": w.genres,
        "origin_country": w.origin_country,
        "meta": w.meta_json,
        "category": if is_av { "AV" } else { w.primary_category.as_str() },
        "primary_category": w.primary_category,
        "sub_category": sub_cat_display,
        "top_group": category_top_group(&w.primary_category, &w.media_type),
        "midnight_tier": if is_midnight { midnight_quality_tier(&w, &curated_erotic_wids) } else { "" },
        "category_source": w.category_source,
        "category_locked": w.category_locked,
        "category_lock_kind": category_lock_kind(w.category_locked, &w.category_source, &w.meta_json),
        "category_lock_label": category_lock_label(w.category_locked, &w.category_source, &w.meta_json),
        "tmdb_id": if is_av { "" } else { w.tmdb_id.as_str() },
        "imdb_id": if is_av { "" } else { w.imdb_id.as_str() },
        "douban_id": if is_av { "" } else { w.douban_id.as_str() },
        "identity_status": w.identity_status,
        "asset_status": w.asset_status,
        "in_library": w.asset_status == "owned",
        "source_label": work_source_label(&w.asset_status),
        "provider_availability": w.meta_json.get("provider_availability").and_then(Value::as_str).unwrap_or(""),
        "provider_playable": prov_playable,
        "provider_line_count": prov_cnt,
        "provider_sources": prov_srcs,
        "best_quality": w.best_quality,
        "season_count": w.season_count,
        "episode_count": w.episode_count,
        "is_favorite": w.is_favorite,
        "favorite_intent": fav_intent,
        "is_played": w.is_played,
        "is_finished": detail_watch_status == "watched",
        "watch_status": detail_watch_status,
        "playback_position_ticks": w.playback_position_ticks.unwrap_or(0),
        "last_played_at": w.last_played_at.map(|d| d.to_rfc3339()),
        "last_played_source": w.last_played_source.as_deref().unwrap_or(""),
        "personal_rating": w.personal_rating,
        "personal_review": w.personal_review.as_deref().unwrap_or(""),
        "personal_note": personal_note,
        "personal_tags": w.personal_tags.unwrap_or_else(|| json!([])),
        "rewatch_worthy": w.rewatch_worthy.unwrap_or(false),
        "rewatch_count": w.rewatch_count.unwrap_or(0),
        "is_pinned": w.is_pinned.unwrap_or(false),
        "intake_tags": intake_tags,
        "poster_url": work_image_url(work_scope, &hex_id, "Primary", Some("raw=1")),
        "backdrop_url": work_image_url(work_scope, &hex_id, "Backdrop", Some("raw=1")),
        "backdrop_urls": backdrop_urls,
        "watch": watch_compat,
        "subscription": subscription,
        "mp_configured": !st.cfg.mp_base_url.trim().is_empty() && !st.cfg.mp_api_token.trim().is_empty(),
        "avdb_base_url": avdb_base_url,
        "episodes": episodes_out,
        "resource_versions": resources_out,
        "resources": resources_out,
        "external_ids": ext_out,
        "av_work_meta": av_json,
        "av_meta": av_json,
        "av_series": av_series_payload,
    })))
}

async fn load_work_and_check_space(
    pool: &PgPool,
    user: &super::CurrentUser,
    work_id: Uuid,
) -> VlResult<(WorkRow, SpaceScope)> {
    let w: WorkRow = sqlx::query_as(
        "SELECT w.work_id, w.media_type, w.canonical_title, w.original_title, w.sort_title, \
         w.year, w.overview, w.poster_path, w.backdrop_path, w.rating, w.genres, w.origin_country, \
         w.meta_json, w.tmdb_id, w.imdb_id, w.douban_id, w.identity_status, w.primary_category, \
         w.sub_category, w.category_source, w.category_locked, w.asset_status, w.best_quality, \
         w.season_count, w.episode_count, w.emby_primary_item_id, w.is_favorite, w.is_played, \
         w.playback_position_ticks, w.last_played_at, w.last_played_source, w.personal_rating, \
         w.personal_review, w.personal_tags, w.rewatch_worthy, w.rewatch_count, w.is_pinned, \
         w.classification_state, w.review_status, w.first_seen_at, w.last_seen_at, w.updated_at \
         FROM works w WHERE w.work_id = $1 AND w.merged_into_work_id IS NULL",
    )
    .bind(work_id)
    .fetch_optional(pool)
    .await
    .map_err(|e| VlError::Db(format!("查询作品失败: {e}")))?
    .ok_or_else(|| VlError::NotFound("作品不存在".into()))?;
    let ws = work_space_of(w.classification_state.as_deref(), &w.primary_category);
    enforce_space(user, ws)?;
    Ok((w, ws))
}

// ============================================================================
// 3. 原有单作品互动路由（收藏 / 已看 / 评分短评 / 分类 / 元数据）
// ============================================================================

#[derive(Debug, Deserialize)]
struct FavoriteToggleBody {
    value: bool,
    #[serde(default)]
    adult_mode: Option<String>,
    #[serde(default)]
    scope: Option<String>,
    #[serde(default, deserialize_with = "de_opt_i32")]
    season_number: Option<i32>,
    #[serde(default, deserialize_with = "de_opt_i64")]
    updated_at_ms: Option<i64>,
    #[serde(default)]
    device_id: Option<String>,
}

#[derive(Debug, Deserialize)]
struct WatchStatusBody {
    watch_status: String,
    #[serde(default)]
    adult_mode: Option<String>,
    #[serde(default, deserialize_with = "de_opt_i64")]
    progress_ticks: Option<i64>,
    #[serde(default, deserialize_with = "de_opt_i32")]
    season_number: Option<i32>,
    #[serde(default, deserialize_with = "de_opt_i32")]
    episode_number: Option<i32>,
    #[serde(default, deserialize_with = "de_opt_i64")]
    updated_at_ms: Option<i64>,
    #[serde(default)]
    device_id: Option<String>,
}

async fn toggle_favorite(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(work_id): Path<Uuid>,
    Json(body): Json<FavoriteToggleBody>,
) -> VlResult<Json<Value>> {
    let user = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let (w, ws) = load_work_and_check_space(&st.pool, &user, work_id).await?;
    if body.adult_mode.is_some() || headers.get("x-vela-space").is_some() {
        let req_sc = parse_space_with_headers(&headers, None, body.adult_mode.as_deref());
        if req_sc != ws {
            return Err(VlError::NotFound("作品不属于请求指定的空间".into()));
        }
    }

    let now_ms = Utc::now().timestamp_millis();
    let incoming_ms = body.updated_at_ms.unwrap_or(now_ms);
    let stored_fav_ms = w
        .meta_json
        .get("favorite_meta")
        .and_then(|m| m.get("updated_at_ms"))
        .and_then(Value::as_i64)
        .unwrap_or(0);
    if body.updated_at_ms.is_some() && incoming_ms < stored_fav_ms {
        return Ok(Json(json!({
            "ok": true,
            "lww_ignored": true,
            "work_id": work_id,
            "is_favorite": w.is_favorite,
            "favorite_intent": if w.is_favorite { "loved" } else { "" },
            "updated_at_ms": stored_fav_ms,
        })));
    }

    // P1 正交解耦：仅切换真收藏 is_favorite，绝不改动 watch_status 或待观看队列
    let next_fav = body.value;
    let next_intent = if next_fav { "loved" } else { "" };
    let fav_scope = body
        .scope
        .as_deref()
        .map(str::trim)
        .filter(|s| matches!(*s, "series" | "season" | "special"))
        .unwrap_or("series");

    let mut meta = w.meta_json.as_object().cloned().unwrap_or_default();
    if next_fav {
        meta.insert("favorite_intent".into(), json!("loved"));
        meta.remove("favorite_suppressed");
    } else {
        meta.remove("favorite_intent");
        meta.insert("favorite_suppressed".into(), json!(true));
    }
    meta.insert(
        "favorite_meta".into(),
        json!({
            "scope": fav_scope,
            "season_number": body.season_number,
            "updated_at_ms": incoming_ms,
            "device_id": body.device_id.as_deref().unwrap_or(""),
        }),
    );

    if user.is_admin() {
        let mut tx = st
            .pool
            .begin()
            .await
            .map_err(|e| VlError::Db(format!("开启事务失败: {e}")))?;
        sqlx::query(
            "UPDATE works SET is_favorite = $2, meta_json = $3, updated_at = NOW() WHERE work_id = $1",
        )
        .bind(work_id)
        .bind(next_fav)
        .bind(Value::Object(meta))
        .execute(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("更新收藏状态失败: {e}")))?;
        if next_fav {
            sqlx::query(
                "INSERT INTO favorites (work_id, note, created_at) VALUES ($1, '管理台收藏', NOW()) \
                 ON CONFLICT (work_id) DO NOTHING",
            )
            .bind(work_id)
            .execute(&mut *tx)
            .await
            .map_err(|e| VlError::Db(format!("写入 favorites 失败: {e}")))?;
            if let Some(uid) = user.user_id {
                let _ = sqlx::query(
                    "DELETE FROM favorite_suppressions WHERE user_id = $1 AND work_id = $2",
                )
                .bind(uid)
                .bind(work_id)
                .execute(&mut *tx)
                .await;
            }
        } else {
            sqlx::query("DELETE FROM favorites WHERE work_id = $1")
                .bind(work_id)
                .execute(&mut *tx)
                .await
                .map_err(|e| VlError::Db(format!("移除 favorites 失败: {e}")))?;
            if let Some(uid) = user.user_id {
                let _ = sqlx::query(
                    "INSERT INTO favorite_suppressions (user_id, work_id, reason, suppressed_at) \
                     VALUES ($1, $2, 'manual_unfavorite', NOW()) \
                     ON CONFLICT (user_id, work_id) DO UPDATE SET suppressed_at = NOW()",
                )
                .bind(uid)
                .bind(work_id)
                .execute(&mut *tx)
                .await;
            }
        }
        tx.commit()
            .await
            .map_err(|e| VlError::Db(format!("提交收藏事务失败: {e}")))?;
    } else if let Some(uid) = user.user_id {
        sqlx::query(
            "INSERT INTO user_work_state (user_id, work_id, is_favorite, favorite_intent, favorite_suppressed, updated_at) \
             VALUES ($1, $2, $3, $4, $5, NOW()) \
             ON CONFLICT (user_id, work_id) DO UPDATE SET \
               is_favorite = EXCLUDED.is_favorite, \
               favorite_intent = EXCLUDED.favorite_intent, \
               favorite_suppressed = EXCLUDED.favorite_suppressed, \
               updated_at = NOW()",
        )
        .bind(uid)
        .bind(work_id)
        .bind(next_fav)
        .bind(next_intent)
        .bind(!next_fav)
        .execute(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("更新用户收藏状态失败: {e}")))?;
    }

    st.cache.invalidate_all();
    Ok(Json(json!({
        "ok": true,
        "work_id": work_id,
        "is_favorite": next_fav,
        "favorite_intent": next_intent,
        "scope": fav_scope,
        "updated_at_ms": incoming_ms,
    })))
}

/// PUT /api/v1/works/:work_id/watch-status — P1 正交观影状态（none | want | watching | watched），绝不触碰 is_favorite。
async fn set_watch_status(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(work_id): Path<Uuid>,
    Json(body): Json<WatchStatusBody>,
) -> VlResult<Json<Value>> {
    let user = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let (w, ws) = load_work_and_check_space(&st.pool, &user, work_id).await?;
    if body.adult_mode.is_some() || headers.get("x-vela-space").is_some() {
        let req_sc = parse_space_with_headers(&headers, None, body.adult_mode.as_deref());
        if req_sc != ws {
            return Err(VlError::NotFound("作品不属于请求指定的空间".into()));
        }
    }

    let Some(parsed_ws) = vl_domain::WatchStatus::parse_strict(&body.watch_status) else {
        return Err(VlError::BadRequest(
            "watch_status 仅支持 none | want | watching | watched".into(),
        ));
    };

    let now_ms = Utc::now().timestamp_millis();
    let incoming_ms = body.updated_at_ms.unwrap_or(now_ms);
    let stored_ws_ms = w
        .meta_json
        .get("watch_status_meta")
        .and_then(|m| m.get("updated_at_ms"))
        .and_then(Value::as_i64)
        .unwrap_or(0);
    if body.updated_at_ms.is_some() && incoming_ms < stored_ws_ms {
        let cur = derive_watch_status(
            w.is_played,
            w.playback_position_ticks.unwrap_or(0),
            &w.meta_json,
            false,
            false,
        );
        return Ok(Json(json!({
            "ok": true,
            "lww_ignored": true,
            "work_id": work_id,
            "watch_status": cur,
            "is_played": w.is_played,
            "is_favorite": w.is_favorite,
            "updated_at_ms": stored_ws_ms,
        })));
    }

    let mut target_status = parsed_ws.as_str();
    let mut next_played = matches!(parsed_ws, vl_domain::WatchStatus::Watched);
    let mut next_ticks = match parsed_ws {
        vl_domain::WatchStatus::Watching => {
            body.progress_ticks
                .unwrap_or_else(|| w.playback_position_ticks.unwrap_or(0).max(WQ_MIN_PROGRESS_TICKS))
                .max(0)
        }
        vl_domain::WatchStatus::None | vl_domain::WatchStatus::Want | vl_domain::WatchStatus::Watched => 0,
    };

    let mut tx = st
        .pool
        .begin()
        .await
        .map_err(|e| VlError::Db(format!("开启观影状态事务失败: {e}")))?;

    // 剧集指定 season/episode 标已看时：推进该集进度，若后续仍有未看已播集则保持 watching
    if user.is_admin()
        && w.media_type.eq_ignore_ascii_case("tv")
        && matches!(parsed_ws, vl_domain::WatchStatus::Watched)
    {
        if let (Some(sn), Some(en)) = (body.season_number, body.episode_number) {
            let _ = sqlx::query(
                "UPDATE episodes SET is_played = TRUE, last_played_at = NOW(), last_played_source = 'manual' \
                 WHERE work_id = $1 AND (season_number < $2 OR (season_number = $2 AND episode_number <= $3))",
            )
            .bind(work_id)
            .bind(sn)
            .bind(en)
            .execute(&mut *tx)
            .await;
            let remain: i64 = sqlx::query_scalar(
                "SELECT count(*)::bigint FROM episodes \
                 WHERE work_id = $1 AND season_number >= 1 AND is_played = FALSE",
            )
            .bind(work_id)
            .fetch_one(&mut *tx)
            .await
            .unwrap_or(0);
            if remain > 0 {
                target_status = "watching";
                next_played = false;
                next_ticks = body.progress_ticks.unwrap_or(0).max(0);
            }
        } else {
            let _ = sqlx::query(
                "UPDATE episodes SET is_played = TRUE, last_played_at = NOW(), last_played_source = 'manual' \
                 WHERE work_id = $1",
            )
            .bind(work_id)
            .execute(&mut *tx)
            .await;
        }
    } else if user.is_admin()
        && w.media_type.eq_ignore_ascii_case("tv")
        && matches!(parsed_ws, vl_domain::WatchStatus::None | vl_domain::WatchStatus::Want)
    {
        let _ = sqlx::query("UPDATE episodes SET is_played = FALSE, playback_position_ticks = 0 WHERE work_id = $1")
            .bind(work_id)
            .execute(&mut *tx)
            .await;
    }

    let mut meta = w.meta_json.as_object().cloned().unwrap_or_default();
    meta.insert("watch_status".into(), json!(target_status));
    meta.insert(
        "watch_status_meta".into(),
        json!({
            "updated_at_ms": incoming_ms,
            "device_id": body.device_id.as_deref().unwrap_or(""),
            "season_number": body.season_number,
            "episode_number": body.episode_number,
        }),
    );
    match target_status {
        "want" => {
            meta.insert("queue_manual".into(), json!(true));
            meta.remove("queue_override");
        }
        "watching" => {
            meta.remove("queue_override");
        }
        "watched" => {
            meta.remove("queue_manual");
            meta.remove("queue_override");
        }
        _ => {
            meta.insert("queue_manual".into(), json!(false));
            meta.insert("queue_override".into(), json!("dismissed"));
        }
    }

    if user.is_admin() {
        sqlx::query(
            "UPDATE works SET \
               is_played = $2, \
               playback_position_ticks = $3, \
               last_played_at = CASE WHEN $4 IN ('watching', 'watched') THEN NOW() ELSE last_played_at END, \
               last_played_source = CASE WHEN $4 IN ('watching', 'watched') THEN 'manual' ELSE last_played_source END, \
               meta_json = $5, \
               updated_at = NOW() \
             WHERE work_id = $1",
        )
        .bind(work_id)
        .bind(next_played)
        .bind(next_ticks)
        .bind(target_status)
        .bind(Value::Object(meta))
        .execute(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("更新观影状态失败: {e}")))?;

        sqlx::query(
            "INSERT INTO watch_state (work_id, status, progress_seconds, updated_at) \
             VALUES ($1, $2, $3, NOW()) \
             ON CONFLICT (work_id) DO UPDATE SET \
               status = EXCLUDED.status, \
               progress_seconds = EXCLUDED.progress_seconds, \
               updated_at = NOW()",
        )
        .bind(work_id)
        .bind(target_status)
        .bind((next_ticks / 10_000_000) as i32)
        .execute(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("写入 watch_state 失败: {e}")))?;
    } else if let Some(uid) = user.user_id {
        let q_manual = target_status == "want";
        let q_override = if target_status == "none" { "dismissed" } else { "" };
        sqlx::query(
            "INSERT INTO user_work_state (user_id, work_id, is_played, playback_position_ticks, queue_manual, queue_override, last_played_at, last_played_source, updated_at) \
             VALUES ($1, $2, $3, $4, $5, $6, CASE WHEN $3 THEN NOW() ELSE NULL END, 'manual', NOW()) \
             ON CONFLICT (user_id, work_id) DO UPDATE SET \
               is_played = EXCLUDED.is_played, \
               playback_position_ticks = EXCLUDED.playback_position_ticks, \
               queue_manual = EXCLUDED.queue_manual, \
               queue_override = EXCLUDED.queue_override, \
               last_played_at = CASE WHEN EXCLUDED.is_played THEN NOW() ELSE user_work_state.last_played_at END, \
               updated_at = NOW()",
        )
        .bind(uid)
        .bind(work_id)
        .bind(next_played)
        .bind(next_ticks)
        .bind(q_manual)
        .bind(q_override)
        .execute(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("更新用户观影状态失败: {e}")))?;
    }

    let _ = sqlx::query(
        "INSERT INTO watch_events (id, user_id, work_id, kind, detail, created_at) \
         VALUES ($1, $2, $3, $4, $5, NOW())",
    )
    .bind(Uuid::new_v4())
    .bind(user.user_id)
    .bind(work_id)
    .bind(match target_status {
        "watched" => "played",
        "watching" => "watching",
        "want" => "want",
        _ => "unwatched",
    })
    .bind(json!({
        "source": "watch_status",
        "watch_status": target_status,
        "device_id": body.device_id.as_deref().unwrap_or(""),
    }))
    .execute(&mut *tx)
    .await;

    tx.commit()
        .await
        .map_err(|e| VlError::Db(format!("提交观影状态事务失败: {e}")))?;
    st.cache.invalidate_all();

    Ok(Json(json!({
        "ok": true,
        "work_id": work_id,
        "watch_status": target_status,
        "is_played": next_played,
        "is_favorite": w.is_favorite,
        "updated_at_ms": incoming_ms,
    })))
}

async fn toggle_played(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(work_id): Path<Uuid>,
    Json(body): Json<FlagToggleBody>,
) -> VlResult<Json<Value>> {
    let user = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let (w, _ws) = load_work_and_check_space(&st.pool, &user, work_id).await?;
    let mut tx = st
        .pool
        .begin()
        .await
        .map_err(|e| VlError::Db(format!("开启事务失败: {e}")))?;

    if user.is_admin() {
        if body.value {
            sqlx::query(
                "UPDATE works SET is_played = TRUE, last_played_at = NOW(), \
                 last_played_source = 'manual', playback_position_ticks = 0, updated_at = NOW() \
                 WHERE work_id = $1",
            )
            .bind(work_id)
            .execute(&mut *tx)
            .await
            .map_err(|e| VlError::Db(format!("标记已看失败: {e}")))?;
            if w.media_type.eq_ignore_ascii_case("tv") {
                sqlx::query(
                    "UPDATE episodes SET is_played = TRUE, last_played_at = NOW(), \
                     last_played_source = 'manual' WHERE work_id = $1",
                )
                .bind(work_id)
                .execute(&mut *tx)
                .await
                .map_err(|e| VlError::Db(format!("更新剧集已看失败: {e}")))?;
            }
        } else {
            sqlx::query(
                "UPDATE works SET is_played = FALSE, updated_at = NOW() WHERE work_id = $1",
            )
            .bind(work_id)
            .execute(&mut *tx)
            .await
            .map_err(|e| VlError::Db(format!("取消已看失败: {e}")))?;
            if w.media_type.eq_ignore_ascii_case("tv") {
                sqlx::query("UPDATE episodes SET is_played = FALSE WHERE work_id = $1")
                    .bind(work_id)
                    .execute(&mut *tx)
                    .await
                    .map_err(|e| VlError::Db(format!("取消剧集已看失败: {e}")))?;
            }
        }
        sqlx::query(
            "UPDATE works SET meta_json = jsonb_set(COALESCE(meta_json, '{}'::jsonb), '{watch_status}', to_jsonb($2::text), true) WHERE work_id = $1",
        )
        .bind(work_id)
        .bind(if body.value { "watched" } else { "none" })
        .execute(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("更新 watch_status 失败: {e}")))?;
        sqlx::query(
            "INSERT INTO watch_state (work_id, status, progress_seconds, updated_at) \
             VALUES ($1, $2, 0, NOW()) \
             ON CONFLICT (work_id) DO UPDATE SET status = EXCLUDED.status, progress_seconds = 0, updated_at = NOW()",
        )
        .bind(work_id)
        .bind(if body.value { "watched" } else { "none" })
        .execute(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("写入 watch_state 失败: {e}")))?;
    } else if let Some(uid) = user.user_id {
        sqlx::query(
            "INSERT INTO user_work_state (user_id, work_id, is_played, last_played_at, last_played_source, manual_locked, manual_locked_at, updated_at) \
             VALUES ($1, $2, $3, CASE WHEN $3 THEN NOW() ELSE NULL END, 'manual', TRUE, NOW(), NOW()) \
             ON CONFLICT (user_id, work_id) DO UPDATE SET \
               is_played = EXCLUDED.is_played, \
               last_played_at = CASE WHEN EXCLUDED.is_played THEN NOW() ELSE user_work_state.last_played_at END, \
               last_played_source = 'manual', \
               manual_locked = TRUE, \
               manual_locked_at = NOW(), \
               updated_at = NOW()",
        )
        .bind(uid)
        .bind(work_id)
        .bind(body.value)
        .execute(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("更新用户已看状态失败: {e}")))?;
    }

    sqlx::query(
        "INSERT INTO watch_events (id, user_id, work_id, kind, detail, created_at) \
         VALUES ($1, $2, $3, $4, $5, NOW())",
    )
    .bind(Uuid::new_v4())
    .bind(user.user_id)
    .bind(work_id)
    .bind(if body.value { "played" } else { "unplayed" })
    .bind(json!({ "source": "manual" }))
    .execute(&mut *tx)
    .await
    .map_err(|e| VlError::Db(format!("写入 watch_events 失败: {e}")))?;

    tx.commit()
        .await
        .map_err(|e| VlError::Db(format!("提交已看事务失败: {e}")))?;
    st.cache.invalidate_all();
    Ok(Json(json!({
        "ok": true,
        "work_id": work_id,
        "is_played": body.value,
    })))
}

#[allow(clippy::too_many_arguments)]
async fn apply_rating_and_review(
    st: &WebState,
    user: &super::CurrentUser,
    work_id: Uuid,
    personal_rating: Option<i32>,
    rewatch_worthy: Option<bool>,
    rewatch_count: Option<i32>,
    personal_tags: Option<Vec<String>>,
    personal_note: Option<String>,
    personal_review: Option<String>,
    is_pinned: Option<bool>,
) -> VlResult<Value> {
    let (w, ws) = load_work_and_check_space(&st.pool, user, work_id).await?;
    let mut new_rating = w.personal_rating;
    let mut new_rewatch = w.rewatch_worthy.unwrap_or(false);
    let mut new_rewatch_cnt = w.rewatch_count.unwrap_or(0);
    let mut new_fav = w.is_favorite;
    let mut meta = w.meta_json.as_object().cloned().unwrap_or_default();
    let suppressed = meta
        .get("favorite_suppressed")
        .and_then(Value::as_bool)
        .unwrap_or(false);

    if let Some(raw_score) = personal_rating {
        if !(0..=10).contains(&raw_score) {
            return Err(VlError::BadRequest("评分必须为 0（清除）或 1~10 整数".into()));
        }
        new_rating = if raw_score == 0 {
            None
        } else {
            Some(raw_score as f64)
        };
        let flags = rating_pyramid_flags(new_rating, rewatch_worthy.unwrap_or(new_rewatch));
        if flags.rewatch_pool {
            new_rewatch = true;
        }
        // P1 解耦：评分 >= 8 不再自动修改 is_favorite，真收藏仅由用户显式点击控制
        let _ = (suppressed, &mut meta, &mut new_fav);
    }
    if let Some(rw) = rewatch_worthy {
        new_rewatch = rw;
    }
    if let Some(rc) = rewatch_count {
        new_rewatch_cnt = rc.max(0);
    }
    let clean_tags: Option<Value> = personal_tags.map(|list| {
        let trimmed: Vec<String> = list
            .into_iter()
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty())
            .take(8)
            .collect();
        json!(trimmed)
    });
    let clean_note = personal_note.map(|s| s.trim().chars().take(500).collect::<String>());
    let clean_review = personal_review.map(|s| s.trim().chars().take(1000).collect::<String>());

    if user.is_admin() {
        let mut qb = QueryBuilder::new("UPDATE works SET updated_at = NOW()");
        if personal_rating.is_some() {
            qb.push(", personal_rating = ")
                .push_bind(new_rating)
                .push(", personal_rating_updated_at = NOW()")
                .push(", rewatch_worthy = ")
                .push_bind(new_rewatch)
                .push(", is_favorite = ")
                .push_bind(new_fav)
                .push(", meta_json = ")
                .push_bind(Value::Object(meta.clone()));
        } else if rewatch_worthy.is_some() {
            qb.push(", rewatch_worthy = ").push_bind(new_rewatch);
        }
        if rewatch_count.is_some() {
            qb.push(", rewatch_count = ").push_bind(new_rewatch_cnt);
        }
        if let Some(ref tg) = clean_tags {
            qb.push(", personal_tags = ").push_bind(tg.clone());
        }
        if let Some(ref nt) = clean_note {
            qb.push(", personal_note = ").push_bind(nt.clone());
        }
        if let Some(ref rv) = clean_review {
            qb.push(", personal_review = ").push_bind(rv.clone());
        }
        if let Some(pin) = is_pinned {
            qb.push(", is_pinned = ")
                .push_bind(pin)
                .push(", pinned_at = ")
                .push(if pin { "NOW()" } else { "NULL" });
        }
        qb.push(" WHERE work_id = ").push_bind(work_id);
        qb.build()
            .execute(&st.pool)
            .await
            .map_err(|e| VlError::Db(format!("保存评分/短评失败: {e}")))?;

        if new_fav && !w.is_favorite {
            let _ = sqlx::query(
                "INSERT INTO favorites (work_id, note, created_at) VALUES ($1, '高分自动收藏', NOW()) \
                 ON CONFLICT (work_id) DO NOTHING",
            )
            .bind(work_id)
            .execute(&st.pool)
            .await;
        }
    } else if let Some(uid) = user.user_id {
        let score_i32 = new_rating.map(|v| v as i32);
        let note_val = clean_note.clone().or_else(|| clean_review.clone());
        sqlx::query(
            "INSERT INTO user_work_state (user_id, work_id, personal_rating, personal_rating_updated_at, rewatch_worthy, rewatch_count, is_favorite, favorite_intent, is_pinned, personal_note, personal_tags, updated_at) \
             VALUES ($1, $2, $3, CASE WHEN $4 THEN NOW() ELSE NULL END, COALESCE($5, FALSE), COALESCE($6, 0), COALESCE($7, FALSE), COALESCE($8, ''), COALESCE($9, FALSE), COALESCE($10, ''), COALESCE($11, '[]'::jsonb), NOW()) \
             ON CONFLICT (user_id, work_id) DO UPDATE SET \
               personal_rating = CASE WHEN $4 THEN $3 ELSE user_work_state.personal_rating END, \
               personal_rating_updated_at = CASE WHEN $4 THEN NOW() ELSE user_work_state.personal_rating_updated_at END, \
               rewatch_worthy = COALESCE($5, user_work_state.rewatch_worthy), \
               rewatch_count = COALESCE($6, user_work_state.rewatch_count), \
               is_favorite = COALESCE($7, user_work_state.is_favorite), \
               favorite_intent = COALESCE($8, user_work_state.favorite_intent), \
               is_pinned = COALESCE($9, user_work_state.is_pinned), \
               personal_note = COALESCE($10, user_work_state.personal_note), \
               personal_tags = COALESCE($11, user_work_state.personal_tags), \
               updated_at = NOW()",
        )
        .bind(uid)
        .bind(work_id)
        .bind(score_i32)
        .bind(personal_rating.is_some())
        .bind(if personal_rating.is_some() || rewatch_worthy.is_some() {
            Some(new_rewatch)
        } else {
            None
        })
        .bind(rewatch_count.map(|c| c.max(0)))
        .bind(if personal_rating.is_some() && new_fav && !suppressed {
            Some(true)
        } else {
            None
        })
        .bind(if personal_rating.is_some() && new_fav && !suppressed {
            Some("loved")
        } else {
            None
        })
        .bind(is_pinned)
        .bind(note_val)
        .bind(clean_tags.clone())
        .execute(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("保存用户评分状态失败: {e}")))?;
    }

    let flags = rating_pyramid_flags(new_rating, new_rewatch);
    st.cache.invalidate_all();

    Ok(json!({
        "ok": true,
        "work_id": work_id,
        "personal_rating": new_rating,
        "rewatch_worthy": new_rewatch,
        "rewatch_count": new_rewatch_cnt,
        "personal_tags": clean_tags.or(w.personal_tags).unwrap_or_else(|| json!([])),
        "personal_note": clean_note.unwrap_or_default(),
        "personal_review": clean_review.or(w.personal_review).unwrap_or_default(),
        "is_pinned": is_pinned.unwrap_or(w.is_pinned.unwrap_or(false)),
        "is_favorite": new_fav,
        "favorite_intent": favorite_intent_of(new_fav, &Value::Object(meta), ws),
        "rating_flags": {
            "auto_loved": flags.auto_loved,
            "rewatch_pool": flags.rewatch_pool,
            "hall_of_fame": flags.hall_of_fame,
        },
    }))
}

async fn quick_rate_work(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(work_id): Path<Uuid>,
    Json(body): Json<QuickRateBody>,
) -> VlResult<Json<Value>> {
    let user = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let res = apply_rating_and_review(
        &st,
        &user,
        work_id,
        body.personal_rating,
        body.rewatch_worthy,
        None,
        None,
        body.personal_note,
        None,
        None,
    )
    .await?;
    Ok(Json(res))
}

async fn update_review(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(work_id): Path<Uuid>,
    Json(body): Json<ReviewBody>,
) -> VlResult<Json<Value>> {
    let user = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let res = apply_rating_and_review(
        &st,
        &user,
        work_id,
        body.personal_rating,
        body.rewatch_worthy,
        body.rewatch_count,
        body.personal_tags,
        body.personal_note,
        body.personal_review,
        body.is_pinned,
    )
    .await?;
    Ok(Json(res))
}

async fn update_category(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(work_id): Path<Uuid>,
    Json(body): Json<CategoryBody>,
) -> VlResult<Json<Value>> {
    let user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let target_cat = body.primary_category.trim();
    if target_cat.is_empty() {
        return Err(VlError::BadRequest("primary_category 不能为空".into()));
    }
    let locked = body.locked.unwrap_or(true);
    let (w, ws) = load_work_and_check_space(&st.pool, &user, work_id).await?;

    let is_av_work_target = matches!(ws, SpaceScope::Av);
    if is_av_work_target && !is_valid_av_category(target_cat) {
        return Err(VlError::BadRequest(
            "L0 安全域拦截：AV 域作品禁止移入常规或午夜分类".into(),
        ));
    }

    let db_primary_cat = if is_av_work_target { "AV" } else { target_cat };
    let norm_av_cat = if is_av_work_target && target_cat != "AV" {
        Some(display_av_category(target_cat))
    } else {
        None
    };
    let next_state = if is_av_work_target {
        "av"
    } else if target_cat == "午夜剧场" {
        "midnight"
    } else {
        "normal"
    };
    let mut meta = w.meta_json.as_object().cloned().unwrap_or_default();
    meta.insert("lock_trust".into(), json!("single_manual"));
    if target_cat == "午夜剧场" {
        meta.remove("manual_category_override");
    } else if !is_av_work_target {
        meta.insert("manual_category_override".into(), json!(true));
    }
    let effective_cat = norm_av_cat.as_deref().unwrap_or(db_primary_cat);
    let evidence = json!({
        "manual_single": true,
        "primary_category": effective_cat,
    });
    let sub_val = body
        .sub_category
        .as_deref()
        .map(str::trim)
        .unwrap_or_else(|| w.sub_category.as_deref().unwrap_or(""));

    let mut tx = st
        .pool
        .begin()
        .await
        .map_err(|e| VlError::Db(format!("开启分类事务失败: {e}")))?;
    sqlx::query(
        "UPDATE works SET primary_category = $2, sub_category = $3, category_source = 'manual', \
         category_locked = $4, classification_state = $5, review_status = 'confirmed', \
         classification_evidence = $6, meta_json = $7, updated_at = NOW() \
         WHERE work_id = $1",
    )
    .bind(work_id)
    .bind(db_primary_cat)
    .bind(sub_val)
    .bind(locked)
    .bind(next_state)
    .bind(&evidence)
    .bind(Value::Object(meta))
    .execute(&mut *tx)
    .await
    .map_err(|e| VlError::Db(format!("更新作品分类失败: {e}")))?;

    if let Some(ref av_cat) = norm_av_cat {
        sqlx::query(
            "UPDATE av_work_meta \
             SET primary_av_category = $2, \
                 version_categories = jsonb_build_array($2::text), \
                 updated_at = NOW() \
             WHERE work_id = $1",
        )
        .bind(work_id)
        .bind(av_cat)
        .execute(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("更新 AV 子分类失败: {e}")))?;
    }

    let _ = sqlx::query(
        "INSERT INTO classification_decisions \
         (decision_id, work_id, space, source_kind, category, confidence, evidence_json, \
          locked, decision_status, previous_space, previous_category, reviewed_by, created_at) \
         VALUES ($1, $2, $3, 'manual_single', $4, 1.0, $5, $6, 'confirmed', $7, $8, $9, NOW())",
    )
    .bind(Uuid::new_v4())
    .bind(work_id)
    .bind(if next_state == "normal" {
        "regular"
    } else {
        next_state
    })
    .bind(effective_cat)
    .bind(&evidence)
    .bind(locked)
    .bind(ws.as_str())
    .bind(&w.primary_category)
    .bind(&user.username)
    .execute(&mut *tx)
    .await;

    tx.commit()
        .await
        .map_err(|e| VlError::Db(format!("提交分类事务失败: {e}")))?;
    st.cache.invalidate_all();

    Ok(Json(json!({
        "ok": true,
        "work_id": work_id,
        "category": effective_cat,
        "primary_av_category": norm_av_cat.unwrap_or_default(),
        "sub_category": sub_val,
        "category_source": "manual",
        "category_locked": locked,
        "locked": locked,
        "classification_state": next_state,
    })))
}

async fn patch_metadata(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(work_id): Path<Uuid>,
    Json(body): Json<MetadataPatchBody>,
) -> VlResult<Json<Value>> {
    let user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let (_w, ws) = load_work_and_check_space(&st.pool, &user, work_id).await?;

    let mut qb = QueryBuilder::new("UPDATE works SET updated_at = NOW()");
    if let Some(ref t) = body.title {
        let t = t.trim();
        if !t.is_empty() {
            qb.push(", canonical_title = ").push_bind(t.to_string());
        }
    }
    if let Some(ref ot) = body.original_title {
        qb.push(", original_title = ")
            .push_bind(ot.trim().to_string());
    }
    if let Some(y) = body.year {
        qb.push(", year = ").push_bind(y);
    }
    if let Some(ref mt) = body.media_type {
        let m = mt.trim().to_ascii_lowercase();
        if matches!(m.as_str(), "movie" | "tv") {
            qb.push(", media_type = ").push_bind(m);
        }
    }
    if !matches!(ws, SpaceScope::Av) {
        if let Some(ref tmdb) = body.tmdb_id {
            qb.push(", tmdb_id = ").push_bind(tmdb.trim().to_string());
        }
        if let Some(ref imdb) = body.imdb_id {
            qb.push(", imdb_id = ").push_bind(imdb.trim().to_string());
        }
    }
    if let Some(ref ov) = body.overview {
        qb.push(", overview = ").push_bind(ov.trim().to_string());
    }
    qb.push(" WHERE work_id = ").push_bind(work_id);
    qb.build()
        .execute(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("更新作品元数据失败: {e}")))?;

    st.cache.invalidate_all();
    Ok(Json(json!({ "ok": true, "work_id": work_id })))
}

// ============================================================================
// 4. 新增 15 大块（16 条）核心操作路由
// ============================================================================

/// POST /api/v1/works/:work_id/midnight-tier
async fn set_work_midnight_tier(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(work_id): Path<Uuid>,
    Json(body): Json<MidnightTierBody>,
) -> VlResult<Json<Value>> {
    let user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let val = body.tier.trim().to_ascii_lowercase();
    if !matches!(val.as_str(), "art" | "adult" | "auto") {
        return Err(VlError::BadRequest(
            "tier 必须为 art / adult / auto".into(),
        ));
    }
    let (w, _ws) = load_work_and_check_space(&st.pool, &user, work_id).await?;
    let mut meta = w.meta_json.as_object().cloned().unwrap_or_default();
    if val == "auto" {
        meta.remove("midnight_tier");
        meta.remove("midnight_tier_locked");
    } else {
        meta.insert("midnight_tier".into(), json!(val));
        meta.insert("midnight_tier_locked".into(), json!(true));
    }
    sqlx::query("UPDATE works SET meta_json = $2, updated_at = NOW() WHERE work_id = $1")
        .bind(work_id)
        .bind(Value::Object(meta))
        .execute(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("更新午夜质感分级失败: {e}")))?;

    st.cache.invalidate_all();
    Ok(Json(json!({
        "ok": true,
        "work_id": work_id,
        "midnight_tier": val,
    })))
}

/// POST /api/v1/works/:work_id/tombstone
async fn create_work_tombstone(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(work_id): Path<Uuid>,
    body: Option<Json<TombstoneCreateBody>>,
) -> VlResult<Json<Value>> {
    let user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let (w, ws) = load_work_and_check_space(&st.pool, &user, work_id).await?;

    let reason = body
        .and_then(|Json(b)| b.reason)
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| "手动删除".into());

    // 若已有活跃墓碑，直接返回，避免重复插入
    if let Some((existing_tid,)) = sqlx::query_as::<_, (Uuid,)>(
        "SELECT tombstone_id FROM tombstones \
         WHERE work_id = $1 AND scope = 'work' AND active = TRUE LIMIT 1",
    )
    .bind(work_id)
    .fetch_optional(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询墓碑状态失败: {e}")))?
    {
        return Ok(Json(json!({
            "ok": true,
            "tombstone_id": existing_tid,
        })));
    }

    let av_meta: Option<AvWorkMetaRow> = if matches!(ws, SpaceScope::Av) {
        sqlx::query_as(
            "SELECT work_id, identity_track, canonical_code, actresses, studio, series_name, \
                    release_date, is_episodic, creator_group, duration_seconds, \
                    primary_av_category, version_categories, has_zh_sub, is_playable, \
                    av_tags, updated_at \
             FROM av_work_meta WHERE work_id = $1",
        )
        .bind(work_id)
        .fetch_optional(&st.pool)
        .await
        .ok()
        .flatten()
    } else {
        None
    };

    let fp = build_identity_fingerprint(&w, av_meta.as_ref());
    let tb_media_type = if matches!(ws, SpaceScope::Av) {
        "av"
    } else {
        w.media_type.as_str()
    };
    let tid = Uuid::new_v4();

    let mut tx = st
        .pool
        .begin()
        .await
        .map_err(|e| VlError::Db(format!("开启墓碑事务失败: {e}")))?;
    sqlx::query(
        "INSERT INTO tombstones \
         (tombstone_id, scope, work_id, reason, media_type, title_snapshot, year_snapshot, \
          tmdb_snapshot, imdb_snapshot, identity_fingerprint, actor, active, restored_by, created_at) \
         VALUES ($1, 'work', $2, $3, $4, $5, $6, $7, $8, $9, $10, TRUE, '', NOW())",
    )
    .bind(tid)
    .bind(work_id)
    .bind(&reason)
    .bind(tb_media_type)
    .bind(&w.canonical_title)
    .bind(w.year)
    .bind(&w.tmdb_id)
    .bind(&w.imdb_id)
    .bind(&fp)
    .bind(&user.username)
    .execute(&mut *tx)
    .await
    .map_err(|e| VlError::Db(format!("写入墓碑失败: {e}")))?;

    let _ = sqlx::query(
        "INSERT INTO audit_events (id, kind, actor, detail, created_at) \
         VALUES ($1, 'tombstone_create', $2, $3, NOW())",
    )
    .bind(Uuid::new_v4())
    .bind(&user.username)
    .bind(json!({
        "work_id": work_id,
        "title": w.canonical_title,
        "reason": reason,
    }))
    .execute(&mut *tx)
    .await;

    tx.commit()
        .await
        .map_err(|e| VlError::Db(format!("提交墓碑事务失败: {e}")))?;
    st.cache.invalidate_all();

    Ok(Json(json!({
        "ok": true,
        "tombstone_id": tid,
    })))
}

/// POST /api/v1/works/:work_id/mp-subscribe
async fn push_work_mp_subscribe(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(work_id): Path<Uuid>,
    body: Option<Json<MpSubscribeBody>>,
) -> VlResult<Json<Value>> {
    let user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let (w, ws) = load_work_and_check_space(&st.pool, &user, work_id).await?;
    if matches!(ws, SpaceScope::Av) {
        return Err(VlError::BadRequest(
            "AV 独立域作品不使用 MoviePilot 订阅，请使用 AVDB 订阅".into(),
        ));
    }

    let req_body = body.map(|Json(b)| b).unwrap_or_default();
    let season = req_body.season;

    let mut mp_pushed = false;
    let mut mp_subscribe_id: Option<Value> = None;
    let mut mp_message = String::new();

    let mp_base = st.cfg.mp_base_url.trim().trim_end_matches('/');
    let mp_token = st.cfg.mp_api_token.trim();
    if !mp_base.is_empty() && !mp_token.is_empty() {
        if let Ok(cli) = build_direct_client(12) {
            let tmdb_num = w.tmdb_id.trim().parse::<i64>().ok();
            let mp_type = if w.media_type.eq_ignore_ascii_case("tv") {
                "电视剧"
            } else {
                "电影"
            };
            let mut payload = serde_json::Map::new();
            payload.insert("name".into(), json!(w.canonical_title));
            payload.insert("type".into(), json!(mp_type));
            if let Some(y) = w.year {
                payload.insert("year".into(), json!(y.to_string()));
            }
            if let Some(tid) = tmdb_num {
                payload.insert("tmdbid".into(), json!(tid));
            }
            if let Some(sn) = season.filter(|&s| s > 0) {
                payload.insert("season".into(), json!(sn));
            }
            let url = format!("{mp_base}/api/v1/subscribe/");
            match cli
                .post(&url)
                .header("X-API-KEY", mp_token)
                .json(&Value::Object(payload))
                .send()
                .await
            {
                Ok(resp) if resp.status().is_success() => {
                    mp_pushed = true;
                    if let Ok(v) = resp.json::<Value>().await {
                        mp_subscribe_id = v
                            .get("data")
                            .and_then(|d| d.get("id"))
                            .or_else(|| v.get("id"))
                            .cloned();
                        mp_message = v
                            .get("message")
                            .and_then(Value::as_str)
                            .unwrap_or("已推送至 MoviePilot")
                            .to_string();
                    } else {
                        mp_message = "已推送至 MoviePilot".into();
                    }
                }
                Ok(resp) => {
                    let code = resp.status().as_u16();
                    tracing::warn!(work_id = %work_id, status = code, "MoviePilot 订阅接口返回非 2xx，已降级记录本地订阅意图");
                    mp_message = format!("MoviePilot 返回 HTTP {code}，已登记本地订阅意图");
                }
                Err(_) => {
                    tracing::warn!(work_id = %work_id, "连接 MoviePilot 超时或失败，已降级记录本地订阅意图");
                    mp_message = "MoviePilot 暂不可达，已登记本地订阅意图".into();
                }
            }
        }
    } else {
        mp_message = "未配置 MoviePilot，已登记本地订阅意图".into();
    }

    let detail = json!({
        "title": w.canonical_title,
        "year": w.year,
        "season": season,
        "source": "manual",
        "mp_pushed": mp_pushed,
        "subscribe_id": mp_subscribe_id,
        "message": mp_message,
        "updated_by": user.username,
        "pushed_at": Utc::now().to_rfc3339(),
    });

    let existing: Option<(Uuid,)> = sqlx::query_as(
        "SELECT id FROM subscription_intents WHERE work_id = $1 ORDER BY last_seen_at DESC LIMIT 1",
    )
    .bind(work_id)
    .fetch_optional(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询订阅意图失败: {e}")))?;

    if let Some((sid,)) = existing {
        sqlx::query(
            "UPDATE subscription_intents \
             SET status = 'active', tmdb_id = $2, media_type = $3, detail = $4, last_seen_at = NOW() \
             WHERE id = $1",
        )
        .bind(sid)
        .bind(&w.tmdb_id)
        .bind(&w.media_type)
        .bind(&detail)
        .execute(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("更新订阅意图失败: {e}")))?;
    } else {
        sqlx::query(
            "INSERT INTO subscription_intents \
             (id, work_id, tmdb_id, media_type, status, detail, first_seen_at, last_seen_at) \
             VALUES ($1, $2, $3, $4, 'active', $5, NOW(), NOW())",
        )
        .bind(Uuid::new_v4())
        .bind(work_id)
        .bind(&w.tmdb_id)
        .bind(&w.media_type)
        .bind(&detail)
        .execute(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("创建订阅意图失败: {e}")))?;
    }

    let _ = sqlx::query(
        "INSERT INTO audit_events (id, kind, actor, detail, created_at) \
         VALUES ($1, 'mp_subscribe_push', $2, $3, NOW())",
    )
    .bind(Uuid::new_v4())
    .bind(&user.username)
    .bind(json!({ "work_id": work_id, "mp_pushed": mp_pushed }))
    .execute(&st.pool)
    .await;

    st.cache.invalidate_all();
    Ok(Json(json!({
        "ok": true,
        "work_id": work_id,
        "status": "active",
        "mp_pushed": mp_pushed,
        "message": mp_message,
    })))
}

/// DELETE /api/v1/works/:work_id/mp-subscribe
async fn cancel_work_mp_subscribe(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(work_id): Path<Uuid>,
) -> VlResult<Json<Value>> {
    let user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let (_w, _ws) = load_work_and_check_space(&st.pool, &user, work_id).await?;

    let rows: Vec<(Uuid, Value)> = sqlx::query_as(
        "SELECT id, COALESCE(detail, '{}'::jsonb) FROM subscription_intents \
         WHERE work_id = $1 AND status <> 'ended'",
    )
    .bind(work_id)
    .fetch_all(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询订阅意图失败: {e}")))?;

    let mut mp_cancelled = false;
    let mp_base = st.cfg.mp_base_url.trim().trim_end_matches('/');
    let mp_token = st.cfg.mp_api_token.trim();

    if !mp_base.is_empty() && !mp_token.is_empty() {
        if let Ok(cli) = build_direct_client(12) {
            for (_, detail) in &rows {
                let sub_id_str = detail
                    .get("subscribe_id")
                    .or_else(|| detail.get("mp_subscribe_id"))
                    .and_then(|v| {
                        v.as_i64()
                            .map(|n| n.to_string())
                            .or_else(|| v.as_str().map(str::trim).map(ToOwned::to_owned))
                    })
                    .filter(|s| !s.is_empty());
                if let Some(sub_id) = sub_id_str {
                    let url = format!("{mp_base}/api/v1/subscribe/{sub_id}");
                    if let Ok(resp) = cli.delete(&url).header("X-API-KEY", mp_token).send().await {
                        if resp.status().is_success() {
                            mp_cancelled = true;
                        }
                    }
                }
            }
        }
    }

    sqlx::query(
        "UPDATE subscription_intents \
         SET status = 'ended', \
             detail = COALESCE(detail, '{}'::jsonb) || jsonb_build_object('cancelled_at', $2::text, 'cancelled_by', $3::text), \
             last_seen_at = NOW() \
         WHERE work_id = $1 AND status <> 'ended'",
    )
    .bind(work_id)
    .bind(Utc::now().to_rfc3339())
    .bind(&user.username)
    .execute(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("取消订阅意图失败: {e}")))?;

    let _ = sqlx::query(
        "INSERT INTO audit_events (id, kind, actor, detail, created_at) \
         VALUES ($1, 'mp_subscribe_cancel', $2, $3, NOW())",
    )
    .bind(Uuid::new_v4())
    .bind(&user.username)
    .bind(json!({ "work_id": work_id, "mp_cancelled": mp_cancelled }))
    .execute(&st.pool)
    .await;

    st.cache.invalidate_all();
    Ok(Json(json!({
        "ok": true,
        "work_id": work_id,
        "status": "ended",
        "mp_cancelled": mp_cancelled,
    })))
}

/// GET /api/v1/works/:work_id/streams
async fn get_work_streams(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(work_id): Path<Uuid>,
    Query(q): Query<StreamsQuery>,
) -> VlResult<Json<Value>> {
    let user = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let (w, ws) = load_work_and_check_space(&st.pool, &user, work_id).await?;
    let is_av = matches!(ws, SpaceScope::Av);
    let url_prefix = match ws {
        SpaceScope::Av => "/AV",
        SpaceScope::Midnight => "/midnight",
        SpaceScope::Regular => "/regular",
    };

    // 若为剧集，定位代表集（优先指定 episode_id，否则首个未看已播集或首集）
    let mut probe_ep: Option<EpisodeDetailRow> = None;
    if let Some(ep_str) = q
        .episode_id
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        if let Ok(eid) = Uuid::parse_str(ep_str) {
            probe_ep = sqlx::query_as(
                "SELECT episode_id, season_number, episode_number, title, overview, meta_json, \
                        best_quality, is_played, playback_position_ticks, last_played_at, last_played_source \
                 FROM episodes WHERE episode_id = $1 AND work_id = $2",
            )
            .bind(eid)
            .bind(work_id)
            .fetch_optional(&st.pool)
            .await
            .unwrap_or(None);
        }
    }
    if probe_ep.is_none() && w.media_type.eq_ignore_ascii_case("tv") {
        let eps: Vec<EpisodeDetailRow> = sqlx::query_as(
            "SELECT episode_id, season_number, episode_number, title, overview, meta_json, \
                    best_quality, is_played, playback_position_ticks, last_played_at, last_played_source \
             FROM episodes WHERE work_id = $1 ORDER BY season_number ASC, episode_number ASC",
        )
        .bind(work_id)
        .fetch_all(&st.pool)
        .await
        .unwrap_or_default();
        let cst = FixedOffset::east_opt(8 * 3600).expect("valid cst");
        let today_s = Utc::now().with_timezone(&cst).format("%Y-%m-%d").to_string();
        probe_ep = eps
            .iter()
            .position(|e| {
                if e.is_played {
                    return false;
                }
                let pd = e
                    .meta_json
                    .get("premiere_date")
                    .and_then(Value::as_str)
                    .map(|s| s.chars().take(10).collect::<String>())
                    .unwrap_or_default();
                pd.is_empty() || pd <= today_s
            })
            .or_else(|| if eps.is_empty() { None } else { Some(0) })
            .map(|idx| eps.into_iter().nth(idx).unwrap());
    }

    let emby_target_id = match probe_ep {
        Some(ref ep) => format!("ep_{}", ep.episode_id.simple()),
        None => w.work_id.simple().to_string(),
    };

    let pref_key = w
        .meta_json
        .get("preferred_stream_key")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();

    // 1. 本地 / 基本盘 resource_versions 线路
    let rvs: Vec<ResourceDetailRow> = sqlx::query_as(
        "SELECT rv.resource_id, rv.source_id, s.name AS source_name, rv.emby_item_id, \
                COALESCE(rv.media_source_id, '') AS media_source_id, \
                rv.file_name, rv.container, rv.size_bytes, rv.bitrate, rv.width, rv.height, \
                rv.video_codec, rv.dynamic_range, rv.source_type, rv.censor_edition, \
                rv.zh_sub_type, rv.availability, rv.missing_streak, rv.last_seen_at \
         FROM resource_versions rv \
         JOIN sources s ON s.source_id = rv.source_id \
         WHERE rv.work_id = $1 AND rv.availability = 'current' \
         ORDER BY rv.height DESC, rv.bitrate DESC, rv.size_bytes DESC",
    )
    .bind(work_id)
    .fetch_all(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询线路资源失败: {e}")))?;

    let mut streams: Vec<Value> = Vec::new();
    let mut seen_keys: HashSet<String> = HashSet::new();
    let mut provider_ids: HashSet<String> = HashSet::new();

    for r in rvs {
        provider_ids.insert(r.source_id.to_string());
        let stream_key = if !r.media_source_id.trim().is_empty() {
            r.media_source_id.trim().to_string()
        } else {
            format!("rv_{}", r.resource_id.simple())
        };
        if !seen_keys.insert(stream_key.clone()) {
            continue;
        }
        let container = if r.container.trim().is_empty() {
            "mkv"
        } else {
            r.container.trim()
        };
        let res_label = if r.height >= 2000 {
            "4K"
        } else if r.height >= 1000 {
            "1080p"
        } else if r.height >= 700 {
            "720p"
        } else if r.height > 0 {
            "SD"
        } else {
            ""
        };
        let quality_label = [res_label, r.dynamic_range.as_str(), r.source_type.as_str()]
            .into_iter()
            .filter(|s| !s.is_empty() && *s != "SDR")
            .collect::<Vec<_>>()
            .join(" ");
        let display_name = if quality_label.is_empty() {
            r.source_name.clone()
        } else {
            format!("{} · {}", r.source_name, quality_label)
        };
        let censor = r.censor_edition.unwrap_or_else(|| "unknown".into());
        let zh_sub = r.zh_sub_type.unwrap_or_else(|| "unknown".into());
        let size_label = if r.size_bytes >= 1_073_741_824 {
            format!("{:.1} GB", r.size_bytes as f64 / 1_073_741_824.0)
        } else if r.size_bytes > 0 {
            format!("{} MB", (r.size_bytes / 1_048_576).max(1))
        } else {
            String::new()
        };
        let bitrate_label = if r.bitrate >= 1_000_000 {
            format!("{:.1}Mbps", r.bitrate as f64 / 1_000_000.0)
        } else if r.bitrate > 0 {
            format!("{}Kbps", r.bitrate / 1000)
        } else {
            String::new()
        };
        let av_is_uncensored = matches!(
            censor.as_str(),
            "uncensored" | "cracked" | "leaked" | "无码破解" | "无码流出" | "原生无码"
        );
        let av_has_zh = !matches!(zh_sub.as_str(), "" | "none" | "unknown");
        let mut av_tags: Vec<&str> = Vec::new();
        if is_av {
            if av_is_uncensored {
                av_tags.push("无码");
            }
            if av_has_zh {
                av_tags.push("中字");
            }
        }
        let play_url = format!(
            "{url_prefix}/emby/Videos/{emby_target_id}/stream.{container}?Static=true&MediaSourceId={stream_key}"
        );
        streams.push(json!({
            "stream_key": stream_key,
            "resource_id": r.resource_id,
            "source_id": r.source_id,
            "source_name": r.source_name,
            "display_name": display_name,
            "file_name": decode_filename(&r.file_name),
            "container": container,
            "size_bytes": r.size_bytes,
            "size_label": size_label,
            "bitrate": r.bitrate,
            "bitrate_label": bitrate_label,
            "width": r.width,
            "height": r.height,
            "video_codec": r.video_codec,
            "audio_summary": "",
            "dynamic_range": r.dynamic_range,
            "source_type": r.source_type,
            "censor_edition": censor,
            "zh_sub_type": zh_sub,
            "av_censor": if is_av { censor.as_str() } else { "" },
            "av_has_zh": is_av && av_has_zh,
            "av_is_ltx": false,
            "av_is_uncensored": is_av && av_is_uncensored,
            "av_tags": av_tags,
            "default_audio_stream_index": Value::Null,
            "default_subtitle_stream_index": Value::Null,
            "availability": r.availability,
            "quality_label": quality_label,
            "is_backup": false,
            "is_preferred": !pref_key.is_empty() && pref_key == stream_key,
            "play_url": play_url,
        }));
    }

    // 2. 外部供源缓存线路（meta_json.provider_streams_cache）
    if let Some(cache_map) = w
        .meta_json
        .get("provider_streams_cache")
        .and_then(Value::as_object)
    {
        for entry in cache_map.values() {
            if let Some(arr) = entry.get("streams").and_then(Value::as_array) {
                for st_obj in arr {
                    let Some(m) = st_obj.as_object() else { continue };
                    let sk = m
                        .get("stream_key")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .trim()
                        .to_string();
                    if sk.is_empty() || !seen_keys.insert(sk.clone()) {
                        continue;
                    }
                    if let Some(sid) = m.get("source_id").and_then(Value::as_str) {
                        provider_ids.insert(sid.to_string());
                    }
                    let mut clean = m.clone();
                    clean.remove("media_streams");
                    clean.remove("direct_url");
                    clean.remove("api_key");
                    let container = clean
                        .get("container")
                        .and_then(Value::as_str)
                        .filter(|s| !s.is_empty())
                        .unwrap_or("mkv");
                    let play_url = format!(
                        "{url_prefix}/emby/Videos/{emby_target_id}/stream.{container}?Static=true&MediaSourceId={sk}"
                    );
                    clean.insert("play_url".into(), json!(play_url));
                    clean.insert(
                        "is_preferred".into(),
                        json!(!pref_key.is_empty() && pref_key == sk),
                    );
                    streams.push(Value::Object(clean));
                }
            }
        }
    }

    // 3. 自定义备用线路（meta_json.custom_backups）
    let mut backups_out: Vec<Value> = Vec::new();
    if let Some(backups) = w.meta_json.get("custom_backups").and_then(Value::as_array) {
        for b in backups {
            let Some(bm) = b.as_object() else { continue };
            let bid = bm
                .get("id")
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim();
            if bid.is_empty() {
                continue;
            }
            let sk = format!("pvs_cb_{bid}");
            let label = bm
                .get("label")
                .and_then(Value::as_str)
                .unwrap_or("备用线路");
            let quality = bm
                .get("quality")
                .and_then(Value::as_str)
                .unwrap_or("备用直链");
            let play_url = format!(
                "{url_prefix}/emby/Videos/{emby_target_id}/stream.mkv?Static=true&MediaSourceId={sk}"
            );
            backups_out.push(json!({
                "id": bid,
                "label": label,
                "quality": quality,
                "created_at": bm.get("created_at").cloned().unwrap_or(Value::Null),
            }));
            if seen_keys.insert(sk.clone()) {
                streams.push(json!({
                    "stream_key": sk,
                    "backup_id": bid,
                    "source_name": label,
                    "display_name": format!("{label} · {quality}"),
                    "container": "mkv",
                    "quality_label": quality,
                    "is_backup": true,
                    "is_custom_backup": true,
                    "is_preferred": !pref_key.is_empty() && pref_key == sk,
                    "play_url": play_url,
                }));
            }
        }
    }

    // 首选线路置顶并补齐缺省展示字段 + final_rank
    if !pref_key.is_empty() {
        streams.sort_by_key(|s| {
            if s.get("stream_key").and_then(Value::as_str) == Some(pref_key.as_str()) {
                0u8
            } else {
                1u8
            }
        });
    }
    let mut provider_counts: HashMap<String, (String, usize)> = HashMap::new();
    for (idx, item) in streams.iter_mut().enumerate() {
        if let Some(m) = item.as_object_mut() {
            m.insert("final_rank".into(), json!(idx + 1));
            let br = m.get("bitrate").and_then(Value::as_i64).unwrap_or(0);
            m.entry("audio_summary".to_string()).or_insert_with(|| json!(""));
            m.entry("bitrate_label".to_string()).or_insert_with(|| {
                if br >= 1_000_000 {
                    json!(format!("{:.1}Mbps", br as f64 / 1_000_000.0))
                } else if br > 0 {
                    json!(format!("{}Kbps", br / 1000))
                } else {
                    json!("")
                }
            });
            m.entry("av_censor".to_string()).or_insert_with(|| json!(""));
            m.entry("av_has_zh".to_string()).or_insert_with(|| json!(false));
            m.entry("av_is_ltx".to_string()).or_insert_with(|| json!(false));
            m.entry("av_is_uncensored".to_string()).or_insert_with(|| json!(false));
            m.entry("av_tags".to_string()).or_insert_with(|| json!([]));
            m.entry("default_audio_stream_index".to_string()).or_insert(Value::Null);
            m.entry("default_subtitle_stream_index".to_string()).or_insert(Value::Null);
            let sid = m
                .get("source_id")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string();
            let sname = m
                .get("source_name")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string();
            if !sid.is_empty() || !sname.is_empty() {
                let key = if !sid.is_empty() { sid } else { sname.clone() };
                let entry = provider_counts.entry(key).or_insert((sname, 0));
                entry.1 += 1;
            }
        }
    }
    let provider_status: Vec<Value> = provider_counts
        .into_iter()
        .map(|(sid, (sname, cnt))| {
            json!({
                "source_id": sid,
                "source_name": sname,
                "ok": true,
                "matched": cnt > 0,
                "stream_count": cnt,
                "error": "",
            })
        })
        .collect();

    let recommended_count = streams.len().min(5);
    let mut out = json!({
        "work_id": work_id,
        "title": w.canonical_title,
        "strategy": "quality_first",
        "sort_chain": ["source_type", "hdr", "resolution", "hq", "bitrate", "server"],
        "preferred_stream_key": pref_key,
        "cached": !q.refresh.unwrap_or(false),
        "cache_source": "db",
        "is_av": is_av,
        "is_uncensored_work": false,
        "av_hidden_censored_count": 0,
        "av_showing_all_versions": q.include_all.unwrap_or(false),
        "av_fallback_censored": false,
        "recommended_count": recommended_count,
        "provider_count": provider_ids.len(),
        "provider_status": provider_status,
        "quality_comparison": {},
        "streams": streams,
        "custom_backups": backups_out,
    });
    if let Some(ep) = probe_ep {
        if let Some(obj) = out.as_object_mut() {
            obj.insert(
                "probe_episode".into(),
                json!({
                    "season": ep.season_number,
                    "episode": ep.episode_number,
                    "title": if ep.title.trim().is_empty() {
                        format!("第 {} 集", ep.episode_number)
                    } else {
                        ep.title
                    },
                }),
            );
        }
    }
    Ok(Json(out))
}

/// POST /api/v1/works/:work_id/streams/preferred
async fn set_work_preferred_stream(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(work_id): Path<Uuid>,
    Json(body): Json<PreferredStreamBody>,
) -> VlResult<Json<Value>> {
    let user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let (w, _ws) = load_work_and_check_space(&st.pool, &user, work_id).await?;
    let sk = body.stream_key.trim().to_string();
    let mut meta = w.meta_json.as_object().cloned().unwrap_or_default();
    if sk.is_empty() {
        meta.remove("preferred_stream_key");
    } else {
        meta.insert("preferred_stream_key".into(), json!(sk));
    }
    sqlx::query("UPDATE works SET meta_json = $2, updated_at = NOW() WHERE work_id = $1")
        .bind(work_id)
        .bind(Value::Object(meta))
        .execute(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("保存首选播放线路失败: {e}")))?;

    st.cache.invalidate_all();
    Ok(Json(json!({
        "ok": true,
        "preferred_stream_key": sk,
    })))
}

/// POST /api/v1/works/:work_id/streams/backup
async fn add_work_backup_stream(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(work_id): Path<Uuid>,
    Json(body): Json<CustomBackupLineBody>,
) -> VlResult<Json<Value>> {
    let user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let (w, _ws) = load_work_and_check_space(&st.pool, &user, work_id).await?;

    let mut url = body.url.trim().to_string();
    let label = body.label.trim().to_string();
    if url.is_empty()
        && !body.source_id.trim().is_empty()
        && !body.remote_item_id.trim().is_empty()
    {
        if let Ok(sid) = Uuid::parse_str(body.source_id.trim()) {
            let src_row: Option<(String, Option<String>, Value)> = sqlx::query_as(
                "SELECT base_url, secret_ref, COALESCE(config_json, '{}'::jsonb) \
                 FROM sources WHERE source_id = $1",
            )
            .bind(sid)
            .fetch_optional(&st.pool)
            .await
            .unwrap_or(None);
            if let Some((base_url, secret_ref, cfg_json)) = src_row {
                let base = base_url.trim().trim_end_matches('/');
                let item = body.remote_item_id.trim();
                let ext = if body.container.trim().is_empty() {
                    "mkv"
                } else {
                    body.container.trim()
                };
                let mut qs = vec!["Static=true".to_string()];
                if !body.remote_media_source_id.trim().is_empty() {
                    qs.push(format!("MediaSourceId={}", body.remote_media_source_id.trim()));
                }
                if let Some(tok) = resolve_source_token(
                    &st.cfg,
                    base,
                    secret_ref.as_deref().unwrap_or(""),
                    &cfg_json,
                ) {
                    qs.push(format!("api_key={tok}"));
                }
                url = format!("{base}/emby/Videos/{item}/stream.{ext}?{}", qs.join("&"));
            }
        }
    }

    if url.is_empty() {
        return Err(VlError::BadRequest(
            "请从供源服选择有效条目，或填写合法的 http/https 直链地址".into(),
        ));
    }
    validate_upstream_url(&url).map_err(|reason| VlError::BadRequest(reason))?;

    let mut meta = w.meta_json.as_object().cloned().unwrap_or_default();
    let mut backups = meta
        .get("custom_backups")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    let bid = Uuid::new_v4().simple().to_string()[..10].to_string();
    let eff_label = if label.is_empty() {
        format!("备用线路 {}", backups.len() + 1)
    } else {
        label
    };
    let eff_quality = if body.quality.trim().is_empty() {
        "备用直链"
    } else {
        body.quality.trim()
    };
    backups.push(json!({
        "id": bid,
        "label": eff_label,
        "quality": eff_quality,
        "url": url,
        "created_at": Utc::now().to_rfc3339(),
    }));
    meta.insert("custom_backups".into(), Value::Array(backups));

    sqlx::query("UPDATE works SET meta_json = $2, updated_at = NOW() WHERE work_id = $1")
        .bind(work_id)
        .bind(Value::Object(meta))
        .execute(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("保存备用线路失败: {e}")))?;

    st.cache.invalidate_all();
    Ok(Json(json!({
        "ok": true,
        "backup_id": bid,
    })))
}

/// DELETE /api/v1/works/:work_id/streams/backup/:stream_id
async fn delete_work_backup_stream(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path((work_id, stream_id)): Path<(Uuid, String)>,
) -> VlResult<Json<Value>> {
    let user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let (w, _ws) = load_work_and_check_space(&st.pool, &user, work_id).await?;

    let mut meta = w.meta_json.as_object().cloned().unwrap_or_default();
    let backups: Vec<Value> = meta
        .get("custom_backups")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
        .into_iter()
        .filter(|b| b.get("id").and_then(Value::as_str) != Some(stream_id.as_str()))
        .collect();
    meta.insert("custom_backups".into(), Value::Array(backups));
    if meta.get("preferred_stream_key").and_then(Value::as_str)
        == Some(format!("pvs_cb_{stream_id}").as_str())
    {
        meta.remove("preferred_stream_key");
    }

    sqlx::query("UPDATE works SET meta_json = $2, updated_at = NOW() WHERE work_id = $1")
        .bind(work_id)
        .bind(Value::Object(meta))
        .execute(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("删除备用线路失败: {e}")))?;

    st.cache.invalidate_all();
    Ok(Json(json!({ "ok": true })))
}

/// GET /api/v1/works/:work_id/tmdb-candidates
async fn get_tmdb_candidates(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(work_id): Path<Uuid>,
    Query(q): Query<TmdbCandidatesQuery>,
) -> VlResult<Json<Value>> {
    let user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let (w, ws) = load_work_and_check_space(&st.pool, &user, work_id).await?;
    if matches!(ws, SpaceScope::Av) {
        return Err(VlError::BadRequest(
            "AV 独立域作品严禁查询或绑定 TMDB".into(),
        ));
    }

    let raw_query = q
        .q
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or(&w.canonical_title);
    let query = clean_match_title(raw_query);
    let title_year = q
        .year
        .filter(|&y| y > 0)
        .or(w.year)
        .or_else(|| extract_year_from_text(&w.canonical_title));

    // 库内重复版本候选（始终可查，不依赖 TMDB Key）
    let local_rows: Vec<(Uuid, String, Option<i32>, String, String, Option<String>, String, i64)> =
        sqlx::query_as(
            "SELECT cw.work_id, cw.canonical_title, cw.year, cw.tmdb_id, cw.imdb_id, \
                    cw.classification_state, cw.primary_category, \
                    (SELECT count(*)::bigint FROM resource_versions rv \
                     WHERE rv.work_id = cw.work_id AND rv.availability = 'current') AS rcnt \
             FROM works cw \
             WHERE cw.merged_into_work_id IS NULL \
               AND cw.work_id <> $1 \
               AND cw.media_type = $2 \
               AND COALESCE(cw.classification_state, 'normal') <> 'av' \
               AND cw.primary_category <> 'AV'",
        )
        .bind(work_id)
        .bind(&w.media_type)
        .fetch_all(&st.pool)
        .await
        .unwrap_or_default();

    let mut local_candidates: Vec<Value> = Vec::new();
    for (cwid, ctitle, cyear, ctmdb, cimdb, ccls, cpcat, rcnt) in local_rows {
        let mut reasons: Vec<&str> = Vec::new();
        if !w.imdb_id.trim().is_empty()
            && cimdb.trim().eq_ignore_ascii_case(w.imdb_id.trim())
        {
            reasons.push("IMDb 一致");
        }
        if !query.is_empty() && clean_match_title(&ctitle) == query {
            reasons.push("库内同名");
        }
        if title_year.is_some() && cyear == title_year && !reasons.is_empty() {
            reasons.push("年份一致");
        }
        if reasons.is_empty() {
            continue;
        }
        let cscope = work_space_of(ccls.as_deref(), &cpcat);
        let chex = cwid.simple().to_string();
        local_candidates.push(json!({
            "work_id": cwid.to_string(),
            "title": ctitle,
            "year": cyear,
            "tmdb_id": ctmdb,
            "imdb_id": cimdb,
            "reasons": reasons,
            "local_resource_count": rcnt,
            "poster_url": work_image_url(cscope, &chex, "Primary", Some("raw=1")),
        }));
    }
    local_candidates.truncate(8);

    let Some(api_key) = resolve_tmdb_api_key(&st).await else {
        return Ok(Json(json!({
            "ok": true,
            "configured": false,
            "message": "尚未配置可用 TMDB API Key（可在环境变量 TMDB_API_KEY 中配置）",
            "query": query,
            "year": title_year,
            "candidates": [],
            "local_candidates": local_candidates,
        })));
    };

    let cli = build_direct_client(15)?;
    let mt = if w.media_type.eq_ignore_ascii_case("movie") {
        "movie"
    } else {
        "tv"
    };
    let mut found: HashMap<String, (Value, &'static str, &'static str)> = HashMap::new();

    // 1. IMDb 精确反查优先
    if !w.imdb_id.trim().is_empty() {
        let url = format!("https://api.themoviedb.org/3/find/{}", w.imdb_id.trim());
        if let Ok(resp) = cli
            .get(&url)
            .query(&[
                ("api_key", api_key.as_str()),
                ("language", "zh-CN"),
                ("external_source", "imdb_id"),
            ])
            .send()
            .await
        {
            if let Ok(data) = resp.json::<Value>().await {
                for (bucket, bmt) in [("movie_results", "movie"), ("tv_results", "tv")] {
                    if let Some(arr) = data.get(bucket).and_then(Value::as_array) {
                        for item in arr {
                            if let Some(id_num) = item.get("id").and_then(Value::as_i64) {
                                found.insert(id_num.to_string(), (item.clone(), "imdb", bmt));
                            }
                        }
                    }
                }
            }
        }
    }

    // 2. 片名 / 原名搜索
    let mut queries: Vec<(String, Option<i32>)> = Vec::new();
    if !query.is_empty() {
        if let Some(yr) = title_year {
            queries.push((query.clone(), Some(yr)));
        }
        queries.push((query.clone(), None));
    }
    let clean_orig = clean_match_title(&w.original_title);
    if !clean_orig.is_empty() && clean_orig != query {
        queries.push((clean_orig.clone(), None));
    }

    let search_url = format!("https://api.themoviedb.org/3/search/{mt}");
    for (qtxt, yr_opt) in queries {
        let mut params: Vec<(&str, String)> = vec![
            ("api_key", api_key.clone()),
            ("language", "zh-CN".into()),
            ("query", qtxt),
        ];
        if let Some(yr) = yr_opt {
            params.push((
                if mt == "movie" {
                    "year"
                } else {
                    "first_air_date_year"
                },
                yr.to_string(),
            ));
        }
        if let Ok(resp) = cli.get(&search_url).query(&params).send().await {
            if let Ok(data) = resp.json::<Value>().await {
                if let Some(arr) = data.get("results").and_then(Value::as_array) {
                    for item in arr {
                        if let Some(id_num) = item.get("id").and_then(Value::as_i64) {
                            let tid = id_num.to_string();
                            found.entry(tid).or_insert((item.clone(), "search", mt));
                        }
                    }
                }
            }
        }
    }

    // 批量查冲突
    let tids: Vec<String> = found.keys().cloned().collect();
    let conflict_map: HashMap<String, String> = if !tids.is_empty() {
        let rows: Vec<(String, String)> = sqlx::query_as(
            "SELECT tmdb_id, canonical_title FROM works \
             WHERE tmdb_id = ANY($1) AND media_type = $2 \
               AND merged_into_work_id IS NULL AND work_id <> $3",
        )
        .bind(&tids)
        .bind(&w.media_type)
        .bind(work_id)
        .fetch_all(&st.pool)
        .await
        .unwrap_or_default();
        rows.into_iter().collect()
    } else {
        HashMap::new()
    };

    let mut scored: Vec<(i32, f64, Value)> = Vec::new();
    for (tid, (r, src, rmt)) in found {
        let title = r
            .get("title")
            .or_else(|| r.get("name"))
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        let orig = r
            .get("original_title")
            .or_else(|| r.get("original_name"))
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        let rel = r
            .get("release_date")
            .or_else(|| r.get("first_air_date"))
            .and_then(Value::as_str)
            .unwrap_or("");
        let cyear: Option<i32> = if rel.len() >= 4 {
            rel[..4].parse().ok()
        } else {
            None
        };
        let rating = r.get("vote_average").and_then(Value::as_f64);
        let mut score: i32 = 0;
        let mut reasons: Vec<&str> = Vec::new();
        if src == "imdb" {
            score += 100;
            reasons.push("IMDb 精确");
        }
        if !query.is_empty() && title == query {
            score += 40;
            reasons.push("片名一致");
        }
        if !clean_orig.is_empty() && orig == clean_orig {
            score += 25;
            reasons.push("原名一致");
        }
        if let (Some(ty), Some(cy)) = (title_year, cyear) {
            if ty == cy {
                score += 30;
                reasons.push("年份一致");
            } else {
                score -= ((cy - ty).abs() * 3).min(30);
            }
        }
        let overview: String = r
            .get("overview")
            .and_then(Value::as_str)
            .unwrap_or("")
            .chars()
            .take(300)
            .collect();
        let poster_path = r.get("poster_path").and_then(Value::as_str).unwrap_or("");
        let conflict_title = conflict_map.get(&tid).cloned().unwrap_or_default();
        scored.push((
            score,
            rating.unwrap_or(0.0),
            json!({
                "tmdb_id": tid,
                "media_type": rmt,
                "title": title,
                "original_title": orig,
                "year": cyear,
                "overview": overview,
                "poster_path": poster_path,
                "rating": rating,
                "score": score,
                "reasons": reasons,
                "conflict_title": conflict_title,
            }),
        ));
    }
    scored.sort_by(|a, b| b.0.cmp(&a.0).then_with(|| b.1.total_cmp(&a.1)));
    let candidates: Vec<Value> = scored.into_iter().take(12).map(|(_, _, v)| v).collect();

    Ok(Json(json!({
        "ok": true,
        "configured": true,
        "query": query,
        "year": title_year,
        "candidates": candidates,
        "local_candidates": local_candidates,
    })))
}

/// POST /api/v1/works/:work_id/bind-tmdb
async fn bind_work_tmdb(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(work_id): Path<Uuid>,
    Json(body): Json<BindTmdbBody>,
) -> VlResult<Json<Value>> {
    let user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let tid = body.tmdb_id.trim().to_string();
    if tid.is_empty() || !tid.chars().all(|c| c.is_ascii_digit()) {
        return Err(VlError::BadRequest("TMDB ID 必须是纯数字".into()));
    }
    let (w, ws) = load_work_and_check_space(&st.pool, &user, work_id).await?;
    if matches!(ws, SpaceScope::Av) {
        return Err(VlError::BadRequest("AV 独立域作品严禁绑定 TMDB".into()));
    }

    if let Some((conflict_title,)) = sqlx::query_as::<_, (String,)>(
        "SELECT canonical_title FROM works \
         WHERE tmdb_id = $1 AND media_type = $2 \
           AND merged_into_work_id IS NULL AND work_id <> $3 LIMIT 1",
    )
    .bind(&tid)
    .bind(&w.media_type)
    .bind(work_id)
    .fetch_optional(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("检查 TMDB 冲突失败: {e}")))?
    {
        return Err(VlError::BadRequest(format!(
            "该 TMDB ID 已绑定《{conflict_title}》，不能重复绑定"
        )));
    }

    // 若已配置 TMDB Key，校验并尝试顺带补全缺漏元数据
    let mut enriched = false;
    let mut tmdb_detail: Option<Value> = None;
    if let Some(api_key) = resolve_tmdb_api_key(&st).await {
        if let Ok(cli) = build_direct_client(15) {
            let mt = if w.media_type.eq_ignore_ascii_case("movie") {
                "movie"
            } else {
                "tv"
            };
            let url = format!("https://api.themoviedb.org/3/{mt}/{tid}");
            if let Ok(resp) = cli
                .get(&url)
                .query(&[("api_key", api_key.as_str()), ("language", "zh-CN")])
                .send()
                .await
            {
                if resp.status().as_u16() == 404 {
                    return Err(VlError::BadRequest(
                        "TMDB 查不到该 ID，请核对媒体类型与数字".into(),
                    ));
                }
                if resp.status().is_success() {
                    if let Ok(v) = resp.json::<Value>().await {
                        tmdb_detail = Some(v);
                    }
                }
            }
        }
    }

    let old_tmdb = w.tmdb_id.clone();
    let mut tx = st
        .pool
        .begin()
        .await
        .map_err(|e| VlError::Db(format!("开启绑定事务失败: {e}")))?;

    sqlx::query(
        "DELETE FROM external_ids \
         WHERE work_id = $1 AND provider = 'tmdb' AND external_id <> $2",
    )
    .bind(work_id)
    .bind(&tid)
    .execute(&mut *tx)
    .await
    .map_err(|e| VlError::Db(format!("清理旧 TMDB 外部 ID 失败: {e}")))?;

    sqlx::query(
        "UPDATE works SET tmdb_id = $2, identity_status = 'confirmed', updated_at = NOW() \
         WHERE work_id = $1",
    )
    .bind(work_id)
    .bind(&tid)
    .execute(&mut *tx)
    .await
    .map_err(|e| VlError::Db(format!("绑定 TMDB ID 失败: {e}")))?;

    sqlx::query(
        "INSERT INTO external_ids \
         (id, work_id, provider, provider_scope, external_id, source_key, is_primary, confidence, valid_from) \
         VALUES ($1, $2, 'tmdb', $3, $4, '', TRUE, 1.0, NOW()) \
         ON CONFLICT (provider, provider_scope, external_id, source_key) \
         DO UPDATE SET work_id = EXCLUDED.work_id, is_primary = TRUE, confidence = 1.0",
    )
    .bind(Uuid::new_v4())
    .bind(work_id)
    .bind(&w.media_type)
    .bind(&tid)
    .execute(&mut *tx)
    .await
    .map_err(|e| VlError::Db(format!("写入 external_ids 失败: {e}")))?;

    // 按需补齐空缺元数据
    if let Some(ref det) = tmdb_detail {
        let ov = det.get("overview").and_then(Value::as_str).unwrap_or("").trim();
        let rating = det
            .get("vote_average")
            .and_then(Value::as_f64)
            .filter(|&r| r > 0.0);
        let poster = det.get("poster_path").and_then(Value::as_str).unwrap_or("").trim();
        let backdrop = det
            .get("backdrop_path")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        let imdb = det.get("imdb_id").and_then(Value::as_str).unwrap_or("").trim();
        let new_ov = if w.overview.trim().is_empty() && !ov.is_empty() {
            ov
        } else {
            w.overview.as_str()
        };
        let new_rating = w.rating.or(rating);
        let new_poster = if w.poster_path.trim().is_empty() && !poster.is_empty() {
            poster
        } else {
            w.poster_path.as_str()
        };
        let new_backdrop = if w.backdrop_path.trim().is_empty() && !backdrop.is_empty() {
            backdrop
        } else {
            w.backdrop_path.as_str()
        };
        let new_imdb = if w.imdb_id.trim().is_empty() && !imdb.is_empty() {
            imdb
        } else {
            w.imdb_id.as_str()
        };
        let _ = sqlx::query(
            "UPDATE works SET overview = $2, rating = $3, poster_path = $4, backdrop_path = $5, \
             imdb_id = $6, updated_at = NOW() WHERE work_id = $1",
        )
        .bind(work_id)
        .bind(new_ov)
        .bind(new_rating)
        .bind(new_poster)
        .bind(new_backdrop)
        .bind(new_imdb)
        .execute(&mut *tx)
        .await;
        enriched = true;
    }

    let _ = sqlx::query(
        "INSERT INTO audit_events (id, kind, actor, detail, created_at) \
         VALUES ($1, 'identity_bind_tmdb', $2, $3, NOW())",
    )
    .bind(Uuid::new_v4())
    .bind(&user.username)
    .bind(json!({
        "work_id": work_id,
        "old_tmdb_id": old_tmdb,
        "tmdb_id": tid,
        "enriched": enriched,
    }))
    .execute(&mut *tx)
    .await;

    tx.commit()
        .await
        .map_err(|e| VlError::Db(format!("提交绑定事务失败: {e}")))?;
    st.cache.invalidate_all();

    Ok(Json(json!({
        "ok": true,
        "work_id": work_id,
        "tmdb_id": tid,
        "identity_status": "confirmed",
        "enriched": enriched,
        "title": w.canonical_title,
    })))
}

/// POST /api/v1/works/:work_id/merge-into（对照 Python routes.py:6370 安全合并两部作品）
async fn merge_work_into(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(work_id): Path<Uuid>,
    Json(body): Json<MergeIntoBody>,
) -> VlResult<Json<Value>> {
    let user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let into_id = Uuid::parse_str(body.into_work_id.trim())
        .map_err(|_| VlError::BadRequest("into_work_id 不是合法的 UUID".into()))?;
    if work_id == into_id {
        return Err(VlError::BadRequest("不能将作品合并到自身".into()));
    }

    let (src, _src_ws) = load_work_and_check_space(&st.pool, &user, work_id).await?;
    let (dst, _dst_ws) = load_work_and_check_space(&st.pool, &user, into_id).await?;

    if !src.media_type.eq_ignore_ascii_case(&dst.media_type) {
        return Err(VlError::BadRequest("电影与剧集类型不同，不能合并".into()));
    }
    if !src.tmdb_id.trim().is_empty()
        && !dst.tmdb_id.trim().is_empty()
        && src.tmdb_id.trim() != dst.tmdb_id.trim()
        && !body.confirm_same_work
    {
        return Err(VlError::BadRequest(format!(
            "两部作品 TMDB ID 不同（{} / {}），如需强制合并请传 confirm_same_work=true",
            src.tmdb_id, dst.tmdb_id
        )));
    }
    if !src.imdb_id.trim().is_empty()
        && !dst.imdb_id.trim().is_empty()
        && !src.imdb_id.trim().eq_ignore_ascii_case(dst.imdb_id.trim())
    {
        return Err(VlError::BadRequest(format!(
            "两部作品 IMDb ID 不同（{} / {}），不能合并",
            src.imdb_id, dst.imdb_id
        )));
    }

    let mut tx = st
        .pool
        .begin()
        .await
        .map_err(|e| VlError::Db(format!("开启合并事务失败: {e}")))?;

    let moved_resources = sqlx::query("UPDATE resource_versions SET work_id = $2 WHERE work_id = $1")
        .bind(work_id)
        .bind(into_id)
        .execute(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("迁移 resource_versions 失败: {e}")))?
        .rows_affected();

    let moved_watch_events = sqlx::query("UPDATE watch_events SET work_id = $2 WHERE work_id = $1")
        .bind(work_id)
        .bind(into_id)
        .execute(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("迁移 watch_events 失败: {e}")))?
        .rows_affected();

    let moved_subs = sqlx::query("UPDATE subscription_intents SET work_id = $2 WHERE work_id = $1")
        .bind(work_id)
        .bind(into_id)
        .execute(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("迁移 subscription_intents 失败: {e}")))?
        .rows_affected();

    // intake_records 去重迁移
    let _ = sqlx::query(
        "DELETE FROM intake_records ir \
         WHERE ir.work_id = $1 AND EXISTS ( \
             SELECT 1 FROM intake_records dst_ir \
             WHERE dst_ir.work_id = $2 \
               AND dst_ir.intake_kind = ir.intake_kind \
               AND dst_ir.intake_key = ir.intake_key)",
    )
    .bind(work_id)
    .bind(into_id)
    .execute(&mut *tx)
    .await;
    let moved_intake = sqlx::query("UPDATE intake_records SET work_id = $2 WHERE work_id = $1")
        .bind(work_id)
        .bind(into_id)
        .execute(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("迁移 intake_records 失败: {e}")))?
        .rows_affected();

    // favorites 去重迁移
    let _ = sqlx::query(
        "DELETE FROM favorites WHERE work_id = $1 \
         AND EXISTS (SELECT 1 FROM favorites WHERE work_id = $2)",
    )
    .bind(work_id)
    .bind(into_id)
    .execute(&mut *tx)
    .await;
    let moved_favorites = sqlx::query("UPDATE favorites SET work_id = $2 WHERE work_id = $1")
        .bind(work_id)
        .bind(into_id)
        .execute(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("迁移 favorites 失败: {e}")))?
        .rows_affected();

    // collection_items 去重迁移
    let _ = sqlx::query(
        "DELETE FROM collection_items ci \
         WHERE ci.work_id = $1 AND EXISTS ( \
             SELECT 1 FROM collection_items d \
             WHERE d.collection_id = ci.collection_id AND d.work_id = $2)",
    )
    .bind(work_id)
    .bind(into_id)
    .execute(&mut *tx)
    .await;
    let moved_collections =
        sqlx::query("UPDATE collection_items SET work_id = $2 WHERE work_id = $1")
            .bind(work_id)
            .bind(into_id)
            .execute(&mut *tx)
            .await
            .map_err(|e| VlError::Db(format!("迁移 collection_items 失败: {e}")))?
            .rows_affected();

    // watch_state 去重迁移
    let _ = sqlx::query(
        "DELETE FROM watch_state WHERE work_id = $1 \
         AND EXISTS (SELECT 1 FROM watch_state WHERE work_id = $2)",
    )
    .bind(work_id)
    .bind(into_id)
    .execute(&mut *tx)
    .await;
    let _ = sqlx::query("UPDATE watch_state SET work_id = $2 WHERE work_id = $1")
        .bind(work_id)
        .bind(into_id)
        .execute(&mut *tx)
        .await;

    // external_ids 去重迁移（跨 TMDB ID 合并时源 TMDB 行标为非主别名）
    let _ = sqlx::query(
        "DELETE FROM external_ids ex \
         WHERE ex.work_id = $1 AND EXISTS ( \
             SELECT 1 FROM external_ids d \
             WHERE d.work_id = $2 AND d.provider = ex.provider \
               AND d.provider_scope = ex.provider_scope \
               AND d.external_id = ex.external_id \
               AND d.source_key = ex.source_key)",
    )
    .bind(work_id)
    .bind(into_id)
    .execute(&mut *tx)
    .await;
    if body.confirm_same_work
        && !src.tmdb_id.trim().is_empty()
        && src.tmdb_id.trim() != dst.tmdb_id.trim()
    {
        let _ = sqlx::query(
            "UPDATE external_ids SET is_primary = FALSE \
             WHERE work_id = $1 AND provider = 'tmdb' AND external_id = $2",
        )
        .bind(work_id)
        .bind(src.tmdb_id.trim())
        .execute(&mut *tx)
        .await;
    }
    let moved_ext_ids = sqlx::query("UPDATE external_ids SET work_id = $2 WHERE work_id = $1")
        .bind(work_id)
        .bind(into_id)
        .execute(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("迁移 external_ids 失败: {e}")))?
        .rows_affected();

    // user_work_state 无损合并
    let _ = sqlx::query(
        "UPDATE user_work_state d SET \
           is_favorite = d.is_favorite OR s.is_favorite, \
           is_played = d.is_played OR s.is_played, \
           rewatch_worthy = d.rewatch_worthy OR s.rewatch_worthy, \
           personal_rating = COALESCE(d.personal_rating, s.personal_rating), \
           updated_at = NOW() \
         FROM user_work_state s \
         WHERE s.work_id = $1 AND d.work_id = $2 AND d.user_id = s.user_id",
    )
    .bind(work_id)
    .bind(into_id)
    .execute(&mut *tx)
    .await;
    let _ = sqlx::query(
        "DELETE FROM user_work_state s \
         WHERE s.work_id = $1 AND EXISTS ( \
             SELECT 1 FROM user_work_state d WHERE d.work_id = $2 AND d.user_id = s.user_id)",
    )
    .bind(work_id)
    .bind(into_id)
    .execute(&mut *tx)
    .await;
    let moved_uws = sqlx::query("UPDATE user_work_state SET work_id = $2 WHERE work_id = $1")
        .bind(work_id)
        .bind(into_id)
        .execute(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("迁移 user_work_state 失败: {e}")))?
        .rows_affected();

    // episodes 按 (season_number, episode_number) 去重迁移
    let _ = sqlx::query(
        "DELETE FROM episodes e \
         WHERE e.work_id = $1 AND EXISTS ( \
             SELECT 1 FROM episodes d \
             WHERE d.work_id = $2 AND d.season_number = e.season_number \
               AND d.episode_number = e.episode_number)",
    )
    .bind(work_id)
    .bind(into_id)
    .execute(&mut *tx)
    .await;
    let moved_episodes = sqlx::query("UPDATE episodes SET work_id = $2 WHERE work_id = $1")
        .bind(work_id)
        .bind(into_id)
        .execute(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("迁移 episodes 失败: {e}")))?
        .rows_affected();

    // 合并目标主档状态
    let mut dst_meta = dst.meta_json.as_object().cloned().unwrap_or_default();
    if body.confirm_same_work
        && !src.tmdb_id.trim().is_empty()
        && src.tmdb_id.trim() != dst.tmdb_id.trim()
    {
        let mut aliases: Vec<String> = dst_meta
            .get("tmdb_alias_ids")
            .and_then(Value::as_array)
            .map(|a| {
                a.iter()
                    .filter_map(Value::as_str)
                    .map(ToOwned::to_owned)
                    .collect()
            })
            .unwrap_or_default();
        if !aliases.iter().any(|x| x == src.tmdb_id.trim()) {
            aliases.push(src.tmdb_id.trim().to_string());
        }
        dst_meta.insert("tmdb_alias_ids".into(), json!(aliases));
    }
    let mut merged_tags: Vec<String> = dst
        .personal_tags
        .as_ref()
        .and_then(Value::as_array)
        .map(|a| {
            a.iter()
                .filter_map(Value::as_str)
                .map(ToOwned::to_owned)
                .collect()
        })
        .unwrap_or_default();
    if let Some(src_tags) = src.personal_tags.as_ref().and_then(Value::as_array) {
        for v in src_tags {
            if let Some(t) = v.as_str() {
                if !merged_tags.iter().any(|x| x == t) {
                    merged_tags.push(t.to_string());
                }
            }
        }
    }
    let next_asset = if src.asset_status == "owned" {
        "owned"
    } else {
        dst.asset_status.as_str()
    };

    sqlx::query(
        "UPDATE works SET \
           is_favorite = is_favorite OR $2, \
           is_played = is_played OR $3, \
           personal_rating = COALESCE(personal_rating, $4), \
           personal_tags = $5, \
           asset_status = $6, \
           meta_json = $7, \
           updated_at = NOW() \
         WHERE work_id = $1",
    )
    .bind(into_id)
    .bind(src.is_favorite)
    .bind(src.is_played)
    .bind(src.personal_rating)
    .bind(json!(merged_tags))
    .bind(next_asset)
    .bind(Value::Object(dst_meta))
    .execute(&mut *tx)
    .await
    .map_err(|e| VlError::Db(format!("更新目标主档失败: {e}")))?;

    sqlx::query("UPDATE works SET merged_into_work_id = $2, updated_at = NOW() WHERE work_id = $1")
        .bind(work_id)
        .bind(into_id)
        .execute(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("标记源作品已合并失败: {e}")))?;

    let moved = json!({
        "resources": moved_resources,
        "watch_events": moved_watch_events,
        "subscriptions": moved_subs,
        "intake": moved_intake,
        "favorites": moved_favorites,
        "collections": moved_collections,
        "external_ids": moved_ext_ids,
        "user_work_state": moved_uws,
        "episodes": moved_episodes,
    });
    let _ = sqlx::query(
        "INSERT INTO audit_events (id, kind, actor, detail, created_at) \
         VALUES ($1, 'work_merge_into', $2, $3, NOW())",
    )
    .bind(Uuid::new_v4())
    .bind(&user.username)
    .bind(json!({
        "from": work_id,
        "into": into_id,
        "moved": moved,
    }))
    .execute(&mut *tx)
    .await;

    tx.commit()
        .await
        .map_err(|e| VlError::Db(format!("提交合并事务失败: {e}")))?;
    st.cache.invalidate_all();

    Ok(Json(json!({
        "ok": true,
        "merged_into": into_id,
        "into_title": dst.canonical_title,
        "moved": moved,
    })))
}

/// POST /api/v1/works/batch（批量整理作品）
async fn batch_works_action(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<BatchWorksActionBody>,
) -> VlResult<Json<Value>> {
    let user = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let wids: Vec<Uuid> = body
        .work_ids
        .iter()
        .filter_map(|raw| Uuid::parse_str(raw.trim()).ok())
        .collect();
    if wids.is_empty() {
        return Ok(Json(json!({ "ok": false, "affected": 0 })));
    }
    let action = body.action.trim();
    if matches!(action, "category" | "tombstone") && !user.is_privileged() {
        return Err(VlError::Forbidden("仅管理员可执行批量分类或移入墓碑".into()));
    }

    let mut affected: i64 = 0;
    let mut tx = st
        .pool
        .begin()
        .await
        .map_err(|e| VlError::Db(format!("开启批量操作事务失败: {e}")))?;

    match action {
        "category" => {
            let target_cat = body.category.as_deref().map(str::trim).unwrap_or("");
            if !STANDARD_CATEGORIES.contains(&target_cat) {
                return Err(VlError::BadRequest(format!("不支持的分类：{target_cat}")));
            }
            let next_state = if target_cat == "午夜剧场" {
                "midnight"
            } else {
                "normal"
            };
            for wid in &wids {
                let row: Option<(Option<String>, String, Value)> = sqlx::query_as(
                    "SELECT classification_state, primary_category, COALESCE(meta_json, '{}'::jsonb) \
                     FROM works WHERE work_id = $1 AND merged_into_work_id IS NULL",
                )
                .bind(wid)
                .fetch_optional(&mut *tx)
                .await
                .unwrap_or(None);
                let Some((cls, pcat, meta_val)) = row else {
                    continue;
                };
                if is_av_work(cls.as_deref(), &pcat) {
                    continue; // L0 红线：AV 作品不参与批量常规分类
                }
                if meta_val.get("lock_trust").and_then(Value::as_str) == Some("single_manual") {
                    continue; // 单部手动锁最高优先级，批量不覆盖
                }
                let mut meta = meta_val.as_object().cloned().unwrap_or_default();
                meta.remove("manual_category_override");
                meta.insert("lock_trust".into(), json!("bulk_unverified"));
                sqlx::query(
                    "UPDATE works SET primary_category = $2, category_source = 'manual', \
                     category_locked = TRUE, classification_state = $3, review_status = 'confirmed', \
                     classification_evidence = $4, meta_json = $5, updated_at = NOW() \
                     WHERE work_id = $1",
                )
                .bind(wid)
                .bind(target_cat)
                .bind(next_state)
                .bind(json!({ "bulk_category": target_cat }))
                .bind(Value::Object(meta))
                .execute(&mut *tx)
                .await
                .map_err(|e| VlError::Db(format!("批量更新分类失败: {e}")))?;
                affected += 1;
            }
        }
        "collection" => {
            let cid_raw = body.collection_id.as_deref().map(str::trim).unwrap_or("");
            let cid = Uuid::parse_str(cid_raw)
                .map_err(|_| VlError::BadRequest("collection_id 无效".into()))?;
            let col_owner: Option<(Option<Uuid>,)> = sqlx::query_as(
                "SELECT owner_user_id FROM collections WHERE collection_id = $1",
            )
            .bind(cid)
            .fetch_optional(&mut *tx)
            .await
            .map_err(|e| VlError::Db(format!("查询片单失败: {e}")))?;
            let Some((owner_uid,)) = col_owner else {
                return Err(VlError::NotFound("目标片单不存在".into()));
            };
            if !user.is_admin() && owner_uid != user.user_id {
                return Err(VlError::Forbidden("无权编辑他人片单".into()));
            }
            for wid in &wids {
                let res = sqlx::query(
                    "INSERT INTO collection_items (collection_id, work_id, sort_order, created_at) \
                     VALUES ($1, $2, 0, NOW()) ON CONFLICT DO NOTHING",
                )
                .bind(cid)
                .bind(wid)
                .execute(&mut *tx)
                .await
                .map_err(|e| VlError::Db(format!("批量加入片单失败: {e}")))?;
                affected += res.rows_affected() as i64;
            }
        }
        "played" | "unplayed" => {
            let val = action == "played";
            for wid in &wids {
                let row: Option<(String, Option<String>, String)> = sqlx::query_as(
                    "SELECT media_type, classification_state, primary_category \
                     FROM works WHERE work_id = $1 AND merged_into_work_id IS NULL",
                )
                .bind(wid)
                .fetch_optional(&mut *tx)
                .await
                .unwrap_or(None);
                let Some((mt, cls, pcat)) = row else {
                    continue;
                };
                if !user.can_access_space(work_space_of(cls.as_deref(), &pcat)) {
                    continue;
                }
                if user.is_admin() {
                    if val {
                        sqlx::query(
                            "UPDATE works SET is_played = TRUE, playback_position_ticks = 0, \
                             last_played_at = NOW(), last_played_source = 'manual', updated_at = NOW() \
                             WHERE work_id = $1",
                        )
                        .bind(wid)
                        .execute(&mut *tx)
                        .await
                        .map_err(|e| VlError::Db(format!("批量标已看失败: {e}")))?;
                    } else {
                        sqlx::query(
                            "UPDATE works SET is_played = FALSE, updated_at = NOW() WHERE work_id = $1",
                        )
                        .bind(wid)
                        .execute(&mut *tx)
                        .await
                        .map_err(|e| VlError::Db(format!("批量标未看失败: {e}")))?;
                    }
                    if mt.eq_ignore_ascii_case("tv") {
                        sqlx::query("UPDATE episodes SET is_played = $2 WHERE work_id = $1")
                            .bind(wid)
                            .bind(val)
                            .execute(&mut *tx)
                            .await
                            .map_err(|e| VlError::Db(format!("批量更新剧集已看失败: {e}")))?;
                    }
                    sqlx::query(
                        "INSERT INTO watch_state (work_id, status, progress_seconds, updated_at) \
                         VALUES ($1, $2, 0, NOW()) \
                         ON CONFLICT (work_id) DO UPDATE SET status = EXCLUDED.status, progress_seconds = 0, updated_at = NOW()",
                    )
                    .bind(wid)
                    .bind(if val { "watched" } else { "unwatched" })
                    .execute(&mut *tx)
                    .await
                    .map_err(|e| VlError::Db(format!("批量更新 watch_state 失败: {e}")))?;
                } else if let Some(uid) = user.user_id {
                    sqlx::query(
                        "INSERT INTO user_work_state (user_id, work_id, is_played, last_played_at, last_played_source, manual_locked, manual_locked_at, updated_at) \
                         VALUES ($1, $2, $3, CASE WHEN $3 THEN NOW() ELSE NULL END, 'manual', TRUE, NOW(), NOW()) \
                         ON CONFLICT (user_id, work_id) DO UPDATE SET \
                           is_played = EXCLUDED.is_played, \
                           last_played_at = CASE WHEN EXCLUDED.is_played THEN NOW() ELSE user_work_state.last_played_at END, \
                           last_played_source = 'manual', manual_locked = TRUE, manual_locked_at = NOW(), updated_at = NOW()",
                    )
                    .bind(uid)
                    .bind(wid)
                    .bind(val)
                    .execute(&mut *tx)
                    .await
                    .map_err(|e| VlError::Db(format!("批量更新用户已看状态失败: {e}")))?;
                }
                affected += 1;
            }
        }
        "favorite" | "unfavorite" => {
            let val = action == "favorite";
            let intent = if val { "loved" } else { "" };
            for wid in &wids {
                let row: Option<(Option<String>, String, Value)> = sqlx::query_as(
                    "SELECT classification_state, primary_category, COALESCE(meta_json, '{}'::jsonb) \
                     FROM works WHERE work_id = $1 AND merged_into_work_id IS NULL",
                )
                .bind(wid)
                .fetch_optional(&mut *tx)
                .await
                .unwrap_or(None);
                let Some((cls, pcat, meta_val)) = row else {
                    continue;
                };
                if !user.can_access_space(work_space_of(cls.as_deref(), &pcat)) {
                    continue;
                }
                if user.is_admin() {
                    let mut meta = meta_val.as_object().cloned().unwrap_or_default();
                    if val {
                        meta.insert("favorite_intent".into(), json!("loved"));
                        meta.remove("favorite_suppressed");
                    } else {
                        meta.remove("favorite_intent");
                        meta.insert("favorite_suppressed".into(), json!(true));
                    }
                    sqlx::query(
                        "UPDATE works SET is_favorite = $2, meta_json = $3, updated_at = NOW() WHERE work_id = $1",
                    )
                    .bind(wid)
                    .bind(val)
                    .bind(Value::Object(meta))
                    .execute(&mut *tx)
                    .await
                    .map_err(|e| VlError::Db(format!("批量更新收藏失败: {e}")))?;
                    if val {
                        let _ = sqlx::query(
                            "INSERT INTO favorites (work_id, note, created_at) VALUES ($1, '批量收藏', NOW()) \
                             ON CONFLICT (work_id) DO NOTHING",
                        )
                        .bind(wid)
                        .execute(&mut *tx)
                        .await;
                    } else {
                        let _ = sqlx::query("DELETE FROM favorites WHERE work_id = $1")
                            .bind(wid)
                            .execute(&mut *tx)
                            .await;
                    }
                } else if let Some(uid) = user.user_id {
                    sqlx::query(
                        "INSERT INTO user_work_state (user_id, work_id, is_favorite, favorite_intent, favorite_suppressed, updated_at) \
                         VALUES ($1, $2, $3, $4, $5, NOW()) \
                         ON CONFLICT (user_id, work_id) DO UPDATE SET \
                           is_favorite = EXCLUDED.is_favorite, favorite_intent = EXCLUDED.favorite_intent, \
                           favorite_suppressed = EXCLUDED.favorite_suppressed, updated_at = NOW()",
                    )
                    .bind(uid)
                    .bind(wid)
                    .bind(val)
                    .bind(intent)
                    .bind(!val)
                    .execute(&mut *tx)
                    .await
                    .map_err(|e| VlError::Db(format!("批量更新用户收藏失败: {e}")))?;
                }
                affected += 1;
            }
        }
        "pin" | "unpin" => {
            let val = action == "pin";
            for wid in &wids {
                if user.is_admin() {
                    let res = sqlx::query(
                        "UPDATE works SET is_pinned = $2, pinned_at = CASE WHEN $2 THEN NOW() ELSE NULL END, \
                         updated_at = NOW() WHERE work_id = $1 AND merged_into_work_id IS NULL",
                    )
                    .bind(wid)
                    .bind(val)
                    .execute(&mut *tx)
                    .await
                    .map_err(|e| VlError::Db(format!("批量置顶失败: {e}")))?;
                    affected += res.rows_affected() as i64;
                } else if let Some(uid) = user.user_id {
                    sqlx::query(
                        "INSERT INTO user_work_state (user_id, work_id, is_pinned, updated_at) \
                         VALUES ($1, $2, $3, NOW()) \
                         ON CONFLICT (user_id, work_id) DO UPDATE SET is_pinned = EXCLUDED.is_pinned, updated_at = NOW()",
                    )
                    .bind(uid)
                    .bind(wid)
                    .bind(val)
                    .execute(&mut *tx)
                    .await
                    .map_err(|e| VlError::Db(format!("批量更新用户置顶失败: {e}")))?;
                    affected += 1;
                }
            }
        }
        "tombstone" => {
            let reason = body
                .reason
                .as_deref()
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .unwrap_or("批量删除");
            for wid in &wids {
                let exists: Option<(Uuid,)> = sqlx::query_as(
                    "SELECT tombstone_id FROM tombstones \
                     WHERE work_id = $1 AND scope = 'work' AND active = TRUE LIMIT 1",
                )
                .bind(wid)
                .fetch_optional(&mut *tx)
                .await
                .unwrap_or(None);
                if exists.is_some() {
                    continue;
                }
                let row: Option<WorkRow> = sqlx::query_as(
                    "SELECT w.work_id, w.media_type, w.canonical_title, w.original_title, w.sort_title, \
                     w.year, w.overview, w.poster_path, w.backdrop_path, w.rating, w.genres, w.origin_country, \
                     w.meta_json, w.tmdb_id, w.imdb_id, w.douban_id, w.identity_status, w.primary_category, \
                     w.sub_category, w.category_source, w.category_locked, w.asset_status, w.best_quality, \
                     w.season_count, w.episode_count, w.emby_primary_item_id, w.is_favorite, w.is_played, \
                     w.playback_position_ticks, w.last_played_at, w.last_played_source, w.personal_rating, \
                     w.personal_review, w.personal_tags, w.rewatch_worthy, w.rewatch_count, w.is_pinned, \
                     w.classification_state, w.review_status, w.first_seen_at, w.last_seen_at, w.updated_at \
                     FROM works w WHERE w.work_id = $1 AND w.merged_into_work_id IS NULL",
                )
                .bind(wid)
                .fetch_optional(&mut *tx)
                .await
                .unwrap_or(None);
                let Some(w) = row else { continue };
                let is_av = is_av_work(w.classification_state.as_deref(), &w.primary_category);
                let fp = build_identity_fingerprint(&w, None);
                let mt = if is_av { "av" } else { w.media_type.as_str() };
                sqlx::query(
                    "INSERT INTO tombstones \
                     (tombstone_id, scope, work_id, reason, media_type, title_snapshot, year_snapshot, \
                      tmdb_snapshot, imdb_snapshot, identity_fingerprint, actor, active, restored_by, created_at) \
                     VALUES ($1, 'work', $2, $3, $4, $5, $6, $7, $8, $9, $10, TRUE, '', NOW())",
                )
                .bind(Uuid::new_v4())
                .bind(wid)
                .bind(reason)
                .bind(mt)
                .bind(&w.canonical_title)
                .bind(w.year)
                .bind(&w.tmdb_id)
                .bind(&w.imdb_id)
                .bind(&fp)
                .bind(&user.username)
                .execute(&mut *tx)
                .await
                .map_err(|e| VlError::Db(format!("批量移入墓碑失败: {e}")))?;
                affected += 1;
            }
        }
        other => {
            return Err(VlError::BadRequest(format!("不支持的批量操作：{other}")));
        }
    }

    tx.commit()
        .await
        .map_err(|e| VlError::Db(format!("提交批量操作事务失败: {e}")))?;
    st.cache.invalidate_all();

    Ok(Json(json!({
        "ok": true,
        "affected": affected,
        "auto_subscribed": 0,
        "auto_subscribe_errors": [],
    })))
}

#[derive(Debug, FromRow)]
struct TmdbStatsRow {
    total: i64,
    remaining: i64,
    no_tmdb_id: i64,
    no_tmdb_with_imdb: i64,
    no_tmdb_no_imdb: i64,
    no_rating: i64,
    no_overview: i64,
    no_poster: i64,
}

async fn compute_tmdb_missing_stats(st: &WebState) -> VlResult<Value> {
    let row: TmdbStatsRow = sqlx::query_as(
        "SELECT \
            count(*)::bigint AS total, \
            count(*) FILTER (WHERE COALESCE(tmdb_id, '') = '' OR rating IS NULL OR COALESCE(overview, '') = '' OR COALESCE(poster_path, '') = '')::bigint AS remaining, \
            count(*) FILTER (WHERE COALESCE(tmdb_id, '') = '')::bigint AS no_tmdb_id, \
            count(*) FILTER (WHERE COALESCE(tmdb_id, '') = '' AND COALESCE(imdb_id, '') <> '')::bigint AS no_tmdb_with_imdb, \
            count(*) FILTER (WHERE COALESCE(tmdb_id, '') = '' AND COALESCE(imdb_id, '') = '')::bigint AS no_tmdb_no_imdb, \
            count(*) FILTER (WHERE rating IS NULL)::bigint AS no_rating, \
            count(*) FILTER (WHERE COALESCE(overview, '') = '')::bigint AS no_overview, \
            count(*) FILTER (WHERE COALESCE(poster_path, '') = '')::bigint AS no_poster \
         FROM works w \
         WHERE w.merged_into_work_id IS NULL \
           AND NOT EXISTS (SELECT 1 FROM tombstones t WHERE t.work_id = w.work_id AND t.active = TRUE AND t.scope = 'work') \
           AND COALESCE(w.classification_state, 'normal') <> 'av' \
           AND COALESCE(w.primary_category, '') <> 'AV'",
    )
    .fetch_one(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("统计 TMDB 补全状态失败: {e}")))?;

    let configured = is_tmdb_configured(st).await;
    let mut state = get_state(&st.pool, ENRICH_STATE_KEY)
        .await
        .ok()
        .flatten()
        .unwrap_or_else(|| json!({}));

    let db_fresh = state
        .get("running")
        .and_then(Value::as_bool)
        .unwrap_or(false)
        && state
            .get("updated_at")
            .or_else(|| state.get("started_at"))
            .and_then(Value::as_str)
            .and_then(|s| DateTime::parse_from_rfc3339(s).ok())
            .map(|dt| (Utc::now() - dt.with_timezone(&Utc)).num_seconds() < 180)
            .unwrap_or(false);
    let running = TMDB_ENRICH_RUNNING.load(Ordering::Relaxed) || db_fresh;
    if running {
        if let Some(obj) = state.as_object_mut() {
            let tot = obj.get("total").and_then(Value::as_i64).unwrap_or(0).max(1);
            let chk = obj.get("checked").and_then(Value::as_i64).unwrap_or(0);
            obj.insert(
                "percent".into(),
                json!(((chk as f64 * 100.0 / tot as f64) * 10.0).round() / 10.0),
            );
        }
    }

    Ok(json!({
        "total": row.total,
        "remaining": row.remaining,
        "no_tmdb_id": row.no_tmdb_id,
        "no_tmdb_with_imdb": row.no_tmdb_with_imdb,
        "no_tmdb_no_imdb": row.no_tmdb_no_imdb,
        "no_rating": row.no_rating,
        "no_overview": row.no_overview,
        "no_poster": row.no_poster,
        "due_remaining": row.remaining,
        "backoff_remaining": 0,
        "reasons": {},
        "configured": configured,
        "running": running,
        "state": state,
    }))
}

/// GET /api/v1/works/enrich-tmdb/status
async fn tmdb_enrich_status(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
) -> VlResult<Json<Value>> {
    let _user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let stats = compute_tmdb_missing_stats(&st).await?;
    Ok(Json(stats))
}

/// POST /api/v1/works/enrich-tmdb
async fn run_tmdb_enrich(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
) -> VlResult<Json<Value>> {
    let _user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let stats = compute_tmdb_missing_stats(&st).await?;

    let Some(api_key) = resolve_tmdb_api_key(&st).await else {
        let mut out = stats.as_object().cloned().unwrap_or_default();
        out.insert("ok".into(), json!(false));
        out.insert("started".into(), json!(false));
        out.insert("running".into(), json!(false));
        out.insert(
            "message".into(),
            json!("尚未配置可用 TMDB API Key（请在环境变量 TMDB_API_KEY 中配置）"),
        );
        return Ok(Json(Value::Object(out)));
    };

    if TMDB_ENRICH_RUNNING
        .compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst)
        .is_err()
    {
        let mut out = stats.as_object().cloned().unwrap_or_default();
        out.insert("ok".into(), json!(true));
        out.insert("started".into(), json!(false));
        out.insert("running".into(), json!(true));
        return Ok(Json(Value::Object(out)));
    }

    let bg_st = st.clone();
    tokio::spawn(async move {
        let started_at = Utc::now().to_rfc3339();
        let candidates: Vec<(Uuid, String, String, Option<i32>, String, String, String, String, Option<f64>)> =
            sqlx::query_as(
                "SELECT work_id, media_type, canonical_title, year, \
                        COALESCE(tmdb_id, ''), COALESCE(imdb_id, ''), \
                        COALESCE(overview, ''), COALESCE(poster_path, ''), rating \
                 FROM works w \
                 WHERE w.merged_into_work_id IS NULL \
                   AND NOT EXISTS (SELECT 1 FROM tombstones t WHERE t.work_id = w.work_id AND t.active = TRUE AND t.scope = 'work') \
                   AND COALESCE(w.classification_state, 'normal') <> 'av' \
                   AND COALESCE(w.primary_category, '') <> 'AV' \
                   AND COALESCE(w.tmdb_id, '') <> '' \
                   AND (w.rating IS NULL OR COALESCE(w.overview, '') = '' OR COALESCE(w.poster_path, '') = '') \
                 ORDER BY w.last_seen_at DESC \
                 LIMIT 200",
            )
            .fetch_all(&bg_st.pool)
            .await
            .unwrap_or_default();

        let total = candidates.len();
        let _ = set_state(
            &bg_st.pool,
            ENRICH_STATE_KEY,
            &json!({
                "running": true,
                "trigger": "manual",
                "total": total,
                "checked": 0,
                "enriched": 0,
                "failed": 0,
                "percent": 0.0,
                "started_at": started_at,
                "updated_at": Utc::now().to_rfc3339(),
            }),
        )
        .await;

        let mut checked = 0usize;
        let mut enriched = 0usize;
        let mut failed = 0usize;
        if let Ok(cli) = build_direct_client(15) {
            for (wid, mt, _title, _year, tid, imdb, ov, poster, rating) in candidates {
                let kind = if mt.eq_ignore_ascii_case("movie") {
                    "movie"
                } else {
                    "tv"
                };
                let url = format!("https://api.themoviedb.org/3/{kind}/{tid}");
                match cli
                    .get(&url)
                    .query(&[("api_key", api_key.as_str()), ("language", "zh-CN")])
                    .send()
                    .await
                {
                    Ok(resp) if resp.status().is_success() => {
                        if let Ok(det) = resp.json::<Value>().await {
                            let new_ov = if ov.trim().is_empty() {
                                det.get("overview")
                                    .and_then(Value::as_str)
                                    .unwrap_or("")
                                    .trim()
                                    .to_string()
                            } else {
                                ov
                            };
                            let new_poster = if poster.trim().is_empty() {
                                det.get("poster_path")
                                    .and_then(Value::as_str)
                                    .unwrap_or("")
                                    .trim()
                                    .to_string()
                            } else {
                                poster
                            };
                            let new_rating = rating.or_else(|| {
                                det.get("vote_average")
                                    .and_then(Value::as_f64)
                                    .filter(|&r| r > 0.0)
                            });
                            let new_imdb = if imdb.trim().is_empty() {
                                det.get("imdb_id")
                                    .and_then(Value::as_str)
                                    .unwrap_or("")
                                    .trim()
                                    .to_string()
                            } else {
                                imdb
                            };
                            let _ = sqlx::query(
                                "UPDATE works SET overview = $2, poster_path = $3, rating = $4, \
                                 imdb_id = $5, updated_at = NOW() WHERE work_id = $1",
                            )
                            .bind(wid)
                            .bind(&new_ov)
                            .bind(&new_poster)
                            .bind(new_rating)
                            .bind(&new_imdb)
                            .execute(&bg_st.pool)
                            .await;
                            enriched += 1;
                        } else {
                            failed += 1;
                        }
                    }
                    _ => {
                        failed += 1;
                    }
                }
                checked += 1;
                if checked % 10 == 0 || checked == total {
                    let pct = if total == 0 {
                        100.0
                    } else {
                        ((checked as f64 * 100.0 / total as f64) * 10.0).round() / 10.0
                    };
                    let _ = set_state(
                        &bg_st.pool,
                        ENRICH_STATE_KEY,
                        &json!({
                            "running": true,
                            "trigger": "manual",
                            "total": total,
                            "checked": checked,
                            "enriched": enriched,
                            "failed": failed,
                            "percent": pct,
                            "started_at": started_at,
                            "updated_at": Utc::now().to_rfc3339(),
                        }),
                    )
                    .await;
                }
                tokio::time::sleep(std::time::Duration::from_millis(120)).await;
            }
        }

        let _ = set_state(
            &bg_st.pool,
            ENRICH_STATE_KEY,
            &json!({
                "running": false,
                "trigger": "manual",
                "total": total,
                "checked": checked,
                "enriched": enriched,
                "failed": failed,
                "percent": 100.0,
                "started_at": started_at,
                "finished_at": Utc::now().to_rfc3339(),
                "updated_at": Utc::now().to_rfc3339(),
            }),
        )
        .await;
        bg_st.cache.invalidate_all();
        TMDB_ENRICH_RUNNING.store(false, Ordering::SeqCst);
    });

    let mut out = stats.as_object().cloned().unwrap_or_default();
    out.insert("ok".into(), json!(true));
    out.insert("started".into(), json!(true));
    out.insert("running".into(), json!(true));
    Ok(Json(Value::Object(out)))
}

/// POST /api/v1/works/probe-providers-batch（单次最多 24 部按需供源探测/汇总写回）
async fn probe_works_providers_batch(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<BatchProviderProbeBody>,
) -> VlResult<Json<Value>> {
    let user = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let targets: Vec<Uuid> = body
        .work_ids
        .iter()
        .filter_map(|raw| Uuid::parse_str(raw.trim()).ok())
        .take(24)
        .collect();

    let mut results = serde_json::Map::new();
    let mut updated_any = false;

    for wid in targets {
        let Ok((w, _ws)) = load_work_and_check_space(&st.pool, &user, wid).await else {
            continue;
        };

        let mut srcs: Vec<String> = Vec::new();
        let mut line_count: usize = 0;

        // 统计当前可用资源与已缓存外部供源线路
        let rv_sources: Vec<(String,)> = sqlx::query_as(
            "SELECT s.name FROM resource_versions rv \
             JOIN sources s ON s.source_id = rv.source_id \
             WHERE rv.work_id = $1 AND rv.availability = 'current'",
        )
        .bind(wid)
        .fetch_all(&st.pool)
        .await
        .unwrap_or_default();
        for (sname,) in rv_sources {
            line_count += 1;
            let nm = sname.trim();
            if !nm.is_empty() && !srcs.iter().any(|x| x == nm) {
                srcs.push(nm.to_string());
            }
        }

        if let Some(cache_map) = w
            .meta_json
            .get("provider_streams_cache")
            .and_then(Value::as_object)
        {
            for entry in cache_map.values() {
                if let Some(arr) = entry.get("streams").and_then(Value::as_array) {
                    for st_obj in arr {
                        line_count += 1;
                        if let Some(nm) = st_obj
                            .get("source_name")
                            .or_else(|| st_obj.get("display_name"))
                            .and_then(Value::as_str)
                            .map(str::trim)
                            .filter(|s| !s.is_empty())
                        {
                            if !srcs.iter().any(|x| x == nm) {
                                srcs.push(nm.to_string());
                            }
                        }
                    }
                }
            }
        }
        if let Some(backups) = w.meta_json.get("custom_backups").and_then(Value::as_array) {
            for b in backups {
                line_count += 1;
                if let Some(nm) = b
                    .get("label")
                    .and_then(Value::as_str)
                    .map(str::trim)
                    .filter(|s| !s.is_empty())
                {
                    if !srcs.iter().any(|x| x == nm) {
                        srcs.push(nm.to_string());
                    }
                }
            }
        }

        let playable = line_count > 0;
        srcs.truncate(6);
        let mut meta = w.meta_json.as_object().cloned().unwrap_or_default();
        meta.insert(
            "provider_availability".into(),
            json!(if playable { "available" } else { "missing" }),
        );
        meta.insert("provider_line_count".into(), json!(line_count as i64));
        meta.insert("provider_sources".into(), json!(srcs));
        meta.insert("provider_checked_at".into(), json!(Utc::now().to_rfc3339()));
        let _ = sqlx::query("UPDATE works SET meta_json = $2, updated_at = NOW() WHERE work_id = $1")
            .bind(wid)
            .bind(Value::Object(meta))
            .execute(&st.pool)
            .await;
        updated_any = true;
        results.insert(
            wid.to_string(),
            json!({
                "provider_playable": playable,
                "provider_line_count": line_count,
                "provider_sources": srcs,
            }),
        );
    }

    if updated_any {
        st.cache.invalidate_all();
    }
    Ok(Json(json!({
        "ok": true,
        "probed": results.len(),
        "results": Value::Object(results),
    })))
}

/// POST /api/v1/av/reclassify（安全重算存量 AV 账本，严守人工锁）
async fn reclassify_av_library(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Query(q): Query<AvReclassifyQuery>,
) -> VlResult<Json<Value>> {
    let user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let clean_empty_shells = q.clean_empty_shells.unwrap_or(true);

    let av_works: Vec<WorkRow> = sqlx::query_as(
        "SELECT w.work_id, w.media_type, w.canonical_title, w.original_title, w.sort_title, \
         w.year, w.overview, w.poster_path, w.backdrop_path, w.rating, w.genres, w.origin_country, \
         w.meta_json, w.tmdb_id, w.imdb_id, w.douban_id, w.identity_status, w.primary_category, \
         w.sub_category, w.category_source, w.category_locked, w.asset_status, w.best_quality, \
         w.season_count, w.episode_count, w.emby_primary_item_id, w.is_favorite, w.is_played, \
         w.playback_position_ticks, w.last_played_at, w.last_played_source, w.personal_rating, \
         w.personal_review, w.personal_tags, w.rewatch_worthy, w.rewatch_count, w.is_pinned, \
         w.classification_state, w.review_status, w.first_seen_at, w.last_seen_at, w.updated_at \
         FROM works w \
         WHERE w.merged_into_work_id IS NULL \
           AND NOT EXISTS (SELECT 1 FROM tombstones t WHERE t.work_id = w.work_id AND t.active = TRUE AND t.scope = 'work') \
           AND (COALESCE(w.classification_state, 'normal') = 'av' OR w.primary_category = 'AV')",
    )
    .fetch_all(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("加载 AV 作品列表失败: {e}")))?;

    let ids: Vec<Uuid> = av_works.iter().map(|w| w.work_id).collect();
    let av_meta_map: HashMap<Uuid, AvWorkMetaRow> = if !ids.is_empty() {
        let rows: Vec<AvWorkMetaRow> = sqlx::query_as(
            "SELECT work_id, identity_track, canonical_code, actresses, studio, series_name, \
                    release_date, is_episodic, creator_group, duration_seconds, \
                    primary_av_category, version_categories, has_zh_sub, is_playable, \
                    av_tags, updated_at \
             FROM av_work_meta WHERE work_id = ANY($1)",
        )
        .bind(&ids)
        .fetch_all(&st.pool)
        .await
        .unwrap_or_default();
        rows.into_iter().map(|m| (m.work_id, m)).collect()
    } else {
        HashMap::new()
    };

    let rv_stats: HashMap<Uuid, (i64, bool)> = if !ids.is_empty() {
        let rows: Vec<(Uuid, i64, bool)> = sqlx::query_as(
            "SELECT work_id, \
                    count(*) FILTER (WHERE availability = 'current')::bigint AS cur_cnt, \
                    bool_or(COALESCE(zh_sub_type, '') IN ('embedded', 'external', 'hardsub', 'zh')) AS has_zh \
             FROM resource_versions \
             WHERE work_id = ANY($1) \
             GROUP BY work_id",
        )
        .bind(&ids)
        .fetch_all(&st.pool)
        .await
        .unwrap_or_default();
        rows.into_iter()
            .map(|(wid, cnt, zh)| (wid, (cnt, zh)))
            .collect()
    } else {
        HashMap::new()
    };

    let scanned = av_works.len() as i64;
    let mut updated: i64 = 0;
    let mut locked_skipped: i64 = 0;
    let mut empty_shells_cleaned: i64 = 0;

    let mut tx = st
        .pool
        .begin()
        .await
        .map_err(|e| VlError::Db(format!("开启 AV 重分类事务失败: {e}")))?;

    for w in &av_works {
        let am = av_meta_map.get(&w.work_id);
        let (cur_cnt, rv_zh) = rv_stats.get(&w.work_id).copied().unwrap_or((0, false));

        // 1. 清理 Emby 合集空壳（仅针对未锁定、无当前资源且明确标为 BoxSet/CollectionFolder 的空壳）
        if clean_empty_shells && !w.category_locked && cur_cnt == 0 && w.asset_status != "owned" {
            let emby_type = w
                .meta_json
                .get("emby_type")
                .and_then(Value::as_str)
                .unwrap_or("");
            if matches!(emby_type, "BoxSet" | "CollectionFolder" | "Folder") {
                let fp = build_identity_fingerprint(w, am);
                sqlx::query(
                    "INSERT INTO tombstones \
                     (tombstone_id, scope, work_id, reason, media_type, title_snapshot, year_snapshot, \
                      tmdb_snapshot, imdb_snapshot, identity_fingerprint, actor, active, restored_by, created_at) \
                     VALUES ($1, 'work', $2, 'AV重分类清理合集空壳', 'av', $3, $4, '', '', $5, $6, TRUE, '', NOW())",
                )
                .bind(Uuid::new_v4())
                .bind(w.work_id)
                .bind(&w.canonical_title)
                .bind(w.year)
                .bind(&fp)
                .bind(&user.username)
                .execute(&mut *tx)
                .await
                .map_err(|e| VlError::Db(format!("清理空壳写入墓碑失败: {e}")))?;
                empty_shells_cleaned += 1;
                continue;
            }
        }

        // 2. 年份回填（从 av_work_meta.release_date 补缺，不破坏人工锁）
        if w.year.is_none() {
            if let Some(m) = am {
                if let Some(y) = m
                    .release_date
                    .trim()
                    .get(..4)
                    .and_then(|s| s.parse::<i32>().ok())
                    .filter(|&y| (1970..=2099).contains(&y))
                {
                    let _ = sqlx::query(
                        "UPDATE works SET year = $2, updated_at = NOW() WHERE work_id = $1",
                    )
                    .bind(w.work_id)
                    .bind(y)
                    .execute(&mut *tx)
                    .await;
                    updated += 1;
                }
            }
        }

        // 3. 严守人工锁：已锁定作品跳过分类重写
        if w.category_locked {
            locked_skipped += 1;
            continue;
        }

        // 4. 归一化 AV 展示分类名与可播/中字状态
        if let Some(m) = am {
            let norm_cat = match m.primary_av_category.trim() {
                "有码" => "日本有码",
                "AV院线三级" => "院线三级",
                "国产" => "国产传媒",
                "探花素人" => "探花约拍",
                "私拍合集" => "私拍自拍",
                "AI短剧" | "AI 短剧" | "微短剧" => "成人短剧",
                "" => "日本有码",
                other => other,
            };
            let next_playable = cur_cnt > 0;
            let next_zh = m.has_zh_sub || rv_zh;
            if norm_cat != m.primary_av_category
                || next_playable != m.is_playable
                || next_zh != m.has_zh_sub
            {
                sqlx::query(
                    "UPDATE av_work_meta \
                     SET primary_av_category = $2, is_playable = $3, has_zh_sub = $4, updated_at = NOW() \
                     WHERE work_id = $1",
                )
                .bind(w.work_id)
                .bind(norm_cat)
                .bind(next_playable)
                .bind(next_zh)
                .execute(&mut *tx)
                .await
                .map_err(|e| VlError::Db(format!("更新 av_work_meta 失败: {e}")))?;
                updated += 1;
            }
        }
    }

    let _ = sqlx::query(
        "INSERT INTO audit_events (id, kind, actor, detail, created_at) \
         VALUES ($1, 'av_reclassify', $2, $3, NOW())",
    )
    .bind(Uuid::new_v4())
    .bind(&user.username)
    .bind(json!({
        "scanned": scanned,
        "updated": updated,
        "locked_skipped": locked_skipped,
        "empty_shells_cleaned": empty_shells_cleaned,
    }))
    .execute(&mut *tx)
    .await;

    tx.commit()
        .await
        .map_err(|e| VlError::Db(format!("提交 AV 重分类事务失败: {e}")))?;
    st.cache.invalidate_all();

    Ok(Json(json!({
        "ok": true,
        "scanned": scanned,
        "updated": updated,
        "locked_skipped": locked_skipped,
        "empty_shells_cleaned": empty_shells_cleaned,
    })))
}

#[derive(Debug, Deserialize)]
struct SearchExternalQuery {
    #[serde(default)]
    q: Option<String>,
    #[serde(default)]
    adult_mode: Option<String>,
    #[serde(default)]
    space: Option<String>,
    #[serde(default, deserialize_with = "de_opt_i64")]
    limit: Option<i64>,
}

fn urlencode_param(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for b in s.as_bytes() {
        if b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.' | b'~') {
            out.push(*b as char);
        } else {
            out.push_str(&format!("%{:02X}", b));
        }
    }
    out
}

/// GET /api/v1/search/external — V3.5 站外联合搜索（常规/午夜查 TMDB，AV 查本机 AVDB/JavDB）
async fn search_external_catalog(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Query(q): Query<SearchExternalQuery>,
) -> VlResult<Json<Value>> {
    let user = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let scope = parse_space(q.space.as_deref(), q.adult_mode.as_deref());
    enforce_space(&user, scope)?;
    let kw = q.q.as_deref().unwrap_or("").trim().to_string();
    let limit = q.limit.unwrap_or(18).clamp(1, 30) as usize;
    let is_av = matches!(scope, SpaceScope::Av);

    if kw.is_empty() {
        return Ok(Json(json!({
            "query": "",
            "configured": true,
            "provider": if is_av { "avdb" } else { "tmdb" },
            "items": [],
            "warning": "",
        })));
    }

    if is_av {
        let Some(mut sess) = super::ops::open_avdb_session(&st).await? else {
            return Ok(Json(json!({
                "query": kw,
                "configured": false,
                "provider": "avdb",
                "items": [],
                "warning": "未配置本机 AVDB，仅展示本地 AV 片库结果（配置 AVDB 后可直搜 JavDB 全网番号并一键订阅）",
            })));
        };
        let payload = match sess
            .request_json(
                reqwest::Method::GET,
                "/api/v1/javdb/search",
                &[
                    ("q", kw.clone()),
                    ("page", "1".to_string()),
                    ("limit", limit.min(40).to_string()),
                ],
                None,
            )
            .await
        {
            Ok(v) => v,
            Err(e) => {
                return Ok(Json(json!({
                    "query": kw,
                    "configured": true,
                    "provider": "avdb",
                    "items": [],
                    "warning": format!("{e}"),
                })));
            }
        };
        let data_node = payload.get("data").unwrap_or(&payload);
        let raw_arr: Vec<Value> = if let Some(arr) = data_node.as_array() {
            arr.clone()
        } else {
            ["items", "movies", "results", "list"]
                .iter()
                .find_map(|k| data_node.get(*k).and_then(Value::as_array).cloned())
                .unwrap_or_default()
        };

        let codes_up: Vec<String> = raw_arr
            .iter()
            .filter_map(|it| {
                it.get("number")
                    .or_else(|| it.get("code"))
                    .or_else(|| it.get("uid"))
                    .and_then(Value::as_str)
                    .map(|s| s.trim().to_ascii_uppercase())
                    .filter(|s| !s.is_empty())
            })
            .collect();
        let mut local_map: HashMap<String, (String, bool)> = HashMap::new();
        if !codes_up.is_empty() {
            let rows: Vec<(String, Uuid, bool)> = sqlx::query_as(
                "SELECT UPPER(canonical_code), work_id, is_playable \
                 FROM av_work_meta WHERE UPPER(canonical_code) = ANY($1)",
            )
            .bind(&codes_up)
            .fetch_all(&st.pool)
            .await
            .unwrap_or_default();
            for (c, wid, playable) in rows {
                local_map.insert(c, (wid.to_string(), playable));
            }
        }

        let mut items_out = Vec::new();
        for it in raw_arr.into_iter().take(limit) {
            let Some(m) = it.as_object() else { continue };
            let num = m
                .get("number")
                .or_else(|| m.get("code"))
                .or_else(|| m.get("uid"))
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim()
                .to_ascii_uppercase();
            let mid = m
                .get("id")
                .or_else(|| m.get("movie_id"))
                .or_else(|| m.get("javdb_id"))
                .map(|v| match v {
                    Value::String(s) => s.trim().to_string(),
                    Value::Number(n) => n.to_string(),
                    _ => String::new(),
                })
                .unwrap_or_default();
            let title = m
                .get("title")
                .or_else(|| m.get("name"))
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .unwrap_or(num.as_str())
                .to_string();
            let rdate: String = m
                .get("release_date")
                .or_else(|| m.get("date"))
                .or_else(|| m.get("publish_date"))
                .and_then(Value::as_str)
                .unwrap_or("")
                .chars()
                .take(10)
                .collect();
            let year: Option<i32> = rdate.get(..4).and_then(|s| s.parse().ok());
            let score = m
                .get("score")
                .or_else(|| m.get("rating"))
                .and_then(|v| v.as_f64().or_else(|| v.as_str().and_then(|s| s.parse().ok())));
            let actresses: Vec<String> = m
                .get("actors")
                .or_else(|| m.get("actresses"))
                .and_then(Value::as_array)
                .map(|arr| {
                    arr.iter()
                        .filter_map(|a| {
                            a.as_str()
                                .or_else(|| a.get("name").and_then(Value::as_str))
                                .map(str::trim)
                                .filter(|s| !s.is_empty())
                                .map(ToOwned::to_owned)
                        })
                        .collect()
                })
                .unwrap_or_default();
            let studio = match m.get("maker").or_else(|| m.get("studio")) {
                Some(Value::String(s)) => s.trim().to_string(),
                Some(Value::Object(o)) => o
                    .get("name")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .trim()
                    .to_string(),
                _ => String::new(),
            };
            let cover = m
                .get("cover_url")
                .or_else(|| m.get("thumb_url"))
                .or_else(|| m.get("poster_url"))
                .or_else(|| m.get("cover"))
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim();
            let poster_url = if !cover.is_empty() {
                format!(
                    "/api/v1/persons/avdb-image?url={}&number={}",
                    urlencode_param(cover),
                    urlencode_param(&num)
                )
            } else {
                String::new()
            };
            let (loc_wid, loc_playable) = local_map
                .get(&num)
                .cloned()
                .unwrap_or_else(|| (String::new(), false));
            items_out.push(json!({
                "number": num,
                "movie_id": mid,
                "title": title,
                "year": year,
                "release_date": rdate,
                "rating": score,
                "actresses": actresses,
                "studio": studio,
                "poster_url": poster_url,
                "in_library": !loc_wid.is_empty(),
                "is_playable": loc_playable,
                "work_id": loc_wid,
            }));
        }
        return Ok(Json(json!({
            "query": kw,
            "configured": true,
            "provider": "avdb",
            "items": items_out,
            "warning": "",
        })));
    }

    // 常规 / 午夜：查 TMDB /search/multi
    let Some(api_key) = resolve_tmdb_api_key(&st).await else {
        return Ok(Json(json!({
            "query": kw,
            "configured": false,
            "provider": "tmdb",
            "items": [],
            "warning": "未配置 TMDB API Key，请前往设置页配置后即可站外搜索全网影视",
        })));
    };

    let client = reqwest::Client::builder()
        .timeout(std::time::Duration::from_secs(12))
        .build()
        .map_err(|e| VlError::Upstream(format!("初始化 TMDB HTTP 客户端失败: {e}")))?;

    let include_adult = if matches!(scope, SpaceScope::Midnight) {
        "true"
    } else {
        "false"
    };
    let resp = match client
        .get("https://api.themoviedb.org/3/search/multi")
        .query(&[
            ("api_key", api_key.as_str()),
            ("language", "zh-CN"),
            ("query", kw.as_str()),
            ("include_adult", include_adult),
            ("page", "1"),
        ])
        .send()
        .await
    {
        Ok(r) => r,
        Err(e) => {
            return Ok(Json(json!({
                "query": kw,
                "configured": true,
                "provider": "tmdb",
                "items": [],
                "warning": format!("连接 TMDB 失败：{}", e.without_url()),
            })));
        }
    };
    if !resp.status().is_success() {
        return Ok(Json(json!({
            "query": kw,
            "configured": true,
            "provider": "tmdb",
            "items": [],
            "warning": format!("TMDB 返回 HTTP {}", resp.status().as_u16()),
        })));
    }
    let data: Value = resp.json().await.unwrap_or_else(|_| json!({}));
    let results = data
        .get("results")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();

    let tmdb_ids: Vec<String> = results
        .iter()
        .filter_map(|r| r.get("id").and_then(|v| v.as_i64().map(|n| n.to_string())))
        .collect();
    let mut local_by_key: HashMap<(String, String), (Uuid, String, bool, String)> = HashMap::new();
    if !tmdb_ids.is_empty() {
        let rows: Vec<(Uuid, String, String, String, bool, Value)> = sqlx::query_as(
            "SELECT work_id, media_type, tmdb_id, asset_status, is_favorite, COALESCE(meta_json, '{}'::jsonb) \
             FROM works \
             WHERE merged_into_work_id IS NULL \
               AND COALESCE(classification_state, 'normal') <> 'av' \
               AND COALESCE(primary_category, '') <> 'AV' \
               AND NOT EXISTS (SELECT 1 FROM tombstones t WHERE t.work_id = works.work_id AND t.active = TRUE AND t.scope = 'work') \
               AND tmdb_id = ANY($1)",
        )
        .bind(&tmdb_ids)
        .fetch_all(&st.pool)
        .await
        .unwrap_or_default();
        for (wid, mt, tid, astat, fav, meta) in rows {
            let pav = meta
                .get("provider_availability")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string();
            local_by_key.insert((mt.clone(), tid.clone()), (wid, astat.clone(), fav, pav.clone()));
            local_by_key.insert((String::new(), tid), (wid, astat, fav, pav));
        }
    }
    let sub_tmdbs: HashSet<String> = {
        let rows: Vec<(Option<String>,)> = sqlx::query_as(
            "SELECT COALESCE(NULLIF(si.detail->>'tmdb_id', ''), NULLIF(w.tmdb_id, '')) \
             FROM subscription_intents si \
             LEFT JOIN works w ON w.work_id = si.work_id \
             WHERE si.status <> 'ended'",
        )
        .fetch_all(&st.pool)
        .await
        .unwrap_or_default();
        rows.into_iter().filter_map(|(s,)| s).collect()
    };

    let mut items_out = Vec::new();
    for row in results {
        let Some(m) = row.as_object() else { continue };
        let mtype = m.get("media_type").and_then(Value::as_str).unwrap_or("");
        if mtype != "movie" && mtype != "tv" {
            continue;
        }
        let tid = match m.get("id") {
            Some(Value::Number(n)) => n.to_string(),
            Some(Value::String(s)) => s.trim().to_string(),
            _ => String::new(),
        };
        if tid.is_empty() {
            continue;
        }
        let title = m
            .get("title")
            .or_else(|| m.get("name"))
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .to_string();
        let orig = m
            .get("original_title")
            .or_else(|| m.get("original_name"))
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .to_string();
        let rdate: String = m
            .get("release_date")
            .or_else(|| m.get("first_air_date"))
            .and_then(Value::as_str)
            .unwrap_or("")
            .chars()
            .take(10)
            .collect();
        let yr: Option<i32> = rdate.get(..4).and_then(|s| s.parse().ok());
        let ppath = m
            .get("poster_path")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        let rating = m
            .get("vote_average")
            .and_then(Value::as_f64)
            .filter(|&v| v > 0.0)
            .map(|v| (v * 10.0).round() / 10.0);
        let overview: String = m
            .get("overview")
            .and_then(Value::as_str)
            .unwrap_or("")
            .chars()
            .take(180)
            .collect();
        let loc = local_by_key
            .get(&(mtype.to_string(), tid.clone()))
            .or_else(|| local_by_key.get(&(String::new(), tid.clone())));
        items_out.push(json!({
            "tmdb_id": tid,
            "media_type": mtype,
            "title": if title.is_empty() { orig.clone() } else { title },
            "original_title": orig,
            "year": yr,
            "release_date": rdate,
            "rating": rating,
            "overview": overview,
            "poster_url": if ppath.is_empty() { String::new() } else { format!("/api/v1/tmdb/image?path={}&size=w500", urlencode_param(ppath)) },
            "in_library": loc.map(|(_, a, _, _)| a == "owned").unwrap_or(false),
            "work_id": loc.map(|(w, _, _, _)| w.to_string()).unwrap_or_default(),
            "is_favorite": loc.map(|(_, _, f, _)| *f).unwrap_or(false),
            "is_subscribed": sub_tmdbs.contains(&tid),
            "provider_availability": loc.map(|(_, _, _, p)| p.as_str()).unwrap_or(""),
        }));
        if items_out.len() >= limit {
            break;
        }
    }

    Ok(Json(json!({
        "query": kw,
        "configured": true,
        "provider": "tmdb",
        "items": items_out,
        "warning": "",
    })))
}
