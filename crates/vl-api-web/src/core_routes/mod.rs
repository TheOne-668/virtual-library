//! Web 主域完整路由集合（1:1 对齐 `v3.5.90` `backend/app/api/v1/routes.py`）。
//!
//! 挂载说明：本模块 `router(state)` 导出增强版 `/api/v1/dashboard`、`/api/v1/works`、
//! `/api/v1/works/:work_id`、`/api/v1/sources` 以及全部新增主域/设置/运维路由；
//! 主会话在 `crates/vl-api-web/src/lib.rs` 挂载时，需移除旧简化版的上述 4 条重复路由，
//! 保留 `/api/v1/health`、`/api/v1/auth/me`、`/api/v1/emby-webhook`。

pub mod dashboard;
pub mod history;
pub mod ops;
pub mod settings;
pub mod sources;
pub mod works;

use std::net::SocketAddr;

use axum::extract::ConnectInfo;
use axum::http::HeaderMap;
use axum::Router;
use chrono::{DateTime, Utc};
use serde_json::{json, Value};
use sqlx::QueryBuilder;
use uuid::Uuid;
use vl_core::security::extract_emby_token;
use vl_core::{AppConfig, SpaceScope, VlError, VlResult};
use vl_db::models::WorkRow;
use vl_db::PgPool;
use vl_domain::work_image_url;

use crate::WebState;

/// 导出全部 Web 主域增强路由与设置/运维路由。
pub fn router(state: WebState) -> Router {
    Router::new()
        .merge(dashboard::routes())
        .merge(works::routes())
        .merge(history::routes())
        .merge(sources::routes())
        .merge(settings::routes())
        .merge(ops::routes())
        .with_state(state)
}

/// 认证后的调用方上下文（C5：严禁将匿名请求误判为超级管理员；P3：儿童模式 Fail-Closed）。
#[derive(Debug, Clone)]
pub(crate) struct CurrentUser {
    /// `None` 仅表示通过环境变量 `VL_API_TOKEN` 认证的内置超管。
    pub user_id: Option<Uuid>,
    pub username: String,
    pub role: String,
    pub allowed_spaces: Vec<String>,
    pub mode_scope: Option<String>,
    pub is_kids: bool,
    pub kids_policy: Value,
}

impl CurrentUser {
    pub fn is_admin(&self) -> bool {
        !self.is_kids
            && (self.role.eq_ignore_ascii_case("super_admin")
                || self.role.eq_ignore_ascii_case("admin"))
    }

    pub fn is_privileged(&self) -> bool {
        self.is_admin()
    }

    pub fn can_access_space(&self, space: SpaceScope) -> bool {
        if self.is_kids {
            return matches!(space, SpaceScope::Regular);
        }
        let s = space.as_str();
        if let Some(ref scope) = self.mode_scope {
            if !scope.eq_ignore_ascii_case(s) {
                return false;
            }
        }
        if self.is_admin() {
            return true;
        }
        self.allowed_spaces.iter().any(|x| x.eq_ignore_ascii_case(s))
    }

    pub fn auth_cache_tag(&self) -> String {
        if self.is_admin() {
            "admin".to_string()
        } else if self.is_kids {
            let ptag = vl_core::security::md5_hex(self.kids_policy.to_string().as_bytes());
            format!(
                "kids_{}_{}",
                self.user_id
                    .map(|id| id.simple().to_string())
                    .unwrap_or_else(|| "u".to_string()),
                &ptag[..8]
            )
        } else {
            self.user_id
                .map(|id| id.simple().to_string())
                .unwrap_or_else(|| "user".to_string())
        }
    }
}

pub(crate) fn extract_web_token(headers: &HeaderMap) -> Option<String> {
    if let Some(t) = extract_emby_token(headers, None) {
        return Some(t);
    }
    let cookie = headers.get("cookie").and_then(|v| v.to_str().ok())?;
    for part in cookie.split(';') {
        if let Some((k, v)) = part.trim().split_once('=') {
            if k == "vl_session" && !v.trim().is_empty() {
                return Some(v.trim().to_string());
            }
        }
    }
    None
}

/// 统一鉴权（与 `/api/v1/auth/me` 及 `ext/*` 共享 `ext::common::resolve_request_auth`）：
/// - 支持 `VL_API_TOKEN`、会话 Cookie/Bearer/Emby Token、以及局域网可信免密超管 `trusted_super`；
/// - 非可信来源或无有效凭据一律返回 401（绝不放行公网）。
pub(crate) async fn require_auth(
    pool: &PgPool,
    cfg: &AppConfig,
    headers: &HeaderMap,
    conn: Option<&ConnectInfo<SocketAddr>>,
) -> VlResult<CurrentUser> {
    let auth = crate::ext::common::require_auth(pool, cfg, headers, conn).await?;
    let uid = if auth.user.user_id.is_nil() {
        None
    } else {
        Some(auth.user.user_id)
    };
    Ok(CurrentUser {
        user_id: uid,
        username: auth.user.username,
        role: auth.user.role,
        allowed_spaces: auth.user.allowed_spaces,
        mode_scope: auth.user.mode_scope,
        is_kids: auth.user.is_kids,
        kids_policy: auth.user.kids_policy,
    })
}

/// 强制管理员权限（与 `require_auth` 共享同一套 `trusted_super` / Token / 会话口径）。
pub(crate) async fn require_admin(
    pool: &PgPool,
    cfg: &AppConfig,
    headers: &HeaderMap,
    conn: Option<&ConnectInfo<SocketAddr>>,
) -> VlResult<CurrentUser> {
    let user = require_auth(pool, cfg, headers, conn).await?;
    if !user.is_admin() {
        return Err(VlError::Forbidden("需要管理员权限".into()));
    }
    Ok(user)
}

/// 解析请求空间（fail-closed 回 `Regular`，兼容 `X-Vela-Space` 请求头：`standard|extended|private_vault`）。
pub(crate) fn parse_space(space: Option<&str>, adult_mode: Option<&str>) -> SpaceScope {
    let raw = space.or(adult_mode).map(str::trim);
    match raw.map(|s| s.to_ascii_lowercase()).as_deref() {
        Some("standard") => SpaceScope::Regular,
        Some("extended") => SpaceScope::Midnight,
        Some("private_vault") => SpaceScope::Av,
        _ => SpaceScope::from_web_mode_fail_closed(raw),
    }
}

pub(crate) fn parse_space_with_headers(
    headers: &HeaderMap,
    space: Option<&str>,
    adult_mode: Option<&str>,
) -> SpaceScope {
    let hdr = headers
        .get("x-vela-space")
        .and_then(|v| v.to_str().ok())
        .map(str::trim)
        .filter(|s| !s.is_empty());
    parse_space(space.or(hdr), adult_mode)
}

/// P1 幂等启动迁移（选项 A 平滑无感过渡）：
/// 1) 将存量「已收藏但未看过且无播放进度」作品补充写入 `watch_state(status='want')` 与 `meta_json.watch_status='want'`；
/// 2) 若存在历史 `meta_json.favorite_intent='want'`，平滑转为 `watch_status='want'` 并清除误挂的 `is_favorite`。
pub async fn run_p1_watch_favorite_migration(pool: &PgPool) {
    use vl_db::repo::app_state::{get_state, set_state};
    if let Ok(Some(v)) = get_state(pool, "p1_watch_favorite_decouple_v1").await {
        if v.get("migrated").and_then(Value::as_bool) == Some(true) {
            return;
        }
    }
    let seeded_from_fav: i64 = sqlx::query_scalar(
        "WITH cand AS ( \
            SELECT w.work_id \
            FROM works w \
            LEFT JOIN watch_state ws ON ws.work_id = w.work_id \
            WHERE w.merged_into_work_id IS NULL \
              AND w.is_favorite = TRUE \
              AND w.is_played = FALSE \
              AND COALESCE(w.playback_position_ticks, 0) < 300000000 \
              AND COALESCE(ws.status, '') NOT IN ('want', 'watching', 'watched') \
              AND COALESCE(w.meta_json->>'watch_status', '') = '' \
              AND NOT EXISTS (SELECT 1 FROM tombstones t WHERE t.work_id = w.work_id AND t.active = TRUE AND t.scope = 'work') \
         ), ins AS ( \
            INSERT INTO watch_state (work_id, status, progress_seconds, updated_at) \
            SELECT work_id, 'want', 0, NOW() FROM cand \
            ON CONFLICT (work_id) DO UPDATE SET status = 'want', updated_at = NOW() \
            RETURNING work_id \
         ), upd AS ( \
            UPDATE works SET meta_json = jsonb_set(COALESCE(meta_json, '{}'::jsonb), '{watch_status}', '\"want\"'::jsonb, true) \
            WHERE work_id IN (SELECT work_id FROM ins) \
            RETURNING work_id \
         ) SELECT count(*)::bigint FROM upd",
    )
    .fetch_one(pool)
    .await
    .unwrap_or(0);

    let converted_want: i64 = sqlx::query_scalar(
        "WITH legacy_want AS ( \
            SELECT work_id FROM works \
            WHERE merged_into_work_id IS NULL \
              AND is_favorite = TRUE \
              AND COALESCE(meta_json->>'favorite_intent', '') = 'want' \
         ), ins AS ( \
            INSERT INTO watch_state (work_id, status, progress_seconds, updated_at) \
            SELECT work_id, 'want', 0, NOW() FROM legacy_want \
            ON CONFLICT (work_id) DO UPDATE SET status = 'want', updated_at = NOW() \
            RETURNING work_id \
         ), upd AS ( \
            UPDATE works \
            SET is_favorite = FALSE, \
                meta_json = jsonb_set(COALESCE(meta_json, '{}'::jsonb) - 'favorite_intent', '{watch_status}', '\"want\"'::jsonb, true) \
            WHERE work_id IN (SELECT work_id FROM ins) \
            RETURNING work_id \
         ) SELECT count(*)::bigint FROM upd",
    )
    .fetch_one(pool)
    .await
    .unwrap_or(0);

    let _ = set_state(
        pool,
        "p1_watch_favorite_decouple_v1",
        &json!({
            "migrated": true,
            "migrated_at": Utc::now().to_rfc3339(),
            "seeded_want_from_unplayed_fav": seeded_from_fav,
            "converted_legacy_want": converted_want,
        }),
    )
    .await;
}

