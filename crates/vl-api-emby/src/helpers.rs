use std::collections::{BTreeSet, HashMap};

use axum::http::HeaderMap;
use axum::Extension;
use chrono::{DateTime, Utc};
use serde_json::{json, Map, Value};
use sqlx::{FromRow, PgPool, QueryBuilder};
use uuid::Uuid;
use vl_core::{AppConfig, SpaceScope, VlError, VlResult};
use vl_db::models::AuthUser;
use vl_db::repo::app_state::{get_state, set_state};

use crate::RequestSpace;

pub const EMBY_USER_ID: &str = "00000000000000000000000000000001";

pub const CAT_PREFIX: &str = "cat_";
pub const WATCHLIST_ID: &str = "cat_watchlist";
pub const WATCHING_ID: &str = "cat_watching";
pub const REWATCH_ID: &str = "cat_rewatch";
pub const PENDING_ID: &str = "cat_pending";
pub const FAV_ROOT_ID: &str = "fav_root";
pub const HISTORY_ID: &str = "cat_history";
pub const COL_ROOT_ID: &str = "col_root";
pub const TRACK_ROOT_ID: &str = "track_root";
pub const MINE_ROOT_ID: &str = "mine_root";
pub const RATING_ID: &str = "cat_ratings";
pub const SUB_TODAY_ID: &str = "subs_today";
pub const CAL_ROOT_ID: &str = "subs_calendar";
pub const CAL_DAY_PREFIX: &str = "subs_cal_";
pub const COL_PREFIX: &str = "col_";
pub const SMART_COL_PREFIX: &str = "scol_";
pub const SUB_ROOT_ID: &str = "subs_root";
pub const SUB_GROUP_PREFIX: &str = "subs_grp_";
pub const TV_ENT_ROOT_ID: &str = "tv_ent_root";
pub const TV_ENT_PREFIX: &str = "tvent_";
pub const MID_REGION_PREFIX: &str = "mid_region_";
pub const MID_TIER_PREFIX: &str = "mid_tier_";
pub const TOP_GROUP_PREFIX: &str = "top_";
pub const TOP_REGION_PREFIX: &str = "topreg_";
pub const FINE_VIEW_PREFIX: &str = "fview_";
pub const CN_MOVIE_SUB_PREFIX: &str = "cnmov_";
pub const FOR_MOVIE_SUB_PREFIX: &str = "formov_";
pub const USER_SMART_PREFIX: &str = "uspl_";
pub const DYN_PREFIX: &str = "dyn_";
pub const SEASON_PREFIX: &str = "s_";
pub const EP_PREFIX: &str = "ep_";
pub const AV_CAT_PREFIX: &str = "av_cat_";
pub const AV_GRP_PREFIX: &str = "av_grp_";
pub const AV_SER_PREFIX: &str = "avser_";
pub const AV_SSEA_PREFIX: &str = "avssea_";
pub const AV_EP_PREFIX: &str = "avep_";

pub const STANDARD_CATEGORIES: &[&str] = &[
    "华语电影",
    "日韩电影",
    "欧美电影",
    "动画电影",
    "国产剧",
    "日韩剧",
    "欧美剧",
    "国漫",
    "日漫",
    "欧美动漫",
    "综艺",
    "纪录片",
    "儿童片",
    "演唱会",
    "午夜剧场",
    "其他电影",
    "其他剧集",
];

pub const PRIMARY_TOP_GROUPS: &[&str] = &[
    "电影",
    "电视剧",
    "动漫",
    "综艺",
    "纪录片",
    "演唱会",
    "午夜剧场",
];

pub const FINE_VIEWS: &[(&str, &str, &str)] = &[
    ("cn_movie", "华语电影", "movies"),
    ("foreign_movie", "外语电影", "movies"),
    ("anim_movie", "动画电影", "movies"),
    ("cn_tv", "国产剧", "tvshows"),
    ("jpkr_tv", "日韩剧", "tvshows"),
    ("west_tv", "欧美剧", "tvshows"),
    ("cn_anime", "国漫", "tvshows"),
    ("jp_anime", "日漫", "tvshows"),
    ("variety", "综艺", "tvshows"),
    ("doc", "纪录片", "mixed"),
    ("concert", "演唱会", "movies"),
    ("midnight", "午夜剧场", "boxsets"),
];

pub const AV_VIRTUAL_LIBRARIES: &[&str] = &[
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

pub const AV_CATEGORY_TREE: &[(&str, &[&str])] = &[
    (
        "日系 AV",
        &["日本有码", "中文字幕", "无码流出", "无码破解", "原生无码", "日系素人", "FC2"],
    ),
    (
        "国产成人",
        &["国产传媒", "成人短剧", "探花约拍", "网红博主", "国产剧情", "私拍自拍"],
    ),
    ("主播直播", &["中文主播", "韩国 BJ", "欧美主播"]),
    ("欧美成人", &["欧美厂牌", "欧美素人"]),
    ("里番动漫", &["2D 里番", "3D 动漫"]),
    ("特色专区", &["VR专区", "R18综艺", "院线三级", "其他精选"]),
];

pub const AV_VSER_FOLD_CATS: &[&str] = &[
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

pub const AV_VSER_IGNORE: &[&str] = &[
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

pub fn av_category_aliases(cat: &str) -> &'static [&'static str] {
    match cat {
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

pub fn category_collection_type(cat_name: &str) -> &'static str {
    match cat_name {
        "华语电影" | "日韩电影" | "欧美电影" | "动画电影" | "演唱会" | "午夜剧场"
        | "其他电影" | "电影" => "movies",
        "国产剧" | "日韩剧" | "欧美剧" | "国漫" | "日漫" | "欧美动漫" | "综艺" | "儿童片"
        | "其他剧集" | "电视剧" | "动漫" => "tvshows",
        "纪录片" => "mixed",
        _ => "mixed",
    }
}

pub fn category_top_group(cat_name: &str, media_type: &str) -> &'static str {
    match cat_name.trim() {
        "午夜剧场" => "午夜剧场",
        "华语电影" | "日韩电影" | "欧美电影" | "动画电影" | "其他电影" => "电影",
        "国产剧" | "日韩剧" | "欧美剧" | "其他剧集" => "电视剧",
        "国漫" | "日漫" | "欧美动漫" => "动漫",
        "综艺" => "综艺",
        "纪录片" => "纪录片",
        "演唱会" => "演唱会",
        "儿童片" => {
            if media_type.eq_ignore_ascii_case("movie") {
                "电影"
            } else {
                "动漫"
            }
        }
        _ => {
            if media_type.eq_ignore_ascii_case("movie") {
                "电影"
            } else {
                "电视剧"
            }
        }
    }
}

pub fn work_fine_view_name(primary_category: &str, media_type: &str) -> &'static str {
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

pub fn fine_view_id(name: &str) -> String {
    if name == "午夜剧场" {
        return cat_id("午夜剧场");
    }
    for (k, n, _) in FINE_VIEWS {
        if *n == name {
            return format!("{FINE_VIEW_PREFIX}{k}");
        }
    }
    cat_id(name)
}

pub fn fine_view_from_id(pid: &str) -> Option<&'static str> {
    let key = pid.strip_prefix(FINE_VIEW_PREFIX)?;
    FINE_VIEWS.iter().find(|(k, _, _)| *k == key).map(|(_, n, _)| *n)
}

pub fn top_group_id(name: &str) -> String {
    if name == "午夜剧场" {
        return cat_id("午夜剧场");
    }
    let idx = PRIMARY_TOP_GROUPS.iter().position(|g| *g == name).unwrap_or(0);
    format!("{TOP_GROUP_PREFIX}{idx:02}")
}

pub fn top_group_from_id(pid: &str) -> Option<&'static str> {
    if pid.starts_with(TOP_REGION_PREFIX) {
        return None;
    }
    let rest = pid.strip_prefix(TOP_GROUP_PREFIX)?;
    let idx: usize = rest.parse().ok()?;
    PRIMARY_TOP_GROUPS.get(idx).copied()
}

pub fn cat_id(cat_name: &str) -> String {
    let idx = STANDARD_CATEGORIES
        .iter()
        .position(|c| *c == cat_name)
        .unwrap_or(STANDARD_CATEGORIES.len() - 1);
    format!("{CAT_PREFIX}{idx:02}")
}

pub fn cat_from_id(item_id: &str) -> Option<&'static str> {
    let rest = item_id.strip_prefix(CAT_PREFIX)?;
    let idx: usize = rest.parse().ok()?;
    STANDARD_CATEGORIES.get(idx).copied()
}

pub fn av_cat_name(item_id: &str) -> Option<&'static str> {
    let rest = item_id.strip_prefix(AV_CAT_PREFIX)?;
    let idx: usize = rest.parse().ok()?;
    AV_VIRTUAL_LIBRARIES.get(idx).copied()
}

pub fn av_cat_id(name: &str) -> Option<String> {
    let idx = AV_VIRTUAL_LIBRARIES.iter().position(|n| *n == name)?;
    Some(format!("{AV_CAT_PREFIX}{idx:02}"))
}

