use axum::extract::{ConnectInfo, Extension};
use std::net::SocketAddr;
use std::collections::{HashMap, HashSet};
use std::path::PathBuf;
use std::sync::{LazyLock, Mutex};
use std::time::{Duration, UNIX_EPOCH};

use axum::extract::{Path, Query, State};
use axum::http::{HeaderMap, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use axum::{Json, Router};
use chrono::{DateTime, Datelike, FixedOffset, NaiveDate, Utc};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sqlx::FromRow;
use uuid::Uuid;
use vl_core::security::validate_upstream_url;
use vl_core::{SpaceScope, VlError, VlResult, VERSION};
use vl_db::repo::app_state::{get_state, set_state};

use super::{
    category_top_group, enforce_space, parse_space, redact_sensitive_json, require_admin,
    require_auth, CurrentUser, AV_CATEGORY_TREE, PRIMARY_TOP_GROUPS,
};
use crate::WebState;

const MIN_PROGRESS_TICKS: i64 = 120 * 10_000_000;
const EROTIC_COLLECTION_PREFIX: &str = "情色高分";

const TRACK_ROOT_ID: &str = "track_root";
const MINE_ROOT_ID: &str = "mine_root";
const COL_ROOT_ID: &str = "col_root";
const FAV_ROOT_ID: &str = "fav_root";
const SUB_ROOT_ID: &str = "subs_root";
const SUB_TODAY_ID: &str = "subs_today";
const CAL_ROOT_ID: &str = "subs_calendar";
const CAL_DAY_PREFIX: &str = "subs_cal_";
const SUB_GROUP_PREFIX: &str = "subs_grp_";
const WATCHLIST_ID: &str = "cat_watchlist";
const WATCHING_ID: &str = "cat_watching";
const HISTORY_ID: &str = "cat_history";
const REWATCH_ID: &str = "cat_rewatch";
const RATING_ID: &str = "cat_ratings";
const PENDING_ID: &str = "cat_pending";
const COL_PREFIX: &str = "col_";
const USER_SMART_PREFIX: &str = "uspl_";
const MID_REGION_PREFIX: &str = "mid_region_";
const MID_TIER_PREFIX: &str = "mid_tier_";
const TOP_GROUP_PREFIX: &str = "top_";
const TOP_REGION_PREFIX: &str = "topreg_";
const FINE_VIEW_PREFIX: &str = "fview_";
const CN_MOVIE_SUB_PREFIX: &str = "cnmov_";
const FOR_MOVIE_SUB_PREFIX: &str = "formov_";
const MIDNIGHT_CAT_ID: &str = "cat_14";

const FINE_VIEWS: &[(&str, &str, &str)] = &[
    ("cn_movie", "华语电影", "华语电影（支持平铺大类，或切为大陆/港台片单合集）"),
    ("foreign_movie", "外语电影", "欧美/日韩及其他未分类电影（支持平铺大类，或切为地区片单合集）"),
    ("anim_movie", "动画电影", "独立动画电影库（日漫剧场版、皮克斯与国产动画电影）"),
    ("cn_tv", "国产剧", "国产剧集与华语剧集"),
    ("jpkr_tv", "日韩剧", "日剧与韩剧"),
    ("west_tv", "欧美剧", "欧美剧及其他未分类剧集兜底"),
    ("cn_anime", "国漫", "国产动画番剧"),
    ("jp_anime", "日漫", "日本动漫（含欧美动漫及其他未分类动漫兜底）"),
    ("variety", "综艺", "综艺与真人秀"),
    ("doc", "纪录片", "纪录片（电影与剧集统一归口）"),
    ("concert", "演唱会", "演唱会与音乐现场"),
    ("midnight", "午夜剧场", "隔离库（支持片单合集：艺术情色/感官三级/7地区/情色高分，或切平铺大类）"),
];

const AV_VIRTUAL_LIBRARIES: &[&str] = &[
    "有码",
    "无码破解",
    "无码流出",
    "原生无码",
    "日系素人",
    "中文字幕",
    "VR专区",
    "2D 里番",
    "3D 动漫",
    "里番",
    "里番动漫",
    "国产",
    "国产传媒",
    "网红博主",
    "探花素人",
    "探花约拍",
    "私拍合集",
    "私拍自拍",
    "中文主播",
    "韩国 BJ",
    "欧美主播",
    "欧美",
    "欧美成人",
    "欧美厂牌",
    "欧美素人",
    "FC2",
    "AV院线三级",
    "AV未分类（待复核）",
    "成人短剧",
    "国产剧情",
    "R18综艺",
    "其他精选",
    "日本有码",
    "院线三级",
];

const AV_VSER_FOLD_CATS: &[&str] = &[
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

const AV_SERIES_IGNORE_STORE: &[&str] = &[
    "",
    "散片",
    "未归组",
    "未知",
    "默认",
    "合集",
    "待归档",
    "00-散片",
    "00-待归档",
    "03-国内成人",
    "04-三级写真",
    "05-主播精选",
    "06-探花精选",
    "07-韩国主播",
    "成人短剧",
    "网红博主",
    "国产剧情",
    "私拍自拍",
    "其他精选",
];

const NON_JP_COMMERCIAL_PRIMARY: &[&str] = &[
    "国产传媒",
    "国产",
    "成人短剧",
    "网红博主",
    "探花约拍",
    "探花素人",
    "国产剧情",
    "私拍自拍",
    "私拍合集",
    "中文主播",
    "韩国 BJ",
    "欧美主播",
    "欧美厂牌",
    "欧美素人",
    "欧美成人",
    "欧美",
    "2D 里番",
    "3D 动漫",
    "里番",
    "R18综艺",
    "院线三级",
    "AV院线三级",
    "其他精选",
    "日系素人",
    "FC2",
    "原生无码",
];

const JP_AMATEUR_PREFIXES: &[&str] = &[
    "200GANA", "230OREC", "259LUXU", "261ARA", "277DCV", "300MAAN", "300MIUM", "300NTK",
    "326EVA", "336KNB", "345SIMM", "348NTR", "390JAC", "420STH", "435MFC", "ARA", "BGN",
    "CHU", "DCV", "DDH", "DOCP", "EVA", "G-AREA", "GANA", "GAREA", "HODV", "JAC", "KNB",
    "LUXU", "MAAN", "MFC", "MIUM", "MY", "NAMA", "NTK", "NTR", "OREC", "OTIM", "S-CUTE",
    "SCUTE", "SIMM", "SIRO", "STH", "SUKE", "SWEET",
];

const MOVED_COLLECTION_NAMES: &[&str] = &[
    "订阅中心",
    "收藏待看",
    "在看待续",
    "高分未看",
    "可播高分未看",
    "最近入库未看",
    "90 分钟内",
    "90分钟内",
    "两小时内佳片",
    "4K 未看",
    "4K未看",
];

const MIDNIGHT_SUBCATEGORIES: &[(&str, &str)] = &[
    ("大陆", "cn"),
    ("港台", "hktw"),
    ("韩国", "kr"),
    ("日本", "jp"),
    ("欧美", "western"),
    ("东南亚", "sea"),
    ("其他", "other"),
];

const MIDNIGHT_REGION_ORDER: &[&str] = &[
    "mid_region_cn",
    "mid_region_hktw",
    "mid_region_kr",
    "mid_region_jp",
    "mid_region_western",
    "mid_region_sea",
    "mid_region_other",
];

const MIDNIGHT_LEGACY_REGION_ORDERS: &[&[&str]] = &[
    &[
        "mid_region_kr",
        "mid_region_jp",
        "mid_region_hktw",
        "mid_region_cn",
        "mid_region_sea",
        "mid_region_western",
        "mid_region_other",
    ],
    &[
        "mid_region_cn",
        "mid_region_hktw",
        "mid_region_western",
        "mid_region_kr",
        "mid_region_jp",
        "mid_region_sea",
        "mid_region_other",
    ],
    &[
        "mid_region_cn",
        "mid_region_hktw",
        "mid_region_sea",
        "mid_region_kr",
        "mid_region_jp",
        "mid_region_western",
        "mid_region_other",
    ],
    &[
        "mid_region_0",
        "mid_region_1",
        "mid_region_2",
        "mid_region_3",
        "mid_region_4",
    ],
];

const PROMOTED_MIDNIGHT_PARENTS: &[&str] = &["追看", "我的", "订阅中心", "午夜剧场"];

const SUB_GROUP_DEFS: &[(&str, &str)] = &[
    ("all", "全部"),
    ("today", "今日"),
    ("missing", "缺集"),
    ("movie", "电影"),
    ("tv", "剧集"),
    ("paused", "暂停"),
    ("finished", "已完结"),
];

const TOP_GROUP_CONTAINER_KEYS: &[(&str, &str)] = &[
    ("电影", "top_movie"),
    ("电视剧", "top_tv"),
    ("动漫", "top_anime"),
    ("综艺", "top_variety"),
    ("纪录片", "top_doc"),
    ("演唱会", "top_concert"),
];

const MAINLAND_CN: &[&str] = &["CN", "CHINA", "中国", "中国大陆", "大陆", "内地"];
const HKTW_REGIONS: &[&str] = &[
    "HK",
    "TW",
    "MO",
    "HONG KONG",
    "TAIWAN",
    "MACAU",
    "MACAO",
    "HONG KONG SAR CHINA",
    "MACAU SAR CHINA",
    "MACAO SAR CHINA",
    "TAIWAN, PROVINCE OF CHINA",
    "香港",
    "中国香港",
    "台湾",
    "中国台湾",
    "澳门",
    "中国澳门",
];
const JP_REGIONS: &[&str] = &["JP", "JAPAN", "日本"];
const KR_REGIONS: &[&str] = &["KR", "SOUTH KOREA", "KOREA", "REPUBLIC OF KOREA", "韩国"];
const SEA_REGIONS: &[&str] = &[
    "PH", "TH", "VN", "ID", "MY", "SG", "MM", "KH", "LA", "BN", "TL", "PHILIPPINES", "THAILAND",
    "VIETNAM", "INDONESIA", "MALAYSIA", "SINGAPORE", "MYANMAR", "CAMBODIA", "LAOS", "BRUNEI",
    "TIMOR-LESTE", "菲律宾", "泰国", "越南", "印度尼西亚", "印尼", "马来西亚", "新加坡", "缅甸",
    "柬埔寨", "老挝", "文莱", "东帝汶",
];
const WESTERN_REGIONS: &[&str] = &[
    "US",
    "USA",
    "GB",
    "UK",
    "CA",
    "AU",
    "NZ",
    "FR",
    "DE",
    "IT",
    "ES",
    "SE",
    "NO",
    "DK",
    "NL",
    "BE",
    "CH",
    "AT",
    "IE",
    "PL",
    "RU",
    "BR",
    "MX",
    "AR",
    "CZ",
    "HU",
    "FI",
    "PT",
    "GR",
    "IS",
    "ZA",
    "UNITED STATES",
    "UNITED KINGDOM",
    "FRANCE",
    "GERMANY",
    "CANADA",
    "UNITED STATES OF AMERICA",
    "AUSTRALIA",
    "NEW ZEALAND",
    "ITALY",
    "SPAIN",
    "SWEDEN",
    "NORWAY",
    "DENMARK",
    "NETHERLANDS",
    "BELGIUM",
    "SWITZERLAND",
    "AUSTRIA",
    "IRELAND",
    "POLAND",
    "RUSSIA",
    "BRAZIL",
    "MEXICO",
    "ARGENTINA",
    "CZECH REPUBLIC",
    "CZECHIA",
    "HUNGARY",
    "FINLAND",
    "PORTUGAL",
    "GREECE",
    "ICELAND",
    "SOUTH AFRICA",
    "MONACO",
    "LUXEMBOURG",
    "CROATIA",
    "SERBIA",
    "ROMANIA",
    "BULGARIA",
    "UKRAINE",
    "ESTONIA",
    "LATVIA",
    "LITHUANIA",
    "CL",
    "CO",
    "PE",
    "UY",
    "CHILE",
    "COLOMBIA",
    "PERU",
    "URUGUAY",
    "SOVIET UNION",
    "CZECHOSLOVAKIA",
    "YUGOSLAVIA",
    "AE",
    "UNITED ARAB EMIRATES",
    "波兰",
    "美国",
    "英国",
    "法国",
    "德国",
    "意大利",
    "西班牙",
    "加拿大",
    "澳大利亚",
    "新西兰",
    "荷兰",
    "比利时",
    "瑞士",
    "奥地利",
    "爱尔兰",
    "俄罗斯",
    "巴西",
    "墨西哥",
    "阿根廷",
    "捷克",
    "匈牙利",
    "芬兰",
    "葡萄牙",
    "希腊",
    "冰岛",
    "南非",
    "瑞典",
    "挪威",
    "丹麦",
    "乌克兰",
    "克罗地亚",
    "塞尔维亚",
    "罗马尼亚",
    "保加利亚",
];

pub(crate) fn routes() -> Router<WebState> {
    Router::new()
        .route("/api/v1/settings/view-mode", get(get_view_mode))
        .route(
            "/api/v1/settings/emby-views",
            get(get_emby_views).post(save_emby_views),
        )
        .route(
            "/api/v1/settings/sync-policy",
            get(get_sync_policy).post(save_sync_policy),
        )
        .route(
            "/api/v1/settings/backup",
            get(get_backup_settings).post(save_backup_settings),
        )
        .route(
            "/api/v1/settings/av-display",
            get(get_av_display).post(save_av_display),
        )
        .route(
            "/api/v1/settings/virtual-media-source",
            get(get_vms).post(save_vms),
        )
        .route(
            "/api/v1/settings/cover-style",
            get(get_cover_style).post(save_cover_style),
        )
        .route(
            "/api/v1/settings/runtime-config",
            get(get_runtime_config).post(save_runtime_config),
        )
        .route("/api/v1/settings/tmdb", post(save_tmdb_settings))
        .route(
            "/api/v1/settings/cover-custom/status",
            get(get_custom_cover_status),
        )
        .route("/api/v1/posters/upgrade-hd", post(start_poster_hd_upgrade))
        .route(
            "/api/v1/posters/upgrade-hd/status",
            get(get_poster_hd_upgrade_status),
        )
        .route("/api/v1/mapping/sublists", get(get_mapping_sublists))
        .route(
            "/api/v1/mapping/sublists/:container_key",
            post(save_mapping_sublist),
        )
        .route("/api/v1/mapping/promote-boxset", post(promote_boxset))
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
pub struct SpaceQuery {
    pub adult_mode: Option<String>,
    pub space: Option<String>,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
struct SyncPolicyBody {
    watch_interval_days: Option<f64>,
    today_watch_interval_hours: Option<i64>,
    sync_interval_hours: Option<i64>,
    event_notify_enabled: Option<bool>,
    on_demand_query_enabled: Option<bool>,
    auto_relogin_enabled: Option<bool>,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
struct ToggleBody {
    enabled: bool,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
struct PromoteBoxsetBody {
    #[serde(alias = "boxset_id")]
    id: String,
    promoted: bool,
    adult_mode: Option<String>,
    space: Option<String>,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
struct SublistSaveBody {
    order: Vec<String>,
    hidden: Vec<String>,
    #[serde(default)]
    display_names: Option<HashMap<String, String>>,
    adult_mode: Option<String>,
    space: Option<String>,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
struct EmbyViewsSaveBody {
    order: Option<Vec<String>>,
    hidden: Option<Vec<String>>,
    midnight_mode: Option<String>,
    granularity: Option<String>,
    display_modes: Option<HashMap<String, String>>,
    promoted_boxsets: Option<Vec<String>>,
    display_names: Option<HashMap<String, String>>,
    adult_mode: Option<String>,
    space: Option<String>,
    reset: bool,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
struct RuntimeConfigBody {
    values: HashMap<String, Value>,
    clear: Vec<String>,
    expected_rev: Option<i64>,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
struct TmdbSettingsBody {
    #[serde(alias = "tmdb_api_key", alias = "key")]
    api_key: String,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
struct CustomCoverStatusQuery {
    scope: Option<String>,
    item_id: Option<String>,
    level: Option<String>,
}

#[derive(Debug, Deserialize, Default)]
#[serde(default)]
struct PosterHdUpgradeQuery {
    space: Option<String>,
    min_width: Option<u32>,
    limit: Option<usize>,
    include_missing: Option<bool>,
}

#[derive(Debug, Clone)]
struct SublistCfg {
    order: Vec<String>,
    hidden: HashSet<String>,
    promoted_visible: HashSet<String>,
    order_manual: bool,
}

#[derive(Debug, Clone)]
struct ModeViewsCfg {
    granularity: String,
    order: Vec<String>,
    hidden: HashSet<String>,
    display_modes: serde_json::Map<String, Value>,
    promoted_boxsets: Vec<String>,
    sublist_settings: HashMap<String, SublistCfg>,
    display_names: serde_json::Map<String, Value>,
    raw_mode_cfg: Value,
}

impl ModeViewsCfg {
    fn dm(&self, key: &str, default_val: &str) -> String {
        self.display_modes
            .get(key)
            .and_then(Value::as_str)
            .unwrap_or(default_val)
            .to_string()
    }
}

#[derive(Debug, Clone, FromRow)]
struct LiteWork {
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
    sub_category: String,
    category_locked: bool,
    category_source: String,
    classification_state: String,
    review_status: String,
    asset_status: String,
    best_quality: String,
    is_favorite: bool,
    is_played: bool,
    playback_position_ticks: i64,
    last_played_at: Option<DateTime<Utc>>,
    personal_rating: Option<f64>,
    rewatch_worthy: bool,
}

impl LiteWork {
    fn is_av(&self) -> bool {
        self.classification_state.eq_ignore_ascii_case("av")
            || self.primary_category.eq_ignore_ascii_case("AV")
    }

    fn is_midnight(&self) -> bool {
        self.classification_state.eq_ignore_ascii_case("midnight")
            || self.primary_category == "午夜剧场"
    }

    fn is_pending(&self) -> bool {
        self.review_status.eq_ignore_ascii_case("pending")
    }

    fn allows_space(&self, scope: SpaceScope) -> bool {
        if self.is_pending() {
            return false;
        }
        match scope {
            SpaceScope::Regular => !self.is_av() && !self.is_midnight(),
            SpaceScope::Midnight => !self.is_av() && self.is_midnight(),
            SpaceScope::Av => self.is_av(),
        }
    }

    fn is_loved_favorite(&self) -> bool {
        if !self.is_favorite {
            return false;
        }
        let intent = self
            .meta_json
            .get("favorite_intent")
            .and_then(Value::as_str)
            .map(|s| s.trim().to_ascii_lowercase())
            .unwrap_or_default();
        intent != "want"
    }

    fn is_want_favorite(&self) -> bool {
        if !self.is_favorite {
            return false;
        }
        let intent = self
            .meta_json
            .get("favorite_intent")
            .and_then(Value::as_str)
            .map(|s| s.trim().to_ascii_lowercase())
            .unwrap_or_default();
        intent == "want"
    }

    fn is_rewatch(&self) -> bool {
        self.rewatch_worthy || self.personal_rating.unwrap_or(0.0) >= 9.0
    }
}

#[derive(Debug, Clone, FromRow)]
struct LiteEp {
    episode_id: Uuid,
    work_id: Uuid,
    season_number: i32,
    episode_number: i32,
    is_played: bool,
    playback_position_ticks: i64,
    meta_json: Value,
}

#[derive(Debug, Clone, FromRow)]
struct ColRow {
    collection_id: Uuid,
    owner_user_id: Option<Uuid>,
    name: String,
}

#[derive(Debug, Clone, FromRow)]
struct SubIntentRow {
    work_id: Option<Uuid>,
    media_type: String,
    status: String,
    detail: Value,
}

#[derive(Debug, Clone, FromRow)]
struct IntakeRow {
    work_id: Uuid,
    intake_kind: String,
    intake_key: String,
}

#[derive(Debug, Clone, FromRow)]
struct AvCountRow {
    version_categories: Value,
    primary_av_category: String,
    av_tags: Value,
    canonical_code: String,
    studio: String,
    creator_group: String,
    has_zh_sub: bool,
}

#[derive(Debug, Clone)]
struct BoxsetEntry {
    id: String,
    name: String,
    child_count: i64,
}

fn mapping_mode_key(scope: SpaceScope) -> &'static str {
    match scope {
        SpaceScope::Av => "av_only",
        SpaceScope::Midnight => "midnight_only",
        SpaceScope::Regular => "living_room",
    }
}

fn personal_state_key_for(user: &CurrentUser, base: &str) -> String {
    if user.role.eq_ignore_ascii_case("super_admin") {
        base.to_string()
    } else if let Some(uid) = user.user_id {
        format!("{base}:{uid}")
    } else {
        format!("{base}:anonymous")
    }
}

fn is_super_user(user: &CurrentUser) -> bool {
    user.role.eq_ignore_ascii_case("super_admin")
}

fn default_display_modes_map() -> serde_json::Map<String, Value> {
    let mut m = serde_json::Map::new();
    for (k, v) in [
        ("追看", "boxsets"),
        ("我的", "boxsets"),
        ("订阅中心", "boxsets"),
        ("自定义片单", "boxsets"),
        ("午夜剧场", "boxsets"),
        ("外语电影", "flat"),
        ("华语电影", "flat"),
        ("电影", "boxsets"),
        ("电视剧", "boxsets"),
        ("动漫", "flat"),
        ("综艺", "flat"),
        ("纪录片", "flat"),
        ("演唱会", "flat"),
    ] {
        m.insert(k.to_string(), json!(v));
    }
    m
}

fn mapping_display_name(
    display_names: &serde_json::Map<String, Value>,
    key: &str,
    original: &str,
) -> String {
    display_names
        .get(key)
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(ToOwned::to_owned)
        .unwrap_or_else(|| {
            if key == "自定义片单" {
                "我的片单".to_string()
            } else {
                original.to_string()
            }
        })
}

fn work_fine_view_name(primary_category: &str, media_type: &str) -> &'static str {
    match primary_category.trim() {
        "午夜剧场" => "午夜剧场",
        "华语电影" => "华语电影",
        "动画电影" => "动画电影",
        "国产剧" => "国产剧",
        "日韩剧" => "日韩剧",
        "国漫" => "国漫",
        "综艺" => "综艺",
        "纪录片" => "纪录片",
        "演唱会" => "演唱会",
        "儿童片" => {
            if media_type.eq_ignore_ascii_case("movie") {
                "动画电影"
            } else {
                "日漫"
            }
        }
        "欧美电影" | "日韩电影" | "其他电影" => "外语电影",
        "欧美剧" | "其他剧集" => "欧美剧",
        "日漫" | "欧美动漫" => "日漫",
        _ => {
            if media_type.eq_ignore_ascii_case("movie") {
                "外语电影"
            } else {
                "欧美剧"
            }
        }
    }
}

fn fine_view_id(name: &str) -> String {
    if name == "午夜剧场" {
        return MIDNIGHT_CAT_ID.to_string();
    }
    for &(k, n, _) in FINE_VIEWS {
        if n == name {
            return format!("{FINE_VIEW_PREFIX}{k}");
        }
    }
    format!("{FINE_VIEW_PREFIX}{name}")
}

fn top_group_id(name: &str) -> String {
    if name == "午夜剧场" {
        return MIDNIGHT_CAT_ID.to_string();
    }
    let idx = PRIMARY_TOP_GROUPS
        .iter()
        .position(|g| *g == name)
        .unwrap_or(0);
    format!("{TOP_GROUP_PREFIX}{idx:02}")
}

fn top_group_from_id(pid: &str) -> Option<&'static str> {
    if pid.starts_with(TOP_REGION_PREFIX) {
        return None;
    }
    let rest = pid.strip_prefix(TOP_GROUP_PREFIX)?;
    let idx: usize = rest.parse().ok()?;
    PRIMARY_TOP_GROUPS.get(idx).copied()
}

fn top_region_id(group: &str, bucket: &str) -> String {
    let idx = PRIMARY_TOP_GROUPS
        .iter()
        .position(|g| *g == group)
        .unwrap_or(0);
    format!("{TOP_REGION_PREFIX}{idx}_{bucket}")
}

fn migrate_midnight_region_order(order: Vec<String>) -> Vec<String> {
    let mut region_ids: HashSet<&str> = MIDNIGHT_REGION_ORDER.iter().copied().collect();
    for leg in MIDNIGHT_LEGACY_REGION_ORDERS {
        for x in *leg {
            region_ids.insert(*x);
        }
    }
    let legacy_seq: Vec<&str> = order
        .iter()
        .map(String::as_str)
        .filter(|s| region_ids.contains(*s))
        .collect();
    if !MIDNIGHT_LEGACY_REGION_ORDERS
        .iter()
        .any(|leg| *leg == legacy_seq.as_slice())
    {
        return order;
    }
    let mut rep = MIDNIGHT_REGION_ORDER.iter().copied();
    let mut out = Vec::with_capacity(order.len() + 2);
    for item in order {
        if region_ids.contains(item.as_str()) {
            if let Some(r) = rep.next() {
                out.push(r.to_string());
            }
        } else {
            out.push(item);
        }
    }
    for r in rep {
        out.push(r.to_string());
    }
    out
}

fn extract_mode_cfg_value(stored: &Value, mode_key: &str) -> Value {
    stored
        .get("mode_mappings")
        .and_then(|m| m.get(mode_key))
        .filter(|v| v.is_object())
        .or_else(|| {
            stored
                .get("modes")
                .and_then(|m| m.get(mode_key))
                .filter(|v| v.is_object())
        })
        .or_else(|| {
            stored
                .get("mode_settings")
                .and_then(|m| m.get(mode_key))
                .filter(|v| v.is_object())
        })
        .cloned()
        .unwrap_or_else(|| stored.clone())
}

fn parse_mode_views_cfg(stored: &Value, scope: SpaceScope) -> ModeViewsCfg {
    let mode_key = mapping_mode_key(scope);
    let mode_cfg = extract_mode_cfg_value(stored, mode_key);
    let granularity = mode_cfg
        .get("granularity")
        .or_else(|| stored.get("granularity"))
        .and_then(Value::as_str)
        .filter(|s| matches!(*s, "fine" | "coarse"))
        .unwrap_or("fine")
        .to_string();
    let mut order: Vec<String> = mode_cfg
        .get("order")
        .or_else(|| mode_cfg.get("view_order"))
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(Value::as_str)
                .map(|s| s.trim().to_string())
                .filter(|s| !s.is_empty())
                .collect()
        })
        .unwrap_or_default();
    let mut hidden_vec: Vec<String> = mode_cfg
        .get("hidden")
        .or_else(|| mode_cfg.get("hidden_views"))
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(Value::as_str)
                .map(|s| s.trim().to_string())
                .filter(|s| !s.is_empty())
                .collect()
        })
        .unwrap_or_default();
    let mut promoted_boxsets = Vec::new();
    let mut seen_p = HashSet::new();
    if let Some(arr) = mode_cfg.get("promoted_boxsets").and_then(Value::as_array) {
        for x in arr {
            if let Some(s) = x.as_str().map(str::trim).filter(|s| !s.is_empty()) {
                if seen_p.insert(s.to_string()) {
                    promoted_boxsets.push(s.to_string());
                }
            }
        }
    }
    let mut display_modes = default_display_modes_map();
    if let Some(dm) = mode_cfg.get("display_modes").and_then(Value::as_object) {
        for (k, v) in dm {
            let ks = k.trim();
            if let Some(vs) = v.as_str().map(|s| s.trim().to_ascii_lowercase()) {
                let allowed_key = display_modes.contains_key(ks)
                    || AV_CATEGORY_TREE.iter().any(|(g, _)| *g == ks);
                if allowed_key && matches!(vs.as_str(), "flat" | "boxsets") {
                    display_modes.insert(ks.to_string(), json!(vs));
                }
            }
        }
    }
    let display_names = mode_cfg
        .get("display_names")
        .and_then(Value::as_object)
        .cloned()
        .unwrap_or_default();
    let mut sublist_settings = HashMap::new();
    if let Some(ss) = mode_cfg.get("sublist_settings").and_then(Value::as_object) {
        for (k, val) in ss {
            if let Some(o) = val.as_object() {
                let mut s_order: Vec<String> = Vec::new();
                let mut seen_o = HashSet::new();
                if let Some(arr) = o.get("order").and_then(Value::as_array) {
                    for x in arr {
                        if let Some(s) = x.as_str().map(str::trim).filter(|s| !s.is_empty()) {
                            if seen_o.insert(s.to_string()) {
                                s_order.push(s.to_string());
                            }
                        }
                    }
                }
                if k == "midnight" {
                    s_order = migrate_midnight_region_order(s_order);
                }
                let s_hidden: HashSet<String> = o
                    .get("hidden")
                    .and_then(Value::as_array)
                    .map(|arr| {
                        arr.iter()
                            .filter_map(Value::as_str)
                            .map(|s| s.trim().to_string())
                            .filter(|s| !s.is_empty())
                            .collect()
                    })
                    .unwrap_or_default();
                let s_pv: HashSet<String> = o
                    .get("promoted_visible")
                    .and_then(Value::as_array)
                    .map(|arr| {
                        arr.iter()
                            .filter_map(Value::as_str)
                            .map(|s| s.trim().to_string())
                            .filter(|s| !s.is_empty())
                            .collect()
                    })
                    .unwrap_or_default();
                let order_manual = o
                    .get("order_manual")
                    .and_then(Value::as_bool)
                    .unwrap_or(false);
                sublist_settings.insert(
                    k.clone(),
                    SublistCfg {
                        order: s_order,
                        hidden: s_hidden,
                        promoted_visible: s_pv,
                        order_manual,
                    },
                );
            }
        }
    }

    if granularity == "fine"
        && !order.is_empty()
        && !order.iter().any(|s| s == "华语电影")
        && order.iter().any(|s| matches!(s.as_str(), "电影" | "电视剧" | "动漫"))
    {
        let mut expanded = Vec::new();
        for item in order {
            let repl: &[&str] = match item.as_str() {
                "电影" => &["华语电影", "外语电影", "动画电影"],
                "电视剧" => &["国产剧", "日韩剧", "欧美剧"],
                "动漫" => &["国漫", "日漫"],
                _ => &[],
            };
            if repl.is_empty() {
                if !expanded.contains(&item) {
                    expanded.push(item);
                }
            } else {
                for r in repl {
                    let rs = (*r).to_string();
                    if !expanded.contains(&rs) {
                        expanded.push(rs);
                    }
                }
            }
        }
        order = expanded;
    } else if granularity == "coarse" && !order.is_empty() && !order.iter().any(|s| s == "电影") {
        let mut folded = Vec::new();
        for item in order {
            let mapped = match item.as_str() {
                "华语电影" | "外语电影" | "动画电影" | "欧美电影" | "日韩电影" | "其他电影" => "电影",
                "国产剧" | "日韩剧" | "欧美剧" | "其他剧集" | "电视剧与娱乐" => "电视剧",
                "国漫" | "日漫" | "欧美动漫" => "动漫",
                other => other,
            };
            let ms = mapped.to_string();
            if !folded.contains(&ms) {
                folded.push(ms);
            }
        }
        for grp in ["电影", "电视剧", "动漫", "综艺", "纪录片", "演唱会"] {
            if !folded.iter().any(|s| s == grp) && !hidden_vec.iter().any(|s| s == grp) {
                if let Some(pos) = folded.iter().position(|s| s == "午夜剧场") {
                    folded.insert(pos, grp.to_string());
                } else {
                    folded.push(grp.to_string());
                }
            }
        }
        order = folded;
    }
    if !order.is_empty() && promoted_boxsets.is_empty() {
        let mut folded_order = Vec::new();
        for item in order {
            let mapped = match item.as_str() {
                "待观看" | "观看中" | "观看历史" => "追看",
                "我的收藏" | "百看不厌" | "评分中心" => "我的",
                "今日更新" | "播出日历" => "订阅中心",
                "我的片单" => "自定义片单",
                other => other,
            };
            let ms = mapped.to_string();
            if !folded_order.contains(&ms) {
                folded_order.push(ms);
            }
        }
        order = folded_order;
    }
    let hidden: HashSet<String> = hidden_vec
        .drain(..)
        .map(|h| {
            if h == "我的片单" {
                "自定义片单".to_string()
            } else {
                h
            }
        })
        .collect();

    ModeViewsCfg {
        granularity,
        order,
        hidden,
        display_modes,
        promoted_boxsets,
        sublist_settings,
        display_names,
        raw_mode_cfg: mode_cfg,
    }
}

fn contains_hangul(s: &str) -> bool {
    s.chars()
        .any(|c| ('\u{ac00}'..='\u{d7af}').contains(&c) || ('\u{1100}'..='\u{11ff}').contains(&c))
}

fn contains_kana(s: &str) -> bool {
    s.chars().any(|c| ('\u{3040}'..='\u{30ff}').contains(&c))
}

fn count_cjk(s: &str) -> usize {
    s.chars()
        .filter(|c| ('\u{4e00}'..='\u{9fff}').contains(c))
        .count()
}

fn contains_latin(s: &str) -> bool {
    s.chars().any(|c| c.is_ascii_alphabetic())
}

fn has_any(text: &str, pats: &[&str]) -> bool {
    pats.iter().any(|p| text.contains(p))
}

fn origin_region_code(countries: &HashSet<String>, midnight: bool) -> &'static str {
    if countries.is_empty() {
        return "other";
    }
    let has_set = |list: &[&str]| list.iter().any(|c| countries.contains(*c));
    if has_set(HKTW_REGIONS) {
        return "hktw";
    }
    if has_set(MAINLAND_CN) {
        return "cn";
    }
    if midnight && has_set(KR_REGIONS) {
        return "kr";
    }
    if has_set(JP_REGIONS) {
        return "jp";
    }
    if has_set(KR_REGIONS) {
        return "kr";
    }
    if has_set(SEA_REGIONS) {
        return "sea";
    }
    if has_set(WESTERN_REGIONS) {
        return "western";
    }
    "other"
}

fn explicit_overview_region(overview: &str) -> Option<&'static str> {
    if has_any(
        overview,
        &[
            "中国大陆出品",
            "中国大陆制作",
            "中国大陆制片",
            "大陆出品",
            "大陆制作",
            "大陆制片",
            "国产电影",
            "国产电视剧",
            "国产片",
        ],
    ) {
        return Some("cn");
    }
    if has_any(
        overview,
        &[
            "香港电影工作者总会",
            "香港出品",
            "香港制作",
            "香港制片",
            "台湾出品",
            "台湾制作",
            "台湾制片",
            "港产电影",
            "港产电视剧",
            "港产片",
            "台产电影",
            "台产电视剧",
            "台产片",
        ],
    ) {
        return Some("hktw");
    }
    if has_any(
        overview,
        &["日本出品", "日本制作", "日本制片", "日产电影", "日产电视剧", "日产片"],
    ) {
        return Some("jp");
    }
    if has_any(
        overview,
        &["韩国出品", "韩国制作", "韩国制片", "韩产电影", "韩产电视剧", "韩产片"],
    ) {
        return Some("kr");
    }
    for prefix in ["菲律宾", "泰国", "越南", "印度尼西亚", "印尼", "马来西亚", "新加坡"] {
        for suffix in ["出品", "制作", "制片"] {
            if overview.contains(&format!("{prefix}{suffix}")) {
                return Some("sea");
            }
        }
    }
    for prefix in ["美国", "英国", "法国", "德国", "意大利", "西班牙", "加拿大", "澳大利亚"] {
        for suffix in ["出品", "制作", "制片"] {
            if overview.contains(&format!("{prefix}{suffix}")) {
                return Some("western");
            }
        }
    }
    None
}

fn matches_mainland_theme(overview: &str) -> bool {
    if has_any(overview, &["中国大陆禁映", "大陆禁映", "内地禁映"]) {
        return true;
    }
    for k in ["文革", "文化大革命"] {
        if let Some(idx) = overview.find(k) {
            let tail: String = overview[idx + k.len()..].chars().take(40).collect();
            if tail.contains("知青") || tail.contains("上山下乡") {
                return true;
            }
        }
    }
    if let Some(idx) = overview.find("知青") {
        let tail: String = overview[idx + "知青".len()..].chars().take(40).collect();
        if tail.contains("上山下乡") {
            return true;
        }
    }
    false
}

fn work_region_code_lite(w: &LiteWork, midnight: bool) -> &'static str {
    let manual_sub = w.sub_category.trim();
    if !manual_sub.is_empty() && w.category_locked && w.category_source == "manual" {
        match manual_sub {
            "大陆" => return "cn",
            "港台" => return "hktw",
            "欧美" => return "western",
            "韩国" => return "kr",
            "日本" => return "jp",
            "东南亚" => return "sea",
            "其他" => return "other",
            _ => {}
        }
    }
    let mut c_set = HashSet::new();
    if let Some(arr) = w.origin_country.as_array() {
        for v in arr {
            if let Some(s) = v.as_str() {
                let u = s.trim().to_ascii_uppercase();
                if !u.is_empty() {
                    c_set.insert(u);
                }
            }
        }
    }
    let origin_code = origin_region_code(&c_set, midnight);
    if w.tmdb_id.trim() == "33194" || w.imdb_id.trim() == "tt0115005" {
        return "cn";
    }
    if matches!(origin_code, "western" | "sea" | "other") {
        if let Some(code) = explicit_overview_region(&w.overview) {
            if code != origin_code {
                return code;
            }
        }
        if count_cjk(&w.original_title) >= 2 && matches_mainland_theme(&w.overview) {
            return "cn";
        }
        if contains_hangul(&w.original_title) {
            return "kr";
        }
        if contains_kana(&w.original_title) {
            return "jp";
        }
    }
    if matches!(origin_code, "cn" | "hktw" | "jp" | "kr") {
        let has_us_uk = [
            "US",
            "USA",
            "UNITED STATES",
            "UNITED STATES OF AMERICA",
            "GB",
            "UK",
            "UNITED KINGDOM",
        ]
        .iter()
        .any(|c| c_set.contains(*c));
        if has_us_uk
            && !w.original_title.trim().is_empty()
            && contains_latin(&w.original_title)
            && count_cjk(&w.original_title) == 0
            && !contains_hangul(&w.original_title)
            && !contains_kana(&w.original_title)
        {
            return "western";
        }
    }
    origin_code
}

fn region_label(code: &str) -> &'static str {
    match code {
        "cn" => "大陆",
        "hktw" => "港台",
        "western" => "欧美",
        "kr" => "韩国",
        "jp" => "日本",
        "sea" => "东南亚",
        _ => "其他",
    }
}

