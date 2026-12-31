use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use sqlx::FromRow;
use uuid::Uuid;

/// 作品主表 `works` 核心映射（红线 2：永久 `work_id`，与上游 Emby ItemId 解耦）。
#[derive(Debug, Clone, Serialize, Deserialize, FromRow)]
pub struct WorkRow {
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
    pub genres: serde_json::Value,
    pub origin_country: serde_json::Value,
    pub meta_json: serde_json::Value,
    pub tmdb_id: String,
    pub imdb_id: String,
    pub douban_id: String,
    pub identity_status: String,
    pub primary_category: String,
    pub sub_category: Option<String>,
    pub category_source: String,
    pub category_locked: bool,
    pub asset_status: String,
    pub best_quality: String,
    pub season_count: i32,
    pub episode_count: i32,
    pub emby_primary_item_id: String,
    pub is_favorite: bool,
    pub is_played: bool,
    pub playback_position_ticks: Option<i64>,
    pub last_played_at: Option<DateTime<Utc>>,
    pub last_played_source: Option<String>,
    pub personal_rating: Option<f64>,
    pub personal_review: Option<String>,
    pub personal_tags: Option<serde_json::Value>,
    pub rewatch_worthy: Option<bool>,
    pub rewatch_count: Option<i32>,
    pub is_pinned: Option<bool>,
    pub classification_state: Option<String>,
    pub review_status: Option<String>,
    pub first_seen_at: DateTime<Utc>,
    pub last_seen_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
}

/// AV 专属扩展表 `av_work_meta`（红线 1：与影视元数据硬隔离）。
#[derive(Debug, Clone, Serialize, Deserialize, FromRow)]
pub struct AvWorkMetaRow {
    pub work_id: Uuid,
    pub identity_track: String,
    pub canonical_code: String,
    pub actresses: serde_json::Value,
    pub studio: String,
    pub series_name: String,
    pub release_date: String,
    pub is_episodic: bool,
    pub creator_group: String,
    pub duration_seconds: i32,
    pub primary_av_category: String,
    pub version_categories: serde_json::Value,
    pub has_zh_sub: bool,
    pub is_playable: bool,
    pub av_tags: serde_json::Value,
    pub updated_at: DateTime<Utc>,
}

/// 媒体源表 `sources`。
#[derive(Debug, Clone, Serialize, Deserialize, FromRow)]
pub struct SourceRow {
    pub source_id: Uuid,
    pub kind: String,
    pub name: String,
    pub base_url: String,
    pub enabled: bool,
    pub config_json: serde_json::Value,
    pub health_status: String,
    pub last_success_at: Option<DateTime<Utc>>,
    pub last_error: String,
    pub updated_at: DateTime<Utc>,
}

/// 同步任务记录 `sync_runs`。
#[derive(Debug, Clone, Serialize, Deserialize, FromRow)]
pub struct SyncRunRow {
    pub run_id: Uuid,
    pub source_id: Uuid,
    pub trigger: String,
    pub dry_run: bool,
    pub status: String,
    pub complete: bool,
    pub started_at: DateTime<Utc>,
    pub finished_at: Option<DateTime<Utc>>,
    pub counts: serde_json::Value,
    pub error: String,
}

/// 已认证用户上下文（C5：严禁将 None 误判为超级管理员；P3：增加儿童模式 Fail-Closed 字段）。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AuthUser {
    pub user_id: Uuid,
    pub username: String,
    pub display_name: String,
    pub role: String,
    pub allowed_spaces: Vec<String>,
    pub token_kind: String,
    pub mode_scope: Option<String>,
    #[serde(default)]
    pub is_kids: bool,
    #[serde(default)]
    pub kids_policy: serde_json::Value,
    #[serde(default)]
    pub kids_mode_source: Option<String>,
    #[serde(default)]
    pub active_kids_profile_id: Option<Uuid>,
    #[serde(default)]
    pub session_token_hash: Option<String>,
}

impl AuthUser {
    pub fn is_admin(&self) -> bool {
        !self.is_kids
            && (self.role.eq_ignore_ascii_case("super_admin")
                || self.role.eq_ignore_ascii_case("admin"))
    }

    pub fn can_access_space(&self, space: &str) -> bool {
        // P3 红线：儿童账号强制 Fail-Closed 锁死仅允许 regular，禁止 extended(midnight) / private_vault(av)
        if self.is_kids {
            return space.eq_ignore_ascii_case("regular");
        }
        if let Some(ref scope) = self.mode_scope {
            if !scope.eq_ignore_ascii_case(space) {
                return false;
            }
        }
        if self.is_admin() {
            return true;
        }
        self.allowed_spaces.iter().any(|s| s.eq_ignore_ascii_case(space))
    }
}