pub fn av_grp(item_id: &str) -> Option<(&'static str, &'static [&'static str])> {
    let rest = item_id.strip_prefix(AV_GRP_PREFIX)?;
    let idx: usize = rest.parse().ok()?;
    AV_CATEGORY_TREE.get(idx).copied()
}

pub fn parse_uuid_hex(raw: &str) -> Option<Uuid> {
    Uuid::parse_str(raw.trim()).ok()
}

pub fn require_space(space: Option<Extension<RequestSpace>>) -> VlResult<SpaceScope> {
    space
        .map(|Extension(s)| s.0)
        .ok_or_else(|| VlError::Gone("旧地址已停用，请使用常规 (/regular)、午夜 (/midnight) 或 AV (/AV) 独立入口".into()))
}

pub fn space_mode_key(scope: SpaceScope) -> &'static str {
    match scope {
        SpaceScope::Regular => "living_room",
        SpaceScope::Midnight => "midnight_only",
        SpaceScope::Av => "av_only",
    }
}

pub fn space_slug(scope: SpaceScope) -> &'static str {
    match scope {
        SpaceScope::Regular => "regular",
        SpaceScope::Midnight => "midnight",
        SpaceScope::Av => "AV",
    }
}

pub fn space_label(scope: SpaceScope) -> &'static str {
    match scope {
        SpaceScope::Regular => "常规",
        SpaceScope::Midnight => "午夜",
        SpaceScope::Av => "AV",
    }
}

pub fn fmt_emby_dt(dt: Option<DateTime<Utc>>) -> Option<String> {
    dt.map(|d| d.format("%Y-%m-%dT%H:%M:%S.0000000Z").to_string())
}

pub fn fmt_emby_dt_now(dt: DateTime<Utc>) -> String {
    dt.format("%Y-%m-%dT%H:%M:%S.0000000Z").to_string()
}

pub fn det_id(prefix: &str, text: &str) -> String {
    md5_hex(format!("{prefix}:{text}").as_bytes())
}

pub fn av_vser_hash(series_name: &str) -> String {
    md5_hex(format!("avser:{series_name}").as_bytes())[..12].to_string()
}

/// 纯 Rust RFC 1321 MD5（与 Python `hashlib.md5` 100% 字节一致，零额外依赖）。
pub fn md5_hex(data: &[u8]) -> String {
    const S: [u32; 64] = [
        7, 12, 17, 22, 7, 12, 17, 22, 7, 12, 17, 22, 7, 12, 17, 22, 5, 9, 14, 20, 5, 9, 14, 20,
        5, 9, 14, 20, 5, 9, 14, 20, 4, 11, 16, 23, 4, 11, 16, 23, 4, 11, 16, 23, 4, 11, 16, 23,
        6, 10, 15, 21, 6, 10, 15, 21, 6, 10, 15, 21, 6, 10, 15, 21,
    ];
    const K: [u32; 64] = [
        0xd76aa478, 0xe8c7b756, 0x242070db, 0xc1bdceee, 0xf57c0faf, 0x4787c62a, 0xa8304613,
        0xfd469501, 0x698098d8, 0x8b44f7af, 0xffff5bb1, 0x895cd7be, 0x6b901122, 0xfd987193,
        0xa679438e, 0x49b40821, 0xf61e2562, 0xc040b340, 0x265e5a51, 0xe9b6c7aa, 0xd62f105d,
        0x02441453, 0xd8a1e681, 0xe7d3fbc8, 0x21e1cde6, 0xc33707d6, 0xf4d50d87, 0x455a14ed,
        0xa9e3e905, 0xfcefa3f8, 0x676f02d9, 0x8d2a4c8a, 0xfffa3942, 0x8771f681, 0x6d9d6122,
        0xfde5380c, 0xa4beea44, 0x4bdecfa9, 0xf6bb4b60, 0xbebfbc70, 0x289b7ec6, 0xeaa127fa,
        0xd4ef3085, 0x04881d05, 0xd9d4d039, 0xe6db99e5, 0x1fa27cf8, 0xc4ac5665, 0xf4292244,
        0x432aff97, 0xab9423a7, 0xfc93a039, 0x655b59c3, 0x8f0ccc92, 0xffeff47d, 0x85845dd1,
        0x6fa87e4f, 0xfe2ce6e0, 0xa3014314, 0x4e0811a1, 0xf7537e82, 0xbd3af235, 0x2ad7d2bb,
        0xeb86d391,
    ];

    let mut msg = data.to_vec();
    let bit_len = (data.len() as u64) * 8;
    msg.push(0x80);
    while (msg.len() % 64) != 56 {
        msg.push(0);
    }
    msg.extend_from_slice(&bit_len.to_le_bytes());

    let mut a0: u32 = 0x67452301;
    let mut b0: u32 = 0xefcdab89;
    let mut c0: u32 = 0x98badcfe;
    let mut d0: u32 = 0x10325476;

    for chunk in msg.chunks_exact(64) {
        let mut m = [0u32; 16];
        for i in 0..16 {
            m[i] = u32::from_le_bytes([
                chunk[i * 4],
                chunk[i * 4 + 1],
                chunk[i * 4 + 2],
                chunk[i * 4 + 3],
            ]);
        }
        let (mut a, mut b, mut c, mut d) = (a0, b0, c0, d0);
        for i in 0..64 {
            let (f, g) = match i {
                0..=15 => ((b & c) | (!b & d), i),
                16..=31 => ((d & b) | (!d & c), (5 * i + 1) % 16),
                32..=47 => (b ^ c ^ d, (3 * i + 5) % 16),
                _ => (c ^ (b | !d), (7 * i) % 16),
            };
            let tmp = a.wrapping_add(f).wrapping_add(K[i]).wrapping_add(m[g]);
            a = d;
            d = c;
            c = b;
            b = b.wrapping_add(tmp.rotate_left(S[i]));
        }
        a0 = a0.wrapping_add(a);
        b0 = b0.wrapping_add(b);
        c0 = c0.wrapping_add(c);
        d0 = d0.wrapping_add(d);
    }

    let mut out = [0u8; 16];
    out[0..4].copy_from_slice(&a0.to_le_bytes());
    out[4..8].copy_from_slice(&b0.to_le_bytes());
    out[8..12].copy_from_slice(&c0.to_le_bytes());
    out[12..16].copy_from_slice(&d0.to_le_bytes());
    hex::encode(out)
}

/// 三空间 SQL 硬隔离条件（排除已合并、pending 与活跃墓碑）。
pub fn push_space_filter<'a>(qb: &mut QueryBuilder<'a, sqlx::Postgres>, space: SpaceScope) {
    qb.push(" AND w.merged_into_work_id IS NULL");
    qb.push(" AND COALESCE(w.review_status, 'confirmed') <> 'pending'");
    qb.push(" AND NOT EXISTS (SELECT 1 FROM tombstones t WHERE t.work_id = w.work_id AND t.active = TRUE AND t.scope = 'work')");
    match space {
        SpaceScope::Regular => {
            qb.push(" AND COALESCE(w.classification_state, 'normal') NOT IN ('midnight', 'av')");
            qb.push(" AND COALESCE(w.primary_category, '') <> '午夜剧场'");
        }
        SpaceScope::Midnight => {
            qb.push(" AND (w.classification_state = 'midnight' OR w.primary_category = '午夜剧场')");
            qb.push(" AND COALESCE(w.classification_state, 'normal') <> 'av'");
        }
        SpaceScope::Av => {
            qb.push(" AND w.classification_state = 'av'");
        }
    }
}

/// 详情/播放/写操作用空间过滤（本空间待审 `pending` 放行，跨空间仍严格 404）。
pub fn push_space_filter_allow_pending<'a>(
    qb: &mut QueryBuilder<'a, sqlx::Postgres>,
    space: SpaceScope,
) {
    qb.push(" AND w.merged_into_work_id IS NULL");
    qb.push(" AND NOT EXISTS (SELECT 1 FROM tombstones t WHERE t.work_id = w.work_id AND t.active = TRUE AND t.scope = 'work')");
    match space {
        SpaceScope::Regular => {
            qb.push(" AND COALESCE(w.classification_state, 'normal') NOT IN ('midnight', 'av')");
            qb.push(" AND COALESCE(w.primary_category, '') <> '午夜剧场'");
        }
        SpaceScope::Midnight => {
            qb.push(" AND (w.classification_state = 'midnight' OR w.primary_category = '午夜剧场')");
            qb.push(" AND COALESCE(w.classification_state, 'normal') <> 'av'");
        }
        SpaceScope::Av => {
            qb.push(" AND w.classification_state = 'av'");
        }
    }
}