fn midnight_quality_tier(w: &LiteWork, curated: &HashSet<Uuid>) -> &'static str {
    if let Some(m) = w
        .meta_json
        .get("midnight_tier")
        .and_then(Value::as_str)
        .map(|s| s.trim().to_ascii_lowercase())
    {
        if m == "art" {
            return "art";
        }
        if m == "adult" {
            return "adult";
        }
    }
    if curated.contains(&w.work_id) {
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
        .and_then(|v| v.as_i64().or_else(|| v.as_f64().map(|f| f as i64)))
        .unwrap_or(0);
    if rating >= 6.8 && votes >= 100 {
        return "art";
    }
    "adult"
}

fn av_aliases_for(leaf: &str) -> &'static [&'static str] {
    match leaf {
        "日本有码" | "有码" => &["日本有码", "有码"],
        "院线三级" | "AV院线三级" => &["院线三级", "AV院线三级"],
        "国产传媒" | "国产" => &["国产传媒", "国产"],
        "成人短剧" | "AI短剧" => &["成人短剧", "AI短剧", "AI 短剧", "微短剧"],
        "探花约拍" | "探花素人" => &["探花约拍", "探花素人"],
        "私拍自拍" | "私拍合集" => &["私拍自拍", "私拍合集"],
        "欧美成人" | "欧美" => &["欧美成人", "欧美", "欧美厂牌", "欧美素人"],
        "欧美厂牌" => &["欧美厂牌", "欧美"],
        "里番动漫" | "里番" => &["里番动漫", "里番", "2D 里番", "3D 动漫"],
        "2D 里番" => &["2D 里番", "里番"],
        "R18综艺" => &["R18综艺", "R18 综艺"],
        _ => &[],
    }
}

fn av_ctx_matches_leaf(
    cats: &HashSet<String>,
    tags: &HashSet<String>,
    code_up: &str,
    studio_low: &str,
    group_low: &str,
    primary_cat: &str,
    has_zh_sub: bool,
    leaf: &str,
    hide_censored_after_cracked: bool,
) -> bool {
    if leaf == "中文字幕" {
        return has_zh_sub;
    }
    if leaf == "有码" {
        if hide_censored_after_cracked
            && (cats.contains("无码破解")
                || cats.contains("无码流出")
                || tags.contains("无码破解")
                || tags.contains("无码流出"))
        {
            return false;
        }
        if NON_JP_COMMERCIAL_PRIMARY.contains(&primary_cat) {
            return false;
        }
        return cats.contains("有码") || tags.contains("有码");
    }
    if matches!(leaf, "无码流出" | "无码破解") {
        if NON_JP_COMMERCIAL_PRIMARY.contains(&primary_cat) {
            return false;
        }
        let aliases = av_aliases_for(leaf);
        if aliases.is_empty() {
            return cats.contains(leaf) || tags.contains(leaf);
        }
        return aliases.iter().any(|a| cats.contains(*a) || tags.contains(*a));
    }
    if leaf == "日系素人" {
        if cats.contains("日系素人") || tags.contains("日系素人") {
            return true;
        }
        return JP_AMATEUR_PREFIXES
            .iter()
            .any(|p| code_up.starts_with(&format!("{p}-")));
    }
    if leaf == "韩国 BJ" {
        return cats.contains("韩国 BJ")
            || tags.contains("韩国 BJ")
            || ["bj", "afreeca", "pandatv", "韩国主播"]
                .iter()
                .any(|k| studio_low.contains(k) || group_low.contains(k));
    }
    if leaf == "欧美主播" {
        return cats.contains("欧美主播")
            || tags.contains("欧美主播")
            || ["chaturbate", "stripchat", "cam4", "myfreecams", "欧美主播"]
                .iter()
                .any(|k| studio_low.contains(k) || group_low.contains(k));
    }
    if leaf == "中文主播" {
        return cats.contains("中文主播")
            || tags.contains("中文主播")
            || ["主播", "大秀", "直播"]
                .iter()
                .any(|k| studio_low.contains(k) || group_low.contains(k));
    }
    let aliases = av_aliases_for(leaf);
    if aliases.is_empty() {
        cats.contains(leaf) || tags.contains(leaf)
    } else {
        aliases.iter().any(|a| cats.contains(*a) || tags.contains(*a))
    }
}

fn extract_series_name_from_tags(av_tags: &Value, primary_cat: &str) -> String {
    if !AV_VSER_FOLD_CATS.contains(&primary_cat.trim()) {
        return String::new();
    }
    if let Some(arr) = av_tags.as_array() {
        for v in arr {
            if let Some(s) = v.as_str().map(str::trim) {
                if let Some(nm) = s.strip_prefix("系列:").map(str::trim) {
                    if !nm.is_empty()
                        && !AV_SERIES_IGNORE_STORE.contains(&nm)
                        && nm.chars().count() <= 24
                    {
                        return nm.to_string();
                    }
                }
            }
        }
    }
    String::new()
}

async fn count_av_categories_folded(
    pool: &sqlx::PgPool,
    hide_censored_after_cracked: bool,
) -> HashMap<String, i64> {
    let rows: Vec<AvCountRow> = sqlx::query_as(
        "SELECT COALESCE(am.version_categories, '[]'::jsonb) AS version_categories, \
                COALESCE(am.primary_av_category, '') AS primary_av_category, \
                COALESCE(am.av_tags, '[]'::jsonb) AS av_tags, \
                COALESCE(am.canonical_code, '') AS canonical_code, \
                COALESCE(am.studio, '') AS studio, \
                COALESCE(am.creator_group, '') AS creator_group, \
                COALESCE(am.has_zh_sub, FALSE) AS has_zh_sub \
         FROM av_work_meta am \
         JOIN works w ON w.work_id = am.work_id \
         WHERE w.classification_state = 'av' \
           AND w.merged_into_work_id IS NULL \
           AND COALESCE(w.review_status, 'confirmed') <> 'pending' \
           AND NOT EXISTS (SELECT 1 FROM tombstones t WHERE t.work_id = w.work_id AND t.active = TRUE)",
    )
    .fetch_all(pool)
    .await
    .unwrap_or_default();

    let mut group_children: HashMap<&str, &[&str]> = HashMap::new();
    let mut leaves: HashSet<&str> = HashSet::new();
    let mut all_names: Vec<&str> = Vec::new();
    let mut seen_names: HashSet<&str> = HashSet::new();
    let mut push_name = |n: &'static str| {
        if seen_names.insert(n) {
            all_names.push(n);
        }
    };
    for &(g, kids) in AV_CATEGORY_TREE {
        group_children.insert(g, kids);
        push_name(g);
        for &k in kids {
            push_name(k);
            if k != "中文字幕" {
                leaves.insert(k);
            }
        }
    }
    for &n in AV_VIRTUAL_LIBRARIES {
        push_name(n);
        if !group_children.contains_key(n) {
            leaves.insert(n);
        }
    }

    let mut counts: HashMap<String, i64> = all_names
        .iter()
        .map(|n| ((*n).to_string(), 0i64))
        .collect();
    counts.insert("日系 AV|zh".to_string(), 0);
    let mut seen_series: HashMap<String, HashSet<String>> = HashMap::new();
    let mut bump = |bucket: &str, sname: &str| {
        if !sname.is_empty() {
            let sb = seen_series.entry(bucket.to_string()).or_default();
            if !sb.insert(sname.to_string()) {
                return;
            }
        }
        *counts.entry(bucket.to_string()).or_insert(0) += 1;
    };

    for row in rows {
        let mut cats = HashSet::new();
        if let Some(arr) = row.version_categories.as_array() {
            for v in arr {
                if let Some(s) = v.as_str() {
                    if !s.is_empty() {
                        cats.insert(s.to_string());
                    }
                }
            }
        }
        if !row.primary_av_category.is_empty() {
            cats.insert(row.primary_av_category.clone());
        }
        let mut tags = HashSet::new();
        if let Some(arr) = row.av_tags.as_array() {
            for v in arr {
                if let Some(s) = v.as_str() {
                    if !s.is_empty() {
                        tags.insert(s.to_string());
                    }
                }
            }
        }
        let code_up = row.canonical_code.to_ascii_uppercase();
        let studio_low = row.studio.to_ascii_lowercase();
        let group_low = row.creator_group.to_ascii_lowercase();
        let pcat = row.primary_av_category.as_str();
        let has_zh = row.has_zh_sub;
        let mut matched: HashSet<&str> = HashSet::new();
        for &leaf in &leaves {
            if av_ctx_matches_leaf(
                &cats,
                &tags,
                &code_up,
                &studio_low,
                &group_low,
                pcat,
                has_zh,
                leaf,
                hide_censored_after_cracked,
            ) {
                matched.insert(leaf);
            }
        }
        let sname = extract_series_name_from_tags(&row.av_tags, pcat);
        for &name in &all_names {
            if let Some(kids) = group_children.get(name) {
                if kids.iter().any(|&k| k != "中文字幕" && matched.contains(k)) {
                    bump(name, &sname);
                }
            } else if matched.contains(name) {
                bump(name, &sname);
            }
        }
        if has_zh {
            if let Some(kids) = group_children.get("日系 AV") {
                if kids.iter().any(|&k| {
                    k != "中文字幕"
                        && av_ctx_matches_leaf(
                            &cats,
                            &tags,
                            &code_up,
                            &studio_low,
                            &group_low,
                            pcat,
                            has_zh,
                            k,
                            hide_censored_after_cracked,
                        )
                }) {
                    bump("日系 AV|zh", &sname);
                }
            }
        }
    }
    counts
}

async fn load_av_sub_work_ids(pool: &sqlx::PgPool) -> Vec<Uuid> {
    let cache = get_state(pool, "avdb_subscriptions_cache")
        .await
        .ok()
        .flatten();
    let codes: Vec<String> = cache
        .as_ref()
        .and_then(|v| v.get("items"))
        .and_then(Value::as_array)
        .map(|arr| {
            let mut set = HashSet::new();
            for it in arr {
                if let Some(num) = it.get("number").and_then(Value::as_str) {
                    let up = num.trim().to_ascii_uppercase();
                    if !up.is_empty() {
                        set.insert(up);
                    }
                }
            }
            set.into_iter().collect()
        })
        .unwrap_or_default();
    if codes.is_empty() {
        return Vec::new();
    }
    let rows: Vec<(Uuid,)> = sqlx::query_as(
        "SELECT w.work_id \
         FROM works w \
         JOIN av_work_meta am ON am.work_id = w.work_id \
         WHERE w.merged_into_work_id IS NULL \
           AND COALESCE(w.review_status, 'confirmed') <> 'pending' \
           AND (w.classification_state = 'av' OR w.primary_category = 'AV') \
           AND am.is_playable = TRUE \
           AND UPPER(am.canonical_code) = ANY($1) \
           AND NOT EXISTS (SELECT 1 FROM tombstones t WHERE t.work_id = w.work_id AND t.active = TRUE) \
         ORDER BY w.created_at DESC, w.work_id DESC",
    )
    .bind(&codes)
    .fetch_all(pool)
    .await
    .unwrap_or_default();
    let mut seen = HashSet::new();
    let mut out = Vec::new();
    for (wid,) in rows {
        if seen.insert(wid) {
            out.push(wid);
        }
    }
    out
}

fn subscription_scope(detail: &Value, category: &str) -> &'static str {
    let s = detail
        .get("vl_scope")
        .and_then(Value::as_str)
        .map(|x| x.trim().to_ascii_lowercase())
        .unwrap_or_default();
    if s == "midnight" {
        return "midnight";
    }
    if s == "regular" {
        return "regular";
    }
    let am = detail
        .get("vl_adult_mode")
        .and_then(Value::as_str)
        .map(|x| x.trim().to_ascii_lowercase())
        .unwrap_or_default();
    if matches!(am.as_str(), "only" | "midnight") {
        return "midnight";
    }
    if matches!(am.as_str(), "exclude" | "regular") {
        return "regular";
    }
    if category == "午夜剧场" {
        "midnight"
    } else {
        "regular"
    }
}

fn is_midnight_collection_name(name: &str) -> bool {
    name.starts_with(EROTIC_COLLECTION_PREFIX) || name.contains("午夜") || name.contains("情欲")
}

fn is_midnight_collection(col_id_hex: &str, name: &str, assignments: &HashMap<String, String>) -> bool {
    let box_id = format!("{COL_PREFIX}{col_id_hex}");
    assignments.get(&box_id).map(String::as_str) == Some("midnight")
        || is_midnight_collection_name(name)
}

fn promoted_in_midnight(parent: Option<&str>) -> bool {
    parent
        .map(|p| PROMOTED_MIDNIGHT_PARENTS.contains(&p))
        .unwrap_or(false)
}

fn promoted_disp_name(parent: &str, name: &str, seen: &HashSet<String>) -> (String, String) {
    let old_name = if matches!(parent, "" | "自定义片单" | "我的片单") {
        name.to_string()
    } else {
        format!("{parent} · {name}")
    };
    if !seen.contains(name) {
        (name.to_string(), old_name)
    } else {
        (old_name.clone(), old_name)
    }
}

fn mapping_order_rank(
    candidates: &[&str],
    parent: Option<&str>,
    order_rank: &HashMap<String, usize>,
) -> f64 {
    let mut best: Option<usize> = None;
    for c in candidates {
        if !c.is_empty() {
            if let Some(&r) = order_rank.get(*c) {
                best = Some(match best {
                    Some(b) => b.min(r),
                    None => r,
                });
            }
        }
    }
    if let Some(b) = best {
        return b as f64;
    }
    if let Some(p) = parent {
        if let Some(&r) = order_rank.get(p) {
            return r as f64 + 0.5;
        }
    }
    9999.0
}

fn midnight_selection_rank(name: &str) -> Option<usize> {
    for (p, r) in [
        ("大陆", 0),
        ("港台", 1),
        ("香港", 1),
        ("台湾", 2),
        ("韩国", 3),
        ("日本", 4),
        ("欧美", 5),
        ("东南亚", 6),
        ("其他", 7),
    ] {
        if let Some(rest) = name.strip_prefix(p) {
            if rest.starts_with("精选") || rest.starts_with("午夜精选") {
                return Some(r);
            }
        }
    }
    None
}

fn midnight_default_sort(mut items: Vec<BoxsetEntry>) -> Vec<BoxsetEntry> {
    let recent_id = format!("{MID_TIER_PREFIX}recent");
    let mut keyed: Vec<((u8, usize, usize), BoxsetEntry)> = items
        .drain(..)
        .enumerate()
        .map(|(idx, it)| {
            let k = if it.id == recent_id {
                (0u8, 0usize, idx)
            } else if it.id.starts_with(MID_REGION_PREFIX) {
                (1u8, 0usize, idx)
            } else if let Some(sr) = midnight_selection_rank(&it.name) {
                (3u8, sr, idx)
            } else {
                (2u8, 0usize, idx)
            };
            (k, it)
        })
        .collect();
    keyed.sort_by_key(|(k, _)| *k);
    keyed.into_iter().map(|(_, it)| it).collect()
}

fn is_legacy_midnight_default_order(order: &[String], items: &[BoxsetEntry]) -> bool {
    let by_id: HashMap<&str, &BoxsetEntry> = items.iter().map(|it| (it.id.as_str(), it)).collect();
    let mut seq: Vec<&str> = order
        .iter()
        .map(String::as_str)
        .filter(|x| by_id.contains_key(*x))
        .collect();
    let recent_id = format!("{MID_TIER_PREFIX}recent");
    if seq.first().copied() == Some(recent_id.as_str()) {
        seq.remove(0);
    }
    let art_id = format!("{MID_TIER_PREFIX}art");
    let adult_id = format!("{MID_TIER_PREFIX}adult");
    if seq.len() < 10 || seq[0] != art_id.as_str() || seq[1] != adult_id.as_str() {
        return false;
    }
    let region_ids: Vec<String> = MIDNIGHT_SUBCATEGORIES
        .iter()
        .map(|(_, slug)| format!("{MID_REGION_PREFIX}{slug}"))
        .collect();
    let region_refs: Vec<&str> = region_ids.iter().map(String::as_str).collect();
    if seq.len() == 10 && &seq[3..] == region_refs.as_slice() {
        return by_id
            .get(seq[2])
            .map(|it| it.name.starts_with(EROTIC_COLLECTION_PREFIX))
            .unwrap_or(false);
    }
    if &seq[2..9] != region_refs.as_slice() {
        return false;
    }
    let rest = &seq[9..];
    if rest.len() < 2 {
        return false;
    }
    let all_sel = rest[..rest.len() - 1]
        .iter()
        .all(|id| by_id.get(*id).and_then(|it| midnight_selection_rank(&it.name)).is_some());
    let last_erotic = by_id
        .get(rest[rest.len() - 1])
        .map(|it| it.name.starts_with(EROTIC_COLLECTION_PREFIX))
        .unwrap_or(false);
    all_sel && last_erotic
}

fn apply_sublist_prefs(mut items: Vec<BoxsetEntry>, order_list: &[String]) -> Vec<BoxsetEntry> {
    if !order_list.is_empty() {
        let order_idx: HashMap<&str, usize> = order_list
            .iter()
            .enumerate()
            .map(|(i, s)| (s.as_str(), i))
            .collect();
        if items.iter().any(|it| order_idx.contains_key(it.id.as_str())) {
            items.sort_by_key(|it| order_idx.get(it.id.as_str()).copied().unwrap_or(999_999));
        }
    }
    items
}