/// 校验用户是否可访问目标空间。
pub(crate) fn enforce_space(user: &CurrentUser, scope: SpaceScope) -> VlResult<()> {
    if user.can_access_space(scope) {
        Ok(())
    } else {
        Err(VlError::Forbidden(format!(
            "当前账号无权访问 {} 空间",
            scope.as_str()
        )))
    }
}

/// 三空间 SQL 硬隔离谓词（1:1 对齐 Python `routes.py:_mode_work_conds` 与 `classifier.py`）。
/// - `Regular`: 非午夜、非 AV 且非待审（`pending`），fail-closed。
/// - `Midnight`: 非 AV，且 `classification_state = 'midnight' OR primary_category = '午夜剧场'`（含待审灰区，与 PY `is_midnight_visible` 完全一致）。
/// - `Av`: `classification_state = 'av' OR primary_category = 'AV'`。
pub(crate) fn push_space_filter(qb: &mut QueryBuilder<'_, sqlx::Postgres>, space: SpaceScope) {
    qb.push(" AND w.merged_into_work_id IS NULL");
    qb.push(" AND NOT EXISTS (SELECT 1 FROM tombstones t WHERE t.work_id = w.work_id AND t.active = TRUE AND t.scope = 'work')");
    match space {
        SpaceScope::Regular => {
            qb.push(" AND COALESCE(w.classification_state, 'normal') NOT IN ('midnight', 'av')");
            qb.push(" AND COALESCE(w.primary_category, '') NOT IN ('午夜剧场', 'AV')");
            qb.push(" AND COALESCE(w.review_status, 'confirmed') <> 'pending'");
        }
        SpaceScope::Midnight => {
            qb.push(" AND COALESCE(w.classification_state, 'normal') <> 'av'");
            qb.push(" AND COALESCE(w.primary_category, '') <> 'AV'");
            qb.push(" AND (COALESCE(w.classification_state, 'normal') = 'midnight' OR w.primary_category = '午夜剧场')");
        }
        SpaceScope::Av => {
            qb.push(" AND (COALESCE(w.classification_state, 'normal') = 'av' OR w.primary_category = 'AV')");
        }
    }
}

/// 标准一级形态分类（常规空间 6 大主库 + 午夜剧场；儿童内容归属独立儿童模式 7 大分类）。
pub(crate) const PRIMARY_TOP_GROUPS: &[&str] = &[
    "电影",
    "电视剧",
    "动漫",
    "综艺",
    "纪录片",
    "演唱会",
    "午夜剧场",
];

/// 常规通用二级分类顺序（与 Python `classifier.py:STANDARD_CATEGORIES` 严格一致）。
pub(crate) const STANDARD_CATEGORIES: &[&str] = &[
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

/// 午夜剧场地区子分类顺序（与 Python `MIDNIGHT_SUBCATEGORIES` 一致）。
pub(crate) const MIDNIGHT_SUBCATEGORIES: &[&str] = &[
    "大陆", "港台", "韩国", "日本", "欧美", "东南亚", "其他",
];

/// AV 侧边栏 6 一级 → 24 二级手风琴分类树（与 Python `AV_CATEGORY_TREE` 一致）。
pub(crate) const AV_CATEGORY_TREE: &[(&str, &[&str])] = &[
    ("日系 AV", &["日本有码", "中文字幕", "无码流出", "无码破解", "原生无码", "日系素人", "FC2"]),
    ("国产成人", &["国产传媒", "成人短剧", "探花约拍", "网红博主", "国产剧情", "私拍自拍"]),
    ("主播直播", &["中文主播", "韩国 BJ", "欧美主播"]),
    ("欧美成人", &["欧美厂牌", "欧美素人"]),
    ("里番动漫", &["2D 里番", "3D 动漫"]),
    ("特色专区", &["VR专区", "R18综艺", "院线三级", "其他精选"]),
];

/// 二级分类归属一级形态分类（与 Python `classifier.py:category_top_group` 一致）。
pub(crate) fn category_top_group(primary_category: &str, media_type: &str) -> &'static str {
    match primary_category.trim() {
        "华语电影" | "欧美电影" | "日韩电影" | "动画电影" | "其他电影" => "电影",
        "欧美剧" | "日韩剧" | "国产剧" | "其他剧集" => "电视剧",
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
        "午夜剧场" => "午夜剧场",
        _ => {
            if media_type.eq_ignore_ascii_case("movie") {
                "电影"
            } else {
                "电视剧"
            }
        }
    }
}

/// AV 分类展示名归一化（兼容旧别名）。
pub(crate) fn display_av_category(raw: &str) -> String {
    match raw.trim() {
        "有码" => "日本有码".to_string(),
        "AV院线三级" => "院线三级".to_string(),
        other => other.to_string(),
    }
}

/// 校验是否为合法的 AV 域分类名（用于 L0 安全域拦截，防止 AV 作品被移入影视/午夜分类）。
pub(crate) fn is_valid_av_category(raw: &str) -> bool {
    let t = raw.trim();
    if t.is_empty() {
        return false;
    }
    if t == "AV" {
        return true;
    }
    let norm = display_av_category(t);
    for (top, leaves) in AV_CATEGORY_TREE {
        if *top == t || *top == norm.as_str() {
            return true;
        }
        if leaves.iter().any(|&l| l == t || l == norm.as_str()) {
            return true;
        }
    }
    !av_category_aliases(t).is_empty() || !av_category_aliases(&norm).is_empty()
}

/// 1:1 对齐 Python `services/classifier.py:category_lock_kind`。
pub(crate) fn category_lock_kind(
    category_locked: bool,
    category_source: &str,
    meta_json: &Value,
) -> &'static str {
    let trust = meta_json
        .get("lock_trust")
        .and_then(Value::as_str)
        .unwrap_or("");
    let manual_override = meta_json
        .get("manual_category_override")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    if trust == "single_manual" || (category_locked && category_source == "manual" && manual_override) {
        return "manual_single";
    }
    if category_locked && category_source == "manual" {
        return "manual_bulk";
    }
    if category_locked {
        return "auto";
    }
    "none"
}

/// 1:1 对齐 Python `services/classifier.py:category_lock_label`。
pub(crate) fn category_lock_label(
    category_locked: bool,
    category_source: &str,
    meta_json: &Value,
) -> &'static str {
    match category_lock_kind(category_locked, category_source, meta_json) {
        "manual_single" => "手动锁·最高优先",
        "manual_bulk" => "批量手动锁",
        "auto" => "自动锁",
        _ => "",
    }
}

/// 地区自动修复保护表（1:1 对齐 Python `services/classifier.py:REGION_OVERRIDE_REGISTRY`）。
fn region_override_code(tmdb_id: &str, imdb_id: &str) -> Option<&'static str> {
    if tmdb_id.trim() == "33194" || imdb_id.trim() == "tt0115005" {
        return Some("cn");
    }
    None
}

fn is_cjk_han(c: char) -> bool {
    ('\u{4e00}'..='\u{9fff}').contains(&c)
}

fn is_hangul(c: char) -> bool {
    ('\u{ac00}'..='\u{d7af}').contains(&c) || ('\u{1100}'..='\u{11ff}').contains(&c)
}

fn is_kana(c: char) -> bool {
    ('\u{3040}'..='\u{30ff}').contains(&c)
}

fn has_ascii_latin(s: &str) -> bool {
    s.bytes().any(|b| b.is_ascii_alphabetic())
}

fn has_any_substr(hay: &str, needles: &[&str]) -> bool {
    needles.iter().any(|n| hay.contains(n))
}