/// 判断单条作品行是否属于指定空间（对齐 Python `_mode_allows_work`）。
#[allow(dead_code)]
pub fn work_allowed_in_space(w: &EmbyWorkRow, space: SpaceScope, allow_pending: bool) -> bool {
    if !allow_pending && w.review_status.as_deref() == Some("pending") {
        return false;
    }
    let is_av = w.classification_state.as_deref() == Some("av")
        || w.primary_category.eq_ignore_ascii_case("AV");
    let is_mid = w.classification_state.as_deref() == Some("midnight")
        || w.primary_category == "午夜剧场";
    match space {
        SpaceScope::Av => is_av,
        SpaceScope::Midnight => !is_av && is_mid,
        SpaceScope::Regular => !is_av && !is_mid,
    }
}

#[allow(dead_code)]
#[derive(Debug, Clone, FromRow)]
pub struct EmbyWorkRow {
    pub work_id: Uuid,
    pub media_type: String,
    pub canonical_title: String,
    pub original_title: String,
    pub sort_title: String,
    pub year: Option<i32>,
    pub overview: String,
    pub poster_path: String,
    pub backdrop_path: String,
    pub rating: Option<f64>,
    pub genres: Value,
    pub origin_country: Value,
    pub meta_json: Value,
    pub tmdb_id: String,
    pub imdb_id: String,
    pub douban_id: String,
    pub primary_category: String,
    pub sub_category: Option<String>,
    pub classification_state: Option<String>,
    pub review_status: Option<String>,
    pub asset_status: String,
    pub best_quality: String,
    pub season_count: i32,
    pub episode_count: i32,
    pub intake_tags: Value,
    pub is_favorite: bool,
    pub is_played: bool,
    pub playback_position_ticks: Option<i64>,
    pub last_played_at: Option<DateTime<Utc>>,
    pub last_played_source: Option<String>,
    pub personal_rating: Option<f64>,
    pub personal_note: String,
    pub personal_tags: Option<Value>,
    pub rewatch_worthy: Option<bool>,
    pub rewatch_count: Option<i32>,
    pub is_pinned: Option<bool>,
    pub first_seen_at: DateTime<Utc>,
    pub last_seen_at: DateTime<Utc>,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
}

pub const WORK_SELECT_COLS: &str = "\
    w.work_id, w.media_type, COALESCE(w.canonical_title, '') AS canonical_title, \
    COALESCE(w.original_title, '') AS original_title, COALESCE(w.sort_title, '') AS sort_title, \
    w.year, COALESCE(w.overview, '') AS overview, \
    COALESCE(w.poster_path, '') AS poster_path, COALESCE(w.backdrop_path, '') AS backdrop_path, \
    w.rating, COALESCE(w.genres, '[]'::jsonb) AS genres, \
    COALESCE(w.origin_country, '[]'::jsonb) AS origin_country, \
    COALESCE(w.meta_json, '{}'::jsonb) AS meta_json, \
    COALESCE(w.tmdb_id, '') AS tmdb_id, COALESCE(w.imdb_id, '') AS imdb_id, \
    COALESCE(w.douban_id, '') AS douban_id, \
    COALESCE(w.primary_category, '') AS primary_category, w.sub_category, \
    w.classification_state, w.review_status, \
    COALESCE(w.asset_status, 'owned') AS asset_status, \
    COALESCE(w.best_quality, '') AS best_quality, \
    COALESCE(w.season_count, 0) AS season_count, COALESCE(w.episode_count, 0) AS episode_count, \
    COALESCE(w.intake_tags, '[]'::jsonb) AS intake_tags, \
    COALESCE(w.is_favorite, FALSE) AS is_favorite, COALESCE(w.is_played, FALSE) AS is_played, \
    w.playback_position_ticks, w.last_played_at, w.last_played_source, \
    w.personal_rating, COALESCE(w.personal_note, '') AS personal_note, w.personal_tags, \
    w.rewatch_worthy, w.rewatch_count, w.is_pinned, \
    w.first_seen_at, w.last_seen_at, COALESCE(w.created_at, w.first_seen_at) AS created_at, w.updated_at";

#[allow(dead_code)]
#[derive(Debug, Clone, FromRow)]
pub struct EmbyEpisodeRow {
    pub episode_id: Uuid,
    pub work_id: Uuid,
    pub season_number: i32,
    pub episode_number: i32,
    pub title: String,
    pub overview: String,
    pub meta_json: Value,
    pub best_quality: String,
    pub is_played: bool,
    pub playback_position_ticks: i64,
    pub last_played_at: Option<DateTime<Utc>>,
    pub last_played_source: Option<String>,
    pub first_seen_at: DateTime<Utc>,
    pub last_seen_at: DateTime<Utc>,
}

pub const EPISODE_SELECT_COLS: &str = "\
    e.episode_id, e.work_id, e.season_number, e.episode_number, \
    COALESCE(e.title, '') AS title, COALESCE(e.overview, '') AS overview, \
    COALESCE(e.meta_json, '{}'::jsonb) AS meta_json, \
    COALESCE(e.best_quality, '') AS best_quality, \
    COALESCE(e.is_played, FALSE) AS is_played, \
    COALESCE(e.playback_position_ticks, 0) AS playback_position_ticks, \
    e.last_played_at, e.last_played_source, e.first_seen_at, e.last_seen_at";

#[allow(dead_code)]
#[derive(Debug, Clone, FromRow)]
pub struct LocalResourceRow {
    pub resource_id: Uuid,
    pub source_id: Uuid,
    pub work_id: Option<Uuid>,
    pub emby_item_id: String,
    pub media_source_id: String,
    pub file_name: String,
    pub container: String,
    pub size_bytes: i64,
    pub bitrate: i64,
    pub width: i32,
    pub height: i32,
    pub video_codec: String,
    pub dynamic_range: String,
    pub availability: String,
}

#[allow(dead_code)]
#[derive(Debug, Clone, FromRow)]
pub struct AvMetaLite {
    pub work_id: Uuid,
    pub canonical_code: String,
    pub actresses: Value,
    pub studio: String,
    pub series_name: String,
    pub release_date: String,
    pub creator_group: String,
    pub duration_seconds: i32,
    pub primary_av_category: String,
    pub version_categories: Value,
    pub av_tags: Value,
    pub has_zh_sub: bool,
    pub is_playable: bool,
}

pub async fn load_server_id(pool: &PgPool) -> String {
    if let Ok(Some(val)) = get_state(pool, "emby_server_id").await {
        if let Some(id) = val.get("id").and_then(|v| v.as_str()).filter(|s| !s.is_empty()) {
            return id.to_string();
        }
    }
    let sid = Uuid::new_v4().simple().to_string();
    let _ = set_state(pool, "emby_server_id", &json!({ "id": sid })).await;
    sid
}

pub async fn load_virtual_media_source_enabled(pool: &PgPool, cfg: &AppConfig) -> bool {
    if let Ok(Some(val)) = get_state(pool, "virtual_media_source").await {
        if let Some(b) = val.get("enabled").and_then(|v| v.as_bool()) {
            return b;
        }
    }
    cfg.virtual_media_source
}

pub async fn load_views_settings(pool: &PgPool, scope: SpaceScope) -> Value {
    let raw = get_state(pool, "emby_views_settings")
        .await
        .ok()
        .flatten()
        .unwrap_or_else(|| json!({}));
    let mode_key = space_mode_key(scope);
    if let Some(per_mode) = raw
        .get("modes")
        .and_then(|m| m.get(mode_key))
        .filter(|v| v.is_object())
    {
        return per_mode.clone();
    }
    raw
}

pub fn mapping_display_name(vcfg: &Value, key: &str, default_name: &str) -> String {
    vcfg.get("display_names")
        .and_then(|m| m.get(key))
        .and_then(|v| v.as_str())
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or(default_name)
        .to_string()
}

pub fn request_base_url(headers: &HeaderMap) -> String {
    let proto = headers
        .get("x-forwarded-proto")
        .and_then(|v| v.to_str().ok())
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or("http");
    let host = headers
        .get("x-forwarded-host")
        .or_else(|| headers.get("host"))
        .and_then(|v| v.to_str().ok())
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or("127.0.0.1:8000");
    format!("{proto}://{host}")
}

#[allow(dead_code)]
pub fn absolutize(headers: &HeaderMap, scope: SpaceScope, url: &str) -> String {
    if url.starts_with("http://") || url.starts_with("https://") {
        return url.to_string();
    }
    let base = request_base_url(headers);
    let prefix = scope.emby_prefix();
    if url.starts_with(prefix) {
        format!("{base}{url}")
    } else if url.starts_with('/') {
        format!("{base}{prefix}{url}")
    } else {
        format!("{base}{prefix}/{url}")
    }
}

pub fn query_param_ci(raw_query: Option<&str>, key: &str) -> Option<String> {
    let qs = raw_query?;
    for pair in qs.split('&') {
        if let Some((k, v)) = pair.split_once('=') {
            if k.eq_ignore_ascii_case(key) {
                return Some(percent_decode(v));
            }
        }
    }
    None
}