fn parent_main_name(parent_id: &str) -> &str {
    if parent_id == TRACK_ROOT_ID {
        "追看"
    } else if parent_id == MINE_ROOT_ID {
        "我的"
    } else if parent_id == COL_ROOT_ID {
        "自定义片单"
    } else if parent_id == FAV_ROOT_ID {
        "我的收藏"
    } else if parent_id == SUB_ROOT_ID {
        "订阅中心"
    } else if parent_id == CAL_ROOT_ID {
        "播出日历"
    } else if parent_id == MIDNIGHT_CAT_ID {
        "午夜剧场"
    } else if parent_id == fine_view_id("华语电影") {
        "华语电影"
    } else if parent_id == fine_view_id("外语电影") {
        "外语电影"
    } else {
        top_group_from_id(parent_id).unwrap_or("")
    }
}

fn promoted_parent_displayed(parent_id: &str, vcfg: &ModeViewsCfg, scope: SpaceScope) -> bool {
    let name = parent_main_name(parent_id);
    if name.is_empty() || vcfg.hidden.contains(name) {
        return false;
    }
    if scope == SpaceScope::Regular && name == "午夜剧场" {
        return false;
    }
    if scope == SpaceScope::Midnight && !matches!(name, "追看" | "我的" | "订阅中心" | "午夜剧场") {
        return false;
    }
    if parent_id == CAL_ROOT_ID {
        return vcfg.promoted_boxsets.iter().any(|x| x == CAL_ROOT_ID)
            || promoted_parent_displayed(SUB_ROOT_ID, vcfg, scope);
    }
    if parent_id == FAV_ROOT_ID {
        return promoted_parent_displayed(MINE_ROOT_ID, vcfg, scope);
    }
    true
}

fn container_key_for_parent(parent_id: &str) -> &str {
    if parent_id == TRACK_ROOT_ID {
        return "track";
    }
    if parent_id == MINE_ROOT_ID {
        return "mine";
    }
    if parent_id == COL_ROOT_ID {
        return "my";
    }
    if parent_id == FAV_ROOT_ID {
        return "favorites";
    }
    if parent_id == MIDNIGHT_CAT_ID {
        return "midnight";
    }
    if parent_id == SUB_ROOT_ID {
        return "subs";
    }
    if parent_id == CAL_ROOT_ID {
        return "calendar";
    }
    if parent_id == fine_view_id("外语电影") {
        return "foreign_movies";
    }
    if parent_id == fine_view_id("华语电影") {
        return "chinese_movies";
    }
    if let Some(tg) = top_group_from_id(parent_id) {
        for &(g, k) in TOP_GROUP_CONTAINER_KEYS {
            if g == tg {
                return k;
            }
        }
    }
    ""
}

fn parent_id_for_container_key(ckey: &str) -> Option<String> {
    match ckey {
        "track" => Some(TRACK_ROOT_ID.to_string()),
        "mine" => Some(MINE_ROOT_ID.to_string()),
        "my" => Some(COL_ROOT_ID.to_string()),
        "favorites" => Some(FAV_ROOT_ID.to_string()),
        "midnight" => Some(MIDNIGHT_CAT_ID.to_string()),
        "subs" => Some(SUB_ROOT_ID.to_string()),
        "calendar" => Some(CAL_ROOT_ID.to_string()),
        "foreign_movies" => Some(fine_view_id("外语电影")),
        "chinese_movies" => Some(fine_view_id("华语电影")),
        other => TOP_GROUP_CONTAINER_KEYS
            .iter()
            .find(|(_, k)| *k == other)
            .map(|(g, _)| top_group_id(g)),
    }
}

fn top_region_defs(group: &str) -> &'static [(&'static str, &'static str)] {
    match group {
        "电影" => &[
            ("recent", "最近添加"),
            ("cn", "大陆"),
            ("hktw", "港台"),
            ("western", "欧美"),
            ("kr", "韩国"),
            ("jp", "日本"),
            ("sea", "东南亚"),
            ("other", "其他"),
            ("anim", "动画电影"),
        ],
        "动漫" => &[
            ("recent", "最近添加"),
            ("cn_anime", "国漫"),
            ("jp_anime", "日漫"),
            ("west_anime", "欧美动漫"),
        ],
        _ => &[
            ("recent", "最近添加"),
            ("cn", "大陆"),
            ("hktw", "港台"),
            ("western", "欧美"),
            ("kr", "韩国"),
            ("jp", "日本"),
            ("sea", "东南亚"),
            ("other", "其他"),
        ],
    }
}

fn top_region_bucket(group: &str, w: &LiteWork) -> &'static str {
    let cat = w.primary_category.trim();
    if group == "电影" && cat == "动画电影" {
        return "anim";
    }
    if group == "动漫" {
        return match cat {
            "国漫" => "cn_anime",
            "日漫" => "jp_anime",
            _ => "west_anime",
        };
    }
    work_region_code_lite(w, false)
}

fn work_runtime_min(w: &LiteWork) -> Option<i64> {
    let ticks = w
        .meta_json
        .get("runtime_ticks")
        .and_then(|v| v.as_i64().or_else(|| v.as_f64().map(|f| f as i64)))
        .unwrap_or(0);
    if ticks > 0 {
        return Some((ticks as f64 / 600_000_000.0).round().max(1.0) as i64);
    }
    let rt = w
        .meta_json
        .get("runtime_minutes")
        .or_else(|| w.meta_json.get("runtime"))
        .and_then(|v| v.as_i64().or_else(|| v.as_f64().map(|f| f as i64)))
        .unwrap_or(0);
    if rt > 0 {
        Some(rt)
    } else {
        None
    }
}