/// 儿童模式 7 大云端分类定义（第 8 类 `kids_offline` 为 Vela 客户端本地离线虚拟分类，策略原样透传）。
pub const KIDS_CATEGORIES: &[(&str, &str, &str)] = &[
    ("kids_movies", "动画电影", "ANIMATED MOVIES"),
    ("kids_series", "少儿剧集", "KIDS SERIES"),
    ("kids_english", "英语启蒙", "ENGLISH KIDS"),
    ("kids_nature", "自然与科普", "NATURE & SCIENCE"),
    ("kids_songs", "儿歌与音乐", "KIDS MUSIC"),
    ("kids_cn_classics", "经典国漫", "CLASSIC ANIMATION"),
    ("kids_collections", "家长精选片单", "CURATED LISTS"),
];

pub fn kids_category_meta(key: &str) -> Option<(&'static str, &'static str, &'static str)> {
    let clean = key.trim();
    KIDS_CATEGORIES
        .iter()
        .copied()
        .find(|(k, name, _)| *k == clean || *name == clean)
}

/// 生成符合 `vl-vela-interaction-v2.md` §7.1 契约的默认儿童策略。
pub fn default_kids_policy() -> serde_json::Value {
    serde_json::json!({
        "age_tier": "7-12",
        "max_certification": "PG",
        "allowed_categories": [
            "kids_movies", "kids_series", "kids_english", "kids_nature",
            "kids_songs", "kids_cn_classics", "kids_collections", "kids_offline"
        ],
        "allowed_source_ids": [],
        "allowed_collection_ids": [],
        "blocked_canonical_keys": []
    })
}

/// 归一化儿童模式年龄档标识：主标准为 `0-6` / `7-12` / `13+`（向后兼容历史 `3-6`）。
pub fn normalize_kids_age_tier(raw: &str) -> Option<&'static str> {
    match raw.trim().to_ascii_lowercase().as_str() {
        "0-6" | "3-6" | "0-6岁" | "3-6岁" | "preschool" => Some("0-6"),
        "7-12" | "7-12岁" | "elementary" => Some("7-12"),
        "13+" | "13+岁" | "teen" => Some("13+"),
        _ => None,
    }
}

/// 年龄档默认对应的最高适龄分级（`0-6` → `G`、`7-12` → `PG`、`13+` → `PG-13`）。
pub fn kids_age_tier_max_cert(tier: &str) -> &'static str {
    match normalize_kids_age_tier(tier) {
        Some("0-6") => "G",
        Some("13+") => "PG-13",
        _ => "PG",
    }
}

/// 年龄档严格升序权重（用于判定会话内切档是降龄直切还是升龄需家长验证）。
pub fn kids_age_tier_rank(tier: &str) -> u8 {
    match normalize_kids_age_tier(tier) {
        Some("0-6") => 0,
        Some("13+") => 2,
        _ => 1,
    }
}

/// 字段级合并儿童策略：以 `base` 为底（保留全局/档案 `allowed_collection_ids` 与黑名单等），
/// 叠加 `override_obj` 的非空字段及可选顶层 `explicit_age_tier`，并自动联动 `max_certification`。
pub fn merge_kids_policy(
    base: &serde_json::Value,
    override_obj: &serde_json::Value,
    explicit_age_tier: Option<&str>,
) -> serde_json::Value {
    let mut merged = default_kids_policy();
    if let (Some(mobj), Some(bobj)) = (merged.as_object_mut(), base.as_object()) {
        for (k, v) in bobj {
            // 保留默认 allowed_collection_ids，仅当 base 有值时覆盖
            if k == "allowed_collection_ids"
                && v.as_array().map(|a| a.is_empty()).unwrap_or(true)
            {
                continue;
            }
            mobj.insert(k.clone(), v.clone());
        }
    }

    let mut override_has_max_cert = false;
    let mut override_tier: Option<&'static str> = None;
    if let (Some(mobj), Some(oobj)) = (merged.as_object_mut(), override_obj.as_object()) {
        for (k, v) in oobj {
            if k == "age_tier" {
                if let Some(t) = v.as_str().and_then(normalize_kids_age_tier) {
                    mobj.insert("age_tier".into(), serde_json::json!(t));
                    override_tier = Some(t);
                }
                continue;
            }
            if k == "max_certification" {
                if let Some(mc) = v.as_str().map(str::trim).filter(|s| !s.is_empty()) {
                    mobj.insert("max_certification".into(), serde_json::json!(mc.to_ascii_uppercase()));
                    override_has_max_cert = true;
                }
                continue;
            }
            // 对白名单数组：空数组不抹除 base 已有配置，非空数组才覆盖
            if matches!(
                k.as_str(),
                "allowed_collection_ids" | "allowed_source_ids" | "blocked_canonical_keys" | "allowed_categories"
            ) && v.as_array().map(|a| a.is_empty()).unwrap_or(true)
            {
                continue;
            }
            mobj.insert(k.clone(), v.clone());
        }
    }

    if let Some(mobj) = merged.as_object_mut() {
        // 统一归一化现有 age_tier（如历史 3-6 -> 0-6）
        if let Some(cur) = mobj
            .get("age_tier")
            .and_then(serde_json::Value::as_str)
            .and_then(normalize_kids_age_tier)
        {
            mobj.insert("age_tier".into(), serde_json::json!(cur));
        }

        if let Some(exp_tier) = explicit_age_tier.and_then(normalize_kids_age_tier) {
            mobj.insert("age_tier".into(), serde_json::json!(exp_tier));
            if !override_has_max_cert {
                mobj.insert(
                    "max_certification".into(),
                    serde_json::json!(kids_age_tier_max_cert(exp_tier)),
                );
            }
        } else if let Some(ot) = override_tier {
            if !override_has_max_cert {
                mobj.insert(
                    "max_certification".into(),
                    serde_json::json!(kids_age_tier_max_cert(ot)),
                );
            }
        }
    }
    merged
}