pub fn percent_decode(input: &str) -> String {
    let bytes = input.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        match bytes[i] {
            b'+' => {
                out.push(b' ');
                i += 1;
            }
            b'%' if i + 2 < bytes.len() => {
                if let Ok(b) = u8::from_str_radix(&input[i + 1..i + 3], 16) {
                    out.push(b);
                    i += 3;
                    continue;
                }
                out.push(b'%');
                i += 1;
            }
            b => {
                out.push(b);
                i += 1;
            }
        }
    }
    String::from_utf8_lossy(&out).into_owned()
}

pub fn user_emby_id(user: Option<&AuthUser>) -> String {
    match user {
        None => EMBY_USER_ID.to_string(),
        Some(u) if u.role.eq_ignore_ascii_case("super_admin") => EMBY_USER_ID.to_string(),
        Some(u) => u.user_id.simple().to_string(),
    }
}

pub fn user_dto(server_id: &str, cfg: &AppConfig, user: Option<&AuthUser>, has_password: bool) -> Value {
    let name = user
        .map(|u| u.username.as_str())
        .unwrap_or(&cfg.emby_username);
    let id = user_emby_id(user);
    let is_admin = user.map(|u| u.is_admin()).unwrap_or(true);
    json!({
        "Name": name,
        "ServerId": server_id,
        "Id": id,
        "HasPassword": has_password,
        "HasConfiguredPassword": has_password,
        "HasConfiguredEasyPassword": false,
        "EnableAutoLogin": !has_password,
        "Configuration": {
            "PlayDefaultAudioTrack": true,
            "SubtitleLanguagePreference": "chi",
            "DisplayMissingEpisodes": true,
            "GroupedFolders": [],
            "SubtitleMode": "Default",
            "DisplayCollectionsView": true,
            "EnableLocalPassword": false,
            "OrderedViews": [],
            "LatestItemsExcludes": [],
            "MyMediaExcludes": [],
            "HidePlayedInLatest": false,
            "RememberAudioSelections": true,
            "RememberSubtitleSelections": true,
            "EnableNextEpisodeAutoPlay": true,
        },
        "Policy": {
            "IsAdministrator": is_admin,
            "IsHidden": false,
            "IsDisabled": false,
            "EnableAllFolders": true,
            "EnableAllDevices": true,
            "EnableAllChannels": true,
            "EnableMediaPlayback": true,
            "EnableAudioPlaybackTranscoding": true,
            "EnableVideoPlaybackTranscoding": true,
            "EnablePlaybackRemuxing": true,
            "EnableContentDeletion": false,
            "EnableSyncTranscoding": false,
        }
    })
}

pub fn player_is_movie(w: &EmbyWorkRow) -> bool {
    if w.classification_state.as_deref() == Some("av")
        || w.primary_category.eq_ignore_ascii_case("AV")
    {
        return true;
    }
    w.media_type.eq_ignore_ascii_case("movie")
}

pub fn player_type(w: &EmbyWorkRow) -> &'static str {
    if player_is_movie(w) {
        "Movie"
    } else {
        "Series"
    }
}

/// C2 / 红线 1：AV 域与 pending 作品绝不下发 TMDB/IMDb/Douban/Tvdb ProviderIds！
pub fn provider_ids_for_work(w: &EmbyWorkRow, scope: SpaceScope) -> Map<String, Value> {
    let mut pids = Map::new();
    let is_av = scope == SpaceScope::Av
        || w.classification_state.as_deref() == Some("av")
        || w.primary_category.eq_ignore_ascii_case("AV");
    if is_av || w.review_status.as_deref() == Some("pending") {
        return pids;
    }
    if !w.tmdb_id.trim().is_empty() {
        pids.insert("Tmdb".into(), Value::String(w.tmdb_id.trim().to_string()));
    }
    if !w.imdb_id.trim().is_empty() {
        pids.insert("Imdb".into(), Value::String(w.imdb_id.trim().to_string()));
    }
    if !w.douban_id.trim().is_empty() {
        pids.insert("Douban".into(), Value::String(w.douban_id.trim().to_string()));
    }
    if let Some(tvdb) = w
        .meta_json
        .get("tvdb_id")
        .or_else(|| w.meta_json.get("tvdb"))
        .and_then(|v| v.as_str())
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        pids.insert("Tvdb".into(), Value::String(tvdb.to_string()));
    }
    pids
}

pub fn json_str_vec(v: &Value) -> Vec<String> {
    v.as_array()
        .map(|arr| {
            arr.iter()
                .filter_map(|x| x.as_str().map(str::trim).filter(|s| !s.is_empty()).map(ToOwned::to_owned))
                .collect()
        })
        .unwrap_or_default()
}

pub fn people_dto(w: &EmbyWorkRow, av_meta: Option<&AvMetaLite>) -> Vec<Value> {
    let mut out = Vec::new();
    let mut seen = BTreeSet::new();
    let arr = w
        .meta_json
        .get("people")
        .or_else(|| w.meta_json.get("av_people"))
        .and_then(|v| v.as_array());
    if let Some(list) = arr {
        for p in list {
            if let Some(obj) = p.as_object() {
                let name = obj
                    .get("Name")
                    .or_else(|| obj.get("name"))
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .trim();
                if name.is_empty() || !seen.insert(name.to_lowercase()) {
                    continue;
                }
                let ptype = obj
                    .get("Type")
                    .or_else(|| obj.get("type"))
                    .and_then(|v| v.as_str())
                    .unwrap_or("Actor");
                let role = obj
                    .get("Role")
                    .or_else(|| obj.get("role"))
                    .and_then(|v| v.as_str())
                    .unwrap_or(if ptype.eq_ignore_ascii_case("Director") {
                        "导演"
                    } else {
                        "演员"
                    });
                out.push(json!({
                    "Name": name,
                    "Id": det_id("person", name),
                    "Role": role,
                    "Type": ptype,
                    "PrimaryImageTag": det_id("person", name)[..12].to_string(),
                }));
            }
        }
    }
    if let Some(am) = av_meta {
        for act in json_str_vec(&am.actresses) {
            if seen.insert(act.to_lowercase()) {
                let pid = det_id("person", &act);
                out.push(json!({
                    "Name": act,
                    "Id": pid,
                    "Role": "女优",
                    "Type": "Actor",
                    "PrimaryImageTag": pid[..12].to_string(),
                }));
            }
        }
    }
    out
}

pub fn studios_dto(w: &EmbyWorkRow, av_meta: Option<&AvMetaLite>) -> Vec<Value> {
    let mut out = Vec::new();
    let mut seen = BTreeSet::new();
    if let Some(list) = w.meta_json.get("studios").and_then(|v| v.as_array()) {
        for st in list {
            let nm = st
                .get("Name")
                .and_then(|v| v.as_str())
                .or_else(|| st.as_str())
                .unwrap_or("")
                .trim();
            if !nm.is_empty() && seen.insert(nm.to_lowercase()) {
                out.push(json!({
                    "Name": nm,
                    "Id": det_id("studio", nm),
                }));
            }
        }
    }
    if let Some(am) = av_meta {
        let nm = am.studio.trim();
        if !nm.is_empty() && seen.insert(nm.to_lowercase()) {
            out.push(json!({
                "Name": nm,
                "Id": det_id("studio", nm),
            }));
        }
    }
    out
}

pub fn genre_items(genres: &[String]) -> Vec<Value> {
    genres
        .iter()
        .map(|g| json!({ "Name": g, "Id": det_id("genre", g) }))
        .collect()
}

pub fn work_image_tag(w: &EmbyWorkRow) -> String {
    md5_hex(format!("{}:{}", w.work_id.simple(), w.updated_at.timestamp()).as_bytes())[..12]
        .to_string()
}