fn work_is_playable_smart(w: &LiteWork, playable_works: &HashSet<Uuid>) -> bool {
    if w.asset_status == "owned" || playable_works.contains(&w.work_id) {
        return true;
    }
    if w.meta_json.get("provider_availability").and_then(Value::as_str) == Some("available") {
        return true;
    }
    if let Some(cache) = w.meta_json.get("provider_streams_cache").and_then(Value::as_object) {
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

fn work_matches_decade(year: Option<i32>, decade: &str) -> bool {
    if decade.is_empty() {
        return true;
    }
    let Some(y) = year else {
        return false;
    };
    match decade {
        "2020s" => y >= 2020,
        "2010s" => (2010..=2019).contains(&y),
        "2000s" => (2000..=2009).contains(&y),
        "1990s" | "90s" => (1990..=1999).contains(&y),
        "classic" => y < 1990,
        _ => true,
    }
}

fn eval_smart_playlist_ids(
    works: &[LiteWork],
    rule: &Value,
    scope: SpaceScope,
    curated_erotic: &HashSet<Uuid>,
    playable_works: &HashSet<Uuid>,
) -> Vec<Uuid> {
    let get_str = |k: &str| rule.get(k).and_then(Value::as_str).unwrap_or("").trim();
    let get_opt_i = |k: &str| {
        rule.get(k)
            .and_then(|v| v.as_i64().or_else(|| v.as_f64().map(|f| f as i64)))
    };
    let get_opt_f = |k: &str| rule.get(k).and_then(Value::as_f64);
    let get_bool = |k: &str| rule.get(k).and_then(Value::as_bool).unwrap_or(false);

    let top_group = get_str("top_group");
    let region_raw = get_str("region").to_ascii_lowercase();
    let region = if region_raw == "west" {
        "western"
    } else {
        region_raw.as_str()
    };
    let decade = get_str("decade");
    let year_min = get_opt_i("year_min");
    let year_max = get_opt_i("year_max");
    let watched_status = get_str("watched_status");
    let only_4k = get_bool("only_4k");
    let quality_tier = get_str("quality_tier");
    let only_playable = get_bool("only_playable");
    let only_anim = get_bool("only_anim");
    let only_favorite = get_bool("only_favorite");
    let only_rewatch = get_bool("only_rewatch");
    let min_rating = get_opt_f("min_rating").unwrap_or(0.0);
    let min_personal = get_opt_f("min_personal_rating").unwrap_or(0.0);
    let min_diff = get_opt_f("min_diff_vs_public");
    let max_runtime = get_opt_i("max_runtime_min");
    let min_days = get_opt_i("min_days_since_played");
    let midnight_tier = get_str("midnight_tier");
    let limit = get_opt_i("limit").unwrap_or(0).max(0) as usize;
    let now = Utc::now();

    let mut out = Vec::new();
    for w in works {
        if !w.allows_space(scope) {
            continue;
        }
        let tg = category_top_group(&w.primary_category, &w.media_type);
        if !top_group.is_empty() && tg != top_group {
            continue;
        }
        if !region.is_empty() && work_region_code_lite(w, w.is_midnight()) != region {
            continue;
        }
        if !decade.is_empty() && !work_matches_decade(w.year, decade) {
            continue;
        }
        if let Some(ymin) = year_min {
            if w.year.map(|y| (y as i64) < ymin).unwrap_or(true) {
                continue;
            }
        }
        if let Some(ymax) = year_max {
            if w.year.map(|y| (y as i64) > ymax).unwrap_or(true) {
                continue;
            }
        }
        match watched_status {
            "unwatched" if w.is_played => continue,
            "watched" if !w.is_played => continue,
            "watching" if (w.is_played || w.playback_position_ticks <= 0) => continue,
            _ => {}
        }
        if only_4k || !quality_tier.is_empty() {
            let p_q = w
                .meta_json
                .get("provider_best_quality")
                .and_then(Value::as_str)
                .unwrap_or("");
            let bq = format!("{} {p_q}", w.best_quality).to_ascii_uppercase();
            let is_4k = bq.contains("2160") || bq.contains("4K");
            let is_hdr = ["DV", "DOLBY", "HDR", "HLG"].iter().any(|k| bq.contains(k));
            let is_1080 = bq.contains("1080");
            if only_4k && !is_4k {
                continue;
            }
            match quality_tier {
                "4k" if !is_4k => continue,
                "hdr_dv" if !is_hdr => continue,
                "1080p" if !is_1080 => continue,
                "low_res" if is_4k => continue,
                _ => {}
            }
        }
        if only_playable && !work_is_playable_smart(w, playable_works) {
            continue;
        }
        if only_anim && !matches!(w.primary_category.as_str(), "动画电影" | "国漫" | "日漫" | "欧美动漫") {
            continue;
        }
        if only_favorite && !w.is_loved_favorite() {
            continue;
        }
        if only_rewatch && !w.is_rewatch() {
            continue;
        }
        if min_rating > 0.0 && w.rating.unwrap_or(0.0) < min_rating {
            continue;
        }
        if min_personal > 0.0 && w.personal_rating.unwrap_or(0.0) < min_personal {
            continue;
        }
        if let Some(md) = min_diff {
            match (w.personal_rating, w.rating) {
                (Some(pr), Some(pub_r)) if (pr - pub_r) >= md => {}
                _ => continue,
            }
        }
        if let Some(mr) = max_runtime {
            if work_runtime_min(w).map(|rt| rt > mr).unwrap_or(true) {
                continue;
            }
        }
        if let Some(days) = min_days {
            match w.last_played_at {
                Some(lp) if (now - lp).num_days() >= days => {}
                _ => continue,
            }
        }
        if !midnight_tier.is_empty() && midnight_quality_tier(w, curated_erotic) != midnight_tier {
            continue;
        }
        out.push(w.work_id);
        if limit > 0 && out.len() >= limit {
            break;
        }
    }
    out
}

fn progress_started(ticks: i64, runtime_ticks: i64) -> bool {
    if ticks <= 0 {
        return false;
    }
    if ticks >= MIN_PROGRESS_TICKS {
        return true;
    }
    runtime_ticks > 0 && (ticks as f64) / (runtime_ticks as f64) >= 0.02
}

fn parse_date_prefix(raw: &str) -> Option<NaiveDate> {
    let s = raw.trim();
    if s.len() < 10 {
        return None;
    }
    NaiveDate::parse_from_str(&s[..10], "%Y-%m-%d").ok()
}

struct MappingCtx {
    scope: SpaceScope,
    vcfg: ModeViewsCfg,
    works: Vec<LiteWork>,
    by_id: HashMap<Uuid, usize>,
    collections: Vec<ColRow>,
    col_items: HashMap<Uuid, Vec<Uuid>>,
    assignments: HashMap<String, String>,
    collections_hidden: HashSet<String>,
    collections_order: Vec<String>,
    smart_playlists: Vec<Value>,
    curated_erotic_col: Option<ColRow>,
    curated_erotic_wids: HashSet<Uuid>,
    playable_works: HashSet<Uuid>,
    queued_ids: HashSet<Uuid>,
    watching_ids: HashSet<Uuid>,
    history_ids: HashSet<Uuid>,
    sub_groups: HashMap<String, Vec<Uuid>>,
    cal_today: Vec<Uuid>,
    cal_days: [Vec<Uuid>; 7],
    av_sub_wids: Vec<Uuid>,
}

impl MappingCtx {
    fn work(&self, wid: &Uuid) -> Option<&LiteWork> {
        self.by_id.get(wid).map(|&i| &self.works[i])
    }

    fn space_works(&self) -> impl Iterator<Item = &LiteWork> {
        let scope = self.scope;
        self.works.iter().filter(move |w| w.allows_space(scope))
    }

    fn dyn_favorite_ids(&self) -> HashSet<Uuid> {
        self.space_works()
            .filter(|w| w.is_loved_favorite())
            .map(|w| w.work_id)
            .collect()
    }

    fn dyn_rewatch_ids(&self) -> HashSet<Uuid> {
        self.space_works()
            .filter(|w| w.is_rewatch())
            .map(|w| w.work_id)
            .collect()
    }

    fn rated_ids(&self) -> HashSet<Uuid> {
        self.space_works()
            .filter(|w| w.personal_rating.unwrap_or(0.0) > 0.0)
            .map(|w| w.work_id)
            .collect()
    }

    fn custom_boxsets(&self, container_key: &str, user: &CurrentUser) -> Vec<BoxsetEntry> {
        let mut out = Vec::new();
        let is_super = is_super_user(user);
        let uid = user.user_id;

        // C21：智能片单严禁混入 AV 空间
        if !matches!(self.scope, SpaceScope::Av) {
            for sp in &self.smart_playlists {
            let sp_id = sp.get("id").and_then(Value::as_str).unwrap_or("").trim();
            let sp_name = sp.get("name").and_then(Value::as_str).unwrap_or("").trim();
            if sp_id.is_empty() || sp_name.is_empty() {
                continue;
            }
            if sp.get("map_to_emby").and_then(Value::as_bool) == Some(false) {
                continue;
            }
            let box_id = format!("{USER_SMART_PREFIX}{sp_id}");
            let assign = self.assignments.get(&box_id).map(String::as_str);
            if !container_key.is_empty() && assign != Some(container_key) {
                continue;
            }
            if container_key.is_empty() && !matches!(assign, None | Some("") | Some("my")) {
                continue;
            }
            let rule = sp.get("rule").cloned().unwrap_or_else(|| json!({}));
            let is_mid = rule.get("top_group").and_then(Value::as_str) == Some("午夜剧场")
                || rule
                    .get("midnight_tier")
                    .and_then(Value::as_str)
                    .map(|s| !s.trim().is_empty())
                    .unwrap_or(false);
            if is_mid && container_key != "midnight" && assign != Some("my") {
                continue;
            }
            if is_mid && container_key == "midnight" && assign == Some("my") {
                continue;
            }
            let matched = eval_smart_playlist_ids(
                &self.works,
                &rule,
                self.scope,
                &self.curated_erotic_wids,
                &self.playable_works,
            );
            if !matched.is_empty() {
                out.push(BoxsetEntry {
                    id: box_id,
                    name: sp_name.to_string(),
                    child_count: matched.len() as i64,
                });
            }
        }
        }

        for c in &self.collections {
            let visible = if is_super {
                c.owner_user_id.is_none() || c.owner_user_id == uid
            } else {
                uid.is_some() && c.owner_user_id == uid
            };
            if !visible || MOVED_COLLECTION_NAMES.contains(&c.name.as_str()) {
                continue;
            }
            let hex = c.collection_id.simple().to_string();
            let box_id = format!("{COL_PREFIX}{hex}");
            let assign = self.assignments.get(&box_id).map(String::as_str);
            if !container_key.is_empty() && assign != Some(container_key) {
                continue;
            }
            if container_key.is_empty() && !matches!(assign, None | Some("") | Some("my")) {
                continue;
            }
            let is_mid_col = is_midnight_collection(&hex, &c.name, &self.assignments);
            if container_key.is_empty() && is_mid_col && assign != Some("my") {
                continue;
            }
            if container_key == "midnight" && assign == Some("my") {
                continue;
            }
            let raw_wids = self
                .col_items
                .get(&c.collection_id)
                .map(Vec::as_slice)
                .unwrap_or(&[]);
            let allowed = match self.scope {
                SpaceScope::Midnight => is_mid_col,
                SpaceScope::Av => raw_wids
                    .iter()
                    .any(|wid| self.work(wid).map(|w| w.is_av()).unwrap_or(false)),
                SpaceScope::Regular => !is_mid_col,
            };
            if !allowed {
                continue;
            }
            let cnt = raw_wids
                .iter()
                .filter(|wid| self.work(wid).map(|w| w.allows_space(self.scope)).unwrap_or(false))
                .count() as i64;
            if cnt <= 0 {
                continue;
            }
            out.push(BoxsetEntry {
                id: box_id,
                name: c.name.clone(),
                child_count: cnt,
            });
        }
        out
    }

    fn my_boxsets(&self, include_hidden: bool, user: &CurrentUser) -> Vec<BoxsetEntry> {
        let mut out = self.custom_boxsets("", user);
        if !include_hidden && !self.collections_hidden.is_empty() {
            out.retain(|it| !self.collections_hidden.contains(&it.id));
        }
        if !self.collections_order.is_empty() {
            let idx_map: HashMap<&str, usize> = self
                .collections_order
                .iter()
                .enumerate()
                .map(|(i, s)| (s.as_str(), i))
                .collect();
            if out.iter().any(|it| idx_map.contains_key(it.id.as_str())) {
                out.sort_by_key(|it| idx_map.get(it.id.as_str()).copied().unwrap_or(999_999));
            }
        }
        out
    }

    fn compute_root_boxsets_all(&self, parent_id: &str, user: &CurrentUser) -> Vec<BoxsetEntry> {
        if parent_id == MIDNIGHT_CAT_ID && matches!(self.scope, SpaceScope::Regular | SpaceScope::Av)
        {
            return Vec::new();
        }
        if self.scope == SpaceScope::Av && (parent_id == SUB_ROOT_ID || parent_id == CAL_ROOT_ID) {
            return Vec::new();
        }
        if matches!(self.scope, SpaceScope::Midnight | SpaceScope::Av)
            && (parent_id == fine_view_id("华语电影")
                || parent_id == fine_view_id("外语电影")
                || top_group_from_id(parent_id)
                    .map(|g| g != "午夜剧场")
                    .unwrap_or(false))
        {
            return Vec::new();
        }
        if parent_id == COL_ROOT_ID {
            return self.my_boxsets(true, user);
        }

        let mut raw = if parent_id == TRACK_ROOT_ID {
            vec![
                BoxsetEntry {
                    id: WATCHING_ID.to_string(),
                    name: "观看中".to_string(),
                    child_count: self.watching_ids.len() as i64,
                },
                BoxsetEntry {
                    id: WATCHLIST_ID.to_string(),
                    name: "待观看".to_string(),
                    child_count: self.queued_ids.len() as i64,
                },
                BoxsetEntry {
                    id: HISTORY_ID.to_string(),
                    name: "观看历史".to_string(),
                    child_count: self.history_ids.len() as i64,
                },
            ]
        } else if parent_id == MINE_ROOT_ID {
            vec![
                BoxsetEntry {
                    id: FAV_ROOT_ID.to_string(),
                    name: "我的收藏".to_string(),
                    child_count: self.dyn_favorite_ids().len() as i64,
                },
                BoxsetEntry {
                    id: REWATCH_ID.to_string(),
                    name: "百看不厌".to_string(),
                    child_count: self.dyn_rewatch_ids().len() as i64,
                },
                BoxsetEntry {
                    id: RATING_ID.to_string(),
                    name: "评分中心".to_string(),
                    child_count: self.rated_ids().len() as i64,
                },
            ]
        } else if parent_id == CAL_ROOT_ID {
            let labels = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"];
            (0..7)
                .map(|i| BoxsetEntry {
                    id: format!("{CAL_DAY_PREFIX}{i}"),
                    name: labels[i].to_string(),
                    child_count: self.cal_days[i].len() as i64,
                })
                .collect()
        } else if parent_id == SUB_ROOT_ID {
            let mut cal_ids = HashSet::new();
            for day in &self.cal_days {
                for wid in day {
                    cal_ids.insert(*wid);
                }
            }
            let mut items = vec![
                BoxsetEntry {
                    id: SUB_TODAY_ID.to_string(),
                    name: "今日更新".to_string(),
                    child_count: self.cal_today.len() as i64,
                },
                BoxsetEntry {
                    id: CAL_ROOT_ID.to_string(),
                    name: "播出日历".to_string(),
                    child_count: cal_ids.len() as i64,
                },
            ];
            for &(k, label) in SUB_GROUP_DEFS {
                let cnt = self.sub_groups.get(k).map(Vec::len).unwrap_or(0) as i64;
                if cnt > 0 {
                    items.push(BoxsetEntry {
                        id: format!("{SUB_GROUP_PREFIX}{k}"),
                        name: label.to_string(),
                        child_count: cnt,
                    });
                }
            }
            items
        } else if parent_id == MIDNIGHT_CAT_ID {
            let mut items = Vec::new();
            let mid_works: Vec<&LiteWork> = self
                .space_works()
                .filter(|w| w.primary_category == "午夜剧场")
                .collect();
            if !mid_works.is_empty() {
                items.push(BoxsetEntry {
                    id: format!("{MID_TIER_PREFIX}recent"),
                    name: "最近添加".to_string(),
                    child_count: mid_works.len() as i64,
                });
            }
            for &(region, slug) in MIDNIGHT_SUBCATEGORIES {
                let cnt = mid_works
                    .iter()
                    .filter(|w| region_label(work_region_code_lite(w, true)) == region)
                    .count() as i64;
                if cnt > 0 {
                    items.push(BoxsetEntry {
                        id: format!("{MID_REGION_PREFIX}{slug}"),
                        name: region.to_string(),
                        child_count: cnt,
                    });
                }
            }
            for (tier_key, tier_label) in [("art", "艺术情色"), ("adult", "感官三级")] {
                let cnt = mid_works
                    .iter()
                    .filter(|w| midnight_quality_tier(w, &self.curated_erotic_wids) == tier_key)
                    .count() as i64;
                if cnt > 0 {
                    items.push(BoxsetEntry {
                        id: format!("{MID_TIER_PREFIX}{tier_key}"),
                        name: tier_label.to_string(),
                        child_count: cnt,
                    });
                }
            }
            if let Some(col) = &self.curated_erotic_col {
                let box_id = format!("{COL_PREFIX}{}", col.collection_id.simple());
                let assign = self
                    .assignments
                    .get(&box_id)
                    .map(String::as_str)
                    .unwrap_or("");
                if assign.is_empty() || assign == "midnight" {
                    let cnt = self
                        .col_items
                        .get(&col.collection_id)
                        .map(|v| {
                            v.iter()
                                .filter(|wid| {
                                    self.work(wid)
                                        .map(|w| w.allows_space(self.scope))
                                        .unwrap_or(false)
                                })
                                .count() as i64
                        })
                        .unwrap_or(0);
                    if cnt > 0 {
                        items.push(BoxsetEntry {
                            id: box_id,
                            name: col.name.clone(),
                            child_count: cnt,
                        });
                    }
                }
            }
            items
        } else if parent_id == fine_view_id("华语电影") {
            let mut items = Vec::new();
            for (sk, label) in [("hktw", "港台经典"), ("cn", "大陆佳作"), ("other", "其他华语")] {
                let cnt = self
                    .space_works()
                    .filter(|w| work_fine_view_name(&w.primary_category, &w.media_type) == "华语电影")
                    .filter(|w| {
                        let rc = work_region_code_lite(w, false);
                        match sk {
                            "cn" => rc == "cn",
                            "hktw" => rc == "hktw",
                            _ => !matches!(rc, "cn" | "hktw"),
                        }
                    })
                    .count() as i64;
                if cnt > 0 {
                    items.push(BoxsetEntry {
                        id: format!("{CN_MOVIE_SUB_PREFIX}{sk}"),
                        name: label.to_string(),
                        child_count: cnt,
                    });
                }
            }
            items
        } else if parent_id == fine_view_id("外语电影") {
            let mut items = Vec::new();
            for (sk, label) in [("west", "欧美电影"), ("jpkr", "日韩电影"), ("other", "其他外语")] {
                let cnt = self
                    .space_works()
                    .filter(|w| work_fine_view_name(&w.primary_category, &w.media_type) == "外语电影")
                    .filter(|w| match sk {
                        "west" => w.primary_category == "欧美电影",
                        "jpkr" => w.primary_category == "日韩电影",
                        _ => !matches!(w.primary_category.as_str(), "欧美电影" | "日韩电影"),
                    })
                    .count() as i64;
                if cnt > 0 {
                    items.push(BoxsetEntry {
                        id: format!("{FOR_MOVIE_SUB_PREFIX}{sk}"),
                        name: label.to_string(),
                        child_count: cnt,
                    });
                }
            }
            items
        } else if let Some(grp) = top_group_from_id(parent_id) {
            let defs: &[(&str, &str)] = match grp {
                "电影" => &[
                    ("recent", "最近添加"),
                    ("cn", "大陆"),
                    ("hktw", "港台"),
                    ("western", "欧美"),
                    ("kr", "韩国"),
                    ("jp", "日本"),
                    ("sea", "东南亚"),
                    ("other", "其他"),
                    ("anim", "动画电影"),
                ],
                "动漫" => &[
                    ("recent", "最近添加"),
                    ("cn_anime", "国漫"),
                    ("jp_anime", "日漫"),
                    ("west_anime", "欧美动漫"),
                ],
                _ => &[
                    ("recent", "最近添加"),
                    ("cn", "大陆"),
                    ("hktw", "港台"),
                    ("western", "欧美"),
                    ("kr", "韩国"),
                    ("jp", "日本"),
                    ("sea", "东南亚"),
                    ("other", "其他"),
                ],
            };
            let gworks: Vec<&LiteWork> = self
                .space_works()
                .filter(|w| category_top_group(&w.primary_category, &w.media_type) == grp)
                .collect();
            let mut items = Vec::new();
            for &(bucket, label) in defs {
                let cnt = if bucket == "recent" {
                    gworks.len() as i64
                } else {
                    gworks
                        .iter()
                        .filter(|w| {
                            let b = if grp == "电影" && w.primary_category.trim() == "动画电影" {
                                "anim"
                            } else if grp == "动漫" {
                                match w.primary_category.trim() {
                                    "国漫" => "cn_anime",
                                    "日漫" => "jp_anime",
                                    _ => "west_anime",
                                }
                            } else {
                                work_region_code_lite(w, false)
                            };
                            b == bucket
                        })
                        .count() as i64
                };
                if cnt > 0 {
                    items.push(BoxsetEntry {
                        id: top_region_id(grp, bucket),
                        name: label.to_string(),
                        child_count: cnt,
                    });
                }
            }
            items
        } else {
            return Vec::new();
        };

        let ckey = container_key_for_parent(parent_id);
        if !ckey.is_empty() {
            let mut seen_ids: HashSet<String> = raw.iter().map(|it| it.id.clone()).collect();
            for it in self.custom_boxsets(ckey, user) {
                if seen_ids.insert(it.id.clone()) {
                    raw.push(it);
                }
            }
            let ss = self.vcfg.sublist_settings.get(ckey);
            let mut order_list = ss.map(|s| s.order.clone()).unwrap_or_default();
            let order_manual = ss.map(|s| s.order_manual).unwrap_or(false);
            if ckey == "midnight" {
                raw = midnight_default_sort(raw);
                if !order_manual && is_legacy_midnight_default_order(&order_list, &raw) {
                    order_list = raw.iter().map(|it| it.id.clone()).collect();
                }
            }
            raw = apply_sublist_prefs(raw, &order_list);
            let mut pin_ids = HashSet::new();
            let mid_recent = format!("{MID_TIER_PREFIX}recent");
            if !order_list.contains(&mid_recent) {
                pin_ids.insert(mid_recent);
            }
            for &(g, _) in TOP_GROUP_CONTAINER_KEYS {
                let rid = top_region_id(g, "recent");
                if !order_list.contains(&rid) {
                    pin_ids.insert(rid);
                }
            }
            if !pin_ids.is_empty() {
                raw.sort_by_key(|it| if pin_ids.contains(&it.id) { 0u8 } else { 1u8 });
            }
        }
        raw
    }

    fn root_boxsets_visible(&self, parent_id: &str, user: &CurrentUser) -> Vec<BoxsetEntry> {
        let mut out = self.compute_root_boxsets_all(parent_id, user);
        if parent_id == COL_ROOT_ID {
            if !self.collections_hidden.is_empty() {
                out.retain(|it| !self.collections_hidden.contains(&it.id));
            }
        } else {
            let ckey = container_key_for_parent(parent_id);
            if !ckey.is_empty() {
                if let Some(ss) = self.vcfg.sublist_settings.get(ckey) {
                    if !ss.hidden.is_empty() {
                        out.retain(|it| !ss.hidden.contains(&it.id));
                    }
                }
            }
        }
        if promoted_parent_displayed(parent_id, &self.vcfg, self.scope) {
            let ckey = container_key_for_parent(parent_id);
            let manual_vis = if !ckey.is_empty() {
                self.vcfg
                    .sublist_settings
                    .get(ckey)
                    .map(|s| &s.promoted_visible)
            } else {
                None
            };
            let prom_set: HashSet<&str> = self
                .vcfg
                .promoted_boxsets
                .iter()
                .map(String::as_str)
                .filter(|id| !id.is_empty())
                .filter(|id| manual_vis.map(|mv| !mv.contains(*id)).unwrap_or(true))
                .collect();
            if !prom_set.is_empty() {
                out.retain(|it| !prom_set.contains(it.id.as_str()));
            }
        }
        out
    }

    fn root_boxsets_all_for_container(&self, ckey: &str, user: &CurrentUser) -> Vec<BoxsetEntry> {
        let Some(pid) = parent_id_for_container_key(ckey) else {
            return Vec::new();
        };
        self.compute_root_boxsets_all(&pid, user)
    }

    fn promoted_boxset_map(&self, user: &CurrentUser) -> HashMap<String, (BoxsetEntry, String)> {
        let want: HashSet<&str> = self
            .vcfg
            .promoted_boxsets
            .iter()
            .map(String::as_str)
            .filter(|s| !s.is_empty())
            .collect();
        if want.is_empty() {
            return HashMap::new();
        }
        let mut containers: Vec<(&str, &str)> = vec![
            ("track", "追看"),
            ("mine", "我的"),
            ("my", "自定义片单"),
            ("subs", "订阅中心"),
            ("calendar", "播出日历"),
            ("midnight", "午夜剧场"),
            ("chinese_movies", "华语电影"),
            ("foreign_movies", "外语电影"),
        ];
        for &(g, k) in TOP_GROUP_CONTAINER_KEYS {
            containers.push((k, g));
        }
        let mut out: HashMap<String, (BoxsetEntry, String)> = HashMap::new();
        for (ckey, default_parent) in containers {
            for it in self.root_boxsets_all_for_container(ckey, user) {
                if want.contains(it.id.as_str()) && !out.contains_key(&it.id) {
                    let assigned = self.assignments.get(&it.id).map(String::as_str);
                    let parent = match assigned {
                        Some("midnight") => "午夜剧场",
                        Some("subs") => "订阅中心",
                        Some("calendar") => "播出日历",
                        Some("chinese_movies") => "华语电影",
                        Some("foreign_movies") => "外语电影",
                        _ if it.name.starts_with("午夜 · ") || is_midnight_collection_name(&it.name) => {
                            "午夜剧场"
                        }
                        _ => default_parent,
                    };
                    out.insert(it.id.clone(), (it, parent.to_string()));
                }
            }
            if out.len() >= want.len() {
                break;
            }
        }
        out
    }
}

async fn load_mapping_ctx(
    pool: &sqlx::PgPool,
    scope: SpaceScope,
    vcfg: ModeViewsCfg,
    user: &CurrentUser,
) -> VlResult<MappingCtx> {
    let mode_key = mapping_mode_key(scope);
    let assign_raw = get_state(pool, &personal_state_key_for(user, "collection_assignments"))
        .await
        .ok()
        .flatten();
    let mut assignments = HashMap::new();
    if let Some(items) = assign_raw
        .as_ref()
        .and_then(|v| v.get("items"))
        .and_then(Value::as_object)
    {
        for (k, v) in items {
            let ks = k.trim();
            if let Some(vs) = v.as_str().map(str::trim) {
                if matches!(
                    vs,
                    "my" | "midnight" | "subs" | "calendar" | "chinese_movies" | "foreign_movies"
                ) && !ks.is_empty()
                {
                    assignments.insert(ks.to_string(), vs.to_string());
                }
            }
        }
    }

    let co_raw = get_state(pool, &personal_state_key_for(user, "collections_order"))
        .await
        .ok()
        .flatten()
        .unwrap_or_else(|| json!({}));
    let leg_mode_key = scope.as_str();
    let co_chosen = co_raw
        .get("mode_orders")
        .and_then(|m| {
            m.get(mode_key)
                .filter(|v| v.is_object())
                .or_else(|| m.get(leg_mode_key).filter(|v| v.is_object()))
                .or_else(|| {
                    if scope == SpaceScope::Regular {
                        m.get("normal").filter(|v| v.is_object())
                    } else {
                        None
                    }
                })
        })
        .unwrap_or(&co_raw);
    let collections_order: Vec<String> = co_chosen
        .get("order")
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(Value::as_str)
                .map(|s| s.trim().to_string())
                .filter(|s| !s.is_empty())
                .collect()
        })
        .unwrap_or_default();
    let collections_hidden: HashSet<String> = co_chosen
        .get("hidden")
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(Value::as_str)
                .map(|s| s.trim().to_string())
                .filter(|s| !s.is_empty())
                .collect()
        })
        .unwrap_or_default();

    let sp_raw = get_state(pool, &personal_state_key_for(user, "smart_playlists"))
        .await
        .ok()
        .flatten();
    let smart_playlists: Vec<Value> = match sp_raw {
        Some(Value::Array(arr)) => arr,
        Some(Value::Object(m)) => m
            .get("items")
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default(),
        _ => Vec::new(),
    };

    let works: Vec<LiteWork> = sqlx::query_as(
        "SELECT w.work_id, COALESCE(w.media_type, 'movie') AS media_type, \
                COALESCE(w.canonical_title, '') AS canonical_title, \
                COALESCE(w.original_title, '') AS original_title, \
                w.year, COALESCE(w.overview, '') AS overview, w.rating, \
                COALESCE(w.origin_country, '[]'::jsonb) AS origin_country, \
                COALESCE(w.meta_json, '{}'::jsonb) AS meta_json, \
                COALESCE(w.tmdb_id, '') AS tmdb_id, COALESCE(w.imdb_id, '') AS imdb_id, \
                COALESCE(w.primary_category, '') AS primary_category, \
                COALESCE(w.sub_category, '') AS sub_category, \
                COALESCE(w.category_locked, FALSE) AS category_locked, \
                COALESCE(w.category_source, 'auto') AS category_source, \
                COALESCE(w.classification_state, 'normal') AS classification_state, \
                COALESCE(w.review_status, 'confirmed') AS review_status, \
                COALESCE(w.asset_status, 'owned') AS asset_status, \
                COALESCE(w.best_quality, '') AS best_quality, \
                COALESCE(w.is_favorite, FALSE) AS is_favorite, \
                COALESCE(w.is_played, FALSE) AS is_played, \
                COALESCE(w.playback_position_ticks, 0) AS playback_position_ticks, \
                w.last_played_at, w.personal_rating, \
                COALESCE(w.rewatch_worthy, FALSE) AS rewatch_worthy \
         FROM works w \
         WHERE w.merged_into_work_id IS NULL \
           AND NOT EXISTS (SELECT 1 FROM tombstones t WHERE t.work_id = w.work_id AND t.active = TRUE)",
    )
    .fetch_all(pool)
    .await
    .map_err(|e| VlError::Db(format!("加载映射作品失败: {e}")))?;

    let by_id: HashMap<Uuid, usize> = works
        .iter()
        .enumerate()
        .map(|(i, w)| (w.work_id, i))
        .collect();

    let collections: Vec<ColRow> = sqlx::query_as(
        "SELECT collection_id, owner_user_id, COALESCE(name, '') AS name \
         FROM collections ORDER BY updated_at DESC",
    )
    .fetch_all(pool)
    .await
    .unwrap_or_default();

    let ci_rows: Vec<(Uuid, Uuid)> = sqlx::query_as(
        "SELECT ci.collection_id, ci.work_id \
         FROM collection_items ci \
         JOIN works w ON w.work_id = ci.work_id \
         WHERE w.merged_into_work_id IS NULL \
           AND NOT EXISTS (SELECT 1 FROM tombstones t WHERE t.work_id = w.work_id AND t.active = TRUE) \
         ORDER BY ci.sort_order ASC, ci.created_at ASC",
    )
    .fetch_all(pool)
    .await
    .unwrap_or_default();
    let mut col_items: HashMap<Uuid, Vec<Uuid>> = HashMap::new();
    for (cid, wid) in ci_rows {
        col_items.entry(cid).or_default().push(wid);
    }

    let is_super = is_super_user(user);
    let uid = user.user_id;
    let curated_erotic_col = collections
        .iter()
        .find(|c| {
            let vis = if is_super {
                c.owner_user_id.is_none() || c.owner_user_id == uid
            } else {
                uid.is_some() && c.owner_user_id == uid
            };
            vis && c.name.starts_with(EROTIC_COLLECTION_PREFIX)
        })
        .cloned();
    let curated_erotic_wids: HashSet<Uuid> = curated_erotic_col
        .as_ref()
        .and_then(|c| col_items.get(&c.collection_id))
        .map(|v| v.iter().copied().collect())
        .unwrap_or_default();

    let playable_rows: Vec<(Uuid,)> = sqlx::query_as(
        "SELECT DISTINCT work_id FROM resource_versions \
         WHERE availability = 'current' AND work_id IS NOT NULL",
    )
    .fetch_all(pool)
    .await
    .unwrap_or_default();
    let mut playable_works: HashSet<Uuid> = playable_rows.into_iter().map(|(w,)| w).collect();

    let ep_res_rows: Vec<(Uuid,)> = sqlx::query_as(
        "SELECT DISTINCT rel.episode_id \
         FROM resource_episode_links rel \
         JOIN resource_versions rv ON rv.resource_id = rel.resource_id \
         WHERE rv.availability = 'current'",
    )
    .fetch_all(pool)
    .await
    .unwrap_or_default();
    let ep_resource_ids: HashSet<Uuid> = ep_res_rows.into_iter().map(|(e,)| e).collect();

    let eps: Vec<LiteEp> = sqlx::query_as(
        "SELECT episode_id, work_id, season_number, episode_number, \
                COALESCE(is_played, FALSE) AS is_played, \
                COALESCE(playback_position_ticks, 0) AS playback_position_ticks, \
                COALESCE(meta_json, '{}'::jsonb) AS meta_json \
         FROM episodes WHERE season_number >= 1",
    )
    .fetch_all(pool)
    .await
    .unwrap_or_default();
    let mut eps_by_work: HashMap<Uuid, Vec<LiteEp>> = HashMap::new();
    for e in eps {
        eps_by_work.entry(e.work_id).or_default().push(e);
    }

    let is_admin = user.is_admin();
    let sub_rows: Vec<SubIntentRow> = sqlx::query_as(
        "SELECT work_id, COALESCE(media_type, '') AS media_type, \
                COALESCE(status, '') AS status, \
                COALESCE(detail, '{}'::jsonb) AS detail \
         FROM subscription_intents WHERE status <> 'ended'",
    )
    .fetch_all(pool)
    .await
    .unwrap_or_default();

    let mut subs_map: HashMap<Uuid, String> = HashMap::new();
    if is_admin {
        for r in &sub_rows {
            if let Some(wid) = r.work_id {
                if matches!(r.status.as_str(), "active" | "paused") {
                    subs_map.insert(wid, r.status.clone());
                }
            }
        }
    }

    let mut sources_by_work: HashMap<Uuid, Vec<&'static str>> = HashMap::new();
    let mut overrides: HashMap<Uuid, String> = HashMap::new();
    if is_admin {
        let intake_rows: Vec<IntakeRow> = sqlx::query_as(
            "SELECT work_id, COALESCE(intake_kind, '') AS intake_kind, \
                    COALESCE(intake_key, '') AS intake_key \
             FROM intake_records \
             WHERE intake_kind IN ('watch_queue', 'emby_favorite', 'vidora_favorite', 'trakt_watchlist') \
                OR label LIKE '%想看%' \
                OR LOWER(label) LIKE '%watchlist%'",
        )
        .fetch_all(pool)
        .await
        .unwrap_or_default();
        for rec in intake_rows {
            match rec.intake_kind.as_str() {
                "watch_queue" => {
                    if rec.intake_key == "manual" {
                        let v = sources_by_work.entry(rec.work_id).or_default();
                        if !v.contains(&"manual") {
                            v.push("manual");
                        }
                    } else if matches!(rec.intake_key.as_str(), "dismissed" | "snoozed")
                        && overrides.get(&rec.work_id).map(String::as_str) != Some("dismissed")
                    {
                        overrides.insert(rec.work_id, rec.intake_key);
                    }
                }
                "emby_favorite" | "vidora_favorite" => {
                    let v = sources_by_work.entry(rec.work_id).or_default();
                    if !v.contains(&"external_favorite") {
                        v.push("external_favorite");
                    }
                    if rec.intake_kind == "emby_favorite" {
                        playable_works.insert(rec.work_id);
                    }
                }
                _ => {
                    let v = sources_by_work.entry(rec.work_id).or_default();
                    if !v.contains(&"want") {
                        v.push("want");
                    }
                }
            }
        }
    }

    let cst = FixedOffset::east_opt(8 * 3600).unwrap();
    let today = Utc::now().with_timezone(&cst).date_naive();
    let today_s = today.format("%Y-%m-%d").to_string();

    let mut queued_ids = HashSet::new();
    let mut watching_ids = HashSet::new();
    for w in &works {
        let mut sources = sources_by_work.remove(&w.work_id).unwrap_or_default();
        if subs_map.contains_key(&w.work_id) {
            sources.retain(|s| *s != "subscription");
            sources.insert(0, "subscription");
        }
        if w.is_want_favorite() {
            if !sources.contains(&"want") {
                sources.push("want");
            }
        } else if w.is_favorite && !sources.contains(&"favorite") {
            let idx = if sources.first() == Some(&"subscription") { 1 } else { 0 };
            sources.insert(idx, "favorite");
        }
        let ov = overrides.get(&w.work_id).map(String::as_str).unwrap_or("");
        let runtime = w
            .meta_json
            .get("runtime_ticks")
            .and_then(|v| v.as_i64().or_else(|| v.as_f64().map(|f| f as i64)))
            .unwrap_or(0);
        let known_aired = w
            .meta_json
            .get("trakt_aired_episodes")
            .and_then(|v| v.as_i64().or_else(|| v.as_f64().map(|f| f as i64)))
            .unwrap_or(0)
            .max(
                w.meta_json
                    .get("tmdb_aired_episodes")
                    .and_then(|v| v.as_i64().or_else(|| v.as_f64().map(|f| f as i64)))
                    .unwrap_or(0),
            ) as usize;
        let w_eps = eps_by_work.get(&w.work_id).map(Vec::as_slice).unwrap_or(&[]);
        let (started, finished, unaired_cnt) = if w.media_type == "movie" {
            let s = w.is_played || progress_started(w.playback_position_ticks, runtime);
            let f = w.is_played
                || (runtime > 0 && (w.playback_position_ticks as f64) / (runtime as f64) >= 0.9);
            (s, f, 0usize)
        } else {
            let mut played_cnt = 0usize;
            let mut progress_cnt = 0usize;
            let mut rem_aired = 0usize;
            let mut unaired = 0usize;
            for e in w_eps {
                let pd = e
                    .meta_json
                    .get("premiere_date")
                    .and_then(Value::as_str)
                    .map(|s| s.trim())
                    .unwrap_or("");
                let aired = ep_resource_ids.contains(&e.episode_id)
                    || pd.is_empty()
                    || pd.chars().take(10).collect::<String>() <= today_s;
                if aired {
                    if !e.is_played {
                        rem_aired += 1;
                    }
                } else {
                    unaired += 1;
                }
                if e.is_played {
                    played_cnt += 1;
                } else {
                    let ert = e
                        .meta_json
                        .get("runtime_ticks")
                        .and_then(|v| v.as_i64().or_else(|| v.as_f64().map(|f| f as i64)))
                        .unwrap_or(0);
                    if progress_started(e.playback_position_ticks, ert) {
                        progress_cnt += 1;
                    }
                }
            }
            let mut s = played_cnt > 0
                || progress_cnt > 0
                || progress_started(w.playback_position_ticks, runtime);
            if w_eps.is_empty() && w.is_played {
                s = true;
            }
            let has_unreg = known_aired > 0 && played_cnt < known_aired;
            let mut f = false;
            if s && !w_eps.is_empty() && rem_aired == 0 && progress_cnt == 0 && !has_unreg {
                f = true;
            }
            if s && w_eps.is_empty() && w.is_played && !has_unreg {
                f = true;
            }
            (s, f, unaired)
        };
        let sub_status = subs_map.get(&w.work_id).map(String::as_str).unwrap_or("");
        let bucket = if ov == "dismissed" {
            "dismissed"
        } else if ov == "snoozed" {
            "snoozed"
        } else if !started {
            if !sources.is_empty() {
                "queued"
            } else {
                "none"
            }
        } else if finished {
            if w.media_type != "movie" && (unaired_cnt > 0 || sub_status == "active") {
                "caught_up"
            } else {
                "finished"
            }
        } else {
            "watching"
        };

        let in_space = match scope {
            SpaceScope::Av => w.is_av(),
            SpaceScope::Midnight => w.is_midnight() && !w.is_av(),
            SpaceScope::Regular => {
                !w.is_av() && !w.is_pending() && (!w.is_midnight() || sources.contains(&"manual"))
            }
        };
        if !in_space {
            continue;
        }
        match bucket {
            "queued" => {
                queued_ids.insert(w.work_id);
            }
            "watching" | "caught_up" => {
                watching_ids.insert(w.work_id);
            }
            _ => {}
        }
    }

    let mut history_ids = HashSet::new();
    for w in &works {
        if (w.last_played_at.is_some() || w.is_played) && w.allows_space(scope) {
            history_ids.insert(w.work_id);
        }
    }
    let ev_rows: Vec<(Uuid,)> = if is_admin {
        sqlx::query_as(
            "SELECT DISTINCT work_id FROM watch_events \
             WHERE kind IN ('trakt_watched', 'played') AND user_id IS NULL",
        )
        .fetch_all(pool)
        .await
        .unwrap_or_default()
    } else if let Some(u) = uid {
        sqlx::query_as(
            "SELECT DISTINCT work_id FROM watch_events \
             WHERE kind IN ('trakt_watched', 'played') AND user_id = $1",
        )
        .bind(u)
        .fetch_all(pool)
        .await
        .unwrap_or_default()
    } else {
        Vec::new()
    };
    for (wid,) in ev_rows {
        if by_id
            .get(&wid)
            .map(|&i| works[i].allows_space(scope))
            .unwrap_or(false)
        {
            history_ids.insert(wid);
        }
    }
    let ep_hist_rows: Vec<(Uuid,)> = if is_admin {
        sqlx::query_as(
            "SELECT DISTINCT work_id FROM episodes \
             WHERE is_played = TRUE AND last_played_at IS NOT NULL",
        )
        .fetch_all(pool)
        .await
        .unwrap_or_default()
    } else if let Some(u) = uid {
        sqlx::query_as(
            "SELECT DISTINCT e.work_id \
             FROM user_episode_state ues \
             JOIN episodes e ON e.episode_id = ues.episode_id \
             WHERE ues.user_id = $1 AND ues.is_played = TRUE AND ues.last_played_at IS NOT NULL",
        )
        .bind(u)
        .fetch_all(pool)
        .await
        .unwrap_or_default()
    } else {
        Vec::new()
    };
    for (wid,) in ep_hist_rows {
        if by_id
            .get(&wid)
            .map(|&i| works[i].allows_space(scope))
            .unwrap_or(false)
        {
            history_ids.insert(wid);
        }
    }

    let av_sub_wids = if scope == SpaceScope::Av && user.is_privileged() {
        load_av_sub_work_ids(pool).await
    } else {
        Vec::new()
    };
    let mut sub_groups: HashMap<String, Vec<Uuid>> = SUB_GROUP_DEFS
        .iter()
        .map(|(k, _)| ((*k).to_string(), Vec::new()))
        .collect();
    let mut cal_today = Vec::new();
    let mut cal_days: [Vec<Uuid>; 7] = Default::default();
    if scope == SpaceScope::Av {
        if let Some(v) = sub_groups.get_mut("all") {
            *v = av_sub_wids.clone();
        }
    } else if user.is_privileged() {
        let mut seen_sub = HashSet::new();
        for r in &sub_rows {
            let Some(wid) = r.work_id else { continue };
            let Some(&idx) = by_id.get(&wid) else { continue };
            let w = &works[idx];
            if w.is_av() {
                continue;
            }
            let sc = subscription_scope(&r.detail, &w.primary_category);
            if (sc == "midnight") != (scope == SpaceScope::Midnight) {
                continue;
            }
            if !seen_sub.insert(wid) {
                continue;
            }
            let is_movie = r.media_type == "movie";
            let state = r.detail.get("state").and_then(Value::as_str).unwrap_or("");
            let miss = r
                .detail
                .get("missing_eps")
                .or_else(|| r.detail.get("lack_episodes"))
                .and_then(|v| v.as_i64().or_else(|| v.as_f64().map(|f| f as i64)))
                .unwrap_or(0);
            let mut unaired_eps = r
                .detail
                .get("unaired_eps")
                .and_then(|v| v.as_i64().or_else(|| v.as_f64().map(|f| f as i64)))
                .unwrap_or(0);
            let mut max_aired = r
                .detail
                .get("max_aired")
                .and_then(|v| v.as_i64().or_else(|| v.as_f64().map(|f| f as i64)))
                .unwrap_or(0);
            let mut air_dates: Vec<(i64, NaiveDate)> = Vec::new();
            if let Some(ad) = r.detail.get("air_dates").and_then(Value::as_object) {
                for (ek, dv) in ad {
                    if let (Ok(ep_no), Some(d)) =
                        (ek.parse::<i64>(), dv.as_str().and_then(parse_date_prefix))
                    {
                        air_dates.push((ep_no, d));
                    }
                }
            } else if !is_movie {
                let target_season = r
                    .detail
                    .get("season")
                    .and_then(|v| v.as_i64().or_else(|| v.as_f64().map(|f| f as i64)));
                if let Some(w_eps) = eps_by_work.get(&wid) {
                    let mut u_cnt = 0i64;
                    let mut m_air = 0i64;
                    for e in w_eps {
                        if let Some(ts) = target_season {
                            if e.season_number as i64 != ts {
                                continue;
                            }
                        }
                        if let Some(d) = e
                            .meta_json
                            .get("premiere_date")
                            .and_then(Value::as_str)
                            .and_then(parse_date_prefix)
                        {
                            air_dates.push((e.episode_number as i64, d));
                            if d <= today {
                                m_air = m_air.max(e.episode_number as i64);
                            } else {
                                u_cnt += 1;
                            }
                        }
                    }
                    if max_aired == 0 {
                        max_aired = m_air;
                    }
                    if unaired_eps == 0 {
                        unaired_eps = u_cnt;
                    }
                }
            }
            let mut next_ep = 0i64;
            let mut next_d: Option<NaiveDate> = None;
            let mut lat_ep = 0i64;
            let mut lat_d: Option<NaiveDate> = None;
            for (ep, d) in air_dates {
                if d <= today && ep > lat_ep {
                    lat_ep = ep;
                    lat_d = Some(d);
                }
                if d > today && (next_ep == 0 || ep < next_ep) {
                    next_ep = ep;
                    next_d = Some(d);
                }
            }
            let is_today_grp =
                !is_movie && state == "R" && (lat_d == Some(today) || next_d == Some(today));
            let finished = !is_movie
                && !matches!(state, "S" | "P" | "N")
                && miss <= 0
                && unaired_eps == 0
                && max_aired > 0
                && next_ep == 0;
            sub_groups.entry("all".to_string()).or_default().push(wid);
            if is_today_grp {
                sub_groups.entry("today".to_string()).or_default().push(wid);
            }
            if miss > 0 {
                sub_groups.entry("missing".to_string()).or_default().push(wid);
            }
            sub_groups
                .entry(if is_movie { "movie" } else { "tv" }.to_string())
                .or_default()
                .push(wid);
            if state == "S" {
                sub_groups.entry("paused".to_string()).or_default().push(wid);
            }
            if finished {
                sub_groups.entry("finished".to_string()).or_default().push(wid);
            }
            if !is_movie && state == "R" {
                let is_cal_today = lat_d == Some(today);
                let wd_opt = if is_cal_today {
                    Some(today.weekday().num_days_from_monday() as usize)
                } else {
                    next_d.map(|d| d.weekday().num_days_from_monday() as usize)
                };
                if let Some(wd) = wd_opt {
                    if wd < 7 {
                        cal_days[wd].push(wid);
                    }
                    if is_cal_today {
                        cal_today.push(wid);
                    }
                }
            }
        }
    }

    Ok(MappingCtx {
        scope,
        vcfg,
        works,
        by_id,
        collections,
        col_items,
        assignments,
        collections_hidden,
        collections_order,
        smart_playlists,
        curated_erotic_col,
        curated_erotic_wids,
        playable_works,
        queued_ids,
        watching_ids,
        history_ids,
        sub_groups,
        cal_today,
        cal_days,
        av_sub_wids,
    })
}

async fn get_view_mode(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Query(q): Query<SpaceQuery>,
) -> VlResult<Json<Value>> {
    let user = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let stored = get_state(&st.pool, &personal_state_key_for(&user, "emby_views_settings"))
        .await?
        .unwrap_or_else(|| json!({}));
    let mode = if q.space.is_some() || q.adult_mode.is_some() {
        mapping_mode_key(parse_space(q.space.as_deref(), q.adult_mode.as_deref())).to_string()
    } else {
        let raw = stored
            .get("midnight_mode")
            .and_then(Value::as_str)
            .unwrap_or("living_room");
        match raw {
            "midnight_only" | "av_only" => raw.to_string(),
            _ => "living_room".to_string(),
        }
    };
    Ok(Json(json!({ "midnight_mode": mode })))
}

