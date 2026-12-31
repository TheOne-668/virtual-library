use std::collections::{HashMap, HashSet};

use axum::extract::{Path, State};
use axum::http::{HeaderMap, Uri};
use axum::{Extension, Json};
use chrono::{DateTime, Datelike, FixedOffset, NaiveDate, TimeZone, Utc};
use serde_json::{json, Map, Value};
use sqlx::{FromRow, PgPool};
use uuid::Uuid;
use vl_core::{SpaceScope, VlError, VlResult};
use vl_db::models::AuthUser;
use vl_db::repo::app_state::get_state;

use crate::auth::require_emby_auth;
use crate::helpers::{
    av_cat_id, av_cat_name, av_grp, cat_id, category_collection_type, category_top_group,
    fine_view_id, load_server_id, require_space, space_mode_key, top_group_id, view_dto,
    work_fine_view_name, AV_CATEGORY_TREE, AV_GRP_PREFIX, AV_VIRTUAL_LIBRARIES, AV_VSER_FOLD_CATS,
    CAL_DAY_PREFIX, CAL_ROOT_ID, CN_MOVIE_SUB_PREFIX, COL_PREFIX, COL_ROOT_ID, FAV_ROOT_ID,
    FINE_VIEWS, FOR_MOVIE_SUB_PREFIX, HISTORY_ID, MID_REGION_PREFIX, MID_TIER_PREFIX, MINE_ROOT_ID,
    PENDING_ID, PRIMARY_TOP_GROUPS, RATING_ID, REWATCH_ID, SUB_GROUP_PREFIX, SUB_ROOT_ID,
    SUB_TODAY_ID, TOP_REGION_PREFIX, TRACK_ROOT_ID, USER_SMART_PREFIX, WATCHING_ID, WATCHLIST_ID,
};
use crate::{EmbyState, RequestSpace};

const MIN_PROGRESS_TICKS: i64 = 120 * 10_000_000;
const EROTIC_COLLECTION_PREFIX: &str = "情色高分";

const DEFAULT_DISPLAY_MODES: &[(&str, &str)] = &[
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
];

const DEFAULT_DISPLAY_NAMES: &[(&str, &str)] = &[("自定义片单", "我的片单")];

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

const CN_MOVIE_SUB_DEFS: &[&str] = &["hktw", "cn", "other"];
const FOR_MOVIE_SUB_DEFS: &[&str] = &["west", "jpkr", "other"];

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

const MIDNIGHT_REGION_ORDER: &[&str] = &[
    "mid_region_cn",
    "mid_region_hktw",
    "mid_region_kr",
    "mid_region_jp",
    "mid_region_western",
    "mid_region_sea",
    "mid_region_other",
];

#[derive(Debug, Clone)]
struct SublistCfg {
    order: Vec<String>,
    hidden: HashSet<String>,
    promoted_visible: HashSet<String>,
    order_manual: bool,
}

#[derive(Debug, Clone)]
struct ViewsCfg {
    granularity: String,
    order: Vec<String>,
    hidden: HashSet<String>,
    display_modes: HashMap<String, String>,
    promoted_boxsets: Vec<String>,
    sublist_settings: HashMap<String, SublistCfg>,
    display_names: HashMap<String, String>,
}

impl ViewsCfg {
    fn display_mode<'a>(&'a self, key: &str, default_val: &'a str) -> &'a str {
        self.display_modes
            .get(key)
            .map(String::as_str)
            .unwrap_or(default_val)
    }