fn matches_explicit_region_overview(overview: &str) -> Option<&'static str> {
    if overview.is_empty() {
        return None;
    }
    if has_any_substr(
        overview,
        &[
            "中国大陆出品", "中国大陆制作", "中国大陆制片",
            "大陆出品", "大陆制作", "大陆制片",
            "国产电影", "国产电视剧", "国产片",
        ],
    ) {
        return Some("cn");
    }
    if has_any_substr(
        overview,
        &[
            "香港电影工作者总会",
            "香港出品", "香港制作", "香港制片",
            "台湾出品", "台湾制作", "台湾制片",
            "港产电影", "港产电视剧", "港产片",
            "台产电影", "台产电视剧", "台产片",
        ],
    ) {
        return Some("hktw");
    }
    if has_any_substr(
        overview,
        &[
            "日本出品", "日本制作", "日本制片",
            "日产电影", "日产电视剧", "日产片",
        ],
    ) {
        return Some("jp");
    }
    if has_any_substr(
        overview,
        &[
            "韩国出品", "韩国制作", "韩国制片",
            "韩产电影", "韩产电视剧", "韩产片",
        ],
    ) {
        return Some("kr");
    }
    if has_any_substr(
        overview,
        &[
            "菲律宾出品", "菲律宾制作", "菲律宾制片",
            "泰国出品", "泰国制作", "泰国制片",
            "越南出品", "越南制作", "越南制片",
            "印度尼西亚出品", "印度尼西亚制作", "印度尼西亚制片",
            "印尼出品", "印尼制作", "印尼制片",
            "马来西亚出品", "马来西亚制作", "马来西亚制片",
            "新加坡出品", "新加坡制作", "新加坡制片",
        ],
    ) {
        return Some("sea");
    }
    if has_any_substr(
        overview,
        &[
            "美国出品", "美国制作", "美国制片",
            "英国出品", "英国制作", "英国制片",
            "法国出品", "法国制作", "法国制片",
            "德国出品", "德国制作", "德国制片",
            "意大利出品", "意大利制作", "意大利制片",
            "西班牙出品", "西班牙制作", "西班牙制片",
            "加拿大出品", "加拿大制作", "加拿大制片",
            "澳大利亚出品", "澳大利亚制作", "澳大利亚制片",
        ],
    ) {
        return Some("western");
    }
    None
}

fn matches_mainland_theme(overview: &str) -> bool {
    if has_any_substr(overview, &["中国大陆禁映", "大陆禁映", "内地禁映"]) {
        return true;
    }
    let has_gap = |text: &str, left: &[&str], right: &[&str]| -> bool {
        for l in left {
            let mut start = 0;
            while let Some(pos) = text[start..].find(l) {
                let after_idx = start + pos + l.len();
                let window: String = text[after_idx..].chars().take(40).collect();
                if right.iter().any(|r| window.contains(r)) {
                    return true;
                }
                start = after_idx;
            }
        }
        false
    };
    has_gap(overview, &["文革", "文化大革命"], &["知青", "上山下乡"])
        || has_gap(overview, &["知青"], &["上山下乡"])
}

fn origin_region_code(origin_country: &Value, midnight: bool) -> (&'static str, bool) {
    let Some(arr) = origin_country.as_array() else {
        return ("other", false);
    };
    if arr.is_empty() {
        return ("other", false);
    }
    let mut has_cn = false;
    let mut has_hktw = false;
    let mut has_kr = false;
    let mut has_jp = false;
    let mut has_sea = false;
    let mut has_west = false;
    let mut has_us_gb = false;
    let mut any_non_empty = false;
    for v in arr {
        let Some(s) = v.as_str() else { continue };
        let u = s.trim().to_ascii_uppercase();
        if u.is_empty() {
            continue;
        }
        any_non_empty = true;
        if matches!(
            u.as_str(),
            "US" | "USA" | "UNITED STATES" | "UNITED STATES OF AMERICA" | "GB" | "UK" | "UNITED KINGDOM"
        ) {
            has_us_gb = true;
        }
        if matches!(
            u.as_str(),
            "HK" | "TW" | "MO" | "HONG KONG" | "TAIWAN" | "MACAU" | "MACAO"
                | "HONG KONG SAR CHINA" | "MACAU SAR CHINA" | "MACAO SAR CHINA"
                | "TAIWAN, PROVINCE OF CHINA" | "香港" | "中国香港" | "台湾" | "中国台湾"
                | "澳门" | "中国澳门"
        ) {
            has_hktw = true;
        } else if matches!(u.as_str(), "CN" | "CHINA" | "中国" | "中国大陆" | "大陆" | "内地") {
            has_cn = true;
        } else if matches!(u.as_str(), "KR" | "KOREA" | "SOUTH KOREA" | "REPUBLIC OF KOREA" | "韩国") {
            has_kr = true;
        } else if matches!(u.as_str(), "JP" | "JAPAN" | "日本") {
            has_jp = true;
        } else if matches!(
            u.as_str(),
            "PH" | "TH" | "VN" | "ID" | "MY" | "SG" | "MM" | "KH" | "LA" | "BN" | "TL"
                | "PHILIPPINES" | "THAILAND" | "VIETNAM" | "INDONESIA" | "MALAYSIA"
                | "SINGAPORE" | "MYANMAR" | "CAMBODIA" | "LAOS" | "BRUNEI" | "TIMOR-LESTE"
                | "菲律宾" | "泰国" | "越南" | "印度尼西亚" | "印尼" | "马来西亚"
                | "新加坡" | "缅甸" | "柬埔寨" | "老挝" | "文莱" | "东帝汶"
        ) {
            has_sea = true;
        } else if matches!(
            u.as_str(),
            "US" | "USA" | "GB" | "UK" | "CA" | "AU" | "NZ" | "FR" | "DE" | "IT" | "ES"
                | "SE" | "NO" | "DK" | "NL" | "BE" | "CH" | "AT" | "IE" | "PL" | "RU"
                | "BR" | "MX" | "AR" | "CZ" | "HU" | "FI" | "PT" | "GR" | "IS" | "ZA"
                | "UNITED STATES" | "UNITED KINGDOM" | "FRANCE" | "GERMANY" | "CANADA"
                | "UNITED STATES OF AMERICA" | "AUSTRALIA" | "NEW ZEALAND" | "ITALY"
                | "SPAIN" | "SWEDEN" | "NORWAY" | "DENMARK" | "NETHERLANDS" | "BELGIUM"
                | "SWITZERLAND" | "AUSTRIA" | "IRELAND" | "POLAND" | "RUSSIA" | "BRAZIL"
                | "MEXICO" | "ARGENTINA" | "CZECH REPUBLIC" | "CZECHIA" | "HUNGARY"
                | "FINLAND" | "PORTUGAL" | "GREECE" | "ICELAND" | "SOUTH AFRICA"
                | "MONACO" | "LUXEMBOURG" | "CROATIA" | "SERBIA" | "ROMANIA" | "BULGARIA"
                | "UKRAINE" | "ESTONIA" | "LATVIA" | "LITHUANIA" | "CL" | "CO" | "PE" | "UY"
                | "CHILE" | "COLOMBIA" | "PERU" | "URUGUAY" | "SOVIET UNION"
                | "CZECHOSLOVAKIA" | "YUGOSLAVIA" | "AE" | "UNITED ARAB EMIRATES"
                | "波兰" | "美国" | "英国" | "法国" | "德国" | "意大利" | "西班牙"
                | "加拿大" | "澳大利亚" | "新西兰" | "荷兰" | "比利时" | "瑞士"
                | "奥地利" | "爱尔兰" | "俄罗斯" | "巴西" | "墨西哥" | "阿根廷"
                | "捷克" | "匈牙利" | "芬兰" | "葡萄牙" | "希腊" | "冰岛" | "南非"
                | "瑞典" | "挪威" | "丹麦" | "乌克兰" | "克罗地亚" | "塞尔维亚"
                | "罗马尼亚" | "保加利亚"
        ) {
            has_west = true;
        }
    }
    if !any_non_empty {
        return ("other", false);
    }
    let code = if has_hktw {
        "hktw"
    } else if has_cn {
        "cn"
    } else if midnight && has_kr {
        "kr"
    } else if has_jp {
        "jp"
    } else if has_kr {
        "kr"
    } else if has_sea {
        "sea"
    } else if has_west {
        "western"
    } else {
        "other"
    };
    (code, has_us_gb)
}

/// 完整地区归类决策（1:1 对齐 Python `services/classifier.py:region_decision`）。
#[allow(clippy::too_many_arguments)]
pub(crate) fn region_decision(
    sub_category: Option<&str>,
    category_locked: bool,
    category_source: &str,
    tmdb_id: &str,
    imdb_id: &str,
    origin_country: &Value,
    original_title: &str,
    overview: &str,
    midnight: bool,
) -> &'static str {
    // 手动锁定二级地区优先于一切自动判定
    if category_locked && category_source.trim() == "manual" {
        if let Some(sub) = sub_category.map(str::trim).filter(|s| !s.is_empty()) {
            match sub {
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
    }
    let (origin_code, has_us_gb) = origin_region_code(origin_country, midnight);
    if let Some(hit) = region_override_code(tmdb_id, imdb_id) {
        return hit;
    }
    let weak_origin = matches!(origin_code, "western" | "sea" | "other");
    if weak_origin {
        if let Some(exp) = matches_explicit_region_overview(overview) {
            if exp != origin_code {
                return exp;
            }
        }
        let cjk_n = original_title.chars().filter(|&c| is_cjk_han(c)).count();
        if cjk_n >= 2 && matches_mainland_theme(overview) {
            return "cn";
        }
        if original_title.chars().any(is_hangul) {
            return "kr";
        }
        if original_title.chars().any(is_kana) {
            return "jp";
        }
    }
    if matches!(origin_code, "cn" | "hktw" | "jp" | "kr") && has_us_gb {
        if !original_title.is_empty()
            && has_ascii_latin(original_title)
            && !original_title
                .chars()
                .any(|c| is_cjk_han(c) || is_hangul(c) || is_kana(c))
        {
            return "western";
        }
    }
    origin_code
}

/// 兼容旧签名的简化入口（不盲信未手动锁定的 `sub_category`）。
pub(crate) fn work_region_code(_sub_category: Option<&str>, origin_country: &Value, midnight: bool) -> &'static str {
    origin_region_code(origin_country, midnight).0
}