async fn get_emby_views(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Query(q): Query<SpaceQuery>,
) -> VlResult<Json<Value>> {
    let user = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let stored = get_state(&st.pool, &personal_state_key_for(&user, "emby_views_settings"))
        .await?
        .unwrap_or_else(|| json!({}));
    let am_raw = q
        .adult_mode
        .as_deref()
        .or(q.space.as_deref())
        .unwrap_or("")
        .trim()
        .to_ascii_lowercase();
    let stored_mm = stored
        .get("midnight_mode")
        .and_then(Value::as_str)
        .unwrap_or("living_room");
    let scope = match am_raw.as_str() {
        "only" | "midnight" | "midnight_only" => SpaceScope::Midnight,
        "av" | "av_only" => SpaceScope::Av,
        "exclude" | "regular" | "living_room" => SpaceScope::Regular,
        "" => match stored_mm {
            "midnight_only" => SpaceScope::Midnight,
            "av_only" => SpaceScope::Av,
            _ => SpaceScope::Regular,
        },
        _ => SpaceScope::Regular,
    };
    enforce_space(&user, scope)?;

    let mode_key = mapping_mode_key(scope);
    let vcfg = parse_mode_views_cfg(&stored, scope);
    let ctx = load_mapping_ctx(&st.pool, scope, vcfg.clone(), &user).await?;

    let order_rank: HashMap<String, usize> = vcfg
        .order
        .iter()
        .enumerate()
        .map(|(i, s)| (s.clone(), i))
        .collect();
    let hidden_set = &vcfg.hidden;

    if matches!(scope, SpaceScope::Av) {
        let hide_censored = get_state(&st.pool, "av_display_settings")
            .await
            .ok()
            .flatten()
            .and_then(|v| v.get("hide_censored_after_cracked").and_then(Value::as_bool))
            .unwrap_or(false);
        let av_counts = count_av_categories_folded(&st.pool, hide_censored).await;
        let kpi_rows: (i64, i64) = sqlx::query_as(
            "SELECT count(*)::bigint, count(*) FILTER (WHERE COALESCE(is_playable, FALSE) = TRUE)::bigint \
             FROM av_work_meta",
        )
        .fetch_one(&st.pool)
        .await
        .unwrap_or((0, 0));
        let kpi = json!({
            "total": kpi_rows.0,
            "playable": kpi_rows.1,
            "unplayable": (kpi_rows.0 - kpi_rows.1).max(0),
        });

        let tr_sub_cnt = ctx.root_boxsets_visible(TRACK_ROOT_ID, &user).len() as i64;
        let mi_sub_cnt = ctx.root_boxsets_visible(MINE_ROOT_ID, &user).len() as i64;
        let co_sub_cnt = ctx.root_boxsets_visible(COL_ROOT_ID, &user).len() as i64;
        let mut tr_work_set: HashSet<Uuid> = HashSet::new();
        tr_work_set.extend(&ctx.queued_ids);
        tr_work_set.extend(&ctx.watching_ids);
        tr_work_set.extend(&ctx.history_ids);
        let mut mi_work_set: HashSet<Uuid> = HashSet::new();
        mi_work_set.extend(ctx.dyn_favorite_ids());
        mi_work_set.extend(ctx.dyn_rewatch_ids());
        mi_work_set.extend(ctx.rated_ids());
        let sub_work_cnt = ctx.av_sub_wids.len() as i64;

        let mut av_items: Vec<(f64, usize, Value)> = Vec::new();
        let push_av = |list: &mut Vec<(f64, usize, Value)>, rk: f64, obj: Value| {
            let seq = list.len();
            list.push((rk, seq, obj));
        };

        let tr_dm = vcfg.dm("追看", "boxsets");
        push_av(
            &mut av_items,
            order_rank.get("追看").copied().map(|i| i as f64).unwrap_or(1.0),
            json!({
                "id": TRACK_ROOT_ID, "name": "追看", "original_name": "追看",
                "rename_key": "追看", "display_name": mapping_display_name(&vcfg.display_names, "追看", "追看"),
                "is_renamed": mapping_display_name(&vcfg.display_names, "追看", "追看") != "追看",
                "group": "追看", "kind": if tr_dm == "boxsets" { "片单合集" } else { "一级主库" },
                "count": tr_work_set.len() as i64, "work_count": tr_work_set.len() as i64,
                "sub_count": tr_sub_cnt,
                "display_mode": tr_dm, "supports_dual_mode": true,
                "sublist_key": "track", "is_promoted": false, "promoted_id": "",
                "visible": !hidden_set.contains("追看") && !hidden_set.contains(TRACK_ROOT_ID),
                "desc": "一级菜单 · 合集内含观看中 / 待观看 / 观看历史，可平铺或任一二级升为主映射",
            }),
        );
        let mi_dm = vcfg.dm("我的", "boxsets");
        push_av(
            &mut av_items,
            order_rank.get("我的").copied().map(|i| i as f64).unwrap_or(2.0),
            json!({
                "id": MINE_ROOT_ID, "name": "我的", "original_name": "我的",
                "rename_key": "我的", "display_name": mapping_display_name(&vcfg.display_names, "我的", "我的"),
                "is_renamed": mapping_display_name(&vcfg.display_names, "我的", "我的") != "我的",
                "group": "我的", "kind": if mi_dm == "boxsets" { "片单合集" } else { "一级主库" },
                "count": mi_work_set.len() as i64, "work_count": mi_work_set.len() as i64,
                "sub_count": mi_sub_cnt,
                "display_mode": mi_dm, "supports_dual_mode": true,
                "sublist_key": "mine", "is_promoted": false, "promoted_id": "",
                "visible": !hidden_set.contains("我的") && !hidden_set.contains(MINE_ROOT_ID),
                "desc": "一级菜单 · 合集内含作品收藏 / 百看不厌 / 评分中心，可平铺或升主",
            }),
        );
        push_av(
            &mut av_items,
            order_rank.get("订阅中心").copied().map(|i| i as f64).unwrap_or(3.0),
            json!({
                "id": SUB_ROOT_ID, "name": "订阅中心", "original_name": "订阅中心",
                "rename_key": "订阅中心", "display_name": mapping_display_name(&vcfg.display_names, "订阅中心", "订阅中心"),
                "is_renamed": mapping_display_name(&vcfg.display_names, "订阅中心", "订阅中心") != "订阅中心",
                "group": "订阅中心", "kind": "一级主库",
                "count": sub_work_cnt, "work_count": sub_work_cnt,
                "sub_count": 0,
                "display_mode": "flat", "supports_dual_mode": false,
                "sublist_key": "", "is_promoted": false, "promoted_id": "",
                "visible": !hidden_set.contains("订阅中心") && !hidden_set.contains(SUB_ROOT_ID),
                "desc": "AVDB 订阅已入库可播作品平铺直出（0 部自动隐藏）",
            }),
        );
        let co_dm = vcfg.dm("自定义片单", "boxsets");
        push_av(
            &mut av_items,
            order_rank.get("自定义片单").copied().map(|i| i as f64).unwrap_or(4.0),
            json!({
                "id": COL_ROOT_ID, "name": "自定义片单", "original_name": "自定义片单",
                "rename_key": "自定义片单", "display_name": mapping_display_name(&vcfg.display_names, "自定义片单", "自定义片单"),
                "is_renamed": mapping_display_name(&vcfg.display_names, "自定义片单", "自定义片单") != "自定义片单",
                "group": "自定义片单", "kind": if co_dm == "boxsets" { "片单合集" } else { "一级主库" },
                "count": co_sub_cnt, "work_count": co_sub_cnt,
                "sub_count": co_sub_cnt,
                "display_mode": co_dm, "supports_dual_mode": true,
                "sublist_key": "my", "is_promoted": false, "promoted_id": "",
                "visible": !hidden_set.contains("自定义片单") && !hidden_set.contains(COL_ROOT_ID),
                "desc": "一级菜单 · 存放 AV 自定义/智能片单（0 个自动在播放器隐藏）",
            }),
        );

        let mut seen_av_disp: HashSet<String> = av_items
            .iter()
            .filter_map(|(_, _, v)| v.get("name").and_then(Value::as_str).map(ToOwned::to_owned))
            .collect();
        for (idx, &(gname, kids)) in AV_CATEGORY_TREE.iter().enumerate() {
            let cnt = av_counts.get(gname).copied().unwrap_or(0);
            if cnt <= 0 {
                continue;
            }
            let dm = vcfg.dm(gname, "boxsets");
            let sub_cnt = kids
                .iter()
                .filter(|&&k| {
                    let key = if k == "中文字幕" && gname == "日系 AV" {
                        "日系 AV|zh"
                    } else {
                        k
                    };
                    av_counts.get(key).copied().unwrap_or(0) > 0
                })
                .count() as i64;
            let gid = format!("av_grp_{idx:02}");
            let disp = mapping_display_name(&vcfg.display_names, gname, gname);
            seen_av_disp.insert(gname.to_string());
            push_av(
                &mut av_items,
                order_rank.get(gname).copied().map(|i| i as f64).unwrap_or(20.0 + idx as f64),
                json!({
                    "id": gid, "name": gname, "original_name": gname,
                    "rename_key": gname, "display_name": disp,
                    "is_renamed": disp != gname,
                    "group": "AV 一级主映射", "kind": if dm == "boxsets" { "片单合集" } else { "一级主库" },
                    "count": cnt, "work_count": cnt,
                    "sub_count": sub_cnt,
                    "display_mode": dm, "supports_dual_mode": true,
                    "sublist_key": gid, "is_promoted": false, "promoted_id": "",
                    "visible": !hidden_set.contains(gname) && !hidden_set.contains(&gid),
                    "desc": "一级菜单 · 合集内含二级分类，可平铺或任一二级升为主映射",
                }),
            );
        }

        let non_cat_want: HashSet<&str> = vcfg
            .promoted_boxsets
            .iter()
            .map(String::as_str)
            .filter(|p| !p.is_empty() && !p.starts_with("av_cat_"))
            .collect();
        let mut non_cat_map: HashMap<String, (BoxsetEntry, &'static str)> = HashMap::new();
        if !non_cat_want.is_empty() {
            for (ckey, pname) in [("track", "追看"), ("mine", "我的"), ("my", "自定义片单")] {
                for bs in ctx.root_boxsets_all_for_container(ckey, &user) {
                    if non_cat_want.contains(bs.id.as_str()) && !non_cat_map.contains_key(&bs.id) {
                        non_cat_map.insert(bs.id.clone(), (bs, pname));
                    }
                }
            }
        }
        for pid in &vcfg.promoted_boxsets {
            if let Some(rest) = pid.strip_prefix("av_cat_") {
                let Ok(cidx) = rest.parse::<usize>() else {
                    continue;
                };
                let Some(&cname) = AV_VIRTUAL_LIBRARIES.get(cidx) else {
                    continue;
                };
                let parent = AV_CATEGORY_TREE
                    .iter()
                    .find(|(_, kids)| kids.contains(&cname))
                    .map(|(g, _)| *g)
                    .unwrap_or("AV");
                let cnt = if cname == "中文字幕" {
                    av_counts.get("日系 AV|zh").copied().unwrap_or(0)
                } else {
                    av_counts.get(cname).copied().unwrap_or(0)
                };
                let cid = format!("av_cat_{cidx:02}");
                let disp = mapping_display_name(&vcfg.display_names, &cid, cname);
                let rk = order_rank
                    .get(&cid)
                    .copied()
                    .map(|i| i as f64)
                    .unwrap_or_else(|| order_rank.get(parent).copied().map(|i| i as f64).unwrap_or(20.0) + 0.5);
                push_av(
                    &mut av_items,
                    rk,
                    json!({
                        "id": cid, "name": cname, "original_name": cname,
                        "rename_key": cid, "display_name": disp,
                        "is_renamed": disp != cname,
                        "group": "已升主映射", "kind": "二级升主", "count": cnt, "work_count": cnt,
                        "sub_count": 0, "display_mode": "flat", "supports_dual_mode": false,
                        "sublist_key": "", "is_promoted": true, "promoted_id": cid,
                        "promoted_parent": parent,
                        "visible": !hidden_set.contains(&cid),
                        "desc": format!("由「{parent}」二级分类升为主映射（随时可撤回）"),
                    }),
                );
            } else if let Some((bs, par)) = non_cat_map.get(pid) {
                let (disp_name, _) = promoted_disp_name(par, &bs.name, &seen_av_disp);
                seen_av_disp.insert(disp_name.clone());
                let disp = mapping_display_name(&vcfg.display_names, pid, &disp_name);
                let rk = order_rank
                    .get(pid)
                    .or_else(|| order_rank.get(&bs.name))
                    .copied()
                    .map(|i| i as f64)
                    .unwrap_or_else(|| order_rank.get(*par).copied().map(|i| i as f64).unwrap_or(10.0) + 0.5);
                push_av(
                    &mut av_items,
                    rk,
                    json!({
                        "id": pid, "name": disp_name, "original_name": disp_name,
                        "rename_key": pid, "display_name": disp,
                        "is_renamed": disp != disp_name,
                        "group": "已升主映射", "kind": "二级升主", "count": bs.child_count, "work_count": bs.child_count,
                        "sub_count": 0, "display_mode": "flat", "supports_dual_mode": false,
                        "sublist_key": "", "is_promoted": true, "promoted_id": pid,
                        "promoted_parent": par,
                        "visible": !hidden_set.contains(pid) && !hidden_set.contains(&bs.name),
                        "desc": format!("由「{par}」合集升为主映射（随时可撤回）"),
                    }),
                );
            }
        }

        av_items.sort_by(|a, b| {
            a.0.partial_cmp(&b.0)
                .unwrap_or(std::cmp::Ordering::Equal)
                .then_with(|| a.1.cmp(&b.1))
        });
        let final_items: Vec<Value> = av_items
            .into_iter()
            .enumerate()
            .map(|(i, (_, _, mut v))| {
                if let Some(obj) = v.as_object_mut() {
                    obj.insert("position".into(), json!(i + 1));
                }
                v
            })
            .collect();
        let hidden_list: Vec<String> = hidden_set.iter().cloned().collect();
        return Ok(Json(json!({
            "space": "av",
            "adult_mode": "av",
            "midnight_mode": "av_only",
            "kpi": kpi,
            "items": final_items,
            "order": vcfg.order,
            "hidden": hidden_list,
            "granularity": vcfg.granularity,
            "display_modes": Value::Object(vcfg.display_modes),
            "promoted_boxsets": vcfg.promoted_boxsets,
            "display_names": Value::Object(vcfg.display_names),
        })));
    }

    // 常规 / 午夜空间（1:1 复刻 Python routes.py _read_emby_views_uncached）
    let mut fine_counts: HashMap<&'static str, i64> = HashMap::new();
    let mut top_counts: HashMap<&'static str, i64> = HashMap::new();
    for w in &ctx.works {
        if w.classification_state.eq_ignore_ascii_case("av") || w.primary_category == "AV" {
            continue;
        }
        *fine_counts
            .entry(work_fine_view_name(&w.primary_category, &w.media_type))
            .or_insert(0) += 1;
        *top_counts
            .entry(category_top_group(&w.primary_category, &w.media_type))
            .or_insert(0) += 1;
    }

    let track_sub_cnt = ctx.root_boxsets_visible(TRACK_ROOT_ID, &user).len() as i64;
    let mine_sub_cnt = ctx.root_boxsets_visible(MINE_ROOT_ID, &user).len() as i64;
    let my_sub_cnt = ctx.root_boxsets_visible(COL_ROOT_ID, &user).len() as i64;
    let sub_box_cnt = ctx.root_boxsets_visible(SUB_ROOT_ID, &user).len() as i64;
    let mid_box_cnt = ctx.root_boxsets_visible(MIDNIGHT_CAT_ID, &user).len() as i64;
    let cn_mov_box_cnt = ctx
        .root_boxsets_visible(&fine_view_id("华语电影"), &user)
        .len() as i64;
    let for_mov_box_cnt = ctx
        .root_boxsets_visible(&fine_view_id("外语电影"), &user)
        .len() as i64;

    let mut track_work_set = ctx.queued_ids.clone();
    track_work_set.extend(ctx.watching_ids.iter().cloned());
    track_work_set.extend(ctx.history_ids.iter().cloned());
    let track_work_cnt = track_work_set.len() as i64;

    let mut mine_work_set = HashSet::new();
    mine_work_set.extend(ctx.dyn_favorite_ids());
    mine_work_set.extend(ctx.dyn_rewatch_ids());
    mine_work_set.extend(ctx.rated_ids());
    let mine_work_cnt = mine_work_set.len() as i64;

    let sub_total = ctx.sub_groups.get("all").map(Vec::len).unwrap_or(0) as i64;

    let track_dm = vcfg.dm("追看", "boxsets");
    let mine_dm = vcfg.dm("我的", "boxsets");
    let custom_dm = vcfg.dm("自定义片单", "boxsets");
    let sub_dm = vcfg.dm("订阅中心", "boxsets");
    let mid_dm = vcfg.dm("午夜剧场", "boxsets");
    let cn_dm = vcfg.dm("华语电影", "flat");
    let for_dm = vcfg.dm("外语电影", "flat");

    let mut defaults: Vec<Value> = vec![
        json!({
            "id": TRACK_ROOT_ID, "name": "追看",
            "kind": if track_dm == "boxsets" { "片单合集" } else { "一级主库" },
            "count": track_work_cnt, "work_count": track_work_cnt,
            "sub_count": track_sub_cnt,
            "display_mode": track_dm, "supports_dual_mode": true, "sublist_key": "track",
            "is_promoted": false, "promoted_id": "",
            "desc": "一级菜单 · 合集内含观看中 / 待观看 / 观看历史，可平铺或任一二级升为主映射",
        }),
        json!({
            "id": MINE_ROOT_ID, "name": "我的",
            "kind": if mine_dm == "boxsets" { "片单合集" } else { "一级主库" },
            "count": mine_work_cnt, "work_count": mine_work_cnt,
            "sub_count": mine_sub_cnt,
            "display_mode": mine_dm, "supports_dual_mode": true, "sublist_key": "mine",
            "is_promoted": false, "promoted_id": "",
            "desc": "一级菜单 · 合集内含我的收藏 / 百看不厌 / 评分中心（人物收藏播放器隐藏），可平铺或升主",
        }),
        json!({
            "id": SUB_ROOT_ID, "name": "订阅中心",
            "kind": if scope == SpaceScope::Midnight || sub_dm != "boxsets" { "一级主库" } else { "片单合集" },
            "count": sub_total, "work_count": sub_total, "sub_count": sub_box_cnt,
            "display_mode": if scope == SpaceScope::Midnight { "flat" } else { sub_dm.as_str() },
            "supports_dual_mode": true, "sublist_key": "subs",
            "is_promoted": false, "promoted_id": "",
            "desc": if scope == SpaceScope::Midnight {
                "午夜模式订阅平铺：午夜订阅直接平铺，不进分组/日历合集"
            } else {
                "一级菜单 · 合集内含今日更新 / 播出日历 / 状态分组，可切全部订阅平铺"
            },
        }),
        json!({
            "id": COL_ROOT_ID, "name": "自定义片单",
            "kind": if custom_dm == "boxsets" { "片单合集" } else { "一级主库" },
            "count": my_sub_cnt, "work_count": my_sub_cnt, "sub_count": my_sub_cnt,
            "display_mode": custom_dm, "supports_dual_mode": true, "sublist_key": "my",
            "is_promoted": false, "promoted_id": "",
            "desc": "一级菜单 · 只放自定义片单（智能规则 + 手动自定义），可平铺或任一项升为主映射",
        }),
    ];

    // 对齐 Python routes.py：amode != "exclude" 且 pending_cnt > 0（全库未合并无墓碑 pending）
    if scope != SpaceScope::Regular {
        let pend_cnt = ctx.works.iter().filter(|w| w.is_pending()).count() as i64;
        if pend_cnt > 0 {
            defaults.push(json!({
                "id": PENDING_ID, "name": "待审核", "kind": "一级主库",
                "count": pend_cnt, "work_count": pend_cnt,
                "sub_count": 0, "display_mode": "flat",
                "supports_dual_mode": false, "sublist_key": "",
                "is_promoted": false, "promoted_id": "",
                "desc": "低置信分类待审核平铺（0 部自动隐藏）",
            }));
        }
    }

    if vcfg.granularity == "coarse" {
        for &grp in PRIMARY_TOP_GROUPS {
            let gcnt = top_counts.get(grp).copied().unwrap_or(0);
            if gcnt <= 0 {
                continue;
            }
            let is_mid = grp == "午夜剧场";
            let dm = if is_mid {
                mid_dm.clone()
            } else {
                vcfg.dm(grp, "boxsets")
            };
            let sub_cnt = if is_mid {
                mid_box_cnt
            } else {
                ctx.root_boxsets_visible(&top_group_id(grp), &user).len() as i64
            };
            let sk = if is_mid {
                "midnight"
            } else {
                TOP_GROUP_CONTAINER_KEYS
                    .iter()
                    .find(|(g, _)| *g == grp)
                    .map(|(_, k)| *k)
                    .unwrap_or("")
            };
            let desc = match grp {
                "电影" => "一级大类 · 可平铺全部电影，或进库按大陆/港台/欧美/韩国/日本/东南亚/动画电影分子片单",
                "电视剧" => "一级大类 · 可平铺全部剧集，或进库按大陆/港台/欧美/韩国/日本/东南亚分子片单",
                "动漫" => "一级大类 · 可平铺，或进库按国漫/日漫分子片单（只算国漫+日漫）",
                "综艺" => "一级大类 · 可平铺，或进库按地区分子片单",
                "纪录片" => "一级大类 · 可平铺，或进库按地区分子片单（电影与剧集统一归口）",
                "演唱会" => "一级大类 · 可平铺，或进库按地区分子片单",
                "儿童片" => "一级大类 · 可平铺，或进库按地区分子片单",
                "午夜剧场" => "隔离库（支持在片单合集与平铺大类间切换，下方可调子片单顺序）",
                _ => "一级分类媒体库",
            };
            defaults.push(json!({
                "id": top_group_id(grp),
                "name": grp,
                "kind": if dm == "boxsets" { "片单合集" } else { "一级大类" },
                "count": gcnt,
                "work_count": gcnt,
                "sub_count": sub_cnt,
                "display_mode": dm,
                "supports_dual_mode": true,
                "sublist_key": sk,
                "is_promoted": false,
                "promoted_id": "",
                "desc": desc,
            }));
        }
    } else {
        for &(_k, fname, fdesc) in FINE_VIEWS {
            let fcnt = fine_counts.get(fname).copied().unwrap_or(0);
            if fcnt <= 0 {
                continue;
            }
            let (dm, dual, sk, sc) = match fname {
                "午夜剧场" => (mid_dm.as_str(), true, "midnight", mid_box_cnt),
                "外语电影" => (for_dm.as_str(), true, "foreign_movies", for_mov_box_cnt),
                "华语电影" => (cn_dm.as_str(), true, "chinese_movies", cn_mov_box_cnt),
                _ => ("flat", false, "", 0),
            };
            defaults.push(json!({
                "id": fine_view_id(fname),
                "name": fname,
                "kind": if dm == "boxsets" { "片单合集" } else { "一级主库" },
                "count": fcnt,
                "work_count": fcnt,
                "sub_count": sc,
                "display_mode": dm,
                "supports_dual_mode": dual,
                "sublist_key": sk,
                "is_promoted": false,
                "promoted_id": "",
                "desc": fdesc,
            }));
        }
    }

    let mut seen_names: HashSet<String> = defaults
        .iter()
        .filter_map(|v| v.get("name").and_then(Value::as_str).map(ToOwned::to_owned))
        .collect();
    let promoted_map = ctx.promoted_boxset_map(&user);
    for pid in &vcfg.promoted_boxsets {
        let Some((bs, parent)) = promoted_map.get(pid) else {
            continue;
        };
        let (disp_name, old_name) = promoted_disp_name(parent, &bs.name, &seen_names);
        if !seen_names.insert(disp_name.clone()) {
            continue;
        }
        let par_label = if parent.is_empty() { "自定义片单" } else { parent.as_str() };
        defaults.push(json!({
            "id": pid,
            "name": disp_name,
            "kind": "二级升主",
            "count": bs.child_count,
            "work_count": bs.child_count,
            "sub_count": 0,
            "display_mode": "flat",
            "supports_dual_mode": false,
            "sublist_key": "",
            "is_promoted": true,
            "promoted_id": pid,
            "promoted_parent": parent,
            "promoted_old_name": old_name,
            "desc": format!("由「{par_label}」二级子片单升为主映射独立展示（原合集内自动隐藏，进库直接平铺，随时可撤回）"),
        }));
    }

    // 空间过滤
    defaults.retain(|x| {
        let name = x.get("name").and_then(Value::as_str).unwrap_or("");
        let pp = x.get("promoted_parent").and_then(Value::as_str);
        match scope {
            SpaceScope::Regular => name != "午夜剧场" && pp != Some("午夜剧场"),
            SpaceScope::Midnight => {
                matches!(name, "追看" | "我的" | "订阅中心" | "午夜剧场" | "待审核")
                    || promoted_in_midnight(pp)
            }
            SpaceScope::Av => false,
        }
    });

    let sidebar_rank = |name: &str, is_prom: bool| -> usize {
        match name {
            "追看" => 1,
            "我的" => 2,
            "订阅中心" => 3,
            "自定义片单" => 4,
            "电影" => 5,
            "电视剧" => 6,
            "动漫" => 7,
            "综艺" => 8,
            "纪录片" => 9,
            "演唱会" => 10,
            "儿童片" => 11,
            "午夜剧场" => 12,
            "待审核" => 13,
            _ if is_prom => 25,
            _ => 20,
        }
    };

    defaults.sort_by(|a, b| {
        let a_name = a.get("name").and_then(Value::as_str).unwrap_or("");
        let b_name = b.get("name").and_then(Value::as_str).unwrap_or("");
        let a_pid = a.get("promoted_id").and_then(Value::as_str).unwrap_or("");
        let b_pid = b.get("promoted_id").and_then(Value::as_str).unwrap_or("");
        let a_old = a.get("promoted_old_name").and_then(Value::as_str).unwrap_or("");
        let b_old = b.get("promoted_old_name").and_then(Value::as_str).unwrap_or("");
        let a_pp = a.get("promoted_parent").and_then(Value::as_str);
        let b_pp = b.get("promoted_parent").and_then(Value::as_str);
        let ra = mapping_order_rank(&[a_pid, a_name, a_old], a_pp, &order_rank);
        let rb = mapping_order_rank(&[b_pid, b_name, b_old], b_pp, &order_rank);
        ra.partial_cmp(&rb)
            .unwrap_or(std::cmp::Ordering::Equal)
            .then_with(|| {
                let da = sidebar_rank(
                    a_name,
                    a.get("is_promoted").and_then(Value::as_bool).unwrap_or(false),
                );
                let db = sidebar_rank(
                    b_name,
                    b.get("is_promoted").and_then(Value::as_bool).unwrap_or(false),
                );
                da.cmp(&db)
            })
    });

    let final_items: Vec<Value> = defaults
        .into_iter()
        .enumerate()
        .map(|(idx, mut it)| {
            let name = it
                .get("name")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string();
            let is_prom = it
                .get("is_promoted")
                .and_then(Value::as_bool)
                .unwrap_or(false);
            let pid = it
                .get("promoted_id")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string();
            let old_name = it
                .get("promoted_old_name")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string();
            let group = if is_prom {
                "已升主映射"
            } else {
                match name.as_str() {
                    "追看" => "追看",
                    "我的" => "我的",
                    "订阅中心" => "订阅中心",
                    "自定义片单" => "自定义片单",
                    _ => "智能媒体库",
                }
            };
            let visible = !hidden_set.contains(&name)
                && (pid.is_empty() || !hidden_set.contains(&pid))
                && (old_name.is_empty() || !hidden_set.contains(&old_name));
            let rkey = if is_prom { pid.as_str() } else { name.as_str() };
            let disp = mapping_display_name(&vcfg.display_names, rkey, &name);
            if let Some(obj) = it.as_object_mut() {
                obj.insert("group".into(), json!(group));
                obj.insert("visible".into(), json!(visible));
                obj.insert("position".into(), json!(idx + 1));
                obj.insert("rename_key".into(), json!(rkey));
                obj.insert("original_name".into(), json!(name));
                obj.insert("display_name".into(), json!(disp));
                obj.insert("is_renamed".into(), json!(disp != name));
                obj.entry("promoted_parent".to_string()).or_insert_with(|| json!(""));
                obj.entry("promoted_old_name".to_string()).or_insert_with(|| json!(""));
            }
            it
        })
        .collect();

    let hidden_list: Vec<String> = hidden_set.iter().cloned().collect();
    Ok(Json(json!({
        "space": scope.as_str(),
        "adult_mode": scope.adult_mode(),
        "midnight_mode": mode_key,
        "granularity": vcfg.granularity,
        "items": final_items,
        "order": vcfg.order,
        "hidden": hidden_list,
        "display_modes": Value::Object(vcfg.display_modes),
        "promoted_boxsets": vcfg.promoted_boxsets,
        "display_names": Value::Object(vcfg.display_names),
        "settings": redact_sensitive_json(&vcfg.raw_mode_cfg),
        "sublist_settings": vcfg.raw_mode_cfg.get("sublist_settings").cloned().unwrap_or_else(|| json!({})),
        "hidden_views": hidden_list,
        "view_order": vcfg.order,
    })))
}

const MAPPING_MODE_KEYS: &[&str] = &["living_room", "midnight_only", "av_only"];

const VALID_SUBLIST_CONTAINERS: &[&str] = &[
    "my",
    "track",
    "mine",
    "midnight",
    "subs",
    "calendar",
    "foreign_movies",
    "chinese_movies",
    "favorites",
    "top_movie",
    "top_tv",
    "top_anime",
    "top_variety",
    "top_doc",
    "top_concert",
    "top_kids",
];

fn normalize_mapping_mode_str(raw: Option<&str>) -> Option<&'static str> {
    match raw?.trim().to_ascii_lowercase().as_str() {
        "living_room" | "normal" | "regular" | "exclude" => Some("living_room"),
        "midnight_only" | "midnight" | "only" => Some("midnight_only"),
        "av_only" | "av" => Some("av_only"),
        _ => None,
    }
}