pub fn work_dto(
    w: &EmbyWorkRow,
    server_id: &str,
    scope: SpaceScope,
    unplayed_count: Option<i64>,
    media_sources: Option<Vec<Value>>,
    av_meta: Option<&AvMetaLite>,
) -> Value {
    let item_id = w.work_id.simple().to_string();
    let emby_type = player_type(w);
    let rt = w
        .meta_json
        .get("runtime_ticks")
        .and_then(|v| v.as_i64())
        .unwrap_or(0);
    let pos = w.playback_position_ticks.unwrap_or(0).max(0);
    let pct = if rt > 0 && pos > 0 {
        ((pos as f64) * 100.0 / (rt as f64)).min(99.0).round_to_1()
    } else if w.is_played {
        100.0
    } else {
        0.0
    };
    let play_cnt = (if w.is_played { 1 } else { 0 }).max(w.rewatch_count.unwrap_or(0));

    let mut ud = Map::new();
    ud.insert("PlaybackPositionTicks".into(), json!(pos));
    ud.insert("PlayCount".into(), json!(play_cnt));
    ud.insert("IsFavorite".into(), json!(w.is_favorite));
    ud.insert("Played".into(), json!(w.is_played));
    ud.insert("PlayedPercentage".into(), json!(pct));
    ud.insert("Key".into(), json!(item_id));
    if let Some(lp) = fmt_emby_dt(w.last_played_at) {
        ud.insert("LastPlayedDate".into(), Value::String(lp));
    }
    if let Some(r) = w.personal_rating {
        ud.insert("Rating".into(), json!(r));
    }
    if emby_type == "Series" {
        let ep_total = w.episode_count.max(0) as i64;
        let unp = unplayed_count.unwrap_or(if w.is_played { 0 } else { ep_total });
        ud.insert("UnplayedItemCount".into(), json!(unp));
        if ep_total > 0 {
            let sp = (((ep_total - unp).max(0) as f64) * 100.0 / (ep_total as f64)).round_to_1();
            ud.insert("PlayedPercentage".into(), json!(sp));
        }
    }

    let genres = if scope == SpaceScope::Av {
        av_meta
            .map(|am| {
                let mut gs = vec![am.primary_av_category.clone()];
                for vc in json_str_vec(&am.version_categories) {
                    if !gs.contains(&vc) {
                        gs.push(vc);
                    }
                }
                gs.retain(|x| !x.is_empty());
                gs
            })
            .unwrap_or_else(|| json_str_vec(&w.genres))
    } else {
        json_str_vec(&w.genres)
    };

    let mut taglines: Vec<String> = Vec::new();
    let mut personal_parts: Vec<String> = Vec::new();
    if w.is_pinned.unwrap_or(false) {
        personal_parts.push("分区置顶".into());
    }
    if let Some(pr) = w.personal_rating {
        personal_parts.push(format!("我的评分 {pr}"));
    }
    if w.rewatch_count.unwrap_or(0) >= 2 {
        personal_parts.push(format!("已刷 {} 次", w.rewatch_count.unwrap_or(0)));
    } else if w.rewatch_worthy.unwrap_or(false) {
        personal_parts.push("值得重刷".into());
    }
    if let Some(ref ptags) = w.personal_tags {
        let pts = json_str_vec(ptags);
        if !pts.is_empty() {
            personal_parts.push(pts.into_iter().take(3).collect::<Vec<_>>().join(" · "));
        }
    }
    if !personal_parts.is_empty() {
        taglines.push(format!("★ {}", personal_parts.join(" · ")));
    }
    if let Some(tl) = w.meta_json.get("taglines").and_then(|v| v.as_array()) {
        for x in tl {
            if let Some(s) = x.as_str() {
                taglines.push(s.to_string());
            }
        }
    }

    let overview_text = if !w.personal_note.trim().is_empty() {
        let line = format!("【我的短评】{}", w.personal_note.trim());
        if w.overview.is_empty() {
            line
        } else {
            format!("{line}\n\n{}", w.overview)
        }
    } else {
        w.overview.clone()
    };

    let mut tags: Vec<String> = Vec::new();
    let mut tag_seen = BTreeSet::new();
    for t in json_str_vec(&w.intake_tags) {
        if tag_seen.insert(t.clone()) {
            tags.push(t);
        }
    }
    if let Some(ref ptags) = w.personal_tags {
        for t in json_str_vec(ptags) {
            if tag_seen.insert(t.clone()) {
                tags.push(t);
            }
        }
    }
    if let Some(am) = av_meta {
        for t in json_str_vec(&am.av_tags) {
            if tag_seen.insert(t.clone()) {
                tags.push(t);
            }
        }
    }
    if let Some(pr) = w.personal_rating {
        let rt_tag = format!("{pr}分");
        if tag_seen.insert(rt_tag.clone()) {
            tags.push(rt_tag);
        }
    }

    let img_tag = work_image_tag(w);
    let date_created = w
        .meta_json
        .get("date_created")
        .and_then(|v| v.as_str())
        .map(ToOwned::to_owned)
        .unwrap_or_else(|| fmt_emby_dt_now(w.first_seen_at));
    let premiere_date = w
        .meta_json
        .get("premiere_date")
        .and_then(|v| v.as_str())
        .map(ToOwned::to_owned)
        .or_else(|| w.year.map(|y| format!("{y:04}-01-01T00:00:00.0000000Z")));

    let mut map = Map::new();
    map.insert(
        "Name".into(),
        Value::String(if w.canonical_title.is_empty() {
            "未命名".into()
        } else {
            w.canonical_title.clone()
        }),
    );
    map.insert(
        "OriginalTitle".into(),
        Value::String(if w.original_title.is_empty() {
            w.canonical_title.clone()
        } else {
            w.original_title.clone()
        }),
    );
    map.insert("ServerId".into(), Value::String(server_id.to_string()));
    map.insert("Id".into(), Value::String(item_id.clone()));
    map.insert("Etag".into(), Value::String(item_id[..12].to_string()));
    map.insert("DateCreated".into(), Value::String(date_created.clone()));
    map.insert("DateLastContentAdded".into(), Value::String(date_created));
    if let Some(pd) = premiere_date {
        map.insert("PremiereDate".into(), Value::String(pd));
    }
    if let Some(ed) = w.meta_json.get("end_date").and_then(|v| v.as_str()) {
        map.insert("EndDate".into(), Value::String(ed.to_string()));
    }
    if let Some(st) = w.meta_json.get("status").and_then(|v| v.as_str()) {
        map.insert("Status".into(), Value::String(st.to_string()));
    }
    map.insert("Type".into(), Value::String(emby_type.into()));
    map.insert("LocationType".into(), Value::String("FileSystem".into()));
    if emby_type == "Movie" {
        map.insert("MediaType".into(), Value::String("Video".into()));
    }
    map.insert("IsFolder".into(), Value::Bool(emby_type == "Series"));
    map.insert("CanDownload".into(), Value::Bool(false));
    map.insert("PrimaryImageAspectRatio".into(), json!(0.6666667));
    if let Some(y) = w.year {
        map.insert("ProductionYear".into(), json!(y));
    }
    map.insert("Overview".into(), Value::String(overview_text));
    map.insert("Taglines".into(), json!(taglines));
    if let Some(r) = w.rating {
        map.insert("CommunityRating".into(), json!(r));
    }
    if let Some(or_val) = w.meta_json.get("official_rating").and_then(|v| v.as_str()) {
        map.insert("OfficialRating".into(), Value::String(or_val.to_string()));
    }
    map.insert("RunTimeTicks".into(), json!(rt));
    map.insert("GenreItems".into(), json!(genre_items(&genres)));
    map.insert("Genres".into(), json!(genres));
    map.insert("ProductionLocations".into(), json!(json_str_vec(&w.origin_country)));
    map.insert("Studios".into(), json!(studios_dto(w, av_meta)));
    map.insert("People".into(), json!(people_dto(w, av_meta)));
    map.insert("ProviderIds".into(), Value::Object(provider_ids_for_work(w, scope)));
    map.insert(
        "ImageTags".into(),
        json!({ "Primary": img_tag, "Thumb": format!("{img_tag}_tb") }),
    );
    map.insert("BackdropImageTags".into(), json!([format!("{img_tag}_bd")]));
    map.insert("ParentId".into(), Value::String(cat_id(&w.primary_category)));
    map.insert("UserData".into(), Value::Object(ud));
    map.insert("Tags".into(), json!(tags));
    if emby_type == "Series" {
        map.insert("ChildCount".into(), json!(w.season_count.max(0)));
        map.insert("RecursiveItemCount".into(), json!(w.episode_count.max(0)));
    }
    if emby_type == "Movie" {
        let ms = media_sources.unwrap_or_default();
        if let Some(first) = ms.first() {
            if let Some(p) = first.get("Path").and_then(|v| v.as_str()) {
                map.insert("Path".into(), Value::String(p.to_string()));
            }
            if let Some(c) = first.get("Container").and_then(|v| v.as_str()) {
                map.insert("Container".into(), Value::String(c.to_string()));
            }
            if let Some(sz) = first.get("Size").and_then(|v| v.as_i64()) {
                map.insert("Size".into(), json!(sz));
            }
            if let Some(br) = first.get("Bitrate").and_then(|v| v.as_i64()) {
                map.insert("Bitrate".into(), json!(br));
            }
        }
        map.insert("MediaSources".into(), Value::Array(ms));
    }
    Value::Object(map)
}

pub fn season_dto(
    w: &EmbyWorkRow,
    season_num: i32,
    ep_count: i64,
    unplayed: i64,
    server_id: &str,
    scope: SpaceScope,
) -> Value {
    let sid = format!("{SEASON_PREFIX}{}_{season_num}", w.work_id.simple());
    let name = if season_num > 0 {
        format!("第 {season_num} 季")
    } else {
        "特别篇".into()
    };
    let ptag = md5_hex(
        format!("season:{}:{season_num}:{}", w.work_id.simple(), work_image_tag(w)).as_bytes(),
    )[..12]
        .to_string();
    let img_tag = work_image_tag(w);
    json!({
        "Name": name,
        "ServerId": server_id,
        "Id": sid,
        "Type": "Season",
        "LocationType": "FileSystem",
        "IsFolder": true,
        "IndexNumber": season_num,
        "ProductionYear": w.year,
        "SeriesName": w.canonical_title,
        "SeriesId": w.work_id.simple().to_string(),
        "SeriesPrimaryImageTag": img_tag,
        "People": people_dto(w, None),
        "Genres": json_str_vec(&w.genres),
        "GenreItems": genre_items(&json_str_vec(&w.genres)),
        "Overview": w.overview,
        "ParentId": w.work_id.simple().to_string(),
        "ChildCount": ep_count,
        "ImageTags": { "Primary": ptag, "Thumb": format!("{img_tag}_tb") },
        "BackdropImageTags": [format!("{img_tag}_bd")],
        "ProviderIds": if scope.allows_external_media_cloud() { json!({}) } else { json!({}) },
        "UserData": {
            "PlaybackPositionTicks": 0,
            "PlayCount": if ep_count > 0 && unplayed == 0 { 1 } else { 0 },
            "IsFavorite": w.is_favorite,
            "Played": ep_count > 0 && unplayed == 0,
            "UnplayedItemCount": unplayed,
            "Key": sid,
        }
    })
}