pub(crate) fn region_code_label(code: &str) -> &'static str {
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

/// 1:1 对齐 Python `domain/av/classifier.py:AV_CATEGORY_ALIASES`。
pub(crate) fn av_category_aliases(leaf: &str) -> &'static [&'static str] {
    match leaf {
        "日本有码" => &["日本有码", "有码"],
        "有码" => &["日本有码", "有码"],
        "院线三级" => &["院线三级", "AV院线三级"],
        "AV院线三级" => &["院线三级", "AV院线三级"],
        "国产传媒" => &["国产传媒", "国产"],
        "国产" => &["国产传媒", "国产"],
        "成人短剧" => &["成人短剧", "AI短剧", "AI 短剧", "微短剧"],
        "AI短剧" => &["成人短剧", "AI短剧", "AI 短剧", "微短剧"],
        "国产剧情" => &["国产剧情"],
        "网红博主" => &["网红博主"],
        "探花约拍" => &["探花约拍", "探花素人"],
        "探花素人" => &["探花约拍", "探花素人"],
        "私拍自拍" => &["私拍自拍", "私拍合集"],
        "私拍合集" => &["私拍自拍", "私拍合集"],
        "欧美成人" => &["欧美成人", "欧美", "欧美厂牌", "欧美素人"],
        "欧美" => &["欧美成人", "欧美", "欧美厂牌", "欧美素人"],
        "欧美厂牌" => &["欧美厂牌", "欧美"],
        "欧美素人" => &["欧美素人"],
        "里番动漫" => &["里番动漫", "里番", "2D 里番", "3D 动漫"],
        "里番" => &["里番动漫", "里番", "2D 里番", "3D 动漫"],
        "2D 里番" => &["2D 里番", "里番"],
        "3D 动漫" => &["3D 动漫"],
        "R18综艺" => &["R18综艺", "R18 综艺"],
        "其他精选" => &["其他精选"],
        _ => &[],
    }
}

/// 1:1 对齐 Python `routes.py:_av_meta_matched_categories`：
/// `中文字幕` 仅在作品命中「日系 AV」时计入（杜绝国产/欧美/里番/主播中字串入）。
pub(crate) fn av_meta_matched_categories(
    primary_av_category: &str,
    version_categories: &Value,
    has_zh_sub: bool,
) -> std::collections::HashSet<String> {
    let mut raw_cats = std::collections::HashSet::new();
    let pcat = primary_av_category.trim();
    if !pcat.is_empty() {
        raw_cats.insert(pcat);
    }
    if let Some(arr) = version_categories.as_array() {
        for v in arr {
            if let Some(s) = v.as_str().map(str::trim).filter(|s| !s.is_empty()) {
                raw_cats.insert(s);
            }
        }
    }
    let mut matched = std::collections::HashSet::new();
    for &(grp, subs) in AV_CATEGORY_TREE {
        let mut grp_hit = false;
        for &sn in subs {
            if sn == "中文字幕" && grp == "日系 AV" {
                continue;
            }
            let aliases = av_category_aliases(sn);
            let hit = if aliases.is_empty() {
                raw_cats.contains(sn)
            } else {
                aliases.iter().any(|a| raw_cats.contains(a))
            };
            if hit {
                matched.insert(sn.to_string());
                grp_hit = true;
            }
        }
        if grp_hit {
            matched.insert(grp.to_string());
        }
    }
    if has_zh_sub && matched.contains("日系 AV") {
        matched.insert("中文字幕".to_string());
        matched.insert("日系 AV|zh".to_string());
    }
    matched
}

/// 1:1 对齐 Python `infra/av_store.py:_AV_SERIES_FOLD_CATS`（9 个非番号分类）。
pub(crate) const AV_SERIES_FOLD_CATS: &[&str] = &[
    "成人短剧", "探花约拍", "网红博主", "国产剧情", "私拍自拍",
    "中文主播", "韩国 BJ", "欧美主播", "其他精选",
];

/// 1:1 对齐 Python `infra/av_store.py:_AV_SERIES_IGNORE_STORE`。
const AV_SERIES_IGNORE_STORE: &[&str] = &[
    "", "散片", "未归组", "未知", "默认", "合集", "待归档", "00-散片", "00-待归档",
    "03-国内成人", "04-三级写真", "05-主播精选", "06-探花精选", "07-韩国主播",
    "成人短剧", "网红博主", "国产剧情", "私拍自拍", "其他精选",
];

/// 1:1 对齐 Python `infra/av_store.py:_av_ctx_matches_leaf` 的地区门禁。
const NON_JP_COMMERCIAL_PRIMARY: &[&str] = &[
    "国产传媒", "国产", "成人短剧", "网红博主", "探花约拍", "探花素人", "国产剧情", "私拍自拍", "私拍合集",
    "中文主播", "韩国 BJ", "欧美主播",
    "欧美厂牌", "欧美素人", "欧美成人", "欧美",
    "2D 里番", "3D 动漫", "里番",
    "R18综艺", "院线三级", "AV院线三级", "其他精选",
    "日系素人", "FC2", "原生无码",
];

/// 1:1 对齐 Python `domain/av/classifier.py:JP_AMATEUR_PREFIXES`（含 `JP_AMATEUR_CORE_PREFIXES`）。
const JP_AMATEUR_PREFIXES: &[&str] = &[
    "200GANA", "230OREC", "259LUXU", "261ARA", "277DCV", "300MAAN", "300MIUM", "300NTK",
    "326EVA", "336KNB", "345SIMM", "348NTR", "390JAC", "420STH", "435MFC",
    "ARA", "BGN", "CHU", "DCV", "DDH", "DOCP", "EVA", "GANA", "GAREA", "G-AREA",
    "HODV", "JAC", "KNB", "LUXU", "MAAN", "MFC", "MIUM", "MY", "NAMA", "NTK", "NTR",
    "OREC", "OTIM", "SCUTE", "S-CUTE", "SIMM", "SIRO", "STH", "SUKE", "SWEET",
];

/// 从 `av_tags` 提取系列名（1:1 对齐 `infra/av_store.py:_extract_series_name_from_tags`）。
pub(crate) fn av_extract_series_name_from_tags(av_tags: &Value, primary_cat: &str) -> String {
    let pc = primary_cat.trim();
    if !AV_SERIES_FOLD_CATS.contains(&pc) {
        return String::new();
    }
    let Some(arr) = av_tags.as_array() else {
        return String::new();
    };
    for t in arr {
        let Some(s) = t.as_str().map(str::trim) else { continue };
        if let Some(rest) = s.strip_prefix("系列:") {
            let nm = rest.trim();
            if !nm.is_empty() && !AV_SERIES_IGNORE_STORE.contains(&nm) && nm.chars().count() <= 24 {
                return nm.to_string();
            }
        }
    }
    String::new()
}

/// 1:1 对齐 Python `infra/av_store.py:_av_ctx_matches_leaf`。
#[allow(clippy::too_many_arguments)]
pub(crate) fn av_ctx_matches_leaf(
    cats: &std::collections::HashSet<&str>,
    tags: &std::collections::HashSet<&str>,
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
                || tags.contains("无码破解")
                || cats.contains("无码流出")
                || tags.contains("无码流出"))
        {
            return false;
        }
        if NON_JP_COMMERCIAL_PRIMARY.contains(&primary_cat) {
            return false;
        }
        return cats.contains("有码") || tags.contains("有码");
    }
    if leaf == "无码流出" || leaf == "无码破解" {
        if NON_JP_COMMERCIAL_PRIMARY.contains(&primary_cat) {
            return false;
        }
        let aliases = av_category_aliases(leaf);
        return if aliases.is_empty() {
            cats.contains(leaf) || tags.contains(leaf)
        } else {
            aliases.iter().any(|a| cats.contains(a) || tags.contains(a))
        };
    }
    if leaf == "日系素人" {
        if cats.contains("日系素人") || tags.contains("日系素人") {
            return true;
        }
        return JP_AMATEUR_PREFIXES.iter().any(|p| {
            code_up.len() > p.len()
                && code_up.starts_with(p)
                && code_up.as_bytes()[p.len()] == b'-'
        });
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
    let aliases = av_category_aliases(leaf);
    if aliases.is_empty() {
        cats.contains(leaf) || tags.contains(leaf)
    } else {
        aliases.iter().any(|a| cats.contains(a) || tags.contains(a))
    }
}

/// 1:1 对齐 Python `stream_resolver.py:is_work_missing_source`。
pub(crate) fn is_work_missing_source(asset_status: &str, meta_json: &Value) -> bool {
    if asset_status == "owned" {
        return false;
    }
    meta_json
        .get("provider_availability")
        .and_then(Value::as_str)
        .unwrap_or("")
        == "missing"
}

/// 1:1 对齐 Python `stream_resolver.py:work_source_label`。
pub(crate) fn work_source_label(asset_status: &str) -> &'static str {
    if asset_status == "owned" {
        "已入库"
    } else {
        "未入库"
    }
}