fn effective_kids_max_cert(policy: &serde_json::Value) -> String {
    if let Some(mc) = policy
        .get("max_certification")
        .and_then(serde_json::Value::as_str)
        .map(|s| s.trim().to_ascii_uppercase())
        .filter(|s| !s.is_empty())
    {
        return mc;
    }
    let tier = policy
        .get("age_tier")
        .and_then(serde_json::Value::as_str)
        .unwrap_or("7-12");
    kids_age_tier_max_cert(tier).to_string()
}

/// 多国适龄分级白名单（美/日/韩/英/德/澳/新/俄/加）。
pub fn kids_allowed_certifications(policy: &serde_json::Value) -> Vec<String> {
    let mut certs: Vec<&str> = vec![
        "G", "TV-Y", "TV-G", "ALL", "U", "0", "0+", "SG-G", "RU-0+", "DE-0", "FSK 0", "AL", "TP", "L",
    ];
    let mc = effective_kids_max_cert(policy);
    if mc == "PG" || mc == "PG-13" {
        certs.extend_from_slice(&[
            "PG", "TV-Y7", "TV-Y7-FV", "TV-PG", "7", "7+", "6", "6+", "RU-6+", "CA-C8", "C8",
            "8+", "10", "FSK 6",
        ]);
    }
    if mc == "PG-13" {
        certs.extend_from_slice(&[
            "PG-13", "TV-14", "PG12", "12", "12+", "12A", "FSK 12", "13+", "14+", "CA-14A",
        ]);
    }
    certs.into_iter().map(ToOwned::to_owned).collect()
}

pub fn kids_allowed_collection_uuids(policy: &serde_json::Value) -> Vec<Uuid> {
    policy
        .get("allowed_collection_ids")
        .and_then(serde_json::Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(serde_json::Value::as_str)
                .filter_map(|s| Uuid::parse_str(s.trim().trim_start_matches("col_")).ok())
                .collect()
        })
        .unwrap_or_default()
}

pub fn kids_allowed_source_uuids(policy: &serde_json::Value) -> Vec<Uuid> {
    policy
        .get("allowed_source_ids")
        .and_then(serde_json::Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(serde_json::Value::as_str)
                .filter_map(|s| Uuid::parse_str(s.trim()).ok())
                .collect()
        })
        .unwrap_or_default()
}