fn scope_from_mapping_mode(mode_key: &str) -> SpaceScope {
    match mode_key {
        "midnight_only" => SpaceScope::Midnight,
        "av_only" => SpaceScope::Av,
        _ => SpaceScope::Regular,
    }
}

fn stored_midnight_mode_from(stored: &serde_json::Map<String, Value>) -> &'static str {
    normalize_mapping_mode_str(stored.get("midnight_mode").and_then(Value::as_str))
        .unwrap_or("living_room")
}

fn default_mode_mapping_obj() -> serde_json::Map<String, Value> {
    let mut m = serde_json::Map::new();
    m.insert("order".into(), json!([]));
    m.insert("hidden".into(), json!([]));
    m.insert("granularity".into(), json!("fine"));
    m.insert("display_modes".into(), Value::Object(default_display_modes_map()));
    m.insert("promoted_boxsets".into(), json!([]));
    m.insert("sublist_settings".into(), json!({}));
    m.insert("display_names".into(), json!({}));
    m
}

fn clean_dedup_strings(items: &[String]) -> Vec<String> {
    let mut out = Vec::new();
    let mut seen = HashSet::new();
    for raw in items {
        let s = raw.trim();
        if !s.is_empty() && seen.insert(s.to_string()) {
            out.push(s.to_string());
        }
    }
    out
}

fn ensure_all_mode_mappings(
    stored: &serde_json::Map<String, Value>,
) -> serde_json::Map<String, Value> {
    let stored_val = Value::Object(stored.clone());
    let mut out = serde_json::Map::new();
    for &mk in MAPPING_MODE_KEYS {
        let existing = stored
            .get("mode_mappings")
            .and_then(|m| m.get(mk))
            .and_then(Value::as_object)
            .cloned()
            .or_else(|| {
                let extracted = extract_mode_cfg_value(&stored_val, mk);
                extracted.as_object().map(|o| {
                    let mut clean = default_mode_mapping_obj();
                    for k in [
                        "order",
                        "hidden",
                        "granularity",
                        "display_modes",
                        "promoted_boxsets",
                        "sublist_settings",
                        "display_names",
                    ] {
                        if let Some(v) = o.get(k) {
                            clean.insert(k.to_string(), v.clone());
                        }
                    }
                    clean
                })
            })
            .unwrap_or_else(default_mode_mapping_obj);
        out.insert(mk.to_string(), Value::Object(existing));
    }
    out
}

fn assemble_emby_views_state(
    modes: serde_json::Map<String, Value>,
    midnight_mode: &str,
) -> Value {
    let mut root = modes
        .get(midnight_mode)
        .and_then(Value::as_object)
        .cloned()
        .unwrap_or_else(default_mode_mapping_obj);
    root.insert("midnight_mode".into(), json!(midnight_mode));
    root.insert("mode_mappings".into(), Value::Object(modes));
    Value::Object(root)
}

async fn save_emby_views(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Query(q): Query<SpaceQuery>,
    Json(body): Json<EmbyViewsSaveBody>,
) -> VlResult<Json<Value>> {
    let user = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let skey = personal_state_key_for(&user, "emby_views_settings");
    let stored = get_state(&st.pool, &skey)
        .await?
        .and_then(|v| v.as_object().cloned())
        .unwrap_or_default();
    let stored_mm = stored_midnight_mode_from(&stored);

    // 显式传入的 midnight_mode（normal 归一化为 living_room）
    let explicit_mm = normalize_mapping_mode_str(body.midnight_mode.as_deref());
    let has_mapping_fields = body.reset
        || body.order.is_some()
        || body.hidden.is_some()
        || body.granularity.is_some()
        || body.display_modes.is_some()
        || body.promoted_boxsets.is_some()
        || body.display_names.is_some();

    let scope_raw = body
        .space
        .as_deref()
        .or(body.adult_mode.as_deref())
        .or(q.space.as_deref())
        .or(q.adult_mode.as_deref())
        .map(str::trim)
        .filter(|s| !s.is_empty());
    let target_mode = scope_raw
        .and_then(|s| normalize_mapping_mode_str(Some(s)))
        .or_else(|| if has_mapping_fields { explicit_mm } else { None })
        .unwrap_or(stored_mm);
    let scope = scope_from_mapping_mode(target_mode);
    enforce_space(&user, scope)?;

    let mut mode_map = ensure_all_mode_mappings(&stored);

    // 仅切换全局 midnight_mode，不动任何模式的编排
    let mode_only = explicit_mm.is_some() && !has_mapping_fields;
    if mode_only {
        let new_mm = explicit_mm.unwrap_or(stored_mm);
        let next_state = assemble_emby_views_state(mode_map, new_mm);
        set_state(&st.pool, &skey, &next_state).await?;
        st.cache.invalidate_all();
        return Ok(Json(json!({
            "ok": true,
            "midnight_mode": new_mm,
        })));
    }

    let mut cur_mode = if body.reset {
        // 仅重置当前模式映射，不动其他模式
        default_mode_mapping_obj()
    } else {
        mode_map
            .get(target_mode)
            .and_then(Value::as_object)
            .cloned()
            .unwrap_or_else(default_mode_mapping_obj)
    };

    if !body.reset {
        if let Some(ref ord) = body.order {
            cur_mode.insert("order".into(), json!(clean_dedup_strings(ord)));
        }
        if let Some(ref hid) = body.hidden {
            cur_mode.insert("hidden".into(), json!(clean_dedup_strings(hid)));
        }
        if let Some(ref gran) = body.granularity {
            let g = gran.trim().to_ascii_lowercase();
            if matches!(g.as_str(), "fine" | "coarse") {
                cur_mode.insert("granularity".into(), json!(g));
            }
        }
        if let Some(ref dm_patch) = body.display_modes {
            let mut merged_dm = default_display_modes_map();
            if let Some(existing_dm) = cur_mode.get("display_modes").and_then(Value::as_object) {
                for (k, v) in existing_dm {
                    merged_dm.insert(k.clone(), v.clone());
                }
            }
            for (k, v) in dm_patch {
                let ks = k.trim();
                let vs = v.trim().to_ascii_lowercase();
                let allowed_key = merged_dm.contains_key(ks)
                    || AV_CATEGORY_TREE.iter().any(|(g, _)| *g == ks);
                if allowed_key && matches!(vs.as_str(), "flat" | "boxsets") {
                    merged_dm.insert(ks.to_string(), json!(vs));
                }
            }
            cur_mode.insert("display_modes".into(), Value::Object(merged_dm));
        }
        if let Some(ref pb) = body.promoted_boxsets {
            cur_mode.insert("promoted_boxsets".into(), json!(clean_dedup_strings(pb)));
        }
        if let Some(ref dn_patch) = body.display_names {
            // 增量合并：非空更新重命名，空串删除恢复原名，未传键保留不动
            let mut merged_dn = cur_mode
                .get("display_names")
                .and_then(Value::as_object)
                .cloned()
                .unwrap_or_default();
            for (k, v) in dn_patch {
                let ks = k.trim();
                if ks.is_empty() {
                    continue;
                }
                let vs = v.trim();
                if vs.is_empty() {
                    merged_dn.remove(ks);
                } else {
                    let clipped: String = vs.chars().take(40).collect();
                    merged_dn.insert(ks.to_string(), json!(clipped));
                }
            }
            cur_mode.insert("display_names".into(), Value::Object(merged_dn));
        }
    }

    mode_map.insert(target_mode.to_string(), Value::Object(cur_mode.clone()));
    // 仅当请求显式传了 midnight_mode 才更新全局 midnight_mode，否则保持原值
    let new_mm = explicit_mm.unwrap_or(stored_mm);
    let next_state = assemble_emby_views_state(mode_map, new_mm);

    set_state(&st.pool, &skey, &next_state).await?;
    st.cache.invalidate_all();

    Ok(Json(json!({
        "ok": true,
        "space": scope.as_str(),
        "adult_mode": scope.adult_mode(),
        "midnight_mode": new_mm,
        "mapping_mode": target_mode,
        "order": cur_mode.get("order").cloned().unwrap_or_else(|| json!([])),
        "hidden": cur_mode.get("hidden").cloned().unwrap_or_else(|| json!([])),
        "granularity": cur_mode.get("granularity").cloned().unwrap_or_else(|| json!("fine")),
        "display_modes": cur_mode.get("display_modes").cloned().unwrap_or_else(|| json!({})),
        "promoted_boxsets": cur_mode.get("promoted_boxsets").cloned().unwrap_or_else(|| json!([])),
        "display_names": cur_mode.get("display_names").cloned().unwrap_or_else(|| json!({})),
        "settings": Value::Object(cur_mode),
    })))
}

async fn get_sync_policy(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
) -> VlResult<Json<Value>> {
    let _user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    build_sync_policy_response(&st).await
}

async fn save_sync_policy(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<SyncPolicyBody>,
) -> VlResult<Json<Value>> {
    let _user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;

    if let Some(days) = body.watch_interval_days {
        let mut ps = get_state(&st.pool, "provider_settings")
            .await?
            .and_then(|v| v.as_object().cloned())
            .unwrap_or_default();
        ps.insert(
            "watch_interval_hours".into(),
            json!((days.max(0.0) * 24.0).round() as i64),
        );
        set_state(&st.pool, "provider_settings", &Value::Object(ps)).await?;
    }

    let mut sp = get_state(&st.pool, "sync_policy_settings")
        .await?
        .and_then(|v| v.as_object().cloned())
        .unwrap_or_default();
    if let Some(v) = body.today_watch_interval_hours {
        sp.insert("today_watch_interval_hours".into(), json!(v.max(0)));
    }
    if let Some(v) = body.sync_interval_hours {
        sp.insert("sync_interval_hours".into(), json!(v.max(1)));
    }
    if let Some(v) = body.event_notify_enabled {
        sp.insert("event_notify_enabled".into(), json!(v));
    }
    if let Some(v) = body.on_demand_query_enabled {
        sp.insert("on_demand_query_enabled".into(), json!(v));
    }
    if let Some(v) = body.auto_relogin_enabled {
        sp.insert("auto_relogin_enabled".into(), json!(v));
    }
    set_state(&st.pool, "sync_policy_settings", &Value::Object(sp)).await?;
    st.cache.invalidate_all();

    build_sync_policy_response(&st).await
}

async fn build_sync_policy_response(st: &WebState) -> VlResult<Json<Value>> {
    let ps = get_state(&st.pool, "provider_settings")
        .await?
        .unwrap_or_else(|| json!({}));
    let sp = get_state(&st.pool, "sync_policy_settings")
        .await?
        .unwrap_or_else(|| json!({}));
    let wt_hours = ps
        .get("watch_interval_hours")
        .and_then(Value::as_i64)
        .unwrap_or(168);
    let sync_hours = sp
        .get("sync_interval_hours")
        .and_then(Value::as_i64)
        .unwrap_or(st.cfg.sync_interval_hours as i64);
    Ok(Json(json!({
        "watch_interval_hours": wt_hours,
        "watch_interval_days": if wt_hours > 0 { ((wt_hours as f64 / 24.0) * 100.0).round() / 100.0 } else { 0.0 },
        "today_watch_interval_hours": sp.get("today_watch_interval_hours").and_then(Value::as_i64).unwrap_or(6),
        "sync_interval_hours": sync_hours,
        "event_notify_enabled": sp.get("event_notify_enabled").and_then(Value::as_bool).unwrap_or(true),
        "on_demand_query_enabled": sp.get("on_demand_query_enabled").and_then(Value::as_bool).unwrap_or(true),
        "auto_relogin_enabled": sp.get("auto_relogin_enabled").and_then(Value::as_bool).unwrap_or(true),
        "cache_days": ps.get("cache_days").and_then(Value::as_i64).unwrap_or(30),
        "missing_cache_days": ps.get("missing_cache_days").and_then(Value::as_i64).unwrap_or(7),
        "last_watch_probe_at": ps.get("last_watch_probe_at"),
        "last_today_watch_probe_at": sp.get("last_today_watch_probe_at"),
        "last_today_watch_summary": sp.get("last_today_watch_summary").cloned().unwrap_or_else(|| json!({})),
    })))
}

async fn get_backup_settings(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
) -> VlResult<Json<Value>> {
    let _user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let val = get_state(&st.pool, "backup_settings")
        .await?
        .unwrap_or_else(|| {
            json!({
                "enabled": false,
                "interval_hours": 24,
                "max_keep": 3,
                "destinations": [],
            })
        });
    Ok(Json(super::sanitize_backup_settings(&val)))
}

async fn save_backup_settings(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<Value>,
) -> VlResult<Json<Value>> {
    let _user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let patch = body
        .as_object()
        .ok_or_else(|| VlError::BadRequest("请求体必须是 JSON 对象".into()))?;
    let mut cur = get_state(&st.pool, "backup_settings")
        .await?
        .and_then(|v| v.as_object().cloned())
        .unwrap_or_default();
    let old_dests_by_id: HashMap<String, Value> = cur
        .get("destinations")
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(|d| {
                    d.get("id")
                        .and_then(Value::as_str)
                        .map(|id| (id.to_string(), d.clone()))
                })
                .collect()
        })
        .unwrap_or_default();

    for (k, v) in patch {
        if k == "password" || k == "password_enc" || k.starts_with('_') {
            continue;
        }
        if k == "destinations" {
            if let Some(arr) = v.as_array() {
                let mut clean_dests = Vec::with_capacity(arr.len());
                for item in arr {
                    if let Some(mut d) = item.as_object().cloned() {
                        let did = d.get("id").and_then(Value::as_str).unwrap_or("").to_string();
                        if let Some(raw_pw) = d.remove("password").and_then(|x| x.as_str().map(ToOwned::to_owned)) {
                            if !raw_pw.is_empty() {
                                let enc = vl_core::vault::encrypt_password(Some(&st.cfg.secret_dir), &raw_pw)
                                    .map_err(|e| VlError::Internal(format!("加密 WebDAV 密码失败: {e}")))?;
                                d.insert("password_enc".into(), json!(enc));
                            }
                        } else if !d.contains_key("password_enc") {
                            if let Some(old_enc) = old_dests_by_id
                                .get(&did)
                                .and_then(|o| o.get("password_enc"))
                                .cloned()
                            {
                                d.insert("password_enc".into(), old_enc);
                            }
                        }
                        d.remove("password_enc_configured");
                        clean_dests.push(Value::Object(d));
                    }
                }
                cur.insert(k.clone(), Value::Array(clean_dests));
                continue;
            }
        }
        cur.insert(k.clone(), v.clone());
    }
    let next = Value::Object(cur);
    set_state(&st.pool, "backup_settings", &next).await?;
    st.cache.invalidate_all();
    Ok(Json(json!({
        "ok": true,
        "settings": super::sanitize_backup_settings(&next),
    })))
}

async fn get_av_display(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
) -> VlResult<Json<Value>> {
    let _user = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let val = get_state(&st.pool, "av_display_settings")
        .await?
        .unwrap_or_else(|| json!({}));
    let obj = val.as_object();
    Ok(Json(json!({
        "hide_censored_after_cracked": obj.and_then(|m| m.get("hide_censored_after_cracked")).and_then(Value::as_bool).unwrap_or(false),
        "poster_layout_mode": obj.and_then(|m| m.get("poster_layout_mode")).and_then(Value::as_str).filter(|s| matches!(*s, "smart" | "landscape" | "portrait")).unwrap_or("smart"),
        "landscape_ratio": obj.and_then(|m| m.get("landscape_ratio")).and_then(Value::as_str).filter(|s| matches!(*s, "16:9" | "3:2")).unwrap_or("16:9"),
        "category_overrides": obj.and_then(|m| m.get("category_overrides")).filter(|v| v.is_object()).cloned().unwrap_or_else(|| json!({})),
    })))
}

async fn save_av_display(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<Value>,
) -> VlResult<Json<Value>> {
    let _user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let patch = body
        .as_object()
        .ok_or_else(|| VlError::BadRequest("请求体必须是 JSON 对象".into()))?;
    let mut cur = get_state(&st.pool, "av_display_settings")
        .await?
        .and_then(|v| v.as_object().cloned())
        .unwrap_or_default();
    for k in [
        "hide_censored_after_cracked",
        "poster_layout_mode",
        "landscape_ratio",
        "category_overrides",
    ] {
        if let Some(v) = patch.get(k) {
            cur.insert(k.into(), v.clone());
        }
    }
    let next = Value::Object(cur);
    set_state(&st.pool, "av_display_settings", &next).await?;
    st.cache.invalidate_all();
    let mut out = next.as_object().cloned().unwrap_or_default();
    out.insert("ok".into(), json!(true));
    Ok(Json(Value::Object(out)))
}

async fn get_vms(State(st): State<WebState>, headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>) -> VlResult<Json<Value>> {
    let _user = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let enabled = get_state(&st.pool, "virtual_media_source")
        .await?
        .and_then(|v| v.get("enabled").and_then(Value::as_bool))
        .unwrap_or(st.cfg.virtual_media_source);
    Ok(Json(json!({ "enabled": enabled, "virtual_media_source": enabled })))
}

async fn save_vms(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<ToggleBody>,
) -> VlResult<Json<Value>> {
    let _user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    set_state(
        &st.pool,
        "virtual_media_source",
        &json!({ "enabled": body.enabled }),
    )
    .await?;
    st.cache.invalidate_all();
    Ok(Json(json!({ "ok": true, "virtual_media_source": body.enabled })))
}

async fn get_cover_style(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
) -> VlResult<Json<Value>> {
    let _user = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let val = get_state(&st.pool, "cover_style_settings")
        .await?
        .unwrap_or_else(|| json!({}));
    let primary = val
        .get("primary")
        .and_then(Value::as_str)
        .filter(|s| matches!(*s, "arch" | "stack"))
        .unwrap_or("arch");
    let secondary = val
        .get("secondary")
        .and_then(Value::as_str)
        .filter(|s| matches!(*s, "arch" | "stack"))
        .unwrap_or("arch");
    let label_of = |s: &str| if s == "stack" { "叠影风" } else { "月洞风" };
    Ok(Json(json!({
        "primary": primary,
        "secondary": secondary,
        "primary_label": label_of(primary),
        "secondary_label": label_of(secondary),
        "options": [
            { "value": "arch", "label": "月洞风" },
            { "value": "stack", "label": "叠影风" },
        ],
        "primary_orientation": "landscape",
        "secondary_orientation": "portrait",
        "primary_size": [1600, 900],
        "secondary_size": [900, 1350],
        "note": "一级位置封面恒横版 1600×900，二级位置恒竖版 900×1350；二级升主后按一级横版显示、退回二级按竖版显示，层级跟当前位置走。均为自研生成，素材只取作品海报、不混子片单封面。三模式各自样本独立渲染，模式专属上传封面仍优先。切换保存后封面签名变化，播放器刷新即换图。",
    })))
}

async fn save_cover_style(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<Value>,
) -> VlResult<Json<Value>> {
    let _user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    set_state(&st.pool, "cover_style_settings", &body).await?;
    st.cache.invalidate_all();
    Ok(Json(json!({ "ok": true, "cover_style": body })))
}

async fn get_mapping_sublists(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Query(q): Query<SpaceQuery>,
) -> VlResult<Json<Value>> {
    let user = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let stored = get_state(&st.pool, &personal_state_key_for(&user, "emby_views_settings"))
        .await?
        .unwrap_or_else(|| json!({}));
    let stored_mm = stored
        .as_object()
        .map(stored_midnight_mode_from)
        .unwrap_or("living_room");
    let mode_key = q
        .space
        .as_deref()
        .or(q.adult_mode.as_deref())
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .and_then(|s| normalize_mapping_mode_str(Some(s)))
        .unwrap_or(stored_mm);
    let scope = scope_from_mapping_mode(mode_key);
    enforce_space(&user, scope)?;

    let vcfg = parse_mode_views_cfg(&stored, scope);
    let ctx = load_mapping_ctx(&st.pool, scope, vcfg.clone(), &user).await?;
    let promoted_set: HashSet<&str> = vcfg.promoted_boxsets.iter().map(String::as_str).collect();
    let sublist_settings_raw = vcfg
        .raw_mode_cfg
        .get("sublist_settings")
        .cloned()
        .unwrap_or_else(|| json!({}));

    if scope == SpaceScope::Av {
        let hide_censored = get_state(&st.pool, "av_display_settings")
            .await
            .ok()
            .flatten()
            .and_then(|v| v.get("hide_censored_after_cracked").and_then(Value::as_bool))
            .unwrap_or(false);
        let av_counts = count_av_categories_folded(&st.pool, hide_censored).await;
        let mut containers_av = Vec::new();

        for (ckey, cname, cdesc) in [
            ("track", "追看", "追看合集内子片单编排（观看中 / 待观看 / 观看历史）"),
            ("mine", "我的", "我的合集内子片单编排（作品收藏 / 百看不厌 / 评分中心）"),
            ("my", "自定义片单", "AV 自定义/智能片单编排"),
        ] {
            let raw_bs = ctx.root_boxsets_all_for_container(ckey, &user);
            let scfg = vcfg.sublist_settings.get(ckey);
            let hset = if ckey == "my" {
                &ctx.collections_hidden
            } else {
                static EMPTY_HS: LazyLock<HashSet<String>> = LazyLock::new(HashSet::new);
                scfg.map(|s| &s.hidden).unwrap_or(&*EMPTY_HS)
            };
            let pv_set = scfg.map(|s| &s.promoted_visible);
            let items: Vec<Value> = raw_bs
                .into_iter()
                .map(|bs| {
                    let is_prom = promoted_set.contains(bs.id.as_str());
                    let pv = pv_set.map(|p| p.contains(&bs.id)).unwrap_or(false);
                    let disp = mapping_display_name(&vcfg.display_names, &bs.id, &bs.name);
                    json!({
                        "id": bs.id,
                        "name": bs.name,
                        "original_name": bs.name,
                        "display_name": disp,
                        "is_renamed": disp != bs.name,
                        "kind": if ckey == "my" {
                            if bs.id.starts_with(USER_SMART_PREFIX) { "smart_rule" } else { "custom" }
                        } else {
                            "sublist"
                        },
                        "count": bs.child_count,
                        "visible": !hset.contains(&bs.id) && !(is_prom && !pv),
                        "deletable": ckey == "my",
                        "can_promote": true,
                        "promoted": is_prom,
                    })
                })
                .collect();
            let cdisp = mapping_display_name(&vcfg.display_names, cname, cname);
            containers_av.push(json!({
                "key": ckey,
                "name": cdisp,
                "active": true,
                "visible": true,
                "desc": cdesc,
                "count": items.len(),
                "items": items,
            }));
        }

        for (idx, &(gname, kids)) in AV_CATEGORY_TREE.iter().enumerate() {
            if av_counts.get(gname).copied().unwrap_or(0) <= 0 {
                continue;
            }
            let ckey = format!("av_grp_{idx:02}");
            let scfg = vcfg.sublist_settings.get(&ckey);
            let rank: HashMap<&str, usize> = scfg
                .map(|s| {
                    s.order
                        .iter()
                        .enumerate()
                        .map(|(i, x)| (x.as_str(), i))
                        .collect()
                })
                .unwrap_or_default();
            let mut items_av: Vec<(usize, usize, Value)> = Vec::new();
            for (k_i, &kname) in kids.iter().enumerate() {
                let cnt_key = if kname == "中文字幕" && gname == "日系 AV" {
                    "日系 AV|zh"
                } else {
                    kname
                };
                let cnt = av_counts.get(cnt_key).copied().unwrap_or(0);
                if cnt <= 0 {
                    continue;
                }
                let Some(vidx) = AV_VIRTUAL_LIBRARIES.iter().position(|&x| x == kname) else {
                    continue;
                };
                let cid = format!("av_cat_{vidx:02}");
                let is_prom = promoted_set.contains(cid.as_str());
                let is_hidden = scfg.map(|s| s.hidden.contains(&cid)).unwrap_or(false);
                let pv = scfg.map(|s| s.promoted_visible.contains(&cid)).unwrap_or(false);
                let rk = rank.get(cid.as_str()).copied().unwrap_or(99);
                let disp = mapping_display_name(&vcfg.display_names, &cid, kname);
                items_av.push((
                    rk,
                    k_i,
                    json!({
                        "id": cid,
                        "name": kname,
                        "original_name": kname,
                        "display_name": disp,
                        "is_renamed": disp != kname,
                        "kind": "sublist",
                        "count": cnt,
                        "visible": !is_hidden && !(is_prom && !pv),
                        "deletable": false,
                        "can_promote": true,
                        "promoted": is_prom,
                    }),
                ));
            }
            items_av.sort_by(|a, b| a.0.cmp(&b.0).then_with(|| a.1.cmp(&b.1)));
            let items: Vec<Value> = items_av.into_iter().map(|(_, _, v)| v).collect();
            let gdisp = mapping_display_name(&vcfg.display_names, gname, gname);
            containers_av.push(json!({
                "key": ckey,
                "name": gdisp,
                "active": true,
                "visible": true,
                "desc": "AV 一级合集内二级分类编排",
                "count": items.len(),
                "items": items,
            }));
        }

        return Ok(Json(json!({
            "space": "av",
            "adult_mode": "av",
            "promoted_boxsets": vcfg.promoted_boxsets,
            "containers": containers_av,
            "sublist_settings": sublist_settings_raw,
        })));
    }

    // 常规 / 午夜空间：对齐 Python _get_all_mapping_sublists_uncached，按左侧栏顺序输出全部合集容器
    let mut defs: Vec<(&str, String, bool, &str, bool)> = Vec::new();
    let push_def = |list: &mut Vec<(&str, String, bool, &str, bool)>,
                    ckey: &'static str,
                    orig_name: &str,
                    default_dm: &str,
                    desc: &'static str| {
        let disp = mapping_display_name(&vcfg.display_names, orig_name, orig_name);
        let active = vcfg.dm(orig_name, default_dm) == "boxsets";
        let visible = !vcfg.hidden.contains(orig_name);
        list.push((ckey, disp, active, desc, visible));
    };

    push_def(&mut defs, "track", "追看", "boxsets", "追看合集内子片单编排（观看中 / 待观看 / 观看历史）");
    push_def(&mut defs, "mine", "我的", "boxsets", "我的合集内子片单编排（我的收藏 / 百看不厌 / 评分中心）");
    if scope == SpaceScope::Regular {
        push_def(&mut defs, "subs", "订阅中心", "boxsets", "订阅中心合集内子片单编排");
        defs.push((
            "calendar",
            "播出日历".to_string(),
            true,
            "周一到周日 7 天追更日历子片单编排",
            true,
        ));
        push_def(&mut defs, "my", "自定义片单", "boxsets", "自定义片单与智能规则片单编排");
        if vcfg.granularity == "coarse" {
            for &(grp, ckey) in TOP_GROUP_CONTAINER_KEYS {
                push_def(&mut defs, ckey, grp, "boxsets", "一级大类地区/子分类片单编排");
            }
        } else {
            push_def(&mut defs, "chinese_movies", "华语电影", "flat", "华语电影地区子片单编排");
            push_def(&mut defs, "foreign_movies", "外语电影", "flat", "外语电影地区子片单编排");
        }
    } else {
        // 午夜模式：与 Python _get_all_mapping_sublists_uncached 一致输出 5 个合集容器
        push_def(&mut defs, "subs", "订阅中心", "flat", "订阅中心合集内子片单编排");
        defs.push((
            "calendar",
            "播出日历".to_string(),
            false,
            "周一到周日 7 天追更日历子片单编排",
            false,
        ));
        push_def(&mut defs, "midnight", "午夜剧场", "boxsets", "午夜剧场子片单（艺术情色/感官三级/地区/情色高分）编排");
    }

    let mut containers = Vec::new();
    for (ckey, cname, is_active, cdesc, cvisible) in defs {
        let raw_list = ctx.root_boxsets_all_for_container(ckey, &user);
        let scfg = vcfg.sublist_settings.get(ckey);
        let parent_displayed = parent_id_for_container_key(ckey)
            .map(|pid| promoted_parent_displayed(&pid, &vcfg, scope))
            .unwrap_or(true);
        let items: Vec<Value> = raw_list
            .into_iter()
            .map(|it| {
                let is_prom = promoted_set.contains(it.id.as_str());
                let is_hidden = if ckey == "my" {
                    ctx.collections_hidden.contains(&it.id)
                        || scfg.map(|s| s.hidden.contains(&it.id)).unwrap_or(false)
                } else {
                    scfg.map(|s| s.hidden.contains(&it.id)).unwrap_or(false)
                };
                let pv = scfg.map(|s| s.promoted_visible.contains(&it.id)).unwrap_or(false);
                let (kind, deletable) = if it.id.starts_with(COL_PREFIX) {
                    ("custom", ckey == "my")
                } else if it.id.starts_with(USER_SMART_PREFIX) {
                    ("smart_rule", ckey == "my")
                } else {
                    ("sublist", false)
                };
                let disp = mapping_display_name(&vcfg.display_names, &it.id, &it.name);
                json!({
                    "id": it.id,
                    "name": it.name,
                    "original_name": it.name,
                    "display_name": disp,
                    "is_renamed": disp != it.name,
                    "kind": kind,
                    "count": it.child_count,
                    "visible": !is_hidden && !(is_prom && parent_displayed && !pv),
                    "deletable": deletable,
                    "can_promote": true,
                    "promoted": is_prom,
                })
            })
            .collect();
        containers.push(json!({
            "key": ckey,
            "name": cname,
            "active": is_active,
            "visible": cvisible,
            "desc": cdesc,
            "count": items.len(),
            "items": items,
            "settings": sublist_settings_raw.get(ckey).cloned().unwrap_or_else(|| json!({})),
        }));
    }

    Ok(Json(json!({
        "space": scope.as_str(),
        "adult_mode": scope.adult_mode(),
        "promoted_boxsets": vcfg.promoted_boxsets,
        "containers": containers,
        "sublist_settings": sublist_settings_raw,
    })))
}