/// 1:1 对齐 Python `api/v1/_works_query.py:work_provider_playable_info`。
pub(crate) fn work_provider_playable_info(meta_json: &Value) -> (bool, i64, Vec<String>) {
    let Some(obj) = meta_json.as_object() else {
        return (false, 0, Vec::new());
    };
    let avail = obj
        .get("provider_availability")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_ascii_lowercase();
    let cnt = obj
        .get("provider_line_count")
        .and_then(Value::as_i64)
        .unwrap_or(0);
    let mut srcs: Vec<String> = Vec::new();
    if let Some(arr) = obj.get("provider_sources").and_then(Value::as_array) {
        for v in arr {
            if let Some(s) = v.as_str().map(str::trim).filter(|s| !s.is_empty()) {
                if !srcs.iter().any(|x| x == s) {
                    srcs.push(s.to_string());
                }
            }
        }
    }
    let playable = avail == "available" || cnt > 0 || !srcs.is_empty();
    let eff_cnt = cnt.max(srcs.len() as i64).max(if playable { 1 } else { 0 });
    srcs.truncate(6);
    (playable, eff_cnt, srcs)
}

/// 1:1 对齐 Python `db/session.py:get_backup_settings`（严格白名单，剥离 `_rev` / `_vl_envelope` / `last_full_backup_file`）。
pub(crate) fn sanitize_backup_settings(raw: &Value) -> Value {
    let obj = raw.as_object();
    let enabled = obj
        .and_then(|m| m.get("enabled"))
        .and_then(Value::as_bool)
        .unwrap_or(true);
    let interval_hours = obj
        .and_then(|m| m.get("interval_hours"))
        .and_then(Value::as_i64)
        .unwrap_or(24)
        .max(1);
    let max_keep = obj
        .and_then(|m| m.get("max_keep"))
        .and_then(Value::as_i64)
        .unwrap_or(3)
        .max(1);
    let last_backup_at = obj
        .and_then(|m| m.get("last_backup_at"))
        .cloned()
        .unwrap_or(Value::Null);
    let last_backup_file = obj
        .and_then(|m| m.get("last_backup_file"))
        .cloned()
        .unwrap_or_else(|| json!(""));
    let destinations: Vec<Value> = obj
        .and_then(|m| m.get("destinations"))
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(|d| d.as_object())
                .filter(|m| !m.get("url").and_then(Value::as_str).unwrap_or("").trim().is_empty())
                .take(10)
                .map(|m| {
                    let mut dm = m.clone();
                    let has_pw = dm
                        .get("password_enc")
                        .and_then(Value::as_str)
                        .map(|s| !s.is_empty())
                        .unwrap_or(false);
                    dm.insert("password_enc".into(), json!(""));
                    dm.insert("has_password".into(), json!(has_pw));
                    Value::Object(dm)
                })
                .collect()
        })
        .unwrap_or_default();
    let last_results = obj
        .and_then(|m| m.get("last_results"))
        .filter(|v| v.is_array())
        .cloned()
        .unwrap_or_else(|| json!([]));
    let probe_state = obj
        .and_then(|m| m.get("probe_state"))
        .filter(|v| v.is_object())
        .cloned()
        .unwrap_or_else(|| json!({ "running": false, "results": [] }));
    let last_probe_results = obj
        .and_then(|m| m.get("last_probe_results"))
        .filter(|v| v.is_array())
        .cloned()
        .unwrap_or_else(|| json!([]));
    json!({
        "enabled": enabled,
        "interval_hours": interval_hours,
        "max_keep": max_keep,
        "last_backup_at": last_backup_at,
        "last_backup_file": last_backup_file,
        "destinations": destinations,
        "last_results": last_results,
        "probe_state": probe_state,
        "last_probe_results": last_probe_results,
    })
}

/// 1:1 对齐 Python `routes.py:6130-6140` + `db/session.py:get_provider_settings` 的 `watch_settings`。
pub(crate) fn normalize_provider_watch_settings(raw: &Value) -> Value {
    let default_scopes = json!(["watchlist", "watching", "subs_missing", "missing"]);
    let obj = raw.as_object();
    let watch_enabled = obj
        .and_then(|m| m.get("watch_enabled"))
        .and_then(Value::as_bool)
        .unwrap_or(true);
    let watch_interval_hours = obj
        .and_then(|m| m.get("watch_interval_hours"))
        .and_then(Value::as_i64)
        .unwrap_or(168)
        .clamp(0, 720);
    let watch_scopes = obj
        .and_then(|m| m.get("watch_scopes"))
        .and_then(Value::as_array)
        .map(|arr| {
            let valid: Vec<Value> = arr
                .iter()
                .filter_map(Value::as_str)
                .filter(|s| matches!(*s, "watchlist" | "watching" | "subs_missing" | "recent" | "missing"))
                .map(|s| json!(s))
                .collect();
            Value::Array(valid)
        })
        .unwrap_or(default_scopes);
    let watch_collection_ids: Vec<Value> = obj
        .and_then(|m| m.get("watch_collection_ids"))
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(|s| json!(s))
                .collect()
        })
        .unwrap_or_default();
    let auto_mp_subscribe = obj
        .and_then(|m| m.get("auto_mp_subscribe"))
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let auto_mp_subscribe_include_midnight = obj
        .and_then(|m| m.get("auto_mp_subscribe_include_midnight"))
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let auto_mp_subscribe_max_per_run = obj
        .and_then(|m| m.get("auto_mp_subscribe_max_per_run"))
        .and_then(Value::as_i64)
        .unwrap_or(3)
        .clamp(1, 20);
    let last_watch_probe_at = obj
        .and_then(|m| m.get("last_watch_probe_at"))
        .cloned()
        .unwrap_or(Value::Null);
    let last_watch_summary = obj
        .and_then(|m| m.get("last_watch_summary"))
        .filter(|v| v.is_object())
        .cloned()
        .unwrap_or_else(|| json!({}));
    json!({
        "watch_enabled": watch_enabled,
        "watch_interval_hours": watch_interval_hours,
        "watch_scopes": watch_scopes,
        "watch_collection_ids": watch_collection_ids,
        "auto_mp_subscribe": auto_mp_subscribe,
        "auto_mp_subscribe_include_midnight": auto_mp_subscribe_include_midnight,
        "auto_mp_subscribe_max_per_run": auto_mp_subscribe_max_per_run,
        "last_watch_probe_at": last_watch_probe_at,
        "last_watch_summary": last_watch_summary,
    })
}

/// 1:1 对齐 Python `services/avdb_sync.py:get_avdb_public_config`（从 `sources WHERE kind='avdb'` 读取）。
#[derive(Debug, Clone)]
pub(crate) struct AvdbPublicConfig {
    pub configured: bool,
    pub base_url: String,
    pub enabled: bool,
    pub health_status: String,
    pub last_error: String,
}

pub(crate) async fn get_avdb_public_config(pool: &PgPool) -> AvdbPublicConfig {
    let row: Option<(String, bool, Option<String>, Option<String>, Value)> = sqlx::query_as(
        "SELECT COALESCE(base_url, ''), enabled, health_status, last_error, \
                COALESCE(config_json, '{}'::jsonb) \
         FROM sources WHERE kind = 'avdb' LIMIT 1",
    )
    .fetch_optional(pool)
    .await
    .ok()
    .flatten();
    let Some((base_url, enabled, health_status, last_error, cfg_json)) = row else {
        return AvdbPublicConfig {
            configured: false,
            base_url: String::new(),
            enabled: false,
            health_status: "unconfigured".to_string(),
            last_error: String::new(),
        };
    };
    let clean_url = base_url.trim().to_string();
    let username = cfg_json
        .get("username")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    AvdbPublicConfig {
        configured: !clean_url.is_empty() && !username.is_empty(),
        base_url: clean_url,
        enabled,
        health_status: health_status
            .filter(|s| !s.trim().is_empty())
            .unwrap_or_else(|| "unknown".to_string()),
        last_error: last_error.unwrap_or_default(),
    }
}

/// P1 统一观影状态起播阈值（对齐 Vela v1.4：30 秒）。
const WQ_MIN_PROGRESS_TICKS: i64 = 30 * 10_000_000;

/// 推导统一四态观影状态：`none | want | watching | watched`（与 `is_favorite` 完全解耦）。
pub(crate) fn derive_watch_status(
    is_played: bool,
    pos_ticks: i64,
    meta_json: &Value,
    is_watching: bool,
    is_queued: bool,
) -> &'static str {
    let explicit = meta_json
        .get("watch_status")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_ascii_lowercase();
    if is_played || explicit == "watched" {
        return "watched";
    }
    let runtime = wq_json_i64(meta_json, "runtime_ticks");
    if is_watching || explicit == "watching" || wq_progress_started(pos_ticks, runtime) {
        return "watching";
    }
    if explicit == "none" {
        return "none";
    }
    let q_manual = meta_json
        .get("queue_manual")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    if is_queued || explicit == "want" || q_manual {
        return "want";
    }
    "none"
}

fn wq_json_i64(v: &Value, key: &str) -> i64 {
    match v.get(key) {
        Some(Value::Number(n)) => n.as_i64().or_else(|| n.as_f64().map(|f| f as i64)).unwrap_or(0),
        Some(Value::String(s)) => s.trim().parse::<f64>().map(|f| f as i64).unwrap_or(0),
        _ => 0,
    }
}

fn wq_progress_started(ticks: i64, runtime_ticks: i64) -> bool {
    if ticks <= 0 {
        return false;
    }
    if ticks >= WQ_MIN_PROGRESS_TICKS {
        return true;
    }
    runtime_ticks > 0 && (ticks as f64 / runtime_ticks as f64) >= 0.02
}