pub fn episode_dto(
    w: &EmbyWorkRow,
    ep: &EmbyEpisodeRow,
    server_id: &str,
    scope: SpaceScope,
    media_sources: Option<Vec<Value>>,
) -> Value {
    let eid = format!("{EP_PREFIX}{}", ep.episode_id.simple());
    let sid = format!("{SEASON_PREFIX}{}_{}", w.work_id.simple(), ep.season_number);
    let rt = ep
        .meta_json
        .get("runtime_ticks")
        .and_then(|v| v.as_i64())
        .unwrap_or(0);
    let pos = ep.playback_position_ticks.max(0);
    let pct = if rt > 0 && pos > 0 {
        ((pos as f64) * 100.0 / (rt as f64)).min(99.0).round_to_1()
    } else if ep.is_played {
        100.0
    } else {
        0.0
    };
    let mut ud = Map::new();
    ud.insert("PlaybackPositionTicks".into(), json!(pos));
    ud.insert("PlayCount".into(), json!(if ep.is_played { 1 } else { 0 }));
    ud.insert("IsFavorite".into(), json!(w.is_favorite));
    ud.insert("Played".into(), json!(ep.is_played));
    ud.insert("PlayedPercentage".into(), json!(pct));
    ud.insert("Key".into(), json!(eid));
    if let Some(lp) = fmt_emby_dt(ep.last_played_at) {
        ud.insert("LastPlayedDate".into(), Value::String(lp));
    }

    let img_tag = work_image_tag(w);
    let has_still = ep
        .meta_json
        .get("still_path")
        .and_then(|v| v.as_str())
        .map(|s| !s.trim().is_empty())
        .unwrap_or(false);
    let still_tag = if has_still {
        md5_hex(format!("still:{}", ep.episode_id.simple()).as_bytes())[..12].to_string()
    } else {
        img_tag.clone()
    };

    let ep_title = if ep.title.trim().is_empty() {
        format!("第 {} 集", ep.episode_number)
    } else {
        ep.title.trim().to_string()
    };
    let prem = ep.meta_json.get("premiere_date").and_then(|v| v.as_str());
    let ep_year = prem
        .and_then(|s| s.get(..4))
        .and_then(|y| y.parse::<i32>().ok())
        .or(w.year);
    let date_created = ep
        .meta_json
        .get("date_created")
        .and_then(|v| v.as_str())
        .map(ToOwned::to_owned)
        .unwrap_or_else(|| fmt_emby_dt_now(ep.first_seen_at));

    let mut pids = Map::new();
    if scope.allows_external_media_cloud() && w.review_status.as_deref() != Some("pending") {
        if let Some(tid) = ep.meta_json.get("tmdb_id").and_then(|v| v.as_str()) {
            if !tid.trim().is_empty() {
                pids.insert("Tmdb".into(), Value::String(tid.trim().to_string()));
            }
        }
    }
    let ms = media_sources.unwrap_or_default();
    let has_res = !ms.is_empty();

    let mut dto = Map::new();
    dto.insert("Name".into(), Value::String(ep_title));
    dto.insert("ServerId".into(), Value::String(server_id.to_string()));
    dto.insert("Id".into(), Value::String(eid));
    dto.insert("Type".into(), Value::String("Episode".into()));
    dto.insert(
        "LocationType".into(),
        Value::String(if has_res { "FileSystem" } else { "Virtual" }.into()),
    );
    dto.insert("MediaType".into(), Value::String("Video".into()));
    dto.insert("IsFolder".into(), Value::Bool(false));
    dto.insert("CanDownload".into(), Value::Bool(false));
    dto.insert(
        "PrimaryImageAspectRatio".into(),
        json!(if has_still { 1.7777778 } else { 0.6666667 }),
    );
    dto.insert("IndexNumber".into(), json!(ep.episode_number));
    dto.insert("ParentIndexNumber".into(), json!(ep.season_number));
    dto.insert("SeriesName".into(), Value::String(w.canonical_title.clone()));
    dto.insert("SeriesId".into(), Value::String(w.work_id.simple().to_string()));
    dto.insert("SeasonId".into(), Value::String(sid.clone()));
    dto.insert(
        "SeasonName".into(),
        Value::String(if ep.season_number > 0 {
            format!("第 {} 季", ep.season_number)
        } else {
            "特别篇".into()
        }),
    );
    dto.insert("SeriesPrimaryImageTag".into(), Value::String(img_tag.clone()));
    dto.insert("People".into(), json!(people_dto(w, None)));
    dto.insert("Genres".into(), json!(json_str_vec(&w.genres)));
    dto.insert("GenreItems".into(), json!(genre_items(&json_str_vec(&w.genres))));
    dto.insert("Overview".into(), Value::String(ep.overview.clone()));
    if let Some(p) = prem {
        dto.insert("PremiereDate".into(), Value::String(p.to_string()));
    }
    if let Some(cr) = ep.meta_json.get("community_rating").and_then(|v| v.as_f64()) {
        dto.insert("CommunityRating".into(), json!(cr));
    }
    dto.insert("RunTimeTicks".into(), json!(rt));
    if let Some(y) = ep_year {
        dto.insert("ProductionYear".into(), json!(y));
    }
    dto.insert("DateCreated".into(), Value::String(date_created));
    dto.insert(
        "ImageTags".into(),
        json!({ "Primary": still_tag, "Thumb": still_tag }),
    );
    dto.insert("BackdropImageTags".into(), json!([format!("{img_tag}_bd")]));
    dto.insert(
        "ParentBackdropItemId".into(),
        Value::String(w.work_id.simple().to_string()),
    );
    dto.insert(
        "ParentBackdropImageTags".into(),
        json!([format!("{img_tag}_bd")]),
    );
    dto.insert("ProviderIds".into(), Value::Object(pids));
    dto.insert(
        "SortName".into(),
        Value::String(format!("S{:02}E{:02}", ep.season_number, ep.episode_number)),
    );
    dto.insert("ParentId".into(), Value::String(sid));
    dto.insert("UserData".into(), Value::Object(ud));
    if let Some(first) = ms.first() {
        if let Some(p) = first.get("Path").and_then(|v| v.as_str()) {
            dto.insert("Path".into(), Value::String(p.to_string()));
        }
        if let Some(c) = first.get("Container").and_then(|v| v.as_str()) {
            dto.insert("Container".into(), Value::String(c.to_string()));
        }
    }
    dto.insert("MediaSources".into(), Value::Array(ms));
    Value::Object(dto)
}

pub fn view_dto(
    name: &str,
    count: i64,
    server_id: &str,
    custom_id: &str,
    ctype: &str,
    level: &str,
) -> Value {
    let tag_seed = format!("{custom_id}:{name}:{count}:{level}");
    let ctag = format!(
        "vl{}-{}",
        if level == "secondary" { "2" } else { "1" },
        &md5_hex(tag_seed.as_bytes())[..12]
    );
    let aspect = if level == "secondary" {
        0.6666667
    } else {
        1.7777778
    };
    json!({
        "Name": name,
        "ServerId": server_id,
        "Id": custom_id,
        "Etag": ctag,
        "Type": "CollectionFolder",
        "CollectionType": ctype,
        "IsFolder": true,
        "ChildCount": count,
        "PrimaryImageAspectRatio": aspect,
        "ImageTags": { "Primary": ctag },
        "BackdropImageTags": [ctag],
        "UserData": {
            "PlaybackPositionTicks": 0,
            "PlayCount": 0,
            "IsFavorite": false,
            "Played": false,
            "Key": custom_id,
        }
    })
}