async fn save_mapping_sublist(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(container_key): Path<String>,
    Query(q): Query<SpaceQuery>,
    Json(body): Json<SublistSaveBody>,
) -> VlResult<Json<Value>> {
    let user = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let ckey = container_key.trim().to_string();
    if ckey != "my"
        && !VALID_SUBLIST_CONTAINERS.contains(&ckey.as_str())
        && !ckey.starts_with("av_grp_")
    {
        return Err(VlError::BadRequest(format!("unknown container_key: {ckey}")));
    }

    let skey = personal_state_key_for(&user, "emby_views_settings");
    let stored = get_state(&st.pool, &skey)
        .await?
        .and_then(|v| v.as_object().cloned())
        .unwrap_or_default();
    let stored_mm = stored_midnight_mode_from(&stored);

    let mode_key = body
        .space
        .as_deref()
        .or(body.adult_mode.as_deref())
        .or(q.space.as_deref())
        .or(q.adult_mode.as_deref())
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .and_then(|s| normalize_mapping_mode_str(Some(s)))
        .unwrap_or(stored_mm);
    let scope = scope_from_mapping_mode(mode_key);
    enforce_space(&user, scope)?;

    let clean_order = clean_dedup_strings(&body.order);
    let clean_hidden = clean_dedup_strings(&body.hidden);
    let hidden_set: HashSet<&str> = clean_hidden.iter().map(String::as_str).collect();

    let mut mode_map = ensure_all_mode_mappings(&stored);
    let mut cur_mode = mode_map
        .get(mode_key)
        .and_then(Value::as_object)
        .cloned()
        .unwrap_or_else(default_mode_mapping_obj);

    let promoted_set: HashSet<String> = cur_mode
        .get("promoted_boxsets")
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(Value::as_str)
                .map(|s| s.trim().to_string())
                .filter(|s| !s.is_empty())
                .collect()
        })
        .unwrap_or_default();

    let promoted_visible: Vec<String> = clean_order
        .iter()
        .filter(|x| promoted_set.contains(x.as_str()) && !hidden_set.contains(x.as_str()))
        .cloned()
        .collect();

    let mut sublists = cur_mode
        .get("sublist_settings")
        .and_then(Value::as_object)
        .cloned()
        .unwrap_or_default();
    sublists.insert(
        ckey.clone(),
        json!({
            "order": clean_order,
            "hidden": clean_hidden,
            "promoted_visible": promoted_visible,
            "order_manual": true,
        }),
    );
    cur_mode.insert("sublist_settings".into(), Value::Object(sublists));
    if let Some(ref dn_in) = body.display_names {
        let mut dn_map = cur_mode
            .get("display_names")
            .and_then(Value::as_object)
            .cloned()
            .unwrap_or_default();
        for (raw_k, raw_v) in dn_in {
            let k = raw_k.trim();
            if k.is_empty() {
                continue;
            }
            let v: String = raw_v.trim().chars().take(48).collect();
            if v.is_empty() {
                dn_map.remove(k);
            } else {
                dn_map.insert(k.to_string(), Value::String(v));
            }
        }
        cur_mode.insert("display_names".into(), Value::Object(dn_map));
    }
    mode_map.insert(mode_key.to_string(), Value::Object(cur_mode));

    let next_views = assemble_emby_views_state(mode_map, stored_mm);
    set_state(&st.pool, &skey, &next_views).await?;

    // 当 ckey == "my" 时，同步写入 collections_order（使用标准三模式键并同步顶层 order/hidden）
    if ckey == "my" {
        let co_key = personal_state_key_for(&user, "collections_order");
        let existing_co = get_state(&st.pool, &co_key)
            .await?
            .and_then(|v| v.as_object().cloned())
            .unwrap_or_default();
        let mut co_modes = serde_json::Map::new();
        for sp in SpaceScope::ALL {
            let mk = mapping_mode_key(sp);
            let leg = sp.as_str();
            let chosen = existing_co
                .get("mode_orders")
                .and_then(Value::as_object)
                .and_then(|m| {
                    m.get(mk)
                        .and_then(Value::as_object)
                        .or_else(|| m.get(leg).and_then(Value::as_object))
                })
                .unwrap_or(&existing_co);
            let parse_arr = |field: &str| -> Vec<String> {
                chosen
                    .get(field)
                    .and_then(Value::as_array)
                    .map(|arr| {
                        arr.iter()
                            .filter_map(Value::as_str)
                            .map(|s| s.trim().to_string())
                            .filter(|s| !s.is_empty())
                            .collect()
                    })
                    .unwrap_or_default()
            };
            co_modes.insert(
                mk.to_string(),
                json!({
                    "order": clean_dedup_strings(&parse_arr("order")),
                    "hidden": clean_dedup_strings(&parse_arr("hidden")),
                }),
            );
        }
        co_modes.insert(
            mode_key.to_string(),
            json!({ "order": clean_order, "hidden": clean_hidden }),
        );
        let top_src = co_modes
            .get(stored_mm)
            .and_then(Value::as_object)
            .cloned()
            .unwrap_or_default();
        let next_co = json!({
            "order": top_src.get("order").cloned().unwrap_or_else(|| json!(clean_order)),
            "hidden": top_src.get("hidden").cloned().unwrap_or_else(|| json!(clean_hidden)),
            "mode_orders": Value::Object(co_modes),
        });
        set_state(&st.pool, &co_key, &next_co).await?;
    }

    st.cache.invalidate_all();

    Ok(Json(json!({
        "ok": true,
        "container_key": ckey,
        "order": clean_order,
        "hidden": clean_hidden,
    })))
}

async fn promote_boxset(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<PromoteBoxsetBody>,
) -> VlResult<Json<Value>> {
    let user = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let bid = body.id.trim().to_string();
    if bid.is_empty() {
        return Err(VlError::BadRequest("boxset_id required".into()));
    }

    let skey = personal_state_key_for(&user, "emby_views_settings");
    let stored = get_state(&st.pool, &skey)
        .await?
        .and_then(|v| v.as_object().cloned())
        .unwrap_or_default();
    let stored_mm = stored_midnight_mode_from(&stored);

    let mode_key = body
        .space
        .as_deref()
        .or(body.adult_mode.as_deref())
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .and_then(|s| normalize_mapping_mode_str(Some(s)))
        .unwrap_or(stored_mm);
    let scope = scope_from_mapping_mode(mode_key);
    enforce_space(&user, scope)?;

    let mut mode_map = ensure_all_mode_mappings(&stored);
    let mut cur_mode = mode_map
        .get(mode_key)
        .and_then(Value::as_object)
        .cloned()
        .unwrap_or_else(default_mode_mapping_obj);

    let mut promoted: Vec<String> = cur_mode
        .get("promoted_boxsets")
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(Value::as_str)
                .map(|s| s.trim().to_string())
                .filter(|s| !s.is_empty())
                .collect()
        })
        .unwrap_or_default();

    if body.promoted {
        if !promoted.contains(&bid) {
            promoted.push(bid.clone());
        }
        // 升主即补进主映射 order，确保刷新不丢位置（对齐 Python v2.4.1）
        let mut order: Vec<String> = cur_mode
            .get("order")
            .and_then(Value::as_array)
            .map(|arr| {
                arr.iter()
                    .filter_map(Value::as_str)
                    .map(|s| s.trim().to_string())
                    .filter(|s| !s.is_empty())
                    .collect()
            })
            .unwrap_or_default();
        if !order.contains(&bid) {
            order.push(bid.clone());
            cur_mode.insert("order".into(), json!(order));
        }
    } else {
        promoted.retain(|x| x != &bid);
    }

    // 清理各容器 sublist_settings 中该项的 promoted_visible 覆盖
    if let Some(ss) = cur_mode
        .get_mut("sublist_settings")
        .and_then(Value::as_object_mut)
    {
        for val in ss.values_mut() {
            if let Some(obj) = val.as_object_mut() {
                if let Some(pv) = obj.get_mut("promoted_visible").and_then(Value::as_array_mut) {
                    pv.retain(|x| x.as_str().map(str::trim) != Some(bid.as_str()));
                }
            }
        }
    }

    cur_mode.insert("promoted_boxsets".into(), json!(promoted));
    mode_map.insert(mode_key.to_string(), Value::Object(cur_mode));
    let next_views = assemble_emby_views_state(mode_map, stored_mm);
    set_state(&st.pool, &skey, &next_views).await?;
    st.cache.invalidate_all();

    Ok(Json(json!({
        "ok": true,
        "id": bid,
        "boxset_id": bid,
        "promoted": body.promoted,
        "promoted_boxsets": promoted,
    })))
}

// ---------------------------------------------------------------------------
// 运行时配置总览与保存（GET/POST /api/v1/settings/runtime-config）
// ---------------------------------------------------------------------------

#[derive(Clone, Copy)]
enum RuntimeFieldKind {
    Text,
    Url,
    Proxy,
    Host,
    Int { min: i64, max: i64 },
    Secret,
}

#[derive(Clone, Copy)]
struct RuntimeFieldSpec {
    key: &'static str,
    secret: bool,
    kind: RuntimeFieldKind,
}

const RUNTIME_FIELDS: &[RuntimeFieldSpec] = &[
    RuntimeFieldSpec { key: "http_proxy", secret: false, kind: RuntimeFieldKind::Proxy },
    RuntimeFieldSpec { key: "https_proxy", secret: false, kind: RuntimeFieldKind::Proxy },
    RuntimeFieldSpec { key: "no_proxy", secret: false, kind: RuntimeFieldKind::Text },
    RuntimeFieldSpec { key: "mp_base_url", secret: false, kind: RuntimeFieldKind::Url },
    RuntimeFieldSpec { key: "mp_api_token", secret: true, kind: RuntimeFieldKind::Secret },
    RuntimeFieldSpec { key: "emby_new_host", secret: false, kind: RuntimeFieldKind::Url },
    RuntimeFieldSpec { key: "emby_new_apikey", secret: true, kind: RuntimeFieldKind::Secret },
    RuntimeFieldSpec { key: "emby_server_name", secret: false, kind: RuntimeFieldKind::Text },
    RuntimeFieldSpec { key: "emby_username", secret: false, kind: RuntimeFieldKind::Text },
    RuntimeFieldSpec { key: "emby_password", secret: true, kind: RuntimeFieldKind::Secret },
    RuntimeFieldSpec { key: "mount_lan_host", secret: false, kind: RuntimeFieldKind::Host },
    RuntimeFieldSpec { key: "mount_tailscale_host", secret: false, kind: RuntimeFieldKind::Host },
    RuntimeFieldSpec {
        key: "sync_interval_hours",
        secret: false,
        kind: RuntimeFieldKind::Int { min: 1, max: 168 },
    },
    RuntimeFieldSpec {
        key: "mp_sync_interval_minutes",
        secret: false,
        kind: RuntimeFieldKind::Int { min: 5, max: 1440 },
    },
];

fn runtime_field_spec(key: &str) -> Option<&'static RuntimeFieldSpec> {
    RUNTIME_FIELDS.iter().find(|f| f.key == key)
}

fn runtime_env_original(cfg: &vl_core::AppConfig, key: &str) -> Value {
    let env_or = |a: &str, b: &str| {
        std::env::var(a)
            .or_else(|_| std::env::var(b))
            .unwrap_or_default()
    };
    match key {
        "emby_server_name" => json!(cfg.emby_server_name),
        "emby_username" => json!(cfg.emby_username),
        "emby_password" => json!(cfg.emby_password),
        "mount_lan_host" => json!(cfg.mount_lan_host),
        "mount_tailscale_host" => json!(cfg.mount_tailscale_host),
        "emby_new_host" => json!(cfg.emby_new_host),
        "emby_new_apikey" => json!(cfg.emby_new_apikey),
        "mp_base_url" => json!(cfg.mp_base_url),
        "mp_api_token" => json!(cfg.mp_api_token),
        "sync_interval_hours" => json!(cfg.sync_interval_hours as i64),
        "mp_sync_interval_minutes" => json!(cfg.mp_sync_interval_minutes as i64),
        "http_proxy" => json!(env_or("HTTP_PROXY", "http_proxy")),
        "https_proxy" => json!(env_or("HTTPS_PROXY", "https_proxy")),
        "no_proxy" => json!(env_or("NO_PROXY", "no_proxy")),
        _ => json!(""),
    }
}

fn unwrap_runtime_state(raw: Option<Value>) -> (serde_json::Map<String, Value>, i64) {
    let Some(Value::Object(obj)) = raw else {
        return (serde_json::Map::new(), 0);
    };
    let rev = obj.get("_rev").and_then(Value::as_i64).unwrap_or(0);
    let mut data = serde_json::Map::new();
    for (k, v) in obj {
        if matches!(k.as_str(), "_vl_envelope" | "_rev") {
            continue;
        }
        if runtime_field_spec(&k).is_some() {
            data.insert(k, v);
        }
    }
    (data, rev)
}

fn validate_runtime_field(spec: &RuntimeFieldSpec, raw: &Value) -> VlResult<Option<Value>> {
    match spec.kind {
        RuntimeFieldKind::Int { min, max } => {
            let parsed = if let Some(n) = raw.as_i64() {
                n
            } else if let Some(s) = raw.as_str() {
                s.trim()
                    .parse::<i64>()
                    .map_err(|_| VlError::BadRequest(format!("{} 必须是整数", spec.key)))?
            } else {
                return Err(VlError::BadRequest(format!("{} 必须是整数", spec.key)));
            };
            if parsed < min || parsed > max {
                return Err(VlError::BadRequest(format!(
                    "{} 须在 {min}–{max} 之间",
                    spec.key
                )));
            }
            Ok(Some(json!(parsed)))
        }
        RuntimeFieldKind::Secret => {
            let s = raw.as_str().unwrap_or("").trim();
            if s.is_empty() {
                Ok(None)
            } else {
                Ok(Some(json!(s)))
            }
        }
        RuntimeFieldKind::Url => {
            let s = raw.as_str().unwrap_or("").trim();
            if s.is_empty() {
                return Ok(None);
            }
            let u = validate_upstream_url(s)
                .map_err(|e| VlError::BadRequest(format!("{} 无效：{e}", spec.key)))?;
            Ok(Some(json!(u.as_str().trim_end_matches('/'))))
        }
        RuntimeFieldKind::Proxy => {
            let s = raw.as_str().unwrap_or("").trim();
            if s.is_empty() {
                return Ok(None);
            }
            let parsed = reqwest::Url::parse(s).map_err(|_| {
                VlError::BadRequest(format!("{} 须是 http(s):// 开头的完整地址", spec.key))
            })?;
            if !matches!(parsed.scheme(), "http" | "https") || parsed.host_str().is_none() {
                return Err(VlError::BadRequest(format!(
                    "{} 须是 http(s):// 开头的完整地址",
                    spec.key
                )));
            }
            Ok(Some(json!(s.trim_end_matches('/'))))
        }
        RuntimeFieldKind::Host => {
            let s = raw.as_str().unwrap_or("").trim();
            if s.is_empty() {
                return Ok(None);
            }
            if s.contains("://") || s.contains('/') || s.contains(' ') {
                return Err(VlError::BadRequest(format!(
                    "{} 须是主机:端口格式（如 192.168.31.107:18097），不要带 http:// 或路径",
                    spec.key
                )));
            }
            let (host_part, port_opt) = match s.rsplit_once(':') {
                Some((h, p)) => (h, Some(p)),
                None => (s, None),
            };
            if host_part.is_empty()
                || !host_part
                    .chars()
                    .all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '-'))
            {
                return Err(VlError::BadRequest(format!(
                    "{} 须是合法主机名或 IP",
                    spec.key
                )));
            }
            if let Some(p_str) = port_opt {
                let port: u16 = p_str.parse().map_err(|_| {
                    VlError::BadRequest(format!("{} 端口须在 1–65535 之间", spec.key))
                })?;
                if port == 0 {
                    return Err(VlError::BadRequest(format!(
                        "{} 端口须在 1–65535 之间",
                        spec.key
                    )));
                }
            }
            Ok(Some(json!(s)))
        }
        RuntimeFieldKind::Text => {
            let s = raw.as_str().unwrap_or("").trim();
            if matches!(spec.key, "emby_server_name" | "emby_username") && s.is_empty() {
                return Err(VlError::BadRequest(format!("{} 不能为空", spec.key)));
            }
            if s.is_empty() {
                Ok(None)
            } else {
                Ok(Some(json!(s)))
            }
        }
    }
}

fn runtime_kind_label(kind: RuntimeFieldKind) -> &'static str {
    match kind {
        RuntimeFieldKind::Text => "text",
        RuntimeFieldKind::Url => "url",
        RuntimeFieldKind::Proxy => "proxy",
        RuntimeFieldKind::Host => "host",
        RuntimeFieldKind::Int { .. } => "int",
        RuntimeFieldKind::Secret => "secret",
    }
}

fn db_display_redacted(url: &str) -> String {
    match reqwest::Url::parse(url) {
        Ok(u) => {
            let host = u.host_str().unwrap_or("");
            let port = u.port().map(|p| format!(":{p}")).unwrap_or_default();
            format!("{host}{port}{}", u.path())
        }
        Err(_) => String::new(),
    }
}

fn build_runtime_item(
    cfg: &vl_core::AppConfig,
    overrides: &serde_json::Map<String, Value>,
    key: &str,
    label: &str,
    note: &str,
    placeholder: &str,
) -> Value {
    let spec = runtime_field_spec(key).expect("known runtime field");
    let env_val = runtime_env_original(cfg, key);
    let override_raw = overrides.get(key);
    let overridden = override_raw
        .map(|v| match v {
            Value::Null => false,
            Value::String(s) => !s.trim().is_empty(),
            _ => true,
        })
        .unwrap_or(false);
    let mut decrypt_failed = false;
    if spec.secret && overridden {
        if let Some(raw_s) = override_raw.and_then(Value::as_str) {
            if matches!(
                vl_core::vault::inspect_secret_status(Some(&cfg.secret_dir), raw_s),
                vl_core::vault::SecretDecodeState::DecryptFailed
            ) {
                decrypt_failed = true;
            }
        }
    }
    let eff = if overridden {
        override_raw.cloned().unwrap_or(env_val.clone())
    } else {
        env_val.clone()
    };
    let env_non_empty = match &env_val {
        Value::Null => false,
        Value::String(s) => !s.trim().is_empty(),
        _ => true,
    };
    let configured = if decrypt_failed {
        env_non_empty
    } else {
        match &eff {
            Value::Null => false,
            Value::String(s) => !s.trim().is_empty(),
            _ => true,
        }
    };
    let source = if decrypt_failed {
        "密钥丢失，需重填"
    } else if overridden {
        "页面覆盖"
    } else if env_non_empty {
        "环境变量"
    } else {
        "未配置"
    };
    let secret_error = if decrypt_failed {
        Some(format!("密钥丢失，需要重新填写 {label}"))
    } else {
        None
    };
    let eff_note = if decrypt_failed {
        format!("⚠️ 密钥丢失，需要重新填写 {label}（旧密文无法解密，请确认已挂载 ./data/secrets:/data/secrets 后重新保存）")
    } else {
        note.to_string()
    };
    json!({
        "key": key,
        "label": label,
        "secret": spec.secret,
        "editable": true,
        "kind": runtime_kind_label(spec.kind),
        "value": if spec.secret { Value::Null } else { eff },
        "configured": configured,
        "decrypt_failed": decrypt_failed,
        "secret_error": secret_error,
        "overridden": overridden,
        "source": source,
        "note": eff_note,
        "placeholder": placeholder,
    })
}

fn build_readonly_item(
    key: &str,
    label: &str,
    value: Value,
    note: &str,
    configured: bool,
    secret: bool,
) -> Value {
    json!({
        "key": key,
        "label": label,
        "secret": secret,
        "editable": false,
        "kind": "readonly",
        "value": if secret { Value::Null } else { value },
        "configured": configured,
        "overridden": false,
        "source": "环境变量 / compose",
        "note": note,
        "placeholder": "",
    })
}