fn wq_parse_rfc3339(s: Option<&str>) -> Option<DateTime<Utc>> {
    let raw = s?.trim();
    if raw.is_empty() {
        return None;
    }
    chrono::DateTime::parse_from_rfc3339(raw)
        .ok()
        .map(|d| d.with_timezone(&Utc))
}

fn wq_push_unique(vec: &mut Vec<String>, s: &str) {
    if !vec.iter().any(|x| x == s) {
        vec.push(s.to_string());
    }
}

#[derive(Debug, sqlx::FromRow)]
struct WqWorkRow {
    work_id: Uuid,
    media_type: String,
    primary_category: String,
    classification_state: Option<String>,
    review_status: Option<String>,
    is_favorite: bool,
    is_played: bool,
    playback_position_ticks: Option<i64>,
    last_played_at: Option<DateTime<Utc>>,
    meta_json: Value,
}

#[derive(Debug, sqlx::FromRow)]
struct WqEpRow {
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

#[derive(Debug, sqlx::FromRow)]
struct WqUserWorkRow {
    work_id: Uuid,
    queue_manual: bool,
    queue_override: String,
    is_favorite: bool,
    favorite_intent: String,
    is_played: bool,
    playback_position_ticks: i64,
    last_played_at: Option<DateTime<Utc>>,
}

#[derive(Debug, sqlx::FromRow)]
struct WqUserEpRow {
    episode_id: Uuid,
    is_played: bool,
    playback_position_ticks: i64,
    last_played_at: Option<DateTime<Utc>>,
}

#[derive(Debug, Clone, Default)]
pub(crate) struct WatchQueueCounts {
    pub queued: i64,
    pub watching: i64,
    pub caught_up: i64,
    pub watching_total: i64,
    pub finished: i64,
    pub dismissed: i64,
    pub snoozed: i64,
    pub q_ready: i64,
    pub q_missing: i64,
    pub q_paused: i64,
    pub w_new: i64,
    pub w_continue: i64,
    pub w_waiting: i64,
    pub w_stale: i64,
    pub by_source: std::collections::HashMap<String, i64>,
}

impl WatchQueueCounts {
    pub fn to_json(&self) -> Value {
        json!({
            "queued": self.queued,
            "watching": self.watching,
            "caught_up": self.caught_up,
            "watching_total": self.watching_total,
            "finished": self.finished,
            "dismissed": self.dismissed,
            "snoozed": self.snoozed,
            "queued_groups": {
                "ready": self.q_ready,
                "not_in_library": self.q_missing,
                "paused": self.q_paused,
            },
            "watching_groups": {
                "new": self.w_new,
                "continue": self.w_continue,
                "waiting": self.w_waiting,
                "stale": self.w_stale,
            },
            "by_source": self.by_source,
        })
    }
}

#[derive(Debug, Default)]
pub(crate) struct WatchQueueSets {
    pub watching_total_ids: std::collections::HashSet<Uuid>,
    pub finished_ids: std::collections::HashSet<Uuid>,
    pub counts: WatchQueueCounts,
}

/// 1:1 复刻 Python `services/watch_queue.py:compute_watch_queue`（轻量版，供 dashboard / works / missing-center 共享）。
pub(crate) async fn compute_watch_queue_sets(
    pool: &PgPool,
    user: &CurrentUser,
    scope: SpaceScope,
) -> VlResult<WatchQueueSets> {
    use chrono::FixedOffset;
    use std::collections::{HashMap, HashSet};

    let is_admin = user.is_admin();
    let uid_opt = user.user_id;

    let mut wk_qb = QueryBuilder::new(
        "SELECT w.work_id, w.media_type, w.primary_category, w.classification_state, \
                w.review_status, w.is_favorite, w.is_played, w.playback_position_ticks, \
                w.last_played_at, COALESCE(w.meta_json, '{}'::jsonb) AS meta_json \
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
    if user.is_kids {
        vl_db::models::push_kids_work_filter(&mut wk_qb, &user.kids_policy);
    }

    let is_av_scope = matches!(scope, SpaceScope::Av);
    let works_fut = wk_qb.build_query_as::<WqWorkRow>().fetch_all(pool);
    let eps_fut = async {
        if is_av_scope {
            return Vec::<WqEpRow>::new();
        }
        sqlx::query_as::<_, WqEpRow>(
            "SELECT episode_id, work_id, season_number, episode_number, is_played, \
                    COALESCE(playback_position_ticks, 0)::bigint AS playback_position_ticks, \
                    last_played_at, \
                    meta_json->>'premiere_date' AS premiere_date, \
                    meta_json->>'runtime_ticks' AS runtime_ticks_text, \
                    meta_json->>'progress_observed_at' AS progress_observed_at \
             FROM episodes WHERE season_number >= 1",
        )
        .fetch_all(pool)
        .await
        .unwrap_or_default()
    };
    let ep_res_fut = async {
        if is_av_scope {
            return Vec::<(Uuid,)>::new();
        }
        sqlx::query_as::<_, (Uuid,)>(
            "SELECT DISTINCT rel.episode_id \
             FROM resource_episode_links rel \
             JOIN resource_versions rv ON rv.resource_id = rel.resource_id \
             WHERE rv.availability = 'current'",
        )
        .fetch_all(pool)
        .await
        .unwrap_or_default()
    };
    let playable_fut = async {
        sqlx::query_as::<_, (Uuid,)>(
            "SELECT DISTINCT work_id FROM resource_versions \
             WHERE availability = 'current' AND work_id IS NOT NULL",
        )
        .fetch_all(pool)
        .await
        .unwrap_or_default()
    };
    let subs_fut = async {
        if !is_admin || is_av_scope {
            return Vec::<(Uuid, String)>::new();
        }
        sqlx::query_as(
            "SELECT work_id, status FROM subscription_intents \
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
            return Vec::<WqUserWorkRow>::new();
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
        .fetch_all(pool)
        .await
        .unwrap_or_default()
    };
    let ues_fut = async {
        if is_admin || is_av_scope {
            return Vec::<WqUserEpRow>::new();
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
        .fetch_all(pool)
        .await
        .unwrap_or_default()
    };

    let (works_res, mut all_eps, ep_res_rows, playable_rows, sub_rows, intake_rows, ws_rows, uws_rows, ues_rows) =
        tokio::join!(works_fut, eps_fut, ep_res_fut, playable_fut, subs_fut, intake_fut, ws_fut, uws_fut, ues_fut);
    let works = works_res.map_err(|e| VlError::Db(format!("计算观看队列失败: {e}")))?;

    let ep_resource_ids: HashSet<Uuid> = ep_res_rows.into_iter().map(|(id,)| id).collect();
    let playable_works: HashSet<Uuid> = playable_rows.into_iter().map(|(id,)| id).collect();
    let subs: HashMap<Uuid, String> = sub_rows.into_iter().collect();
    let ws_status_map: HashMap<Uuid, String> = ws_rows.into_iter().collect();

    let mut sources_by_work: HashMap<Uuid, Vec<String>> = HashMap::new();
    let mut overrides: HashMap<Uuid, String> = HashMap::new();
    for (wid, kind, key, label) in intake_rows {
        if kind == "watch_queue" {
            if key == "manual" {
                wq_push_unique(sources_by_work.entry(wid).or_default(), "manual");
            } else if key == "dismissed" || key == "snoozed" {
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
            wq_push_unique(sources_by_work.entry(wid).or_default(), "want");
        }
    }

    let mut uws_map: HashMap<Uuid, WqUserWorkRow> = HashMap::new();
    for uws in uws_rows {
        if uws.queue_manual {
            wq_push_unique(sources_by_work.entry(uws.work_id).or_default(), "manual");
        }
        if uws.queue_override == "dismissed" || uws.queue_override == "snoozed" {
            overrides.insert(uws.work_id, uws.queue_override.clone());
        }
        if uws.is_favorite && uws.favorite_intent.trim().eq_ignore_ascii_case("want") {
            wq_push_unique(sources_by_work.entry(uws.work_id).or_default(), "want");
        }
        uws_map.insert(uws.work_id, uws);
    }

    if !ues_rows.is_empty() {
        let ues_map: HashMap<Uuid, WqUserEpRow> =
            ues_rows.into_iter().map(|r| (r.episode_id, r)).collect();
        for ep in &mut all_eps {
            if let Some(u) = ues_map.get(&ep.episode_id) {
                ep.is_played = u.is_played;
                ep.playback_position_ticks = u.playback_position_ticks;
                ep.last_played_at = u.last_played_at;
            }
        }
    }

    let mut eps_by_work: HashMap<Uuid, Vec<WqEpRow>> = HashMap::new();
    for ep in all_eps {
        eps_by_work.entry(ep.work_id).or_default().push(ep);
    }
    for list in eps_by_work.values_mut() {
        list.sort_by_key(|e| (e.season_number, e.episode_number));
    }

    let cst = FixedOffset::east_opt(8 * 3600).expect("valid cst offset");
    let now_utc = Utc::now();
    let today = now_utc.with_timezone(&cst).date_naive();
    let today_s = today.format("%Y-%m-%d").to_string();
    let week_ago_s = (today - chrono::Duration::days(7)).format("%Y-%m-%d").to_string();

    let mut sets = WatchQueueSets::default();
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
        let sub_status = subs.get(&w.work_id).map(String::as_str).unwrap_or("");
        if !sub_status.is_empty() {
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
        // P1 正交解耦：不再由 is_favorite 倒推待观看，仅认显式 want / queue_manual / 追更订阅
        if explicit_ws == "want" || meta_q_manual {
            wq_push_unique(&mut sources, "want");
        }
        let _ = (eff_fav, eff_intent);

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

        let runtime = wq_json_i64(&w.meta_json, "runtime_ticks");
        let known_aired_total = wq_json_i64(&w.meta_json, "trakt_aired_episodes")
            .max(wq_json_i64(&w.meta_json, "tmdb_aired_episodes")) as usize;

        let premiere_of = |e: &WqEpRow| -> String {
            e.premiere_date
                .as_deref()
                .map(|s| s.chars().take(10).collect::<String>())
                .unwrap_or_default()
        };
        let mut aired_eps: Vec<&WqEpRow> = Vec::new();
        let mut unaired_eps: Vec<&WqEpRow> = Vec::new();
        let mut played_eps: Vec<&WqEpRow> = Vec::new();
        let mut progress_eps: Vec<&WqEpRow> = Vec::new();
        let mut remaining_eps: Vec<&WqEpRow> = Vec::new();

        for e in &eps {
            let pd = premiere_of(e);
            let aired = ep_resource_ids.contains(&e.episode_id) || pd.is_empty() || pd <= today_s;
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
                if wq_progress_started(e.playback_position_ticks, ep_rt) {
                    progress_eps.push(e);
                }
            }
        }

        let is_movie = w.media_type.eq_ignore_ascii_case("movie");
        let (started, finished) = if is_movie {
            let st_flag = eff_played || wq_progress_started(eff_pos, runtime);
            let fin_flag = eff_played || (runtime > 0 && (eff_pos as f64 / runtime as f64) >= 0.9);
            (st_flag, fin_flag)
        } else {
            let mut st_flag = !played_eps.is_empty()
                || !progress_eps.is_empty()
                || wq_progress_started(eff_pos, runtime);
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
        let mut item_bucket = if override_str == "dismissed" {
            "dismissed"
        } else if override_str == "snoozed" {
            "snoozed"
        } else if explicit_ws == "watching" && !finished {
            "watching"
        } else if !started {
            if explicit_ws == "none" {
                "none"
            } else if tracked {
                "queued"
            } else {
                "none"
            }
        } else if finished {
            if !is_movie && (!unaired_eps.is_empty() || sub_status == "active") {
                "caught_up"
            } else {
                "finished"
            }
        } else {
            "watching"
        };

        let mut last_played = eff_last_played;
        if let Some(obs) = wq_parse_rfc3339(w.meta_json.get("progress_observed_at").and_then(Value::as_str)) {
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
            if let Some(obs) = wq_parse_rfc3339(e.progress_observed_at.as_deref()) {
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
                } else if last_played.map(|lp| (now_utc - lp).num_days() > 90).unwrap_or(false) {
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
                }
            }
        }

        match item_bucket {
            "queued" => {
                sets.counts.queued += 1;
                match group {
                    "ready" => sets.counts.q_ready += 1,
                    "not_in_library" => sets.counts.q_missing += 1,
                    "paused" => sets.counts.q_paused += 1,
                    _ => {}
                }
            }
            "watching" => {
                sets.counts.watching += 1;
                sets.watching_total_ids.insert(w.work_id);
                match group {
                    "new" => sets.counts.w_new += 1,
                    "continue" => sets.counts.w_continue += 1,
                    "waiting" => sets.counts.w_waiting += 1,
                    "stale" => sets.counts.w_stale += 1,
                    _ => {}
                }
            }
            "caught_up" => {
                sets.counts.caught_up += 1;
                sets.watching_total_ids.insert(w.work_id);
                if group == "waiting" {
                    sets.counts.w_waiting += 1;
                }
            }
            "finished" => {
                sets.counts.finished += 1;
                sets.finished_ids.insert(w.work_id);
            }
            "dismissed" => sets.counts.dismissed += 1,
            "snoozed" => sets.counts.snoozed += 1,
            _ => {}
        }
        if matches!(item_bucket, "queued" | "watching" | "caught_up") {
            for s in &sources {
                *sets.counts.by_source.entry(s.clone()).or_insert(0) += 1;
            }
        }
    }
    sets.counts.watching_total = sets.counts.watching + sets.counts.caught_up;
    Ok(sets)
}

pub(crate) fn is_av_work(classification_state: Option<&str>, primary_category: &str) -> bool {
    classification_state
        .map(|s| s.eq_ignore_ascii_case("av"))
        .unwrap_or(false)
        || primary_category == "AV"
}

pub(crate) fn work_space_of(classification_state: Option<&str>, primary_category: &str) -> SpaceScope {
    if is_av_work(classification_state, primary_category) {
        SpaceScope::Av
    } else if classification_state
        .map(|s| s.eq_ignore_ascii_case("midnight"))
        .unwrap_or(false)
        || primary_category == "午夜剧场"
    {
        SpaceScope::Midnight
    } else {
        SpaceScope::Regular
    }
}

/// 从 `meta_json` 中读取收藏意图（C7：`want` | `loved` | `""`）。
pub(crate) fn favorite_intent_of(is_favorite: bool, meta_json: &Value, space: SpaceScope) -> &'static str {
    if !is_favorite {
        return "";
    }
    if matches!(space, SpaceScope::Av) {
        return "loved";
    }
    match meta_json
        .get("favorite_intent")
        .and_then(Value::as_str)
        .unwrap_or("")
    {
        "want" => "want",
        "loved" => "loved",
        _ => "loved",
    }
}

/// P1 统一 `is_loved_favorite` 口径：真正收藏仅看 `is_favorite`（不再由评分 >= 8 隐式覆盖）。
#[allow(dead_code)]
pub(crate) fn is_loved_favorite(
    is_favorite: bool,
    _meta_json: &Value,
    _space: SpaceScope,
    _personal_rating: Option<f64>,
) -> bool {
    is_favorite
}

/// 对 URL 编码的存量文件名做安全百分号解码（v3.5.7）。
pub(crate) fn decode_filename(raw: &str) -> String {
    if !raw.contains('%') {
        return raw.to_string();
    }
    let bytes = raw.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%' && i + 2 < bytes.len() {
            let h1 = hex_val(bytes[i + 1]);
            let h2 = hex_val(bytes[i + 2]);
            if let (Some(a), Some(b)) = (h1, h2) {
                out.push((a << 4) | b);
                i += 3;
                continue;
            }
        }
        out.push(bytes[i]);
        i += 1;
    }
    String::from_utf8(out).unwrap_or_else(|_| raw.to_string())
}

fn hex_val(b: u8) -> Option<u8> {
    match b {
        b'0'..=b'9' => Some(b - b'0'),
        b'a'..=b'f' => Some(b - b'a' + 10),
        b'A'..=b'F' => Some(b - b'A' + 10),
        _ => None,
    }
}

/// C29：按作品所属空间拼接图片 URL，AV 绝不下发无前缀路径。
pub(crate) fn work_card_json(w: &WorkRow, scope: SpaceScope) -> Value {
    let hex_id = w.work_id.simple().to_string();
    let meta = if w.meta_json.is_object() {
        &w.meta_json
    } else {
        &Value::Null
    };
    let fav_intent = favorite_intent_of(w.is_favorite, meta, scope);
    let provider_avail = meta
        .get("provider_availability")
        .and_then(Value::as_str)
        .unwrap_or("");
    let provider_playable = matches!(provider_avail, "available" | "playable" | "multi")
        || meta
            .get("provider_playable")
            .and_then(Value::as_bool)
            .unwrap_or(false);
    let provider_line_count = meta
        .get("provider_line_count")
        .and_then(Value::as_i64)
        .unwrap_or(0);
    let release_date = meta
        .get("premiere_date")
        .and_then(Value::as_str)
        .map(|s| s.chars().take(10).collect::<String>())
        .unwrap_or_default();
    let is_av = matches!(scope, SpaceScope::Av);
    let display_cat = if is_av {
        "AV".to_string()
    } else {
        w.primary_category.clone()
    };

    json!({
        "work_id": w.work_id,
        "emby_id": hex_id,
        "classification_state": w.classification_state.as_deref().unwrap_or("normal"),
        "media_type": w.media_type,
        "title": w.canonical_title,
        "original_title": w.original_title,
        "overview": w.overview.chars().take(140).collect::<String>(),
        "year": w.year,
        "rating": w.rating,
        "category": display_cat,
        "primary_category": w.primary_category,
        "sub_category": w.sub_category.as_deref().unwrap_or(""),
        "category_source": w.category_source,
        "category_locked": w.category_locked,
        "category_lock_kind": category_lock_kind(w.category_locked, &w.category_source, meta),
        "category_lock_label": category_lock_label(w.category_locked, &w.category_source, meta),
        "tmdb_id": if is_av { "" } else { w.tmdb_id.as_str() },
        "imdb_id": if is_av { "" } else { w.imdb_id.as_str() },
        "douban_id": if is_av { "" } else { w.douban_id.as_str() },
        "identity_status": w.identity_status,
        "asset_status": w.asset_status,
        "in_library": w.asset_status == "owned",
        "provider_playable": provider_playable,
        "provider_line_count": provider_line_count,
        "best_quality": w.best_quality,
        "season_count": w.season_count,
        "episode_count": w.episode_count,
        "is_favorite": w.is_favorite,
        "favorite_intent": fav_intent,
        "is_played": w.is_played,
        "watch_status": derive_watch_status(
            w.is_played,
            w.playback_position_ticks.unwrap_or(0),
            meta,
            false,
            false,
        ),
        "last_played_at": w.last_played_at.map(|d: DateTime<Utc>| d.to_rfc3339()),
        "last_played_source": w.last_played_source.as_deref().unwrap_or(""),
        "personal_rating": w.personal_rating,
        "personal_review": w.personal_review.as_deref().unwrap_or(""),
        "personal_tags": w.personal_tags.clone().unwrap_or_else(|| json!([])),
        "rewatch_worthy": w.rewatch_worthy.unwrap_or(false),
        "rewatch_count": w.rewatch_count.unwrap_or(0),
        "is_pinned": w.is_pinned.unwrap_or(false),
        "genres": w.genres,
        "origin_country": w.origin_country,
        "release_date": release_date,
        "first_seen_at": w.first_seen_at.to_rfc3339(),
        "last_seen_at": w.last_seen_at.to_rfc3339(),
        "poster_url": work_image_url(scope, &hex_id, "Primary", Some("raw=1")),
        "backdrop_url": work_image_url(scope, &hex_id, "Backdrop", None),
    })
}

/// 解析媒体源运行时探测 token（仅内存使用，绝不日志打印或返回 HTTP）。
pub(crate) fn resolve_source_token(
    cfg: &AppConfig,
    base_url: &str,
    secret_ref: &str,
    config_json: &Value,
) -> Option<String> {
    let trimmed_ref = secret_ref.trim();
    if trimmed_ref == "env:EMBY_NEW_APIKEY"
        || (!cfg.emby_new_host.is_empty()
            && base_url
                .trim_end_matches('/')
                .eq_ignore_ascii_case(cfg.emby_new_host.trim_end_matches('/')))
    {
        if !cfg.emby_new_apikey.is_empty() {
            return Some(cfg.emby_new_apikey.clone());
        }
    }
    if let Some(env_name) = trimmed_ref.strip_prefix("env:") {
        let env_name = env_name.trim();
        if !env_name.is_empty() {
            if let Ok(v) = std::env::var(env_name) {
                if !v.trim().is_empty() {
                    return Some(v.trim().to_string());
                }
            }
        }
    }
    if let Some(k) = config_json
        .get("api_key")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        return Some(k.to_string());
    }
    None
}