pub fn boxset_dto(
    id: &str,
    name: &str,
    count: i64,
    server_id: &str,
    parent_id: &str,
    overview: &str,
    created_at: Option<DateTime<Utc>>,
    level: &str,
) -> Value {
    let lv = if level == "primary" { "1" } else { "2" };
    let tag = format!("vl{lv}-{}", &md5_hex(format!("{id}:{name}:{count}").as_bytes())[..12]);
    let mut map = Map::new();
    map.insert("Name".into(), Value::String(name.to_string()));
    map.insert("ServerId".into(), Value::String(server_id.to_string()));
    map.insert("Id".into(), Value::String(id.to_string()));
    map.insert("Etag".into(), Value::String(tag.clone()));
    map.insert("Type".into(), Value::String("BoxSet".into()));
    map.insert("LocationType".into(), Value::String("FileSystem".into()));
    map.insert("IsFolder".into(), Value::Bool(true));
    map.insert("Overview".into(), Value::String(overview.to_string()));
    map.insert("ChildCount".into(), json!(count));
    if let Some(dt) = fmt_emby_dt(created_at) {
        map.insert("DateCreated".into(), Value::String(dt));
    }
    map.insert("ParentId".into(), Value::String(parent_id.to_string()));
    map.insert(
        "PrimaryImageAspectRatio".into(),
        json!(if level == "primary" { 1.7777778 } else { 0.6666667 }),
    );
    map.insert("ImageTags".into(), json!({ "Primary": tag }));
    map.insert("BackdropImageTags".into(), json!([tag]));
    map.insert(
        "UserData".into(),
        json!({
            "PlaybackPositionTicks": 0,
            "PlayCount": 0,
            "IsFavorite": false,
            "Played": false,
            "Key": id,
        }),
    );
    Value::Object(map)
}

pub fn local_media_source_json(
    item_id: &str,
    rv: &LocalResourceRow,
    runtime_ticks: i64,
    scope: SpaceScope,
) -> Value {
    let ms_id = format!("local_{}", rv.resource_id.simple());
    let container = if rv.container.trim().is_empty() {
        "mkv"
    } else {
        rv.container.trim()
    };
    let name = if rv.file_name.trim().is_empty() {
        format!("本地线路 · {}", container.to_ascii_uppercase())
    } else {
        rv.file_name.trim().to_string()
    };
    let direct_url = format!(
        "{}/emby/Videos/{item_id}/stream.{container}?Static=true&MediaSourceId={ms_id}",
        scope.emby_prefix()
    );
    json!({
        "Protocol": "Http",
        "Id": ms_id,
        "Path": format!("/virtual/{item_id}/{name}"),
        "Name": name,
        "Type": "Default",
        "Container": container,
        "Size": rv.size_bytes.max(0),
        "Bitrate": rv.bitrate.max(0),
        "IsRemote": false,
        "SupportsTranscoding": true,
        "SupportsDirectStream": true,
        "SupportsDirectPlay": true,
        "DirectStreamUrl": direct_url,
        "RunTimeTicks": runtime_ticks,
        "MediaStreams": if rv.width > 0 {
            vec![json!({
                "Type": "Video",
                "Index": 0,
                "Codec": if rv.video_codec.is_empty() { "h264" } else { &rv.video_codec },
                "Width": rv.width,
                "Height": rv.height,
                "BitRate": rv.bitrate.max(0),
                "VideoRange": if rv.dynamic_range.is_empty() { "SDR" } else { &rv.dynamic_range },
                "IsDefault": true,
            })]
        } else {
            vec![]
        },
    })
}

pub async fn load_local_resources_for_works(
    pool: &PgPool,
    work_ids: &[Uuid],
) -> HashMap<Uuid, Vec<LocalResourceRow>> {
    let mut map: HashMap<Uuid, Vec<LocalResourceRow>> = HashMap::new();
    if work_ids.is_empty() {
        return map;
    }
    let rows: Vec<LocalResourceRow> = sqlx::query_as(
        "SELECT resource_id, source_id, work_id, COALESCE(emby_item_id, '') AS emby_item_id, \
                COALESCE(media_source_id, '') AS media_source_id, \
                COALESCE(file_name, '') AS file_name, COALESCE(container, 'mkv') AS container, \
                COALESCE(size_bytes, 0) AS size_bytes, COALESCE(bitrate, 0) AS bitrate, \
                COALESCE(width, 0) AS width, COALESCE(height, 0) AS height, \
                COALESCE(video_codec, '') AS video_codec, \
                COALESCE(dynamic_range, 'SDR') AS dynamic_range, \
                COALESCE(availability, 'current') AS availability \
         FROM resource_versions \
         WHERE work_id = ANY($1) AND availability = 'current' \
         ORDER BY bitrate DESC, size_bytes DESC",
    )
    .bind(work_ids)
    .fetch_all(pool)
    .await
    .unwrap_or_default();
    for r in rows {
        if let Some(wid) = r.work_id {
            map.entry(wid).or_default().push(r);
        }
    }
    map
}

pub async fn load_av_meta_map(pool: &PgPool, work_ids: &[Uuid]) -> HashMap<Uuid, AvMetaLite> {
    let mut map = HashMap::new();
    if work_ids.is_empty() {
        return map;
    }
    let rows: Vec<AvMetaLite> = sqlx::query_as(
        "SELECT work_id, COALESCE(canonical_code, '') AS canonical_code, \
                COALESCE(actresses, '[]'::jsonb) AS actresses, \
                COALESCE(studio, '') AS studio, \
                COALESCE(series_name, '') AS series_name, \
                COALESCE(release_date, '') AS release_date, \
                COALESCE(creator_group, '') AS creator_group, \
                COALESCE(duration_seconds, 0) AS duration_seconds, \
                COALESCE(primary_av_category, '') AS primary_av_category, \
                COALESCE(version_categories, '[]'::jsonb) AS version_categories, \
                COALESCE(av_tags, '[]'::jsonb) AS av_tags, \
                COALESCE(has_zh_sub, FALSE) AS has_zh_sub, \
                COALESCE(is_playable, TRUE) AS is_playable \
         FROM av_work_meta WHERE work_id = ANY($1)",
    )
    .bind(work_ids)
    .fetch_all(pool)
    .await
    .unwrap_or_default();
    for r in rows {
        map.insert(r.work_id, r);
    }
    map
}

pub async fn load_work_by_id_in_space(
    pool: &PgPool,
    scope: SpaceScope,
    work_id: Uuid,
    allow_pending: bool,
) -> VlResult<Option<EmbyWorkRow>> {
    let mut qb = QueryBuilder::new(format!("SELECT {WORK_SELECT_COLS} FROM works w WHERE w.work_id = "));
    qb.push_bind(work_id);
    if allow_pending {
        push_space_filter_allow_pending(&mut qb, scope);
    } else {
        push_space_filter(&mut qb, scope);
    }
    qb.build_query_as()
        .fetch_optional(pool)
        .await
        .map_err(|e| VlError::Db(format!("查询作品失败: {e}")))
}

pub async fn load_unplayed_counts_map(pool: &PgPool, tv_ids: &[Uuid]) -> HashMap<Uuid, i64> {
    if tv_ids.is_empty() {
        return HashMap::new();
    }
    let rows: Vec<(Uuid, i64)> = sqlx::query_as(
        "SELECT work_id, count(*)::bigint FROM episodes \
         WHERE work_id = ANY($1) AND season_number > 0 AND COALESCE(is_played, FALSE) = FALSE \
         GROUP BY work_id",
    )
    .bind(tv_ids)
    .fetch_all(pool)
    .await
    .unwrap_or_default();
    rows.into_iter().collect()
}

const FIELDS_CORE: &[&str] = &[
    "Name", "OriginalTitle", "ServerId", "Id", "Etag", "Type", "LocationType", "MediaType",
    "IsFolder", "CanDownload", "PrimaryImageAspectRatio", "ProductionYear", "PremiereDate",
    "DateCreated", "DateLastContentAdded", "CommunityRating", "CriticRating", "OfficialRating",
    "RunTimeTicks", "ImageTags", "BackdropImageTags", "ParentId", "UserData", "ChildCount",
    "RecursiveItemCount", "IndexNumber", "ParentIndexNumber", "SeriesName", "SeriesId",
    "SeasonId", "SeasonName", "SeriesPrimaryImageTag", "SortName", "Width", "Height", "Size",
    "Bitrate", "Container", "Path", "Role",
];

const FIELDS_OPTIONAL: &[&str] = &[
    "Overview", "Taglines", "Genres", "GenreItems", "Studios", "People", "ProviderIds",
    "MediaSources", "Chapters", "Tags", "ProductionLocations", "AirDays", "AirTime", "Status",
    "EndDate", "ParentBackdropItemId", "ParentBackdropImageTags", "ParentThumbItemId",
    "ParentThumbImageTag", "ParentLogoItemId", "ParentLogoImageTag",
];

pub fn apply_fields(items: Vec<Value>, fields: Option<&str>) -> Vec<Value> {
    let raw = fields.unwrap_or("").trim();
    if raw.is_empty() {
        return items;
    }
    let want: BTreeSet<String> = raw
        .split(',')
        .map(|s| s.trim().to_ascii_lowercase())
        .filter(|s| !s.is_empty())
        .collect();
    if want.is_empty() {
        return items;
    }
    items
        .into_iter()
        .map(|v| match v {
            Value::Object(map) => {
                let mut out = Map::new();
                for (k, val) in map {
                    let kl = k.to_ascii_lowercase();
                    let keep = FIELDS_CORE.contains(&k.as_str())
                        || (FIELDS_OPTIONAL.contains(&k.as_str()) && want.contains(&kl))
                        || (k == "MediaSources" && want.contains("mediastreams"));
                    if keep {
                        out.insert(k, val);
                    }
                }
                Value::Object(out)
            }
            other => other,
        })
        .collect()
}