/// 统一儿童策略 SQL 过滤器（供 Web REST `/api/v1/*` 与 `/regular/emby/*` 共用，确保两端 1:1 强隔离）。
/// 假设主表别名为 `w`。实现多国分级白名单 + 未知分级 Fail-Closed（仅放行「儿童片」与家长精选片单）+ 源白名单 + 单片黑名单。
pub fn push_kids_work_filter(
    qb: &mut sqlx::QueryBuilder<'_, sqlx::Postgres>,
    policy: &serde_json::Value,
) {
    // 1. 永远硬排除午夜/AV 与成人/恐怖/惊悚/犯罪题材
    qb.push(
        " AND COALESCE(w.classification_state, 'normal') NOT IN ('midnight', 'av') \
          AND COALESCE(w.primary_category, '') NOT IN ('午夜剧场', 'AV') \
          AND NOT (COALESCE(w.genres, '[]'::jsonb) ?| ARRAY['恐怖','惊悚','情色','犯罪','Horror','Thriller','Adult','Erotic','Crime'])",
    );

    // 2. 明确单片黑名单（最高优先级，支持 tmdb:{type}:{id} 与 work_id UUID）
    let blocked: Vec<String> = policy
        .get("blocked_canonical_keys")
        .and_then(serde_json::Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(serde_json::Value::as_str)
                .map(|s| s.trim().to_ascii_lowercase())
                .filter(|s| !s.is_empty())
                .collect()
        })
        .unwrap_or_default();
    if !blocked.is_empty() {
        qb.push(" AND lower(w.work_id::text) <> ALL(")
            .push_bind(blocked.clone())
            .push(") AND ('tmdb:' || lower(COALESCE(w.media_type,'movie')) || ':' || lower(COALESCE(w.tmdb_id,''))) <> ALL(")
            .push_bind(blocked)
            .push(")");
    }

    // 3. 可选安全来源白名单（allowed_source_ids 非空时生效）
    let allowed_srcs = kids_allowed_source_uuids(policy);
    if !allowed_srcs.is_empty() {
        qb.push(
            " AND EXISTS (SELECT 1 FROM resource_versions rv WHERE rv.work_id = w.work_id AND rv.source_id = ANY(",
        )
        .push_bind(allowed_srcs)
        .push("))");
    }

    // 4. 多国适龄分级 + 未知分级 Fail-Closed 门控（兼容 certification 与 official_rating）
    //    放行条件（三选一）：
    //    ① primary_category = '儿童片'（且非明显成人分级）
    //    ② 命中家长精选片单白名单 allowed_collection_ids
    //    ③ 具备明确适龄分级（在多国白名单内）且属于动画/家庭/少儿/自然科普/音乐向内容
    let allowed_certs = kids_allowed_certifications(policy);
    let allowed_cols = kids_allowed_collection_uuids(policy);
    qb.push(
        " AND ( \
            (COALESCE(w.primary_category, '') = '儿童片' \
             AND UPPER(BTRIM(COALESCE(NULLIF(w.meta_json->>'certification',''), NULLIF(w.meta_json->>'official_rating',''), ''))) \
                 NOT IN ('R','NC-17','TV-MA','III','18+','R18','X','MA15+','CAT III')) \
            OR ( \
              UPPER(BTRIM(COALESCE(NULLIF(w.meta_json->>'certification',''), NULLIF(w.meta_json->>'official_rating',''), ''))) = ANY(",
    )
    .push_bind(allowed_certs)
    .push(
        ") AND (COALESCE(w.primary_category, '') IN ('儿童片','动画电影','国漫','日漫','欧美动漫','纪录片','演唱会') \
                OR COALESCE(w.genres, '[]'::jsonb) ?| ARRAY['儿童','动画','家庭','纪录片','音乐','Animation','Family','Kids','Documentary','Music']) \
            )",
    );
    if !allowed_cols.is_empty() {
        qb.push(
            " OR EXISTS (SELECT 1 FROM collection_items ci WHERE ci.work_id = w.work_id AND ci.collection_id = ANY(",
        )
        .push_bind(allowed_cols)
        .push("))");
    }
    qb.push(")");
}

/// 按儿童模式 7 大云端分类 key 追加 SQL 过滤（主表别名为 `w`，需在 `push_kids_work_filter` 基础上叠加）。
pub fn push_kids_category_filter(
    qb: &mut sqlx::QueryBuilder<'_, sqlx::Postgres>,
    kids_cat: &str,
    policy: &serde_json::Value,
) {
    let key = kids_category_meta(kids_cat).map(|(k, _, _)| k).unwrap_or(kids_cat.trim());
    match key {
        "kids_movies" => {
            qb.push(
                " AND w.media_type = 'movie' \
                  AND (COALESCE(w.primary_category, '') = '动画电影' \
                       OR COALESCE(w.genres, '[]'::jsonb) ?| ARRAY['动画','家庭','Animation','Family'])",
            );
        }
        "kids_series" => {
            qb.push(
                " AND (COALESCE(w.primary_category, '') = '儿童片' \
                       OR (w.media_type = 'tv' \
                           AND (COALESCE(w.primary_category, '') IN ('国漫','日漫','欧美动漫') \
                                OR COALESCE(w.genres, '[]'::jsonb) ?| ARRAY['儿童','动画','家庭','Kids','Family','Animation'])))",
            );
        }
        "kids_english" => {
            qb.push(
                " AND (lower(COALESCE(w.meta_json->>'original_language','')) = 'en' \
                       OR COALESCE(w.origin_country, '[]'::jsonb) ?| ARRAY['US','GB','UK','AU','CA','NZ','IE'] \
                       OR w.canonical_title ~* '(英语|英文|双语|启蒙|english|bbc|peppa|佩奇|汪汪队)')",
            );
        }
        "kids_nature" => {
            qb.push(
                " AND (COALESCE(w.primary_category, '') = '纪录片' \
                       OR COALESCE(w.genres, '[]'::jsonb) ?| ARRAY['纪录片','自然','科普','Documentary'])",
            );
        }
        "kids_songs" => {
            qb.push(
                " AND (COALESCE(w.primary_category, '') = '演唱会' \
                       OR COALESCE(w.genres, '[]'::jsonb) ?| ARRAY['音乐','歌舞','儿歌','Music'] \
                       OR w.canonical_title ~* '(儿歌|音乐|童谣|早教|绘本|律动)')",
            );
        }
        "kids_cn_classics" => {
            qb.push(
                " AND COALESCE(w.origin_country, '[]'::jsonb) ?| ARRAY['CN','HK','TW'] \
                  AND (COALESCE(w.primary_category, '') IN ('国漫','动画电影','儿童片') \
                       OR COALESCE(w.genres, '[]'::jsonb) ?| ARRAY['动画','儿童','Animation','Kids'])",
            );
        }
        "kids_collections" => {
            let allowed_cols = kids_allowed_collection_uuids(policy);
            if allowed_cols.is_empty() {
                qb.push(" AND FALSE");
            } else {
                qb.push(
                    " AND EXISTS (SELECT 1 FROM collection_items ci WHERE ci.work_id = w.work_id AND ci.collection_id = ANY(",
                )
                .push_bind(allowed_cols)
                .push("))");
            }
        }
        _ => {}
    }
}