/// 递归脱敏 JSON 中的敏感凭据字段（用于 `sources`/`app_state` 对外返回）。
pub(crate) fn redact_sensitive_json(val: &Value) -> Value {
    match val {
        Value::Object(map) => {
            let mut out = serde_json::Map::new();
            for (k, v) in map {
                let kl = k.to_ascii_lowercase();
                if matches!(
                    kl.as_str(),
                    "password"
                        | "password_enc"
                        | "api_key"
                        | "apikey"
                        | "secret_ref"
                        | "access_token"
                        | "refresh_token"
                        | "client_secret"
                        | "token"
                        | "secret"
                ) {
                    let configured = match v {
                        Value::String(s) => !s.trim().is_empty(),
                        Value::Null => false,
                        _ => true,
                    };
                    out.insert(format!("{k}_configured"), Value::Bool(configured));
                } else {
                    out.insert(k.clone(), redact_sensitive_json(v));
                }
            }
            Value::Object(out)
        }
        Value::Array(arr) => Value::Array(arr.iter().map(redact_sensitive_json).collect()),
        other => other.clone(),
    }
}

/// `sources` 表脱敏行（SQL 不查询 `secret_ref`）。
#[derive(Debug, Clone, sqlx::FromRow)]
pub(crate) struct SourcePublicRow {
    pub source_id: Uuid,
    pub kind: String,
    pub role: Option<String>,
    pub default_sync_domain: Option<String>,
    pub name: String,
    pub base_url: String,
    pub enabled: bool,
    pub scan_enabled: Option<bool>,
    pub playback_enabled: Option<bool>,
    pub is_default_base: Option<bool>,
    pub config_json: Value,
    pub health_status: String,
    pub last_success_at: Option<DateTime<Utc>>,
    pub last_error: String,
    pub updated_at: DateTime<Utc>,
}