pub trait RoundTo1 {
    fn round_to_1(self) -> f64;
}

impl RoundTo1 for f64 {
    fn round_to_1(self) -> f64 {
        (self * 10.0).round() / 10.0
    }
}

/// 将 AV 虚拟剧集索引构建（仅 9 个非番号分类且同 `系列:{name}` >= 2 部）。
pub struct AvVirtualSeriesEntry {
    pub shash: String,
    pub name: String,
    pub category: String,
    pub works: Vec<EmbyWorkRow>,
}

pub async fn load_av_virtual_series_index(
    pool: &PgPool,
) -> (HashMap<String, AvVirtualSeriesEntry>, HashMap<Uuid, (String, String, String, usize, usize)>)
{
    let mut qb = QueryBuilder::new(format!(
        "SELECT {WORK_SELECT_COLS} FROM works w \
         JOIN av_work_meta am ON am.work_id = w.work_id \
         WHERE w.classification_state = 'av' \
           AND w.merged_into_work_id IS NULL \
           AND COALESCE(w.review_status, 'confirmed') <> 'pending' \
           AND NOT EXISTS (SELECT 1 FROM tombstones t WHERE t.work_id = w.work_id AND t.active = TRUE AND t.scope = 'work') \
           AND am.primary_av_category = ANY("
    ));
    let fold: Vec<String> = AV_VSER_FOLD_CATS.iter().map(|s| s.to_string()).collect();
    qb.push_bind(fold).push(")");
    let works: Vec<EmbyWorkRow> = qb.build_query_as().fetch_all(pool).await.unwrap_or_default();
    let wids: Vec<Uuid> = works.iter().map(|w| w.work_id).collect();
    let av_map = load_av_meta_map(pool, &wids).await;
    let current_res = load_local_resources_for_works(pool, &wids).await;

    let mut buckets: HashMap<String, AvVirtualSeriesEntry> = HashMap::new();
    for w in works {
        if !current_res.contains_key(&w.work_id) {
            continue;
        }
        let Some(am) = av_map.get(&w.work_id) else {
            continue;
        };
        let mut sname = String::new();
        for t in json_str_vec(&am.av_tags) {
            if let Some(cand) = t.strip_prefix("系列:").map(str::trim) {
                if !cand.is_empty() && !AV_VSER_IGNORE.contains(&cand) && cand.chars().count() <= 24 {
                    sname = cand.to_string();
                    break;
                }
            }
        }
        if sname.is_empty() {
            continue;
        }
        let sh = av_vser_hash(&sname);
        let entry = buckets.entry(sh.clone()).or_insert_with(|| AvVirtualSeriesEntry {
            shash: sh,
            name: sname,
            category: am.primary_av_category.clone(),
            works: Vec::new(),
        });
        entry.works.push(w);
    }

    let mut by_hash = HashMap::new();
    let mut by_work = HashMap::new();
    for (sh, mut entry) in buckets {
        if entry.works.len() < 2 {
            continue;
        }
        entry.works.sort_by(|a, b| a.canonical_title.cmp(&b.canonical_title));
        let tot = entry.works.len();
        for (idx, w) in entry.works.iter().enumerate() {
            by_work.insert(
                w.work_id,
                (sh.clone(), entry.name.clone(), entry.category.clone(), idx + 1, tot),
            );
        }
        by_hash.insert(sh, entry);
    }
    (by_hash, by_work)
}

pub fn av_virtual_series_dto(server_id: &str, entry: &AvVirtualSeriesEntry) -> Value {
    let tot = entry.works.len() as i64;
    let unplayed = entry.works.iter().filter(|w| !w.is_played).count() as i64;
    let any_fav = entry.works.iter().any(|w| w.is_favorite);
    let rep = &entry.works[0];
    let ptag = format!("{}_sern{tot}", work_image_tag(rep));
    let id = format!("{AV_SER_PREFIX}{}", entry.shash);
    let latest_dt = entry
        .works
        .iter()
        .map(|w| w.last_seen_at)
        .max()
        .unwrap_or_else(Utc::now);
    let played_pct = if tot > 0 {
        (((tot - unplayed) as f64) * 100.0 / (tot as f64)).round_to_1()
    } else {
        0.0
    };
    json!({
        "Name": entry.name,
        "OriginalTitle": entry.name,
        "SortName": entry.name,
        "ServerId": server_id,
        "Id": id,
        "Etag": format!("{id}_{tot}"),
        "Type": "Series",
        "MediaType": "Video",
        "IsFolder": true,
        "ChildCount": 1,
        "RecursiveItemCount": tot,
        "Genres": if entry.category.is_empty() { vec![] } else { vec![entry.category.clone()] },
        "Overview": format!("共 {tot} 集 · {}", entry.category),
        "ProductionYear": rep.year,
        "DateCreated": fmt_emby_dt_now(latest_dt),
        "DateLastContentAdded": fmt_emby_dt_now(latest_dt),
        "OfficialRating": "JP-18+",
        "People": [{ "Name": entry.name, "Id": det_id("person", &entry.name), "Type": "Actor" }],
        "ProviderIds": {},
        "ImageTags": { "Primary": ptag, "Thumb": ptag },
        "BackdropImageTags": [format!("{}_bd", work_image_tag(rep))],
        "PrimaryImageAspectRatio": 0.6666667,
        "UserData": {
            "UnplayedItemCount": unplayed,
            "PlaybackPositionTicks": 0,
            "PlayCount": tot - unplayed,
            "IsFavorite": any_fav,
            "Played": unplayed == 0,
            "PlayedPercentage": played_pct,
            "Key": id,
        }
    })
}

pub fn av_virtual_season_dto(server_id: &str, entry: &AvVirtualSeriesEntry) -> Value {
    let tot = entry.works.len() as i64;
    let unplayed = entry.works.iter().filter(|w| !w.is_played).count() as i64;
    let rep = &entry.works[0];
    let id = format!("{AV_SSEA_PREFIX}{}", entry.shash);
    let ser_id = format!("{AV_SER_PREFIX}{}", entry.shash);
    json!({
        "Name": "合集",
        "SortName": "001",
        "ServerId": server_id,
        "Id": id,
        "Etag": format!("{id}_{tot}"),
        "Type": "Season",
        "IsFolder": true,
        "IndexNumber": 1,
        "SeriesId": ser_id,
        "SeriesName": entry.name,
        "ChildCount": tot,
        "ImageTags": { "Primary": work_image_tag(rep) },
        "BackdropImageTags": [format!("{}_bd", work_image_tag(rep))],
        "ParentBackdropItemId": ser_id,
        "ParentBackdropImageTags": [format!("{}_bd", work_image_tag(rep))],
        "PrimaryImageAspectRatio": 0.6666667,
        "UserData": {
            "UnplayedItemCount": unplayed,
            "PlaybackPositionTicks": 0,
            "PlayCount": tot - unplayed,
            "IsFavorite": entry.works.iter().any(|w| w.is_favorite),
            "Played": unplayed == 0,
            "Key": id,
        }
    })
}

pub fn av_virtual_episode_dto(
    server_id: &str,
    entry: &AvVirtualSeriesEntry,
    w: &EmbyWorkRow,
    ep_num: usize,
    media_sources: Option<Vec<Value>>,
) -> Value {
    let ep_id = format!("{AV_EP_PREFIX}{}", w.work_id.simple());
    let ser_id = format!("{AV_SER_PREFIX}{}", entry.shash);
    let sea_id = format!("{AV_SSEA_PREFIX}{}", entry.shash);
    let mut dto = work_dto(w, server_id, SpaceScope::Av, None, media_sources, None);
    if let Some(obj) = dto.as_object_mut() {
        obj.insert("Id".into(), Value::String(ep_id.clone()));
        obj.insert("Type".into(), Value::String("Episode".into()));
        obj.insert("MediaType".into(), Value::String("Video".into()));
        obj.insert("IsFolder".into(), Value::Bool(false));
        obj.insert("IndexNumber".into(), json!(ep_num));
        obj.insert("ParentIndexNumber".into(), json!(1));
        obj.insert("SeasonName".into(), Value::String("合集".into()));
        obj.insert("SeriesId".into(), Value::String(ser_id.clone()));
        obj.insert("SeriesName".into(), Value::String(entry.name.clone()));
        obj.insert("SeasonId".into(), Value::String(sea_id));
        obj.insert("ParentBackdropItemId".into(), Value::String(ser_id));
        obj.insert("PrimaryImageAspectRatio".into(), json!(1.7777778));
        obj.insert("ProviderIds".into(), json!({}));
        if let Some(ud) = obj.get_mut("UserData").and_then(|v| v.as_object_mut()) {
            ud.insert("Key".into(), Value::String(ep_id));
        }
    }
    dto
}