/// 儿童模式静态二级子菜单定义（方案 A：4 个高体量/高区分度大类按需展开，专题保持一级直达）。
pub fn kids_subcategories_for(kids_cat: &str) -> &'static [(&'static str, &'static str)] {
    let key = kids_category_meta(kids_cat).map(|(k, _, _)| k).unwrap_or(kids_cat.trim());
    match key {
        "kids_movies" => &[
            ("western", "欧美动画"),
            ("jp", "日本动画"),
            ("cn", "国产动画"),
            ("other", "其他地区"),
        ],
        "kids_series" => &[
            ("early", "低幼启蒙"),
            ("adventure", "成长冒险"),
            ("cn", "国产少儿"),
        ],
        "kids_nature" => &[
            ("series", "自然纪录剧集"),
            ("movie", "自然纪录电影"),
        ],
        "kids_cn_classics" => &[
            ("retro", "上美怀旧经典"),
            ("movie", "国漫电影"),
            ("series", "国漫剧集"),
        ],
        _ => &[],
    }
}

/// 按儿童模式二级子分类 key 追加 SQL 过滤（主表别名为 `w`，需在 `push_kids_work_filter` + `push_kids_category_filter` 基础上叠加）。
/// 同一大类下各静态二级子项互斥完备；`kids_collections` 支持动态白名单片单 `col_<uuid>`。
pub fn push_kids_subcategory_filter(
    qb: &mut sqlx::QueryBuilder<'_, sqlx::Postgres>,
    kids_cat: &str,
    kids_sub: &str,
    policy: &serde_json::Value,
) {
    let cat_key = kids_category_meta(kids_cat).map(|(k, _, _)| k).unwrap_or(kids_cat.trim());
    let sub = kids_sub.trim();
    if sub.is_empty() {
        return;
    }

    // 动态片单二级子项（家长精选片单多片单场景：col_<uuid>）
    if cat_key == "kids_collections" || sub.starts_with("col_") {
        let allowed_cols = kids_allowed_collection_uuids(policy);
        if let Ok(target_cid) = Uuid::parse_str(sub.trim_start_matches("col_")) {
            if allowed_cols.contains(&target_cid) {
                qb.push(
                    " AND EXISTS (SELECT 1 FROM collection_items ci WHERE ci.work_id = w.work_id AND ci.collection_id = ",
                )
                .push_bind(target_cid)
                .push(")");
                return;
            }
        }
        qb.push(" AND FALSE");
        return;
    }

    match (cat_key, sub) {
        // 1. 动画电影：按地区互斥拆分
        ("kids_movies", "western") => {
            qb.push(
                " AND COALESCE(w.origin_country, '[]'::jsonb) ?| \
                  ARRAY['US','GB','UK','FR','CA','AU','IE','DE','ES','IT','BE','NL','DK','SE','NO','NZ','CH','AT','PL','CZ','FI']",
            );
        }
        ("kids_movies", "jp") => {
            qb.push(
                " AND COALESCE(w.origin_country, '[]'::jsonb) ?| ARRAY['JP'] \
                  AND NOT (COALESCE(w.origin_country, '[]'::jsonb) ?| \
                  ARRAY['US','GB','UK','FR','CA','AU','IE','DE','ES','IT','BE','NL','DK','SE','NO','NZ','CH','AT','PL','CZ','FI'])",
            );
        }
        ("kids_movies", "cn") => {
            qb.push(
                " AND COALESCE(w.origin_country, '[]'::jsonb) ?| ARRAY['CN','HK','TW'] \
                  AND NOT (COALESCE(w.origin_country, '[]'::jsonb) ?| \
                  ARRAY['US','GB','UK','FR','CA','AU','IE','DE','ES','IT','BE','NL','DK','SE','NO','NZ','CH','AT','PL','CZ','FI','JP'])",
            );
        }
        ("kids_movies", "other") => {
            qb.push(
                " AND NOT (COALESCE(w.origin_country, '[]'::jsonb) ?| \
                  ARRAY['US','GB','UK','FR','CA','AU','IE','DE','ES','IT','BE','NL','DK','SE','NO','NZ','CH','AT','PL','CZ','FI','JP','CN','HK','TW'])",
            );
        }

        // 2. 少儿剧集：国产 / 低幼启蒙(0-6岁) / 成长冒险(7-12岁) 互斥拆分
        ("kids_series", "cn") => {
            qb.push(" AND COALESCE(w.origin_country, '[]'::jsonb) ?| ARRAY['CN','HK','TW']");
        }
        ("kids_series", "early") => {
            qb.push(
                " AND NOT (COALESCE(w.origin_country, '[]'::jsonb) ?| ARRAY['CN','HK','TW']) \
                  AND (UPPER(BTRIM(COALESCE(NULLIF(w.meta_json->>'certification',''), NULLIF(w.meta_json->>'official_rating',''), ''))) \
                       IN ('TV-Y','TV-G','G','U','ALL','0','0+','SG-G','RU-0+','DE-0','FSK 0') \
                       OR w.canonical_title ~* '(佩奇|peppa|布鲁伊|bluey|汪汪队|海底小纵队|数字积木|字母积木|神奇校车|朵拉|小羊肖恩)')",
            );
        }
        ("kids_series", "adventure") => {
            qb.push(
                " AND NOT (COALESCE(w.origin_country, '[]'::jsonb) ?| ARRAY['CN','HK','TW']) \
                  AND NOT (UPPER(BTRIM(COALESCE(NULLIF(w.meta_json->>'certification',''), NULLIF(w.meta_json->>'official_rating',''), ''))) \
                       IN ('TV-Y','TV-G','G','U','ALL','0','0+','SG-G','RU-0+','DE-0','FSK 0') \
                       OR w.canonical_title ~* '(佩奇|peppa|布鲁伊|bluey|汪汪队|海底小纵队|数字积木|字母积木|神奇校车|朵拉|小羊肖恩)')",
            );
        }

        // 3. 自然与科普：系列剧集 / 纪录电影
        ("kids_nature", "series") => {
            qb.push(" AND lower(w.media_type) <> 'movie'");
        }
        ("kids_nature", "movie") => {
            qb.push(" AND lower(w.media_type) = 'movie'");
        }

        // 4. 经典国漫：上美怀旧经典(≤1999) / 国漫电影 / 国漫剧集
        ("kids_cn_classics", "retro") => {
            qb.push(" AND COALESCE(w.year, 9999) <= 1999");
        }
        ("kids_cn_classics", "movie") => {
            qb.push(" AND COALESCE(w.year, 9999) > 1999 AND lower(w.media_type) = 'movie'");
        }
        ("kids_cn_classics", "series") => {
            qb.push(" AND COALESCE(w.year, 9999) > 1999 AND lower(w.media_type) <> 'movie'");
        }

        _ => {}
    }
}