    fn display_name(&self, key: &str, original: &str) -> String {
        if let Some(v) = self
            .display_names
            .get(key)
            .map(|s| s.trim())
            .filter(|s| !s.is_empty())
        {
            return v.to_string();
        }
        for (dk, dv) in DEFAULT_DISPLAY_NAMES {
            if *dk == key {
                return (*dv).to_string();
            }
        }
        original.to_string()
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
    created_at: DateTime<Utc>,
    last_seen_at: DateTime<Utc>,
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
    last_played_at: Option<DateTime<Utc>>,
    meta_json: Value,
}

#[derive(Debug, Clone, FromRow)]
struct ColRow {
    collection_id: Uuid,
    owner_user_id: Option<Uuid>,
    name: String,
    updated_at: DateTime<Utc>,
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
    label: String,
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
    parent_id: String,
}

#[derive(Debug, Clone)]
struct MainViewCandidate {
    dto: Value,
    id: String,
    name: String,
    child_count: i64,
    promoted_parent: Option<String>,
    promoted_old_name: Option<String>,
    orig_idx: usize,
}

fn personal_key(base: &str, user: Option<&AuthUser>) -> String {
    match user {
        Some(u) if !u.role.eq_ignore_ascii_case("super_admin") => {
            format!("{base}:{}", u.user_id)
        }
        _ => base.to_string(),
    }
}

fn is_super_user(user: Option<&AuthUser>) -> bool {
    match user {
        None => true,
        Some(u) => u.role.eq_ignore_ascii_case("super_admin"),
    }
}

fn is_admin_user(user: Option<&AuthUser>) -> bool {
    match user {
        None => true,
        Some(u) => u.is_admin(),
    }
}

fn is_privileged_user(user: Option<&AuthUser>) -> bool {
    match user {
        None => true,
        Some(u) => u.is_admin(),
    }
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
    let matched = MIDNIGHT_LEGACY_REGION_ORDERS
        .iter()
        .any(|leg| *leg == legacy_seq.as_slice());
    if !matched {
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

fn normalize_views_cfg(v: &Value) -> ViewsCfg {
    let mut order: Vec<String> = v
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

    let mut hidden: Vec<String> = v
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

    let gran_raw = v
        .get("granularity")
        .and_then(Value::as_str)
        .unwrap_or("fine")
        .trim()
        .to_ascii_lowercase();
    let granularity = if gran_raw == "coarse" {
        "coarse".to_string()
    } else {
        "fine".to_string()
    };

    let mut display_modes: HashMap<String, String> = DEFAULT_DISPLAY_MODES
        .iter()
        .map(|(k, val)| ((*k).to_string(), (*val).to_string()))
        .collect();
    if let Some(obj) = v.get("display_modes").and_then(Value::as_object) {
        for (k, val) in obj {
            let ks = k.trim();
            if let Some(vs) = val.as_str().map(|s| s.trim().to_ascii_lowercase()) {
                if display_modes.contains_key(ks) && (vs == "flat" || vs == "boxsets") {
                    display_modes.insert(ks.to_string(), vs);
                }
            }
        }
    }

    let mut promoted_boxsets = Vec::new();
    let mut seen_prom = HashSet::new();
    if let Some(arr) = v.get("promoted_boxsets").and_then(Value::as_array) {
        for x in arr {
            if let Some(s) = x.as_str().map(str::trim).filter(|s| !s.is_empty()) {
                if seen_prom.insert(s.to_string()) {
                    promoted_boxsets.push(s.to_string());
                }
            }
        }
    }

    let mut sublist_settings = HashMap::new();
    if let Some(ss) = v.get("sublist_settings").and_then(Value::as_object) {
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

    let mut display_names = HashMap::new();
    if let Some(obj) = v.get("display_names").and_then(Value::as_object) {
        for (k, val) in obj {
            let ks = k.trim();
            if let Some(vs) = val.as_str().map(str::trim).filter(|s| !s.is_empty()) {
                let capped: String = vs.chars().take(40).collect();
                display_names.insert(ks.to_string(), capped);
            }
        }
    }

    // 对齐 Python _normalize_mapping_fields 的平滑迁移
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
            if !folded.iter().any(|s| s == grp) && !hidden.iter().any(|s| s == grp) {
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

    let mut hidden_set = HashSet::new();
    for h in hidden.drain(..) {
        if h == "我的片单" {
            hidden_set.insert("自定义片单".to_string());
        } else {
            hidden_set.insert(h);
        }
    }

    ViewsCfg {
        granularity,
        order,
        hidden: hidden_set,
        display_modes,
        promoted_boxsets,
        sublist_settings,
        display_names,
    }
}

async fn load_mode_views_settings(
    pool: &PgPool,
    scope: SpaceScope,
    user: Option<&AuthUser>,
) -> ViewsCfg {
    let key = personal_key("emby_views_settings", user);
    let raw = get_state(pool, &key)
        .await
        .ok()
        .flatten()
        .unwrap_or_else(|| json!({}));
    let mode_key = space_mode_key(scope);
    let chosen = raw
        .get("mode_mappings")
        .and_then(|m| m.get(mode_key))
        .filter(|v| v.is_object())
        .or_else(|| raw.get("modes").and_then(|m| m.get(mode_key)).filter(|v| v.is_object()))
        .or_else(|| {
            raw.get("mode_settings")
                .and_then(|m| m.get(mode_key))
                .filter(|v| v.is_object())
        })
        .unwrap_or(&raw);
    normalize_views_cfg(chosen)
}

async fn load_collection_assignments(pool: &PgPool, user: Option<&AuthUser>) -> HashMap<String, String> {
    let key = personal_key("collection_assignments", user);
    let raw = get_state(pool, &key).await.ok().flatten();
    let mut out = HashMap::new();
    if let Some(items) = raw.as_ref().and_then(|v| v.get("items")).and_then(Value::as_object) {
        for (k, v) in items {
            let ks = k.trim();
            if let Some(vs) = v.as_str().map(str::trim) {
                if matches!(
                    vs,
                    "my" | "midnight" | "subs" | "calendar" | "chinese_movies" | "foreign_movies"
                ) && !ks.is_empty()
                {
                    out.insert(ks.to_string(), vs.to_string());
                }
            }
        }
    }
    out
}

async fn load_collections_mode_orders(
    pool: &PgPool,
    scope: SpaceScope,
    user: Option<&AuthUser>,
) -> (Vec<String>, HashSet<String>) {
    let key = personal_key("collections_order", user);
    let raw = get_state(pool, &key)
        .await
        .ok()
        .flatten()
        .unwrap_or_else(|| json!({}));
    let mode_key = space_mode_key(scope);
    let chosen = raw
        .get("mode_orders")
        .and_then(|m| m.get(mode_key))
        .filter(|v| v.is_object())
        .unwrap_or(&raw);
    let order: Vec<String> = chosen
        .get("order")
        .or_else(|| chosen.get("ids"))
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(Value::as_str)
                .map(|s| s.trim().to_string())
                .filter(|s| !s.is_empty())
                .collect()
        })
        .unwrap_or_default();
    let hidden: HashSet<String> = chosen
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
    (order, hidden)
}

async fn load_smart_playlists(pool: &PgPool, user: Option<&AuthUser>) -> Vec<Value> {
    let key = personal_key("smart_playlists", user);
    let raw = get_state(pool, &key).await.ok().flatten();
    match raw {
        Some(Value::Array(arr)) => arr,
        Some(Value::Object(map)) => map
            .get("items")
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default(),
        _ => Vec::new(),
    }
}

fn contains_hangul(s: &str) -> bool {
    s.chars().any(|c| ('\u{ac00}'..='\u{d7af}').contains(&c) || ('\u{1100}'..='\u{11ff}').contains(&c))
}

fn contains_kana(s: &str) -> bool {
    s.chars().any(|c| ('\u{3040}'..='\u{30ff}').contains(&c))
}

fn count_cjk(s: &str) -> usize {
    s.chars().filter(|c| ('\u{4e00}'..='\u{9fff}').contains(c)).count()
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

fn work_region_code(w: &LiteWork, midnight: bool) -> &'static str {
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
    let weak_origin = matches!(origin_code, "western" | "sea" | "other");
    if weak_origin {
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
    pool: &PgPool,
    hide_censored_after_cracked: bool,
) -> VlResult<HashMap<String, i64>> {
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
    .map_err(|e| VlError::Db(format!("统计 AV 分类失败: {e}")))?;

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

    Ok(counts)
}

async fn load_av_sub_work_ids(pool: &PgPool) -> Vec<Uuid> {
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

fn collection_mode_allows(
    is_midnight: bool,
    scope: SpaceScope,
    member_wids: &[Uuid],
    by_id: &HashMap<Uuid, &LiteWork>,
) -> bool {
    match scope {
        SpaceScope::Midnight => is_midnight,
        SpaceScope::Av => member_wids
            .iter()
            .any(|wid| by_id.get(wid).map(|w| w.is_av()).unwrap_or(false)),
        SpaceScope::Regular => !is_midnight,
    }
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

fn mapping_order_rank(candidates: &[&str], parent: Option<&str>, order_rank: &HashMap<String, usize>) -> f64 {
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
    let prefixes = [
        ("大陆", 0),
        ("港台", 1),
        ("香港", 1),
        ("台湾", 2),
        ("韩国", 3),
        ("日本", 4),
        ("欧美", 5),
        ("东南亚", 6),
        ("其他", 7),
    ];
    for (p, r) in prefixes {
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
    } else if parent_id == cat_id("午夜剧场") {
        "午夜剧场"
    } else if parent_id == fine_view_id("华语电影") {
        "华语电影"
    } else if parent_id == fine_view_id("外语电影") {
        "外语电影"
    } else {
        crate::helpers::top_group_from_id(parent_id).unwrap_or("")
    }
}

fn promoted_parent_displayed(parent_id: &str, vcfg: &ViewsCfg, scope: SpaceScope) -> bool {
    let name = parent_main_name(parent_id);
    if name.is_empty() {
        return false;
    }
    if vcfg.hidden.contains(name) {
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
    if parent_id == cat_id("午夜剧场") {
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
    if let Some(tg) = crate::helpers::top_group_from_id(parent_id) {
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
        "midnight" => Some(cat_id("午夜剧场")),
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
    work_region_code(w, false)
}

fn top_region_id(group: &str, bucket: &str) -> String {
    let idx = PRIMARY_TOP_GROUPS.iter().position(|g| *g == group).unwrap_or(0);
    format!("{TOP_REGION_PREFIX}{idx}_{bucket}")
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
    let get_opt_i = |k: &str| rule.get(k).and_then(|v| v.as_i64().or_else(|| v.as_f64().map(|f| f as i64)));
    let get_opt_f = |k: &str| rule.get(k).and_then(Value::as_f64);
    let get_bool = |k: &str| rule.get(k).and_then(Value::as_bool).unwrap_or(false);

    let top_group = get_str("top_group");
    let region_raw = get_str("region").to_ascii_lowercase();
    let region = if region_raw == "west" { "western" } else { region_raw.as_str() };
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
        if !region.is_empty() && work_region_code(w, w.is_midnight()) != region {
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

struct ViewsContext {
    scope: SpaceScope,
    vcfg: ViewsCfg,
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
    history_ids: Vec<Uuid>,
    sub_groups: HashMap<String, Vec<Uuid>>,
    cal_today: Vec<Uuid>,
    cal_days: [Vec<Uuid>; 7],
    av_sub_wids: Vec<Uuid>,
}

impl ViewsContext {
    fn work(&self, wid: &Uuid) -> Option<&LiteWork> {
        self.by_id.get(wid).map(|&i| &self.works[i])
    }

    fn space_works(&self) -> impl Iterator<Item = &LiteWork> {
        let scope = self.scope;
        self.works.iter().filter(move |w| w.allows_space(scope))
    }

    fn dyn_favorite_ids(&self) -> Vec<Uuid> {
        self.space_works()
            .filter(|w| w.is_loved_favorite())
            .map(|w| w.work_id)
            .collect()
    }

    fn dyn_rewatch_ids(&self) -> Vec<Uuid> {
        self.space_works()
            .filter(|w| w.is_rewatch())
            .map(|w| w.work_id)
            .collect()
    }

    fn rated_ids(&self) -> Vec<Uuid> {
        self.space_works()
            .filter(|w| w.personal_rating.unwrap_or(0.0) > 0.0)
            .map(|w| w.work_id)
            .collect()
    }

    fn custom_boxsets(&self, parent_id: &str, container_key: &str, user: Option<&AuthUser>) -> Vec<BoxsetEntry> {
        let mut out = Vec::new();
        let is_super = is_super_user(user);
        let uid = user.map(|u| u.user_id);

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
                    parent_id: parent_id.to_string(),
                });
            }
        }
        }

        let by_id_ref: HashMap<Uuid, &LiteWork> = self
            .works
            .iter()
            .map(|w| (w.work_id, w))
            .collect();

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
            if !collection_mode_allows(is_mid_col, self.scope, raw_wids, &by_id_ref) {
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
                parent_id: parent_id.to_string(),
            });
        }

        out
    }

    fn my_boxsets(&self, include_hidden: bool, user: Option<&AuthUser>) -> Vec<BoxsetEntry> {
        let mut out = self.custom_boxsets(COL_ROOT_ID, "", user);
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

    fn compute_root_boxsets_all(
        &self,
        parent_id: &str,
        user: Option<&AuthUser>,
    ) -> Option<Vec<BoxsetEntry>> {
        if parent_id == cat_id("午夜剧场") && matches!(self.scope, SpaceScope::Regular | SpaceScope::Av)
        {
            return Some(Vec::new());
        }
        if self.scope == SpaceScope::Av
            && (parent_id == SUB_ROOT_ID || parent_id == CAL_ROOT_ID)
        {
            return Some(Vec::new());
        }
        if matches!(self.scope, SpaceScope::Midnight | SpaceScope::Av)
            && (parent_id == fine_view_id("华语电影")
                || parent_id == fine_view_id("外语电影")
                || crate::helpers::top_group_from_id(parent_id)
                    .map(|g| g != "午夜剧场")
                    .unwrap_or(false))
        {
            return Some(Vec::new());
        }

        if parent_id == COL_ROOT_ID {
            return Some(self.my_boxsets(true, user));
        }

        let mut raw: Vec<BoxsetEntry> = if parent_id == TRACK_ROOT_ID {
            vec![
                BoxsetEntry {
                    id: WATCHING_ID.to_string(),
                    name: "观看中".to_string(),
                    child_count: self.watching_ids.len() as i64,
                    parent_id: TRACK_ROOT_ID.to_string(),
                },
                BoxsetEntry {
                    id: WATCHLIST_ID.to_string(),
                    name: "待观看".to_string(),
                    child_count: self.queued_ids.len() as i64,
                    parent_id: TRACK_ROOT_ID.to_string(),
                },
                BoxsetEntry {
                    id: HISTORY_ID.to_string(),
                    name: "观看历史".to_string(),
                    child_count: self.history_ids.len() as i64,
                    parent_id: TRACK_ROOT_ID.to_string(),
                },
            ]
        } else if parent_id == MINE_ROOT_ID {
            vec![
                BoxsetEntry {
                    id: FAV_ROOT_ID.to_string(),
                    name: "我的收藏".to_string(),
                    child_count: self.dyn_favorite_ids().len() as i64,
                    parent_id: MINE_ROOT_ID.to_string(),
                },
                BoxsetEntry {
                    id: REWATCH_ID.to_string(),
                    name: "百看不厌".to_string(),
                    child_count: self.dyn_rewatch_ids().len() as i64,
                    parent_id: MINE_ROOT_ID.to_string(),
                },
                BoxsetEntry {
                    id: RATING_ID.to_string(),
                    name: "评分中心".to_string(),
                    child_count: self.rated_ids().len() as i64,
                    parent_id: MINE_ROOT_ID.to_string(),
                },
            ]
        } else if parent_id == FAV_ROOT_ID {
            Vec::new()
        } else if parent_id == CAL_ROOT_ID {
            let labels = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"];
            (0..7)
                .map(|i| BoxsetEntry {
                    id: format!("{CAL_DAY_PREFIX}{i}"),
                    name: labels[i].to_string(),
                    child_count: self.cal_days[i].len() as i64,
                    parent_id: CAL_ROOT_ID.to_string(),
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
                    parent_id: SUB_ROOT_ID.to_string(),
                },
                BoxsetEntry {
                    id: CAL_ROOT_ID.to_string(),
                    name: "播出日历".to_string(),
                    child_count: cal_ids.len() as i64,
                    parent_id: SUB_ROOT_ID.to_string(),
                },
            ];
            for &(k, label) in SUB_GROUP_DEFS {
                let cnt = self.sub_groups.get(k).map(Vec::len).unwrap_or(0) as i64;
                if cnt > 0 {
                    items.push(BoxsetEntry {
                        id: format!("{SUB_GROUP_PREFIX}{k}"),
                        name: label.to_string(),
                        child_count: cnt,
                        parent_id: SUB_ROOT_ID.to_string(),
                    });
                }
            }
            items
        } else if parent_id == cat_id("午夜剧场") {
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
                    parent_id: cat_id("午夜剧场"),
                });
            }
            for &(region, slug) in MIDNIGHT_SUBCATEGORIES {
                let cnt = mid_works
                    .iter()
                    .filter(|w| region_label(work_region_code(w, true)) == region)
                    .count() as i64;
                if cnt > 0 {
                    items.push(BoxsetEntry {
                        id: format!("{MID_REGION_PREFIX}{slug}"),
                        name: region.to_string(),
                        child_count: cnt,
                        parent_id: cat_id("午夜剧场"),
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
                        parent_id: cat_id("午夜剧场"),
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
                            parent_id: cat_id("午夜剧场"),
                        });
                    }
                }
            }
            items
        } else if parent_id == fine_view_id("华语电影") {
            let mut items = Vec::new();
            for &sk in CN_MOVIE_SUB_DEFS {
                let label = match sk {
                    "hktw" => "港台经典",
                    "cn" => "大陆佳作",
                    _ => "其他华语",
                };
                let cnt = self
                    .space_works()
                    .filter(|w| work_fine_view_name(&w.primary_category, &w.media_type) == "华语电影")
                    .filter(|w| {
                        let rc = work_region_code(w, false);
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
                        parent_id: fine_view_id("华语电影"),
                    });
                }
            }
            items
        } else if parent_id == fine_view_id("外语电影") {
            let mut items = Vec::new();
            for &sk in FOR_MOVIE_SUB_DEFS {
                let label = match sk {
                    "west" => "欧美电影",
                    "jpkr" => "日韩电影",
                    _ => "其他外语",
                };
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
                        parent_id: fine_view_id("外语电影"),
                    });
                }
            }
            items
        } else if let Some(grp) = crate::helpers::top_group_from_id(parent_id) {
            let mut items = Vec::new();
            let gworks: Vec<&LiteWork> = self
                .space_works()
                .filter(|w| category_top_group(&w.primary_category, &w.media_type) == grp)
                .collect();
            for &(bucket, label) in top_region_defs(grp) {
                let cnt = if bucket == "recent" {
                    gworks.len() as i64
                } else {
                    gworks
                        .iter()
                        .filter(|w| top_region_bucket(grp, w) == bucket)
                        .count() as i64
                };
                if cnt > 0 {
                    items.push(BoxsetEntry {
                        id: top_region_id(grp, bucket),
                        name: label.to_string(),
                        child_count: cnt,
                        parent_id: top_group_id(grp),
                    });
                }
            }
            items
        } else {
            return None;
        };

        let ckey = container_key_for_parent(parent_id);
        if !ckey.is_empty() {
            let mut seen_ids: HashSet<String> = raw.iter().map(|it| it.id.clone()).collect();
            for it in self.custom_boxsets(parent_id, ckey, user) {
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
            let mut pin_ids: HashSet<String> = HashSet::new();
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
        // 子片单自定义名称透传（复用 display_names，升为主映射或合集内展示 100% 同步）
        for it in &mut raw {
            it.name = self.vcfg.display_name(&it.id, &it.name);
        }
        Some(raw)
    }

    fn root_boxsets_visible(&self, parent_id: &str, user: Option<&AuthUser>) -> Vec<BoxsetEntry> {
        let Some(mut out) = self.compute_root_boxsets_all(parent_id, user) else {
            return Vec::new();
        };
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

    fn root_boxsets_all_for_container(
        &self,
        ckey: &str,
        user: Option<&AuthUser>,
    ) -> Vec<BoxsetEntry> {
        let Some(pid) = parent_id_for_container_key(ckey) else {
            return Vec::new();
        };
        self.compute_root_boxsets_all(&pid, user)
            .unwrap_or_default()
    }

    fn promoted_boxset_map(&self, user: Option<&AuthUser>) -> HashMap<String, (BoxsetEntry, String)> {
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

    fn parent_work_ids_union(&self, parent_id: &str, user: Option<&AuthUser>) -> Vec<Uuid> {
        let mut seen = HashSet::new();
        let mut out = Vec::new();
        let mut push_wid = |wid: Uuid| {
            if seen.insert(wid) {
                out.push(wid);
            }
        };
        if parent_id == TRACK_ROOT_ID {
            for wid in &self.watching_ids {
                push_wid(*wid);
            }
            for wid in &self.queued_ids {
                push_wid(*wid);
            }
            for wid in &self.history_ids {
                push_wid(*wid);
            }
        } else if parent_id == MINE_ROOT_ID {
            for wid in self.dyn_favorite_ids() {
                push_wid(wid);
            }
            for wid in self.dyn_rewatch_ids() {
                push_wid(wid);
            }
            for wid in self.rated_ids() {
                push_wid(wid);
            }
        } else if parent_id == COL_ROOT_ID {
            for bs in self.my_boxsets(false, user) {
                if let Some(hex) = bs.id.strip_prefix(COL_PREFIX) {
                    if let Ok(cid) = Uuid::parse_str(hex) {
                        if let Some(wids) = self.col_items.get(&cid) {
                            for wid in wids {
                                if self.work(wid).map(|w| w.allows_space(self.scope)).unwrap_or(false) {
                                    push_wid(*wid);
                                }
                            }
                        }
                    }
                } else if let Some(sp_id) = bs.id.strip_prefix(USER_SMART_PREFIX) {
                    if let Some(sp) = self
                        .smart_playlists
                        .iter()
                        .find(|x| x.get("id").and_then(Value::as_str) == Some(sp_id))
                    {
                        let rule = sp.get("rule").cloned().unwrap_or_else(|| json!({}));
                        for wid in eval_smart_playlist_ids(
                            &self.works,
                            &rule,
                            self.scope,
                            &self.curated_erotic_wids,
                            &self.playable_works,
                        ) {
                            push_wid(wid);
                        }
                    }
                }
            }
        }
        out
    }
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

fn parse_date_prefix(raw: &str) -> Option<NaiveDate> {
    let s = raw.trim();
    if s.len() < 10 {
        return None;
    }
    NaiveDate::parse_from_str(&s[..10], "%Y-%m-%d").ok()
}

async fn load_views_context(
    pool: &PgPool,
    scope: SpaceScope,
    user: Option<&AuthUser>,
) -> VlResult<ViewsContext> {
    let vcfg = load_mode_views_settings(pool, scope, user).await;
    let assignments = load_collection_assignments(pool, user).await;
    let (collections_order, collections_hidden) = load_collections_mode_orders(pool, scope, user).await;
    let smart_playlists = load_smart_playlists(pool, user).await;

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
                COALESCE(w.rewatch_worthy, FALSE) AS rewatch_worthy, \
                COALESCE(w.created_at, w.first_seen_at) AS created_at, \
                w.last_seen_at \
         FROM works w \
         WHERE w.merged_into_work_id IS NULL \
           AND NOT EXISTS (SELECT 1 FROM tombstones t WHERE t.work_id = w.work_id AND t.active = TRUE)",
    )
    .fetch_all(pool)
    .await
    .map_err(|e| VlError::Db(format!("加载作品快照失败: {e}")))?;

    let by_id: HashMap<Uuid, usize> = works
        .iter()
        .enumerate()
        .map(|(i, w)| (w.work_id, i))
        .collect();

    let collections: Vec<ColRow> = sqlx::query_as(
        "SELECT collection_id, owner_user_id, COALESCE(name, '') AS name, updated_at \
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
    let uid = user.map(|u| u.user_id);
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

    // 播放源、剧集资源关联与集级状态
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
                last_played_at, COALESCE(meta_json, '{}'::jsonb) AS meta_json \
         FROM episodes WHERE season_number >= 1",
    )
    .fetch_all(pool)
    .await
    .unwrap_or_default();
    let mut eps_by_work: HashMap<Uuid, Vec<LiteEp>> = HashMap::new();
    for e in eps {
        eps_by_work.entry(e.work_id).or_default().push(e);
    }

    let is_admin = is_admin_user(user);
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
                    COALESCE(intake_key, '') AS intake_key, \
                    COALESCE(label, '') AS label \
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

    // 观看历史（对齐 Python _history_work_ids）
    let mut latest_hist: HashMap<Uuid, f64> = HashMap::new();
    let mut mark_hist = |wid: Uuid, dt: Option<DateTime<Utc>>| {
        if let Some(&i) = by_id.get(&wid) {
            if !works[i].allows_space(scope) {
                return;
            }
            let ts = dt.map(|d| d.timestamp() as f64).unwrap_or(0.0);
            let cur = latest_hist.entry(wid).or_insert(-1.0);
            if ts > *cur {
                *cur = ts;
            }
        }
    };
    for w in &works {
        if w.last_played_at.is_some() || w.is_played {
            mark_hist(w.work_id, w.last_played_at);
        }
    }
    let ev_rows: Vec<(Uuid, Option<DateTime<Utc>>)> = if is_admin {
        sqlx::query_as(
            "SELECT work_id, MAX(created_at) FROM watch_events \
             WHERE kind IN ('trakt_watched', 'played') AND user_id IS NULL \
             GROUP BY work_id",
        )
        .fetch_all(pool)
        .await
        .unwrap_or_default()
    } else if let Some(u) = uid {
        sqlx::query_as(
            "SELECT work_id, MAX(created_at) FROM watch_events \
             WHERE kind IN ('trakt_watched', 'played') AND user_id = $1 \
             GROUP BY work_id",
        )
        .bind(u)
        .fetch_all(pool)
        .await
        .unwrap_or_default()
    } else {
        Vec::new()
    };
    for (wid, dt) in ev_rows {
        mark_hist(wid, dt);
    }
    let ep_hist_rows: Vec<(Uuid, Option<DateTime<Utc>>)> = if is_admin {
        sqlx::query_as(
            "SELECT work_id, MAX(last_played_at) FROM episodes \
             WHERE is_played = TRUE AND last_played_at IS NOT NULL \
             GROUP BY work_id",
        )
        .fetch_all(pool)
        .await
        .unwrap_or_default()
    } else if let Some(u) = uid {
        sqlx::query_as(
            "SELECT e.work_id, MAX(ues.last_played_at) \
             FROM user_episode_state ues \
             JOIN episodes e ON e.episode_id = ues.episode_id \
             WHERE ues.user_id = $1 AND ues.is_played = TRUE AND ues.last_played_at IS NOT NULL \
             GROUP BY e.work_id",
        )
        .bind(u)
        .fetch_all(pool)
        .await
        .unwrap_or_default()
    } else {
        Vec::new()
    };
    for (wid, dt) in ep_hist_rows {
        mark_hist(wid, dt);
    }
    let mut history_ids: Vec<Uuid> = latest_hist.keys().copied().collect();
    history_ids.sort_by(|a, b| {
        let ta = latest_hist.get(a).copied().unwrap_or(0.0);
        let tb = latest_hist.get(b).copied().unwrap_or(0.0);
        tb.partial_cmp(&ta)
            .unwrap_or(std::cmp::Ordering::Equal)
            .then_with(|| {
                let na = by_id.get(a).map(|&i| works[i].canonical_title.as_str()).unwrap_or("");
                let nb = by_id.get(b).map(|&i| works[i].canonical_title.as_str()).unwrap_or("");
                na.cmp(nb)
            })
    });

    // 订阅分组与播出日历（对齐 Python _sub_groups + subscription_calendar）
    let av_sub_wids = if scope == SpaceScope::Av && is_privileged_user(user) {
        load_av_sub_work_ids(pool).await
    } else {
        Vec::new()
    };
    let mut sub_groups: HashMap<String, Vec<Uuid>> = SUB_GROUP_DEFS
        .iter()
        .map(|(k, _)| ((*k).to_string(), Vec::new()))
        .collect();
    let mut cal_today: Vec<Uuid> = Vec::new();
    let mut cal_days: [Vec<Uuid>; 7] = Default::default();

    if scope == SpaceScope::Av {
        if let Some(v) = sub_groups.get_mut("all") {
            *v = av_sub_wids.clone();
        }
    } else if is_privileged_user(user) {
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
                    if let (Ok(ep_no), Some(d)) = (ek.parse::<i64>(), dv.as_str().and_then(parse_date_prefix)) {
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

            let is_today_grp = !is_movie && state == "R" && (lat_d == Some(today) || next_d == Some(today));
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

    let _ = cst.timestamp_opt(0, 0);
    Ok(ViewsContext {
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

/// `GET /Users/{user_id}/Views` & `/emby/Users/{user_id}/Views`
pub async fn user_views(
    State(st): State<EmbyState>,
    Path(_user_id): Path<String>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<Json<Value>> {
    let scope = require_space(space)?;
    let user = require_emby_auth(&st, &headers, uri.query(), Some(scope)).await?;
    let val = build_views_payload_for_user(&st, scope, Some(&user)).await?;
    Ok(Json(val))
}

pub async fn build_views_payload(st: &EmbyState, scope: SpaceScope) -> VlResult<Value> {
    build_views_payload_for_user(st, scope, None).await
}

async fn build_views_payload_for_user(
    st: &EmbyState,
    scope: SpaceScope,
    user: Option<&AuthUser>,
) -> VlResult<Value> {
    let sid = load_server_id(&st.pool).await;
    let ctx = load_views_context(&st.pool, scope, user).await?;

    if scope == SpaceScope::Av {
        return build_av_views(&st.pool, &ctx, &sid, user).await;
    }

    // 儿童账号 / 会话级一键儿童模式：直接下发纯净儿童 7 大云端分类墙（空分类自动隐藏）
    if let Some(u) = user.filter(|u| u.is_kids) {
        let allowed_set: HashSet<String> = u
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
        let mut kids_views: Vec<Value> = Vec::new();
        for &(kkey, kname, _) in vl_db::models::KIDS_CATEGORIES {
            if !allowed_set.is_empty() && !allowed_set.contains(kkey) {
                continue;
            }
            let mut qb = sqlx::QueryBuilder::new("SELECT count(*)::bigint FROM works w WHERE 1=1");
            crate::helpers::push_space_filter(&mut qb, SpaceScope::Regular);
            vl_db::models::push_kids_work_filter(&mut qb, &u.kids_policy);
            vl_db::models::push_kids_category_filter(&mut qb, kkey, &u.kids_policy);
            let (cnt,): (i64,) = qb
                .build_query_as()
                .fetch_one(&st.pool)
                .await
                .unwrap_or((0,));
            if cnt > 0 {
                let ctype = match kkey {
                    "kids_movies" => "movies",
                    "kids_series" => "tvshows",
                    _ => "mixed",
                };
                kids_views.push(view_dto(kname, cnt, &sid, kkey, ctype, "primary"));
            }
        }
        let total = kids_views.len();
        return Ok(json!({
            "Items": kids_views,
            "TotalRecordCount": total,
            "StartIndex": 0,
        }));
    }

    let mut fine_counts: HashMap<&'static str, i64> = HashMap::new();
    let mut top_counts: HashMap<&'static str, i64> = HashMap::new();
    for w in ctx.space_works() {
        *fine_counts
            .entry(work_fine_view_name(&w.primary_category, &w.media_type))
            .or_insert(0) += 1;
        *top_counts
            .entry(category_top_group(&w.primary_category, &w.media_type))
            .or_insert(0) += 1;
    }

    let track_mode = ctx.vcfg.display_mode("追看", "boxsets");
    let mine_mode = ctx.vcfg.display_mode("我的", "boxsets");
    let custom_mode = ctx.vcfg.display_mode("自定义片单", "boxsets");
    let mut sub_mode = ctx.vcfg.display_mode("订阅中心", "boxsets");
    if scope == SpaceScope::Midnight {
        sub_mode = "flat";
    }
    let mid_mode = ctx.vcfg.display_mode("午夜剧场", "boxsets");
    let cn_mov_mode = ctx.vcfg.display_mode("华语电影", "flat");
    let for_mov_mode = ctx.vcfg.display_mode("外语电影", "flat");

    let track_cnt = if track_mode == "boxsets" {
        ctx.root_boxsets_visible(TRACK_ROOT_ID, user).len() as i64
    } else {
        ctx.parent_work_ids_union(TRACK_ROOT_ID, user).len() as i64
    };
    let mine_cnt = if mine_mode == "boxsets" {
        ctx.root_boxsets_visible(MINE_ROOT_ID, user).len() as i64
    } else {
        ctx.parent_work_ids_union(MINE_ROOT_ID, user).len() as i64
    };
    let custom_cnt = if custom_mode == "boxsets" {
        ctx.root_boxsets_visible(COL_ROOT_ID, user).len() as i64
    } else {
        ctx.parent_work_ids_union(COL_ROOT_ID, user).len() as i64
    };
    let sub_cnt = if sub_mode == "flat" {
        ctx.sub_groups.get("all").map(Vec::len).unwrap_or(0) as i64
    } else {
        ctx.root_boxsets_visible(SUB_ROOT_ID, user).len() as i64
    };
    let mid_cnt = if mid_mode == "flat" {
        fine_counts.get("午夜剧场").copied().unwrap_or(0)
    } else {
        ctx.root_boxsets_visible(&cat_id("午夜剧场"), user).len() as i64
    };
    let cn_mov_box_cnt = if cn_mov_mode == "boxsets" {
        ctx.root_boxsets_visible(&fine_view_id("华语电影"), user).len() as i64
    } else {
        0
    };
    let for_mov_box_cnt = if for_mov_mode == "boxsets" {
        ctx.root_boxsets_visible(&fine_view_id("外语电影"), user).len() as i64
    } else {
        0
    };

    let mut default_items: Vec<MainViewCandidate> = Vec::new();
    let push_cand = |items: &mut Vec<MainViewCandidate>,
                     name: &str,
                     cnt: i64,
                     id: &str,
                     ctype: &str,
                     promoted_parent: Option<String>,
                     promoted_old_name: Option<String>| {
        let idx = items.len();
        let dto = view_dto(name, cnt, &sid, id, ctype, "primary");
        items.push(MainViewCandidate {
            dto,
            id: id.to_string(),
            name: name.to_string(),
            child_count: cnt,
            promoted_parent,
            promoted_old_name,
            orig_idx: idx,
        });
    };

    push_cand(
        &mut default_items,
        "追看",
        track_cnt,
        TRACK_ROOT_ID,
        if track_mode == "boxsets" { "boxsets" } else { "mixed" },
        None,
        None,
    );
    push_cand(
        &mut default_items,
        "我的",
        mine_cnt,
        MINE_ROOT_ID,
        if mine_mode == "boxsets" { "boxsets" } else { "mixed" },
        None,
        None,
    );
    push_cand(
        &mut default_items,
        "订阅中心",
        sub_cnt,
        SUB_ROOT_ID,
        if sub_mode == "flat" { "mixed" } else { "boxsets" },
        None,
        None,
    );
    push_cand(
        &mut default_items,
        "自定义片单",
        custom_cnt,
        COL_ROOT_ID,
        if custom_mode == "boxsets" { "boxsets" } else { "mixed" },
        None,
        None,
    );

    if ctx.vcfg.granularity == "coarse" {
        for &grp in PRIMARY_TOP_GROUPS {
            let gcnt = top_counts.get(grp).copied().unwrap_or(0);
            if gcnt <= 0 {
                continue;
            }
            if grp == "午夜剧场" {
                push_cand(
                    &mut default_items,
                    "午夜剧场",
                    mid_cnt,
                    &cat_id("午夜剧场"),
                    if mid_mode == "flat" { "movies" } else { "boxsets" },
                    None,
                    None,
                );
            } else {
                let grp_mode = ctx.vcfg.display_mode(grp, "boxsets");
                if grp_mode == "boxsets" {
                    let sub_cnt_top = ctx.root_boxsets_visible(&top_group_id(grp), user).len() as i64;
                    push_cand(
                        &mut default_items,
                        grp,
                        sub_cnt_top,
                        &top_group_id(grp),
                        "boxsets",
                        None,
                        None,
                    );
                } else {
                    push_cand(
                        &mut default_items,
                        grp,
                        gcnt,
                        &top_group_id(grp),
                        category_collection_type(grp),
                        None,
                        None,
                    );
                }
            }
        }
    } else {
        for &(_k, fname, base_ctype) in FINE_VIEWS {
            let fcnt = fine_counts.get(fname).copied().unwrap_or(0);
            if fcnt <= 0 {
                continue;
            }
            if fname == "午夜剧场" {
                push_cand(
                    &mut default_items,
                    fname,
                    mid_cnt,
                    &cat_id("午夜剧场"),
                    if mid_mode == "flat" { "movies" } else { "boxsets" },
                    None,
                    None,
                );
            } else if fname == "华语电影" && cn_mov_mode == "boxsets" {
                push_cand(
                    &mut default_items,
                    fname,
                    cn_mov_box_cnt,
                    &fine_view_id(fname),
                    "boxsets",
                    None,
                    None,
                );
            } else if fname == "外语电影" && for_mov_mode == "boxsets" {
                push_cand(
                    &mut default_items,
                    fname,
                    for_mov_box_cnt,
                    &fine_view_id(fname),
                    "boxsets",
                    None,
                    None,
                );
            } else {
                push_cand(
                    &mut default_items,
                    fname,
                    fcnt,
                    &fine_view_id(fname),
                    base_ctype,
                    None,
                    None,
                );
            }
        }
    }

    // 二级升主（对齐 Python _promoted_boxset_map + _promoted_disp_name）
    let mut seen_names: HashSet<String> = default_items.iter().map(|it| it.name.clone()).collect();
    let promoted_map = ctx.promoted_boxset_map(user);
    for pid in &ctx.vcfg.promoted_boxsets {
        let Some((bs, parent)) = promoted_map.get(pid) else {
            continue;
        };
        let (disp_name, old_name) = promoted_disp_name(parent, &bs.name, &seen_names);
        if !seen_names.insert(disp_name.clone()) {
            continue;
        }
        push_cand(
            &mut default_items,
            &disp_name,
            bs.child_count,
            &bs.id,
            "mixed",
            Some(parent.clone()),
            Some(old_name),
        );
    }

    // 待审核（对齐 Python：living_room 恒为 0；midnight_only 只数午夜 pending）
    if scope == SpaceScope::Midnight {
        let pend_cnt = ctx
            .works
            .iter()
            .filter(|w| w.is_pending() && !w.is_av() && w.is_midnight())
            .count() as i64;
        if pend_cnt > 0 {
            push_cand(&mut default_items, "待审核", pend_cnt, PENDING_ID, "mixed", None, None);
        }
    }

    // 主映射无资源隐藏
    default_items.retain(|it| it.child_count > 0);

    let is_midnight_item = |it: &MainViewCandidate| -> bool {
        it.name == "午夜剧场"
            || it.promoted_parent.as_deref() == Some("午夜剧场")
            || it.name.starts_with("午夜剧场 · ")
    };
    let is_hidden = |it: &MainViewCandidate| -> bool {
        ctx.vcfg.hidden.contains(&it.name)
            || ctx.vcfg.hidden.contains(&it.id)
            || it
                .promoted_old_name
                .as_deref()
                .map(|o| ctx.vcfg.hidden.contains(o))
                .unwrap_or(false)
    };

    let mut visible: Vec<MainViewCandidate> = if scope == SpaceScope::Midnight {
        default_items
            .into_iter()
            .filter(|it| {
                !is_hidden(it)
                    && (is_midnight_item(it)
                        || it.name == "待审核"
                        || promoted_in_midnight(it.promoted_parent.as_deref())
                        || (matches!(it.name.as_str(), "追看" | "我的" | "订阅中心")
                            && it.child_count > 0))
            })
            .collect()
    } else {
        default_items
            .into_iter()
            .filter(|it| !is_hidden(it) && !is_midnight_item(it))
            .collect()
    };

    let order_rank: HashMap<String, usize> = ctx
        .vcfg
        .order
        .iter()
        .enumerate()
        .map(|(i, s)| (s.clone(), i))
        .collect();
    if !order_rank.is_empty() {
        visible.sort_by(|a, b| {
            let ra = mapping_order_rank(
                &[
                    a.id.as_str(),
                    a.name.as_str(),
                    a.promoted_old_name.as_deref().unwrap_or(""),
                ],
                a.promoted_parent.as_deref(),
                &order_rank,
            );
            let rb = mapping_order_rank(
                &[
                    b.id.as_str(),
                    b.name.as_str(),
                    b.promoted_old_name.as_deref().unwrap_or(""),
                ],
                b.promoted_parent.as_deref(),
                &order_rank,
            );
            ra.partial_cmp(&rb)
                .unwrap_or(std::cmp::Ordering::Equal)
                .then_with(|| a.orig_idx.cmp(&b.orig_idx))
        });
    }

    let items: Vec<Value> = visible
        .into_iter()
        .map(|mut it| {
            let rkey = if it.promoted_parent.is_some() {
                it.id.as_str()
            } else {
                it.name.as_str()
            };
            let final_name = ctx.vcfg.display_name(rkey, &it.name);
            if let Some(obj) = it.dto.as_object_mut() {
                obj.insert("Name".into(), Value::String(final_name));
            }
            it.dto
        })
        .collect();
    let total = items.len();
    Ok(json!({ "Items": items, "TotalRecordCount": total }))
}

async fn build_av_views(
    pool: &PgPool,
    ctx: &ViewsContext,
    sid: &str,
    user: Option<&AuthUser>,
) -> VlResult<Value> {
    let hide_censored = get_state(pool, "av_display_settings")
        .await
        .ok()
        .flatten()
        .and_then(|v| v.get("hide_censored_after_cracked").and_then(Value::as_bool))
        .unwrap_or(false);
    let cnt_map = count_av_categories_folded(pool, hide_censored).await?;
    let order: HashMap<&str, f64> = ctx
        .vcfg
        .order
        .iter()
        .enumerate()
        .map(|(i, s)| (s.as_str(), i as f64))
        .collect();
    let hidden = &ctx.vcfg.hidden;

    let mut ranked: Vec<(f64, usize, Value)> = Vec::new();
    let push = |list: &mut Vec<(f64, usize, Value)>, rk: f64, dto: Value| {
        let seq = list.len();
        list.push((rk, seq, dto));
    };

    // 1. 追看 / 我的 / 订阅中心 / 自定义片单
    if !hidden.contains("追看") && !hidden.contains(TRACK_ROOT_ID) {
        let tm = ctx.vcfg.display_mode("追看", "boxsets");
        let tc = if tm == "boxsets" {
            ctx.root_boxsets_visible(TRACK_ROOT_ID, user).len() as i64
        } else {
            ctx.parent_work_ids_union(TRACK_ROOT_ID, user).len() as i64
        };
        let r = order.get("追看").copied().unwrap_or(1.0);
        push(
            &mut ranked,
            r,
            view_dto(
                &ctx.vcfg.display_name("追看", "追看"),
                tc,
                sid,
                TRACK_ROOT_ID,
                if tm == "boxsets" { "boxsets" } else { "mixed" },
                "primary",
            ),
        );
    }
    if !hidden.contains("我的") && !hidden.contains(MINE_ROOT_ID) {
        let mm = ctx.vcfg.display_mode("我的", "boxsets");
        let mc = if mm == "boxsets" {
            ctx.root_boxsets_visible(MINE_ROOT_ID, user).len() as i64
        } else {
            ctx.parent_work_ids_union(MINE_ROOT_ID, user).len() as i64
        };
        let r = order.get("我的").copied().unwrap_or(2.0);
        push(
            &mut ranked,
            r,
            view_dto(
                &ctx.vcfg.display_name("我的", "我的"),
                mc,
                sid,
                MINE_ROOT_ID,
                if mm == "boxsets" { "boxsets" } else { "mixed" },
                "primary",
            ),
        );
    }
    if !hidden.contains("订阅中心") && !hidden.contains(SUB_ROOT_ID) {
        let sc = ctx.av_sub_wids.len() as i64;
        if sc > 0 {
            let r = order.get("订阅中心").copied().unwrap_or(3.0);
            push(
                &mut ranked,
                r,
                view_dto(
                    &ctx.vcfg.display_name("订阅中心", "订阅中心"),
                    sc,
                    sid,
                    SUB_ROOT_ID,
                    "mixed",
                    "primary",
                ),
            );
        }
    }
    if !hidden.contains("自定义片单")
        && !hidden.contains("我的片单")
        && !hidden.contains(COL_ROOT_ID)
    {
        let cm = ctx.vcfg.display_mode("自定义片单", "boxsets");
        let cc = if cm == "boxsets" {
            ctx.root_boxsets_visible(COL_ROOT_ID, user).len() as i64
        } else {
            ctx.parent_work_ids_union(COL_ROOT_ID, user).len() as i64
        };
        if cc > 0 {
            let r = order.get("自定义片单").copied().unwrap_or(4.0);
            push(
                &mut ranked,
                r,
                view_dto(
                    &ctx.vcfg.display_name("自定义片单", "自定义片单"),
                    cc,
                    sid,
                    COL_ROOT_ID,
                    if cm == "boxsets" { "boxsets" } else { "mixed" },
                    "primary",
                ),
            );
        }
    }

    // 2. AV 6 大业务分类
    for (idx, &(gname, _kids)) in AV_CATEGORY_TREE.iter().enumerate() {
        let cnt = cnt_map.get(gname).copied().unwrap_or(0);
        let gid = format!("{AV_GRP_PREFIX}{idx:02}");
        if cnt <= 0 || hidden.contains(gname) || hidden.contains(&gid) {
            continue;
        }
        let dm = ctx.vcfg.display_mode(gname, "boxsets");
        let ctype = if dm == "boxsets" {
            if matches!(gname, "日系 AV" | "欧美成人") {
                "mixed"
            } else {
                "boxsets"
            }
        } else {
            "movies"
        };
        let r = order.get(gname).copied().unwrap_or(20.0 + idx as f64);
        push(
            &mut ranked,
            r,
            view_dto(
                &ctx.vcfg.display_name(gname, gname),
                cnt,
                sid,
                &gid,
                ctype,
                "primary",
            ),
        );
    }

    // 3. 二级升主（支持 av_cat_* 及追看/我的/自定义片单子片单升主）
    let mut seen_av_names: HashSet<String> = ranked
        .iter()
        .filter_map(|(_, _, dto)| dto.get("Name").and_then(Value::as_str).map(ToOwned::to_owned))
        .collect();
    let non_cat_want: HashSet<&str> = ctx
        .vcfg
        .promoted_boxsets
        .iter()
        .map(String::as_str)
        .filter(|p| !p.is_empty() && !p.starts_with("av_cat_"))
        .collect();
    let mut non_cat_map: HashMap<String, (BoxsetEntry, &'static str)> = HashMap::new();
    if !non_cat_want.is_empty() {
        for (ckey, pname) in [("track", "追看"), ("mine", "我的"), ("my", "自定义片单")] {
            for bs in ctx.root_boxsets_all_for_container(ckey, user) {
                if non_cat_want.contains(bs.id.as_str()) && !non_cat_map.contains_key(&bs.id) {
                    non_cat_map.insert(bs.id.clone(), (bs, pname));
                }
            }
        }
    }
    for pid in &ctx.vcfg.promoted_boxsets {
        if hidden.contains(pid) {
            continue;
        }
        if let Some(cname) = av_cat_name(pid) {
            let cnt = if cname == "中文字幕" {
                cnt_map.get("日系 AV|zh").copied().unwrap_or(0)
            } else {
                cnt_map.get(cname).copied().unwrap_or(0)
            };
            if cnt <= 0 {
                continue;
            }
            let cidx = AV_VIRTUAL_LIBRARIES
                .iter()
                .position(|n| *n == cname)
                .unwrap_or(0);
            let cid = format!("av_cat_{cidx:02}");
            let parent = AV_CATEGORY_TREE
                .iter()
                .find(|(_, kids)| kids.contains(&cname))
                .map(|(g, _)| *g)
                .unwrap_or("");
            let r = order
                .get(cid.as_str())
                .copied()
                .unwrap_or_else(|| order.get(parent).copied().unwrap_or(20.0) + 0.5);
            push(
                &mut ranked,
                r,
                view_dto(
                    &ctx.vcfg.display_name(&cid, cname),
                    cnt,
                    sid,
                    &cid,
                    "movies",
                    "primary",
                ),
            );
        } else if let Some((bs, par)) = non_cat_map.get(pid) {
            if bs.name.is_empty() || hidden.contains(&bs.name) || bs.child_count <= 0 {
                continue;
            }
            let (disp, _) = promoted_disp_name(par, &bs.name, &seen_av_names);
            seen_av_names.insert(disp.clone());
            let r = order
                .get(pid.as_str())
                .or_else(|| order.get(bs.name.as_str()))
                .copied()
                .unwrap_or_else(|| order.get(*par).copied().unwrap_or(10.0) + 0.5);
            push(
                &mut ranked,
                r,
                view_dto(
                    &ctx.vcfg.display_name(pid, &disp),
                    bs.child_count,
                    sid,
                    pid,
                    "mixed",
                    "primary",
                ),
            );
        }
    }

    // 4. AV 待审核入口（0 隐藏）
    if !hidden.contains("待审核") && !hidden.contains(PENDING_ID) {
        let pend_cnt = ctx
            .works
            .iter()
            .filter(|w| w.is_pending() && w.is_av())
            .count() as i64;
        if pend_cnt > 0 {
            let r = order
                .get(PENDING_ID)
                .or_else(|| order.get("待审核"))
                .copied()
                .unwrap_or(90.0);
            push(
                &mut ranked,
                r,
                view_dto(
                    &ctx.vcfg.display_name(PENDING_ID, "待审核"),
                    pend_cnt,
                    sid,
                    PENDING_ID,
                    "mixed",
                    "primary",
                ),
            );
        }
    }

    ranked.sort_by(|a, b| {
        a.0.partial_cmp(&b.0)
            .unwrap_or(std::cmp::Ordering::Equal)
            .then_with(|| a.1.cmp(&b.1))
    });
    let items: Vec<Value> = ranked.into_iter().map(|(_, _, v)| v).collect();
    let total = items.len();
    Ok(json!({ "Items": items, "TotalRecordCount": total }))
}

/// `GET /Library/VirtualFolders` & `/Library/SelectableMediaFolders` (+ `/emby/...`)
pub async fn library_virtual_folders(
    State(st): State<EmbyState>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<Json<Value>> {
    let scope = require_space(space)?;
    let user = require_emby_auth(&st, &headers, uri.query(), Some(scope)).await?;
    let views = build_views_payload_for_user(&st, scope, Some(&user)).await?;
    let arr = views
        .get("Items")
        .and_then(|v| v.as_array())
        .cloned()
        .unwrap_or_default();
    let folders: Vec<Value> = arr
        .into_iter()
        .map(|v| {
            let name = v.get("Name").and_then(|x| x.as_str()).unwrap_or("").to_string();
            let id = v.get("Id").and_then(|x| x.as_str()).unwrap_or("").to_string();
            let ptag = v
                .get("ImageTags")
                .and_then(|x| x.get("Primary"))
                .and_then(|x| x.as_str())
                .unwrap_or("")
                .to_string();
            let ctype = v
                .get("CollectionType")
                .and_then(|x| x.as_str())
                .unwrap_or("mixed")
                .to_string();
            json!({
                "Name": name,
                "Id": id,
                "ItemId": id,
                "PrimaryImageTag": ptag,
                "CollectionType": ctype,
                "Locations": [format!("/virtual/{name}")],
            })
        })
        .collect();
    Ok(Json(Value::Array(folders)))
}

/// `GET /Library/VirtualFolders/Query` & `/emby/Library/VirtualFolders/Query`
pub async fn library_virtual_folders_query(
    State(st): State<EmbyState>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<Json<Value>> {
    let Json(folders_val) = library_virtual_folders(State(st), headers, uri, space).await?;
    let folders = folders_val.as_array().cloned().unwrap_or_default();
    let items: Vec<Value> = folders
        .into_iter()
        .map(|mut f| {
            let locs = f
                .get("Locations")
                .and_then(|v| v.as_array())
                .cloned()
                .unwrap_or_default();
            let path_infos: Vec<Value> = locs.into_iter().map(|l| json!({ "Path": l })).collect();
            if let Some(obj) = f.as_object_mut() {
                obj.insert("LibraryOptions".into(), json!({ "PathInfos": path_infos }));
            }
            f
        })
        .collect();
    let total = items.len();
    Ok(Json(json!({
        "Items": items,
        "TotalRecordCount": total,
        "StartIndex": 0,
    })))
}

/// 辅助：检查 `av_cat_id` / `av_grp` / `Map` 引用保持零警告
#[allow(dead_code)]
fn _unused_check() -> (Option<String>, Option<(&'static str, &'static [&'static str])>, usize) {
    (av_cat_id("有码"), av_grp("av_grp_00"), Map::new().len())
}