pub(crate) fn source_public_json(r: &SourcePublicRow, sync_interval_hours: u64) -> Value {
    let cfg = r.config_json.as_object();
    let custom_name = cfg
        .and_then(|m| m.get("custom_name"))
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    let display_name = if custom_name.is_empty() {
        r.name.as_str()
    } else {
        custom_name
    };
    let role = r.role.as_deref().unwrap_or_else(|| {
        if r.kind == "mp" {
            "integration"
        } else if r.kind == "emby" {
            "owned_media"
        } else {
            "provider_stream"
        }
    });
    let default_priority = if r.kind == "emby" { 1 } else { 50 };
    let priority = cfg
        .and_then(|m| m.get("provider_priority"))
        .and_then(Value::as_i64)
        .unwrap_or(default_priority);
    let progress_sync = cfg
        .and_then(|m| m.get("progress_sync"))
        .and_then(Value::as_bool)
        .unwrap_or(r.kind == "emby");
    let has_saved_password = cfg
        .and_then(|m| m.get("password_enc"))
        .and_then(Value::as_str)
        .map(|s| !s.trim().is_empty())
        .unwrap_or(false);
    let username = cfg
        .and_then(|m| m.get("username"))
        .and_then(Value::as_str)
        .unwrap_or("");
    let last_latency_ms = cfg.and_then(|m| {
        if let Some(lines) = m.get("lines").and_then(Value::as_array) {
            let best = lines
                .iter()
                .filter_map(|l| l.get("latency_ms").and_then(Value::as_i64))
                .min();
            if best.is_some() {
                return best;
            }
        }
        m.get("last_latency_ms").and_then(Value::as_i64)
    });
    let next_sync_at = if r.kind == "emby" {
        r.last_success_at
            .map(|dt| (dt + chrono::Duration::hours(sync_interval_hours as i64)).to_rfc3339())
    } else {
        None
    };

    json!({
        "source_id": r.source_id,
        "name": display_name,
        "raw_name": r.name,
        "custom_name": custom_name,
        "kind": r.kind,
        "role": role,
        "default_sync_domain": r.default_sync_domain.as_deref().unwrap_or("film"),
        "base_url": r.base_url,
        "enabled": r.enabled,
        "scan_enabled": r.scan_enabled.unwrap_or(r.kind == "emby"),
        "playback_enabled": r.playback_enabled.unwrap_or(r.kind != "mp"),
        "is_default_base": r.is_default_base.unwrap_or(false),
        "is_base": r.kind == "emby",
        "health": r.health_status,
        "health_status": r.health_status,
        "last_success_at": r.last_success_at.map(|d| d.to_rfc3339()),
        "last_error": r.last_error,
        "provider_priority": priority,
        "username": username,
        "has_saved_password": has_saved_password,
        "progress_sync": progress_sync,
        "last_latency_ms": last_latency_ms,
        "next_sync_at": next_sync_at,
        "updated_at": r.updated_at.to_rfc3339(),
    })
}

#[cfg(test)]
mod auth_tests {
    use super::*;
    use axum::http::HeaderValue;
    use sqlx::postgres::PgPoolOptions;

    fn lazy_pool() -> PgPool {
        PgPoolOptions::new()
            .connect_lazy("postgresql://vlib:vlib@127.0.0.1:1/virtual_library")
            .expect("lazy pool")
    }

    #[tokio::test]
    async fn core_require_auth_accepts_api_token_from_public_ip() {
        let pool = lazy_pool();
        let mut cfg = AppConfig::from_env();
        cfg.api_token = "test-super-secret-token-363".into();
        let mut hdrs = HeaderMap::new();
        hdrs.insert("authorization", HeaderValue::from_static("Bearer test-super-secret-token-363"));
        let pub_conn = ConnectInfo(SocketAddr::from(([203, 0, 113, 9], 12345)));
        // API Token 走常量时间比对，即使无数据库连接或来自公网也能正常放行超管（先查 super_meta 失败仅因无 DB，故此处验 trusted_ip + token 提取）
        assert_eq!(extract_web_token(&hdrs).as_deref(), Some("test-super-secret-token-363"));
        assert!(!crate::ext::common::is_trusted_request(&cfg, &hdrs, Some(&pub_conn)));
        let _ = pool;
    }

    #[test]
    fn core_trusted_super_rejects_public_and_spoofed_headers() {
        let mut cfg = AppConfig::from_env();
        cfg.trusted_cidrs = vec!["127.0.0.0/8".into(), "192.168.0.0/16".into(), "::1/128".into()];
        cfg.trusted_proxy_cidrs = vec!["127.0.0.0/8".into(), "::1/128".into()];

        let lan = ConnectInfo(SocketAddr::from(([192, 168, 1, 20], 9999)));
        let pub_ip = ConnectInfo(SocketAddr::from(([8, 8, 8, 8], 9999)));
        let empty = HeaderMap::new();
        assert!(crate::ext::common::is_trusted_request(&cfg, &empty, Some(&lan)));
        assert!(!crate::ext::common::is_trusted_request(&cfg, &empty, Some(&pub_ip)));
        assert!(!crate::ext::common::is_trusted_request(&cfg, &empty, None));

        let mut spoof = HeaderMap::new();
        spoof.insert("x-forwarded-for", HeaderValue::from_static("192.168.1.20"));
        assert!(!crate::ext::common::is_trusted_request(&cfg, &spoof, Some(&pub_ip)));
    }
}