/// 内存态单作品儿童策略检查（用于详情页、播放票据与 Sync Delta 过滤；对齐多国分级与未知分级 Fail-Closed）。
pub fn work_allowed_for_kids(
    primary_category: &str,
    classification_state: &str,
    genres: &serde_json::Value,
    meta_json: &serde_json::Value,
    work_id: Uuid,
    media_type: &str,
    tmdb_id: &str,
    policy: &serde_json::Value,
) -> bool {
    if matches!(classification_state, "midnight" | "av")
        || matches!(primary_category, "午夜剧场" | "AV")
    {
        return false;
    }

    let wid_s = work_id.to_string().to_ascii_lowercase();
    let ckey = format!("tmdb:{}:{}", media_type.to_ascii_lowercase(), tmdb_id.trim().to_ascii_lowercase());
    if let Some(arr) = policy.get("blocked_canonical_keys").and_then(serde_json::Value::as_array) {
        for v in arr {
            if let Some(b) = v.as_str().map(|s| s.trim().to_ascii_lowercase()) {
                if !b.is_empty() && (b == wid_s || b == ckey) {
                    return false;
                }
            }
        }
    }

    let genre_list: Vec<String> = genres
        .as_array()
        .map(|a| {
            a.iter()
                .filter_map(serde_json::Value::as_str)
                .map(ToOwned::to_owned)
                .collect()
        })
        .unwrap_or_default();
    if genre_list.iter().any(|g| {
        matches!(
            g.as_str(),
            "恐怖" | "惊悚" | "情色" | "犯罪" | "Horror" | "Thriller" | "Adult" | "Erotic" | "Crime"
        )
    }) {
        return false;
    }

    let cert = meta_json
        .get("certification")
        .and_then(serde_json::Value::as_str)
        .filter(|s| !s.trim().is_empty())
        .or_else(|| meta_json.get("official_rating").and_then(serde_json::Value::as_str))
        .unwrap_or("")
        .trim()
        .to_ascii_uppercase();
    if matches!(
        cert.as_str(),
        "R" | "NC-17" | "TV-MA" | "III" | "18+" | "R18" | "X" | "MA15+" | "CAT III"
    ) {
        return false;
    }

    // 未知分级 Fail-Closed：仅「儿童片」直通，其余必须命中多国适龄分级白名单
    if primary_category == "儿童片" {
        return true;
    }
    let allowed_certs = kids_allowed_certifications(policy);
    if cert.is_empty() || !allowed_certs.iter().any(|c| c == &cert) {
        return false;
    }

    matches!(
        primary_category,
        "儿童片" | "动画电影" | "国漫" | "日漫" | "欧美动漫" | "纪录片" | "演唱会"
    ) || genre_list.iter().any(|g| {
        matches!(
            g.as_str(),
            "儿童" | "动画" | "家庭" | "纪录片" | "音乐" | "Animation" | "Family" | "Kids" | "Documentary" | "Music"
        )
    })
}