async fn build_runtime_config_response(st: &WebState) -> VlResult<Value> {
    let raw_rc = get_state(&st.pool, "runtime_config").await?;
    let (overrides, rev) = unwrap_runtime_state(raw_rc);

    let tmdb_db_key = get_state(&st.pool, "tmdb_settings")
        .await?
        .and_then(|v| v.get("api_key").and_then(Value::as_str).map(str::trim).map(ToOwned::to_owned))
        .unwrap_or_default();
    let tmdb_configured = !tmdb_db_key.is_empty() || !st.cfg.tmdb_api_key.trim().is_empty();
    let tmdb_overridden = !tmdb_db_key.is_empty();
    let tmdb_source = if tmdb_overridden {
        "页面覆盖"
    } else if !st.cfg.tmdb_api_key.trim().is_empty() {
        "环境变量"
    } else {
        "未配置"
    };

    let bk = get_state(&st.pool, "backup_settings")
        .await?
        .unwrap_or_else(|| json!({ "enabled": false, "interval_hours": 24, "max_keep": 3 }));
    let pv = get_state(&st.pool, "provider_settings")
        .await?
        .unwrap_or_else(|| json!({}));
    let vms = get_state(&st.pool, "virtual_media_source")
        .await?
        .and_then(|v| v.get("enabled").and_then(Value::as_bool))
        .unwrap_or(st.cfg.virtual_media_source);
    let trakt = get_state(&st.pool, "trakt_settings")
        .await?
        .unwrap_or_else(|| json!({}));
    let trakt_client = trakt
        .get("client_id")
        .and_then(Value::as_str)
        .map(|s| !s.trim().is_empty())
        .unwrap_or(false);
    let trakt_auth = trakt
        .get("access_token")
        .and_then(Value::as_str)
        .map(|s| !s.trim().is_empty())
        .unwrap_or(false);
    let trakt_user = trakt
        .get("username")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();
    let trakt_val = if trakt_client || trakt_auth {
        if !trakt_user.is_empty() {
            trakt_user
        } else if trakt_auth {
            "已授权".to_string()
        } else {
            "已填 Client ID".to_string()
        }
    } else {
        "未配置".to_string()
    };

    let emby_src_name: Option<String> = sqlx::query_scalar(
        "SELECT name FROM sources WHERE kind = 'emby' AND enabled = TRUE ORDER BY created_at ASC LIMIT 1",
    )
    .fetch_optional(&st.pool)
    .await
    .ok()
    .flatten();
    let emby_ok = !overrides
        .get("emby_new_host")
        .and_then(Value::as_str)
        .unwrap_or(&st.cfg.emby_new_host)
        .trim()
        .is_empty()
        && !overrides
            .get("emby_new_apikey")
            .and_then(Value::as_str)
            .unwrap_or(&st.cfg.emby_new_apikey)
            .trim()
            .is_empty();
    let emby_title = format!(
        "基本盘 Emby（{}）",
        emby_src_name
            .as_deref()
            .filter(|s| !s.trim().is_empty())
            .unwrap_or(if emby_ok { "已配置" } else { "未配置" })
    );

    let pv_strategy = pv.get("sort_strategy").and_then(Value::as_str).unwrap_or("");
    let pv_mode = match pv.get("stream_mode").and_then(Value::as_str).unwrap_or("smart") {
        "smart" => "智能（局域网代理/远程302）",
        "proxy" => "流式代理",
        _ => "302 直连",
    };
    let pv_pt = if pv.get("passthrough_302").and_then(Value::as_bool).unwrap_or(true) {
        "开"
    } else {
        "关"
    };
    let bk_enabled = if bk.get("enabled").and_then(Value::as_bool).unwrap_or(false) {
        "开"
    } else {
        "关"
    };
    let bk_interval = bk.get("interval_hours").and_then(Value::as_i64).unwrap_or(24);
    let bk_keep = bk.get("max_keep").and_then(Value::as_i64).unwrap_or(3);

    let tmdb_item = json!({
        "key": "tmdb_api_key",
        "label": "TMDB API Key",
        "secret": true,
        "editable": true,
        "kind": "secret",
        "value": Value::Null,
        "configured": tmdb_configured,
        "overridden": tmdb_overridden,
        "source": tmdb_source,
        "note": "与上方 TMDB 卡片同一处，改一处即可",
        "placeholder": "",
    });

    let groups = vec![
        json!({
            "title": emby_title,
            "items": [
                build_runtime_item(&st.cfg, &overrides, "emby_new_host", "Emby 地址", "全量归档同步与播放线路的基本盘", ""),
                build_runtime_item(&st.cfg, &overrides, "sync_interval_hours", "全量同步间隔（小时）", "默认/推荐 24 小时；新入库走 Emby webhook 即时增量", ""),
                build_runtime_item(&st.cfg, &overrides, "emby_new_apikey", "Emby API Key", "留空不改", ""),
            ],
        }),
        json!({
            "title": "MoviePilot 订阅中心",
            "items": [
                build_runtime_item(&st.cfg, &overrides, "mp_base_url", "MP 地址", "订阅同步与 MpTtdLink 快照都走这个地址", ""),
                build_runtime_item(&st.cfg, &overrides, "mp_sync_interval_minutes", "订阅同步间隔（分钟）", "默认/推荐 60 分钟；事件触发及时同步不受此间隔影响", ""),
                build_runtime_item(&st.cfg, &overrides, "mp_api_token", "MP API Token", "只读拉订阅用；留空不改", ""),
            ],
        }),
        json!({
            "title": "外部服务",
            "items": [
                tmdb_item,
                build_readonly_item("trakt", "Trakt", json!(trakt_val), "Client ID / Secret / 授权在下方 Trakt 卡片改（密钥不回显）", trakt_client || trakt_auth, false),
                build_readonly_item("provider_settings", "供源池排序 / 302 透传", json!(format!("策略 {pv_strategy} · 传输 {pv_mode} · 聚合 {pv_pt}")), "各服线路、启用/禁用、备注在下方供源池卡片改", true, false),
                build_readonly_item("backup_settings", "自动备份", json!(format!("{bk_enabled} · 每 {bk_interval} 小时 · 保留 {bk_keep} 份")), "在下方防灾备份卡片改", true, false),
            ],
        }),
        json!({
            "title": "Vidora 挂载（虚拟服对外身份）",
            "items": [
                build_runtime_item(&st.cfg, &overrides, "emby_server_name", "服务器名称", "Vidora 里显示的服名", ""),
                build_runtime_item(&st.cfg, &overrides, "emby_username", "登录用户名", "Vidora 添加服务器时填的用户名，改后播放器侧也要同步改", ""),
                build_runtime_item(&st.cfg, &overrides, "mount_lan_host", "挂载地址 · 局域网主机", "挂载指南局域网地址数据源（主机:端口）", "192.168.31.107:18097"),
                build_runtime_item(&st.cfg, &overrides, "mount_tailscale_host", "挂载地址 · Tailscale 主机", "挂载指南 Tailscale 地址数据源；留空则不显示 Tailscale 行", "100.81.109.17:18097"),
                build_runtime_item(&st.cfg, &overrides, "emby_password", "登录密码", "留空不改；当前内网免密时可不设", ""),
                json!({
                    "key": "virtual_media_source",
                    "label": "虚拟播放源",
                    "secret": false,
                    "editable": true,
                    "kind": "toggle",
                    "value": vms,
                    "configured": true,
                    "overridden": false,
                    "source": "页面设置",
                    "note": "点按钮直接切换：开启为虚拟条目提供占位流信息，便于播放器触发聚合；关闭仅输出纯元数据与 TMDB ID",
                    "placeholder": "",
                }),
                build_readonly_item("supported_players", "目前支持的播放器", json!("Vidora · SenPlayer · Infuse"), "标准 Emby 协议播放器均可挂载播放", true, false),
            ],
        }),
        json!({
            "title": "网络代理（出站请求）",
            "items": [
                build_runtime_item(&st.cfg, &overrides, "http_proxy", "HTTP 代理", "Trakt / TMDB / 海报走此代理", "http://192.168.31.66:7899"),
                build_runtime_item(&st.cfg, &overrides, "https_proxy", "HTTPS 代理", "通常与 HTTP 代理填同一个", "http://192.168.31.66:7899"),
                build_runtime_item(&st.cfg, &overrides, "no_proxy", "不走代理（NO_PROXY）", "填了代理而此项留空时，自动绕过本机/局域网/Tailscale 地址", ""),
            ],
        }),
        json!({
            "title": "部署级（改需动 compose 并重启容器）",
            "items": [
                build_readonly_item("version", "当前版本", json!(VERSION), "", true, false),
                build_readonly_item("database", "数据库", json!(db_display_redacted(&st.cfg.database_url)), "账号密码只在 compose 里，不在此显示", true, false),
                build_readonly_item("poster_dir", "海报缓存目录", json!(st.cfg.poster_dir.display().to_string()), "", true, false),
                build_readonly_item("backup_dir", "备份目录", json!(st.cfg.backup_dir.display().to_string()), "", true, false),
                build_readonly_item("api_token", "管理台 API Token（VL_API_TOKEN）", Value::Null, "改它会让现有调用方失效，须改 compose 后重启", !st.cfg.api_token.trim().is_empty(), true),
            ],
        }),
    ];

    let mut flat_items = Vec::new();
    let mut public_values = serde_json::Map::new();
    for g in &groups {
        if let Some(arr) = g.get("items").and_then(Value::as_array) {
            for item in arr {
                flat_items.push(item.clone());
                if let Some(k) = item.get("key").and_then(Value::as_str) {
                    let is_secret = item.get("secret").and_then(Value::as_bool).unwrap_or(false);
                    if !is_secret {
                        if let Some(v) = item.get("value") {
                            public_values.insert(k.to_string(), v.clone());
                        }
                    }
                }
            }
        }
    }

    let mut override_keys: Vec<String> = overrides.keys().cloned().collect();
    if tmdb_overridden && !override_keys.iter().any(|k| k == "tmdb_api_key") {
        override_keys.push("tmdb_api_key".to_string());
    }
    override_keys.sort();

    Ok(json!({
        "groups": groups,
        "items": flat_items,
        "values": Value::Object(public_values),
        "override_keys": override_keys,
        "rev": rev,
    }))
}

async fn get_runtime_config(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
) -> VlResult<Json<Value>> {
    let _user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    Ok(Json(build_runtime_config_response(&st).await?))
}

async fn save_runtime_config(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<RuntimeConfigBody>,
) -> Response {
    let user = match require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await {
        Ok(u) => u,
        Err(e) => return e.into_response(),
    };

    // SEC-01：普通管理员不得修改超管登录用户名或密码
    let touches_super_cred = body
        .values
        .keys()
        .chain(body.clear.iter())
        .any(|k| matches!(k.trim(), "emby_username" | "emby_password"));
    if touches_super_cred && !is_super_user(&user) {
        return VlError::Forbidden("管理员不能修改超级管理员的登录用户名/密码".into())
            .into_response();
    }

    let raw_rc = match get_state(&st.pool, "runtime_config").await {
        Ok(v) => v,
        Err(e) => return e.into_response(),
    };
    let (mut overrides, actual_rev) = unwrap_runtime_state(raw_rc);

    // CAS 并发版本校验（不匹配返回 HTTP 409）
    if let Some(exp) = body.expected_rev {
        if exp != actual_rev {
            return (
                StatusCode::CONFLICT,
                Json(json!({
                    "detail": format!("配置「runtime_config」已被更新（rev {exp} → {actual_rev}），请刷新后重试")
                })),
            )
                .into_response();
        }
    }

    let mut tmdb_patch: Option<String> = None;
    for raw_k in &body.clear {
        let k = raw_k.trim();
        overrides.remove(k);
        if k == "tmdb_api_key" {
            tmdb_patch = Some(String::new());
        }
    }

    for (raw_k, raw_v) in &body.values {
        let k = raw_k.trim();
        if k == "tmdb_api_key" {
            if let Some(s) = raw_v.as_str().map(str::trim).filter(|s| !s.is_empty()) {
                tmdb_patch = Some(s.to_string());
            }
            continue;
        }
        let Some(spec) = runtime_field_spec(k) else {
            continue;
        };
        // 密钥留空 = 不改
        if spec.secret && raw_v.as_str().map(str::trim).unwrap_or("").is_empty() {
            continue;
        }
        match validate_runtime_field(spec, raw_v) {
            Ok(Some(v)) => {
                if spec.secret {
                    if let Some(s) = v.as_str() {
                        match vl_core::vault::encrypt_value(Some(&st.cfg.secret_dir), s) {
                            Ok(enc) => {
                                overrides.insert(k.to_string(), json!(enc));
                            }
                            Err(e) => {
                                return VlError::Internal(format!("加密运行时密钥失败: {e}")).into_response();
                            }
                        }
                    } else {
                        overrides.insert(k.to_string(), v);
                    }
                } else {
                    overrides.insert(k.to_string(), v);
                }
            }
            Ok(None) => {
                overrides.remove(k);
            }
            Err(e) => return e.into_response(),
        }
    }

    if let Some(tmdb_val) = tmdb_patch {
        let tmdb_obj = if tmdb_val.is_empty() {
            json!({})
        } else {
            let enc = match vl_core::vault::encrypt_value(Some(&st.cfg.secret_dir), &tmdb_val) {
                Ok(v) => v,
                Err(e) => return VlError::Internal(format!("加密 TMDB Key 失败: {e}")).into_response(),
            };
            json!({ "api_key": enc })
        };
        if let Err(e) = set_state(&st.pool, "tmdb_settings", &tmdb_obj).await {
            return e.into_response();
        }
    }

    let new_emby_apikey_enc = overrides
        .get("emby_new_apikey")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty() && body.values.contains_key("emby_new_apikey"))
        .map(ToString::to_string);

    let new_rev = actual_rev + 1;
    let mut wrapped = overrides;
    wrapped.insert("_vl_envelope".into(), json!(1));
    wrapped.insert("_rev".into(), json!(new_rev));
    if let Err(e) = set_state(&st.pool, "runtime_config", &Value::Object(wrapped)).await {
        return e.into_response();
    }

    // 重填 Emby API Key 时同步落盘到主 Emby 源，保证不重启立即生效且 providers.configured=true
    if let Some(enc) = new_emby_apikey_enc {
        let _ = sqlx::query(
            "UPDATE sources \
             SET config_json = jsonb_set(COALESCE(config_json, '{}'::jsonb), '{access_token_enc}', to_jsonb($1::text), true), \
                 last_error = CASE WHEN last_error LIKE '%密钥丢失%' THEN '' ELSE last_error END, \
                 updated_at = NOW() \
             WHERE kind = 'emby' AND (secret_ref = 'env:EMBY_NEW_APIKEY' OR name = 'emby-new' OR is_default_base = TRUE)",
        )
        .bind(&enc)
        .execute(&st.pool)
        .await;
    }

    st.cache.invalidate_all();
    match build_runtime_config_response(&st).await {
        Ok(resp) => (StatusCode::OK, Json(resp)).into_response(),
        Err(e) => e.into_response(),
    }
}

// ---------------------------------------------------------------------------
// TMDB API Key 设置（POST /api/v1/settings/tmdb）
// ---------------------------------------------------------------------------

async fn save_tmdb_settings(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<TmdbSettingsBody>,
) -> VlResult<Json<Value>> {
    let _user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let trimmed = body.api_key.trim();
    let mut cur = get_state(&st.pool, "tmdb_settings")
        .await?
        .and_then(|v| v.as_object().cloned())
        .unwrap_or_default();
    if trimmed.is_empty() {
        cur.remove("api_key");
    } else {
        let enc = vl_core::vault::encrypt_value(Some(&st.cfg.secret_dir), trimmed)
            .map_err(|e| VlError::Internal(format!("加密 TMDB Key 失败: {e}")))?;
        cur.insert("api_key".into(), json!(enc));
    }
    set_state(&st.pool, "tmdb_settings", &Value::Object(cur)).await?;
    st.cache.invalidate_all();

    Ok(Json(json!({
        "ok": true,
        "tmdb_configured": !trimmed.is_empty(),
    })))
}

// ---------------------------------------------------------------------------
// 自定义封面状态探测（GET /api/v1/settings/cover-custom/status）
// ---------------------------------------------------------------------------

fn safe_cover_id(item_id: &str) -> String {
    item_id
        .chars()
        .map(|c| {
            if c.is_ascii_alphanumeric() || matches!(c, '_' | '-') {
                c
            } else {
                '_'
            }
        })
        .take(120)
        .collect()
}

fn cover_user_scope(user: &CurrentUser, mapped_scope: &str) -> String {
    if is_super_user(user) {
        mapped_scope.to_string()
    } else if let Some(uid) = user.user_id {
        let prefix: String = uid.to_string().chars().take(8).collect();
        format!("u{prefix}_{mapped_scope}")
    } else {
        format!("uanon_{mapped_scope}")
    }
}

fn find_custom_cover_file(
    poster_dir: &std::path::Path,
    scope_dir: &str,
    item_id: &str,
    level: &str,
) -> Option<(PathBuf, PathBuf)> {
    let safe = safe_cover_id(item_id);
    let base_dir = poster_dir.join("custom_covers").join(scope_dir);
    let suffixes: Vec<&str> = match level {
        "primary" => vec!["_lvl1", ""],
        "secondary" => vec!["_lvl2", ""],
        _ => vec![""],
    };
    for sfx in suffixes {
        let stem_name = format!("{safe}_primary{sfx}");
        for ext in ["jpg", "png", "gif", "webp"] {
            let fp = base_dir.join(format!("{stem_name}.{ext}"));
            if let Ok(meta) = std::fs::metadata(&fp) {
                if meta.is_file() && meta.len() > 0 {
                    let meta_fp = base_dir.join(format!("{stem_name}.meta.json"));
                    return Some((fp, meta_fp));
                }
            }
        }
    }
    None
}

async fn get_custom_cover_status(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Query(q): Query<CustomCoverStatusQuery>,
) -> VlResult<Json<Value>> {
    let user = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let scope_raw = q.scope.as_deref().unwrap_or("shared").trim();
    let mapped_scope = match scope_raw {
        "shared" => "shared",
        "regular" | "living_room" => "living_room",
        "midnight" | "midnight_only" => "midnight_only",
        "av" | "av_only" => "av_only",
        _ => return Err(VlError::BadRequest("scope / item_id 无效".into())),
    };
    let item_id = q.item_id.as_deref().unwrap_or("").trim();
    if item_id.is_empty() {
        return Err(VlError::BadRequest("scope / item_id 无效".into()));
    }
    let lv = match q.level.as_deref().unwrap_or("").trim() {
        "primary" => "primary",
        "secondary" => "secondary",
        _ => "",
    };

    let user_scope = cover_user_scope(&user, mapped_scope);
    let found = find_custom_cover_file(&st.cfg.poster_dir, &user_scope, item_id, lv);
    let (exists, tag) = match found {
        Some((fp, meta_fp)) => {
            let meta_tag = std::fs::read_to_string(&meta_fp)
                .ok()
                .and_then(|s| serde_json::from_str::<Value>(&s).ok())
                .and_then(|v| v.get("tag").and_then(Value::as_str).map(ToOwned::to_owned))
                .filter(|s| !s.trim().is_empty());
            let tag = meta_tag.unwrap_or_else(|| {
                let meta = std::fs::metadata(&fp).ok();
                let sz = meta.as_ref().map(|m| m.len()).unwrap_or(0);
                let mtime = meta
                    .and_then(|m| m.modified().ok())
                    .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
                    .map(|d| d.as_secs())
                    .unwrap_or(0);
                format!("cust{sz:x}{mtime:x}")
            });
            (true, tag)
        }
        None => (false, String::new()),
    };

    let prefix = match mapped_scope {
        "living_room" => "/regular",
        "midnight_only" => "/midnight",
        "av_only" => "/AV",
        _ => "",
    };
    let url = if exists {
        let mut qs = Vec::new();
        if !lv.is_empty() {
            qs.push(format!("level={lv}"));
        }
        if !tag.is_empty() {
            qs.push(format!("v={tag}"));
        }
        if qs.is_empty() {
            format!("{prefix}/emby/Items/{item_id}/Images/Primary")
        } else {
            format!("{prefix}/emby/Items/{item_id}/Images/Primary?{}", qs.join("&"))
        }
    } else {
        String::new()
    };

    Ok(Json(json!({
        "scope": scope_raw,
        "item_id": item_id,
        "level": lv,
        "exists": exists,
        "has_custom": exists,
        "tag": tag,
        "url": url,
    })))
}

// ---------------------------------------------------------------------------
// 高清海报后台静默升级（POST /api/v1/posters/upgrade-hd & GET .../status）
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Serialize)]
struct PosterHdUpgradeState {
    running: bool,
    space: String,
    min_width: u32,
    scanned: u64,
    lowres_found: u64,
    upgraded: u64,
    skipped_manual: u64,
    failed: u64,
    started_at: Option<String>,
    finished_at: Option<String>,
    last_error: String,
}

impl Default for PosterHdUpgradeState {
    fn default() -> Self {
        Self {
            running: false,
            space: "all".into(),
            min_width: 650,
            scanned: 0,
            lowres_found: 0,
            upgraded: 0,
            skipped_manual: 0,
            failed: 0,
            started_at: None,
            finished_at: None,
            last_error: String::new(),
        }
    }
}

static HD_UPGRADE_STATE: LazyLock<Mutex<PosterHdUpgradeState>> =
    LazyLock::new(|| Mutex::new(PosterHdUpgradeState::default()));

/// 轻量纯 Rust 解析 PNG / JPEG / WebP 图像像素宽度（零重依赖）。
fn image_pixel_width(data: &[u8]) -> u32 {
    // PNG: 8-byte signature + IHDR chunk (width at bytes 16..20, big-endian)
    if data.len() >= 24 && &data[0..8] == b"\x89PNG\r\n\x1a\n" {
        return u32::from_be_bytes([data[16], data[17], data[18], data[19]]);
    }
    // WebP: RIFF....WEBP
    if data.len() >= 30 && &data[0..4] == b"RIFF" && &data[8..12] == b"WEBP" {
        if &data[12..16] == b"VP8X" && data.len() >= 27 {
            let w_minus_1 =
                (data[24] as u32) | ((data[25] as u32) << 8) | ((data[26] as u32) << 16);
            return w_minus_1 + 1;
        }
        if &data[12..16] == b"VP8 " && data.len() >= 30 {
            let w = u16::from_le_bytes([data[26], data[27]]) & 0x3fff;
            return w as u32;
        }
        if &data[12..16] == b"VP8L" && data.len() >= 25 {
            let b0 = data[21] as u32;
            let b1 = data[22] as u32;
            return ((b0 | ((b1 & 0x3f) << 8)) & 0x3fff) + 1;
        }
    }
    // JPEG: scan SOF0..SOF3 / SOF5..SOF7 / SOF9..SOF11 / SOF13..SOF15 markers
    if data.len() >= 4 && data[0] == 0xff && data[1] == 0xd8 {
        let mut i = 2usize;
        while i + 4 < data.len() {
            if data[i] != 0xff {
                i += 1;
                continue;
            }
            while i < data.len() && data[i] == 0xff {
                i += 1;
            }
            if i >= data.len() {
                break;
            }
            let marker = data[i];
            i += 1;
            if marker == 0xd9 || marker == 0xda {
                break;
            }
            if i + 2 > data.len() {
                break;
            }
            let seg_len = u16::from_be_bytes([data[i], data[i + 1]]) as usize;
            if seg_len < 2 || i + seg_len > data.len() {
                break;
            }
            let is_sof = matches!(
                marker,
                0xc0..=0xc3 | 0xc5..=0xc7 | 0xc9..=0xcb | 0xcd..=0xcf
            );
            if is_sof && i + 9 <= data.len() {
                return u16::from_be_bytes([data[i + 5], data[i + 6]]) as u32;
            }
            i += seg_len;
        }
    }
    0
}

fn find_local_work_poster(poster_dir: &std::path::Path, space: &str, work_id: Uuid) -> Option<PathBuf> {
    let dir = poster_dir.join(space);
    let id_hyphen = work_id.to_string();
    let id_simple = work_id.simple().to_string();
    for base in [
        format!("{id_hyphen}_Primary"),
        format!("{id_hyphen}_primary"),
        format!("{id_simple}_Primary"),
        format!("{id_simple}_primary"),
        id_hyphen,
        id_simple,
    ] {
        for ext in ["jpg", "jpeg", "png", "webp"] {
            let fp = dir.join(format!("{base}.{ext}"));
            if fp.is_file() {
                return Some(fp);
            }
        }
    }
    None
}

async fn get_poster_hd_upgrade_status(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
) -> VlResult<Json<Value>> {
    let _user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let snap = HD_UPGRADE_STATE
        .lock()
        .map(|g| g.clone())
        .unwrap_or_default();
    Ok(Json(serde_json::to_value(snap).unwrap_or_else(|_| json!({}))))
}

async fn start_poster_hd_upgrade(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Query(q): Query<PosterHdUpgradeQuery>,
) -> VlResult<Json<Value>> {
    let _user = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let space = match q
        .space
        .as_deref()
        .unwrap_or("all")
        .trim()
        .to_ascii_lowercase()
        .as_str()
    {
        "regular" | "midnight" | "av" => q
            .space
            .as_deref()
            .unwrap_or("all")
            .trim()
            .to_ascii_lowercase(),
        _ => "all".to_string(),
    };
    let min_width = q.min_width.unwrap_or(650).clamp(300, 1200);
    let limit = q.limit.unwrap_or(0).min(20_000);
    let include_missing = q.include_missing.unwrap_or(true);

    let snapshot = {
        let mut guard = HD_UPGRADE_STATE
            .lock()
            .map_err(|_| VlError::Internal("无法获取海报升级状态锁".into()))?;
        if guard.running {
            let mut v = serde_json::to_value(guard.clone()).unwrap_or_else(|_| json!({}));
            if let Some(o) = v.as_object_mut() {
                o.insert("started".into(), json!(false));
                o.insert("already_running".into(), json!(true));
            }
            return Ok(Json(v));
        }
        *guard = PosterHdUpgradeState {
            running: true,
            space: space.clone(),
            min_width,
            scanned: 0,
            lowres_found: 0,
            upgraded: 0,
            skipped_manual: 0,
            failed: 0,
            started_at: Some(Utc::now().to_rfc3339()),
            finished_at: None,
            last_error: String::new(),
        };
        guard.clone()
    };

    let bg_state = st.clone();
    tokio::spawn(async move {
        let run_res: Result<(), String> = async {
            let rows: Vec<(Uuid, String, String, String, Value)> = sqlx::query_as(
                "SELECT work_id, classification_state, primary_category, COALESCE(tmdb_id, ''), meta_json \
                 FROM works WHERE merged_into_work_id IS NULL",
            )
            .fetch_all(&bg_state.pool)
            .await
            .map_err(|e| format!("读取作品列表失败: {e}"))?;

            let manual_rows: Vec<(Uuid,)> = sqlx::query_as(
                "SELECT work_id FROM poster_cache WHERE lower(COALESCE(source, '')) LIKE 'manual%' \
                 OR lower(COALESCE(source, '')) LIKE 'upload%'",
            )
            .fetch_all(&bg_state.pool)
            .await
            .unwrap_or_default();
            let manual_set: HashSet<Uuid> = manual_rows.into_iter().map(|(id,)| id).collect();

            let client = reqwest::Client::builder()
                .timeout(Duration::from_secs(12))
                .build()
                .map_err(|e| format!("创建 HTTP 客户端失败: {e}"))?;

            let mut lowres_count: usize = 0;
            let mut upgraded_total: u64 = 0;

            for (wid, cstate, pcat, _tmdb_id, meta) in rows {
                let w_space = if cstate.eq_ignore_ascii_case("av") || pcat.eq_ignore_ascii_case("AV") {
                    "av"
                } else if cstate.eq_ignore_ascii_case("midnight") || pcat == "午夜剧场" {
                    "midnight"
                } else {
                    "regular"
                };
                if space != "all" && w_space != space {
                    continue;
                }
                if let Ok(mut g) = HD_UPGRADE_STATE.lock() {
                    g.scanned += 1;
                }
                if manual_set.contains(&wid) {
                    if let Ok(mut g) = HD_UPGRADE_STATE.lock() {
                        g.skipped_manual += 1;
                    }
                    continue;
                }
                let existing = find_local_work_poster(&bg_state.cfg.poster_dir, w_space, wid);
                let old_w = match existing {
                    Some(ref fp) => match tokio::fs::read(fp).await {
                        Ok(bytes) => image_pixel_width(&bytes),
                        Err(_) => 0,
                    },
                    None => {
                        if !include_missing {
                            continue;
                        }
                        0
                    }
                };
                if old_w >= min_width {
                    continue;
                }

                lowres_count += 1;
                if let Ok(mut g) = HD_UPGRADE_STATE.lock() {
                    g.lowres_found += 1;
                }
                if limit > 0 && lowres_count > limit {
                    break;
                }

                // 红线：AV 空间绝不访问 TMDB；仅常规/午夜空间使用已落库的安全 TMDB poster_path 升级 w780
                let mut did_upgrade = false;
                if w_space != "av" {
                    if let Some(pp) = meta
                        .get("poster_path")
                        .and_then(Value::as_str)
                        .map(str::trim)
                        .filter(|p| {
                            p.starts_with('/')
                                && !p.contains("..")
                                && p.len() <= 128
                                && p[1..].chars().all(|c| c.is_ascii_alphanumeric() || matches!(c, '_' | '-' | '.'))
                        })
                    {
                        let img_url = format!("https://image.tmdb.org/t/p/w780{pp}");
                        if let Ok(resp) = client.get(&img_url).send().await {
                            if resp.status().is_success() {
                                if let Ok(bytes) = resp.bytes().await {
                                    let new_w = image_pixel_width(&bytes);
                                    if bytes.len() > 200 && (old_w == 0 || new_w > old_w) {
                                        let dest_dir = bg_state.cfg.poster_dir.join(w_space);
                                        if tokio::fs::create_dir_all(&dest_dir).await.is_ok() {
                                            let dest = dest_dir.join(format!("{wid}_Primary.jpg"));
                                            let tmp = dest_dir.join(format!(".{wid}.hd.tmp"));
                                            if tokio::fs::write(&tmp, &bytes).await.is_ok()
                                                && tokio::fs::rename(&tmp, &dest).await.is_ok()
                                            {
                                                let _ = sqlx::query(
                                                    "INSERT INTO poster_cache (work_id, source, path, status, fetched_at) \
                                                     VALUES ($1, 'hd_upgrade', $2, 'cached', NOW()) \
                                                     ON CONFLICT (work_id) DO UPDATE SET \
                                                       source = EXCLUDED.source, path = EXCLUDED.path, \
                                                       status = EXCLUDED.status, fetched_at = NOW()",
                                                )
                                                .bind(wid)
                                                .bind(dest.display().to_string())
                                                .execute(&bg_state.pool)
                                                .await;
                                                did_upgrade = true;
                                                upgraded_total += 1;
                                            } else {
                                                let _ = tokio::fs::remove_file(&tmp).await;
                                            }
                                        }
                                    }
                                }
                            }
                        }
                        tokio::time::sleep(Duration::from_millis(80)).await;
                    }
                }

                if let Ok(mut g) = HD_UPGRADE_STATE.lock() {
                    if did_upgrade {
                        g.upgraded += 1;
                    } else {
                        g.failed += 1;
                    }
                }
            }

            if upgraded_total > 0 {
                bg_state.cache.invalidate_all();
            }
            Ok(())
        }
        .await;

        if let Ok(mut g) = HD_UPGRADE_STATE.lock() {
            if let Err(err) = run_res {
                g.last_error = err;
            }
            g.running = false;
            g.finished_at = Some(Utc::now().to_rfc3339());
        }
    });

    let mut resp = serde_json::to_value(snapshot).unwrap_or_else(|_| json!({}));
    if let Some(o) = resp.as_object_mut() {
        o.insert("started".into(), json!(true));
    }
    Ok(Json(resp))
}