/// 异步 DB 增强版儿童策略检查：在 `work_allowed_for_kids` 基础上同步校验 `allowed_collection_ids` 白名单，
/// 确保家长精选片单中的作品可正常打开详情页与播放（仍对午夜/AV/黑名单/成人题材/成人分级 Fail-Closed）。
pub async fn work_allowed_for_kids_db(
    pool: &sqlx::PgPool,
    primary_category: &str,
    classification_state: &str,
    genres: &serde_json::Value,
    meta_json: &serde_json::Value,
    work_id: Uuid,
    media_type: &str,
    tmdb_id: &str,
    policy: &serde_json::Value,
) -> bool {
    if work_allowed_for_kids(
        primary_category,
        classification_state,
        genres,
        meta_json,
        work_id,
        media_type,
        tmdb_id,
        policy,
    ) {
        return true;
    }
    if matches!(classification_state, "midnight" | "av")
        || matches!(primary_category, "午夜剧场" | "AV")
    {
        return false;
    }
    let wid_s = work_id.to_string().to_ascii_lowercase();
    let ckey = format!(
        "tmdb:{}:{}",
        media_type.to_ascii_lowercase(),
        tmdb_id.trim().to_ascii_lowercase()
    );
    if let Some(arr) = policy
        .get("blocked_canonical_keys")
        .and_then(serde_json::Value::as_array)
    {
        for v in arr {
            if let Some(b) = v.as_str().map(|s| s.trim().to_ascii_lowercase()) {
                if !b.is_empty() && (b == wid_s || b == ckey) {
                    return false;
                }
            }
        }
    }
    let has_forbidden_genre = genres
        .as_array()
        .map(|a| {
            a.iter().filter_map(serde_json::Value::as_str).any(|g| {
                matches!(
                    g,
                    "恐怖"
                        | "惊悚"
                        | "情色"
                        | "犯罪"
                        | "Horror"
                        | "Thriller"
                        | "Adult"
                        | "Erotic"
                        | "Crime"
                )
            })
        })
        .unwrap_or(false);
    if has_forbidden_genre {
        return false;
    }
    let cert = meta_json
        .get("certification")
        .and_then(serde_json::Value::as_str)
        .filter(|s| !s.trim().is_empty())
        .or_else(|| meta_json.get("official_rating").and_then(serde_json::Value::as_str))
        .unwrap_or("")
        .trim()
        .to_ascii_uppercase();
    if matches!(
        cert.as_str(),
        "R" | "NC-17" | "TV-MA" | "III" | "18+" | "R18" | "X" | "MA15+" | "CAT III"
    ) {
        return false;
    }

    let allowed_cols = kids_allowed_collection_uuids(policy);
    if allowed_cols.is_empty() {
        return false;
    }
    sqlx::query_scalar::<_, bool>(
        "SELECT EXISTS(SELECT 1 FROM collection_items WHERE work_id = $1 AND collection_id = ANY($2))",
    )
    .bind(work_id)
    .bind(&allowed_cols)
    .fetch_one(pool)
    .await
    .unwrap_or(false)
}

#[cfg(test)]
mod kids_tests {
    use super::*;

    #[test]
    fn kids_user_is_hard_locked_to_regular_space_only() {
        let kids = AuthUser {
            user_id: Uuid::new_v4(),
            username: "baobei".into(),
            display_name: "宝贝".into(),
            role: "user".into(),
            allowed_spaces: vec!["regular".into(), "midnight".into(), "av".into()],
            token_kind: "web".into(),
            mode_scope: None,
            is_kids: true,
            kids_policy: default_kids_policy(),
            kids_mode_source: Some("account".into()),
            active_kids_profile_id: None,
            session_token_hash: None,
        };
        assert!(!kids.is_admin());
        assert!(kids.can_access_space("regular"));
        assert!(!kids.can_access_space("midnight"));
        assert!(!kids.can_access_space("av"));
    }

    #[test]
    fn kids_work_filter_blocks_adult_horror_and_explicit_blocklist() {
        let mut pol = default_kids_policy();
        pol["blocked_canonical_keys"] = serde_json::json!(["tmdb:movie:999"]);
        assert!(work_allowed_for_kids(
            "动画电影",
            "normal",
            &serde_json::json!(["动画", "家庭"]),
            &serde_json::json!({"certification": "PG"}),
            Uuid::new_v4(),
            "movie",
            "123",
            &pol
        ));
        assert!(!work_allowed_for_kids(
            "动画电影",
            "normal",
            &serde_json::json!(["动画"]),
            &serde_json::json!({"certification": "PG"}),
            Uuid::new_v4(),
            "movie",
            "999",
            &pol
        ));
        assert!(!work_allowed_for_kids(
            "欧美电影",
            "normal",
            &serde_json::json!(["恐怖"]),
            &serde_json::json!({"certification": "R"}),
            Uuid::new_v4(),
            "movie",
            "555",
            &pol
        ));
        assert!(!work_allowed_for_kids(
            "午夜剧场",
            "midnight",
            &serde_json::json!(["剧情"]),
            &serde_json::json!({}),
            Uuid::new_v4(),
            "movie",
            "777",
            &pol
        ));
        // 未知分级 Fail-Closed：非「儿童片」无分级默认拦截，「儿童片」与多国 official_rating 放行
        assert!(!work_allowed_for_kids(
            "动画电影",
            "normal",
            &serde_json::json!(["动画"]),
            &serde_json::json!({}),
            Uuid::new_v4(),
            "movie",
            "888",
            &pol
        ));
        assert!(work_allowed_for_kids(
            "儿童片",
            "normal",
            &serde_json::json!(["动画"]),
            &serde_json::json!({}),
            Uuid::new_v4(),
            "tv",
            "889",
            &pol
        ));
        assert!(work_allowed_for_kids(
            "动画电影",
            "normal",
            &serde_json::json!(["动画"]),
            &serde_json::json!({"official_rating": "TV-Y7"}),
            Uuid::new_v4(),
            "tv",
            "890",
            &pol
        ));
    }

    #[test]
    fn merge_kids_policy_preserves_collections_and_syncs_age_tier_cert() {
        let base = serde_json::json!({
            "age_tier": "7-12",
            "max_certification": "PG",
            "allowed_collection_ids": ["e46eca88-7ba8-4aba-9ed6-7d9b2ae9cca8"],
            "blocked_canonical_keys": ["tmdb:movie:999"]
        });
        let merged_06 = merge_kids_policy(&base, &serde_json::json!({}), Some("3-6"));
        assert_eq!(merged_06["age_tier"], "0-6");
        assert_eq!(merged_06["max_certification"], "G");
        assert_eq!(
            merged_06["allowed_collection_ids"],
            serde_json::json!(["e46eca88-7ba8-4aba-9ed6-7d9b2ae9cca8"])
        );
        assert_eq!(
            merged_06["blocked_canonical_keys"],
            serde_json::json!(["tmdb:movie:999"])
        );

        let merged_13 = merge_kids_policy(&base, &serde_json::json!({"age_tier": "13+"}), None);
        assert_eq!(merged_13["age_tier"], "13+");
        assert_eq!(merged_13["max_certification"], "PG-13");
        assert!(kids_age_tier_rank("0-6") < kids_age_tier_rank("7-12"));
        assert!(kids_age_tier_rank("7-12") < kids_age_tier_rank("13+"));
    }
}
