use std::path::{Path, PathBuf};
use std::sync::OnceLock;
use std::time::{Duration, Instant};

use axum::body::Bytes;
use axum::extract::{Path as AxumPath, State};
use axum::http::{header, HeaderMap, StatusCode, Uri};
use axum::response::{IntoResponse, Response};
use axum::{Extension, Json};
use dashmap::DashMap;
use serde_json::{json, Value};
use sqlx::{PgPool, QueryBuilder};
use tracing::debug;
use uuid::Uuid;
use vl_core::cover_art::{
    adapt_av_aspect, render_collection_cover_styled, resize_thumb_jpeg, try_atomic_write,
};
use vl_core::vault::decrypt_value;
use vl_core::{AppConfig, SpaceScope, VlError, VlResult};
use vl_db::repo::app_state::get_state;

use crate::auth::require_emby_auth;
use crate::helpers::{
    av_cat_name, av_category_aliases, av_grp, cat_from_id, category_top_group,
    load_av_virtual_series_index, load_work_by_id_in_space, md5_hex, parse_uuid_hex,
    push_space_filter, query_param_ci, require_space, top_group_from_id, work_image_tag,
    EmbyWorkRow, AV_EP_PREFIX, AV_GRP_PREFIX, AV_SER_PREFIX, AV_SSEA_PREFIX, AV_VSER_FOLD_CATS,
    AV_VSER_IGNORE, CAL_ROOT_ID, CAT_PREFIX, COL_PREFIX, COL_ROOT_ID, EP_PREFIX, FAV_ROOT_ID,
    FINE_VIEWS, FINE_VIEW_PREFIX, HISTORY_ID, MID_REGION_PREFIX, MID_TIER_PREFIX, MINE_ROOT_ID,
    PENDING_ID, RATING_ID, REWATCH_ID, SEASON_PREFIX, SUB_ROOT_ID, SUB_TODAY_ID, TOP_GROUP_PREFIX,
    TRACK_ROOT_ID, TV_ENT_ROOT_ID, USER_SMART_PREFIX, WATCHING_ID, WATCHLIST_ID,
};
use crate::{EmbyState, RequestSpace};

const CACHE_CONTROL_IMAGE: &str = "private, max-age=86400";
const MAX_UPLOAD_BYTES: usize = 28 * 1024 * 1024;
const MAX_REMOTE_IMAGE_BYTES: usize = 12 * 1024 * 1024;
const MISS_TTL: Duration = Duration::from_secs(600);

static MISS_CACHE: OnceLock<DashMap<String, Instant>> = OnceLock::new();
static FETCH_HTTP: OnceLock<reqwest::Client> = OnceLock::new();

fn miss_cache() -> &'static DashMap<String, Instant> {
    MISS_CACHE.get_or_init(DashMap::new)
}

fn fetch_http() -> &'static reqwest::Client {
    FETCH_HTTP.get_or_init(|| {
        reqwest::Client::builder()
            .timeout(Duration::from_secs(10))
            .connect_timeout(Duration::from_secs(5))
            .redirect(reqwest::redirect::Policy::limited(4))
            .build()
            .unwrap_or_else(|_| reqwest::Client::new())
    })
}

/// 与 Python 基线 `router.py::_monogram_bytes` 保持一致的 8 色渐变色板。
const MONOGRAM_PALETTE: &[(u8, u8, u8)] = &[
    (38, 52, 96),
    (92, 42, 72),
    (24, 84, 88),
    (110, 72, 28),
    (54, 44, 110),
    (128, 48, 48),
    (30, 96, 64),
    (70, 60, 44),
];

/// `GET /Items/{item_id}/Images` & `/emby/Items/{item_id}/Images`
pub async fn list_item_images(
    State(st): State<EmbyState>,
    AxumPath(item_id): AxumPath<String>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<Json<Value>> {
    let scope = require_space(space)?;
    let _user = require_emby_auth(&st, &headers, uri.query(), Some(scope)).await?;
    let mut out = Vec::new();
    if let Some(wid) = parse_uuid_hex(&item_id) {
        if let Some(w) = load_work_by_id_in_space(&st.pool, scope, wid, true).await? {
            let tag = work_image_tag(&w);
            out.push(json!({ "ImageType": "Primary", "ImageIndex": 0, "ImageTag": tag }));
            out.push(json!({ "ImageType": "Backdrop", "ImageIndex": 0, "ImageTag": format!("{tag}_bd") }));
            out.push(json!({ "ImageType": "Thumb", "ImageIndex": 0, "ImageTag": format!("{tag}_tb") }));
            return Ok(Json(Value::Array(out)));
        }
    }
    let tag = md5_hex(item_id.as_bytes())[..12].to_string();
    out.push(json!({ "ImageType": "Primary", "ImageIndex": 0, "ImageTag": tag }));
    out.push(json!({ "ImageType": "Backdrop", "ImageIndex": 0, "ImageTag": tag }));
    Ok(Json(Value::Array(out)))
}

/// `GET /Items/{item_id}/Images/{image_type}/{index}` & `/emby/...`
pub async fn get_item_image_indexed(
    st: State<EmbyState>,
    AxumPath((item_id, image_type, _index)): AxumPath<(String, String, u32)>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<Response> {
    get_item_image(st, AxumPath((item_id, image_type)), headers, uri, space).await
}

/// `GET /Items/{item_id}/Images/{image_type}` & `/emby/...`
///
/// 空间隔离铁律：
/// - `Av` 严禁读取扁平根目录 `/data/posters/`，仅允许读 `/data/posters/av/`；
/// - `Regular` / `Midnight` 优先读本空间目录，未命中且**校验作品确属当前空间后**兼容只读旧版扁平缓存（对齐 Python `poster_cache.py`）；
/// - 媒体库 / Emby Views / 片单等非 UUID 条目自动读取自定义封面或原生合图并落盘缓存，告别红底「暂无封面」。
pub async fn get_item_image(
    State(st): State<EmbyState>,
    AxumPath((item_id, image_type)): AxumPath<(String, String)>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<Response> {
    let scope = require_space(space)?;
    let kind = sanitize_key(&image_type).to_ascii_lowercase();
    let level_q = query_param_ci(uri.query(), "level").unwrap_or_default();
    let level = sanitize_key(&level_q).to_ascii_lowercase();
    let aspect = query_param_ci(uri.query(), "aspect").unwrap_or_default();
    let ratio = query_param_ci(uri.query(), "ratio").unwrap_or_default();
    let tag_q = query_param_ci(uri.query(), "tag").unwrap_or_default();
    let width_hint: Option<u32> = query_param_ci(uri.query(), "w")
        .or_else(|| query_param_ci(uri.query(), "maxWidth"))
        .and_then(|s| s.trim().parse::<u32>().ok())
        .filter(|&w| (120..=1920).contains(&w));
    let adapted_code = parse_aspect_code(&aspect, &ratio, &tag_q);

    let poster_root = &st.cfg.poster_dir;
    let dir: PathBuf = scope.poster_dir(poster_root);
    let safe_id = sanitize_key(&item_id);
    let clean_id = item_id.strip_prefix(AV_EP_PREFIX).unwrap_or(&item_id);
    let parsed_wid = parse_uuid_hex(clean_id);

    // 1. 自定义上传封面优先（空间隔离 custom + 兼容旧 custom_covers/{mode,shared}）
    let eff_level = if level.is_empty() {
        if cover_is_secondary(&item_id, &level_q, &tag_q) {
            "secondary"
        } else {
            "primary"
        }
    } else {
        level.as_str()
    };
    if let Some((bytes, ct)) =
        find_custom_cover(poster_root, &dir, scope, &safe_id, parsed_wid, &kind, eff_level).await
    {
        return Ok(serve_image_maybe_resized(bytes, ct, width_hint, &headers).await);
    }

    // 2. Logo/Banner 无缓存时严格对齐 router.py 返回 404，绝不拿海报或占位图冒充
    if matches!(kind.as_str(), "logo" | "banner") {
        debug!(
            item_id = %item_id,
            image_type = %kind,
            space = %scope.as_str(),
            "Logo/Banner 离线缓存未命中，返回 404"
        );
        return Err(VlError::NotFound("离线海报缓存未命中".into()));
    }

    // 3. 作品 UUID（含 avep_ AV 虚拟分集）
    if let Some(wid) = parsed_wid {
        let eff_code = if matches!(scope, SpaceScope::Av) && (kind == "primary" || kind == "thumb")
        {
            adapted_code.or_else(|| {
                if item_id.starts_with(AV_EP_PREFIX) {
                    Some("avl169")
                } else {
                    None
                }
            })
        } else {
            None
        };

        // 3a. 优先读当前空间隔离目录（零 DB 命中）
        // 关键修复：若请求指定了 AV 适配画幅（eff_code = avl169/avl32/avp23），
        // 仅在命中对应适配画幅缓存文件时直接返回；未命中必须落入 3b 执行高斯模糊无损合成，
        // 绝不把未适配原图直接透出导致前端硬裁切！
        if let Some(code) = eff_code {
            if let Some((bytes, ct)) =
                read_work_adapted_in_dir(&dir, wid, code, width_hint).await
            {
                return Ok(serve_image_maybe_resized(bytes, ct, width_hint, &headers).await);
            }
        } else if let Some((bytes, ct)) =
            read_work_in_dir(&dir, wid, &kind, None, width_hint, false).await
        {
            return Ok(serve_image_maybe_resized(bytes, ct, width_hint, &headers).await);
        }

        // 3b. AV 请求适配画幅且盘上已有原图（或同目录 backdrop/其他变体）：原生高斯模糊无损合成并落盘
        if matches!(scope, SpaceScope::Av) {
            if let Some(code) = eff_code {
                if let Some((raw, _)) = read_work_in_dir(&dir, wid, "primary", None, None, true).await {
                    let code_s = code.to_string();
                    if let Ok(Some(adapted)) =
                        tokio::task::spawn_blocking(move || adapt_av_aspect(&raw, &code_s)).await
                    {
                        let save_path = dir.join(format!("{}_primary_{code}.jpg", wid));
                        try_atomic_write(&save_path, &adapted).await;
                        return Ok(
                            serve_image_maybe_resized(adapted, "image/jpeg", width_hint, &headers)
                                .await,
                        );
                    }
                }
            }
        }

        // 3c. 未命中本空间目录：必须先校验作品确属当前空间（红线 1 严防跨空间串图/泄露）
        let work_opt = load_work_by_id_in_space(&st.pool, scope, wid, true).await?;
        let Some(w) = work_opt else {
            return Err(VlError::NotFound("离线海报缓存未命中".into()));
        };

        // 3d. 仅 Regular / Midnight 兼容读取历史扁平缓存 `/data/posters/{wid|hex}_*`（11,940 张存量）
        //     优先匹配严格同类型（避免 regular/_backdrop 抢先遮蔽扁平库真实竖版 _primary）
        //     AV 空间严禁读取扁平目录！
        if !matches!(scope, SpaceScope::Av) {
            if let Some((bytes, ct)) =
                read_work_in_dir(poster_root, wid, &kind, None, width_hint, false).await
            {
                return Ok(serve_image_maybe_resized(bytes, ct, width_hint, &headers).await);
            }
        }
        // 3d-fallback. 两处均无严格同类型时，才允许回退跨类型图（如仅有 _backdrop 的旧条目）
        if let Some((bytes, ct)) =
            read_work_in_dir(&dir, wid, &kind, None, width_hint, true).await
        {
            return Ok(serve_image_maybe_resized(bytes, ct, width_hint, &headers).await);
        }
        if !matches!(scope, SpaceScope::Av) {
            if let Some((bytes, ct)) =
                read_work_in_dir(poster_root, wid, &kind, None, width_hint, true).await
            {
                return Ok(serve_image_maybe_resized(bytes, ct, width_hint, &headers).await);
            }
        }

        // 3e. 磁盘彻底未命中：受限按需向对应空间上游补图并原子落盘（带 10 分钟负缓存防雪崩）
        if let Some((raw, ct)) =
            fetch_and_cache_work_poster(&st.pool, &st.cfg, scope, &w, &kind).await
        {
            if matches!(scope, SpaceScope::Av) {
                if let Some(code) = eff_code {
                    let code_s = code.to_string();
                    let raw_c = raw.clone();
                    if let Ok(Some(adapted)) =
                        tokio::task::spawn_blocking(move || adapt_av_aspect(&raw_c, &code_s)).await
                    {
                        let save_path = dir.join(format!("{}_primary_{code}.jpg", wid));
                        try_atomic_write(&save_path, &adapted).await;
                        return Ok(
                            serve_image_maybe_resized(adapted, "image/jpeg", width_hint, &headers)
                                .await,
                        );
                    }
                }
            }
            return Ok(serve_image_maybe_resized(raw, ct, width_hint, &headers).await);
        }

        // 3f. 上游也无图：返回轻量 SVG 占位防破图
        let wide = kind == "backdrop"
            || kind == "thumb"
            || matches!(eff_code, Some("avl169" | "avl32"))
            || item_id.starts_with(AV_EP_PREFIX);
        let label = if w.canonical_title.trim().is_empty() {
            "未命名"
        } else {
            w.canonical_title.trim()
        };
        let svg = render_placeholder_svg(label, wide);
        return Ok(serve_image_bytes(
            svg.into_bytes(),
            "image/svg+xml; charset=utf-8",
            &headers,
        ));
    }

    // 4. 剧集季封面 (`s_{wid_hex}_{season_num}`) -> `seasons/` -> 回退主作品海报
    if let Some(rest) = item_id.strip_prefix(SEASON_PREFIX) {
        if let Some((wid_s, snum)) = rest.rsplit_once('_') {
            if let Some(wid) = parse_uuid_hex(wid_s) {
                if load_work_by_id_in_space(&st.pool, scope, wid, true)
                    .await?
                    .is_some()
                {
                    let seasons_dir = poster_root.join("seasons");
                    for cand in [
                        seasons_dir.join(format!("{}_{snum}.jpg", wid.simple())),
                        seasons_dir.join(format!("{}_{snum}.jpg", wid)),
                        seasons_dir.join(format!("{}_{snum}.webp", wid.simple())),
                    ] {
                        if let Ok(b) = tokio::fs::read(&cand).await {
                            if !b.is_empty() {
                                return Ok(
                                    serve_image_maybe_resized(b, ext_to_ct(&cand), width_hint, &headers)
                                        .await,
                                );
                            }
                        }
                    }
                    if let Some((b, ct)) =
                        read_work_poster_verified(poster_root, scope, wid, "primary", None, width_hint)
                            .await
                    {
                        return Ok(serve_image_maybe_resized(b, ct, width_hint, &headers).await);
                    }
                }
            }
        }
    }

    // 5. 剧集分集剧照 (`ep_{ep_uuid_hex}`) -> `stills/` -> 回退父作品 Backdrop/Primary
    if let Some(ep_hex) = item_id.strip_prefix(EP_PREFIX) {
        if let Some(eid) = parse_uuid_hex(ep_hex) {
            let parent_wid: Option<(Uuid,)> =
                sqlx::query_as("SELECT work_id FROM episodes WHERE episode_id = $1")
                    .bind(eid)
                    .fetch_optional(&st.pool)
                    .await
                    .unwrap_or(None);
            if let Some((wid,)) = parent_wid {
                if load_work_by_id_in_space(&st.pool, scope, wid, true)
                    .await?
                    .is_some()
                {
                    let stills_dir = poster_root.join("stills");
                    for cand in [
                        stills_dir.join(format!("{}.jpg", eid.simple())),
                        stills_dir.join(format!("{}.jpg", eid)),
                        stills_dir.join(format!("{}.webp", eid.simple())),
                    ] {
                        if let Ok(b) = tokio::fs::read(&cand).await {
                            if !b.is_empty() {
                                return Ok(
                                    serve_image_maybe_resized(b, ext_to_ct(&cand), width_hint, &headers)
                                        .await,
                                );
                            }
                        }
                    }
                    let fb_kind = if kind == "primary" { "backdrop" } else { &kind };
                    if let Some((b, ct)) =
                        read_work_poster_verified(poster_root, scope, wid, fb_kind, None, width_hint)
                            .await
                    {
                        return Ok(serve_image_maybe_resized(b, ct, width_hint, &headers).await);
                    }
                }
            }
        }
    }

    // 6. AV 虚拟剧集 (`avser_{shash}` / `avssea_{shash}`) -> 取系列代表作真实海报
    if matches!(scope, SpaceScope::Av)
        && (item_id.starts_with(AV_SER_PREFIX) || item_id.starts_with(AV_SSEA_PREFIX))
    {
        let shash = item_id
            .strip_prefix(AV_SER_PREFIX)
            .or_else(|| item_id.strip_prefix(AV_SSEA_PREFIX))
            .unwrap_or("");
        let (by_hash, _) = load_av_virtual_series_index(&st.pool).await;
        if let Some(entry) = by_hash.get(shash) {
            for w in &entry.works {
                if let Some((b, ct)) =
                    read_work_in_dir(&dir, w.work_id, &kind, adapted_code, width_hint, true).await
                {
                    return Ok(serve_image_maybe_resized(b, ct, width_hint, &headers).await);
                }
            }
        }
    }

    // 7. 媒体库 / 智能视图 / 片单等非 UUID 合成封面（16:9 横版一级 / 2:3 竖版二级）
    if kind == "primary" || kind == "backdrop" || kind == "thumb" {
        let wide = if kind == "backdrop" || kind == "thumb" {
            true
        } else {
            !cover_is_secondary(&item_id, &level_q, &tag_q)
        };
        if let Some(jpeg) =
            get_or_render_view_cover(&st.pool, &st.cfg, scope, &item_id, wide).await
        {
            return Ok(serve_image_maybe_resized(jpeg, "image/jpeg", width_hint, &headers).await);
        }

        let fallback_label = if item_id.starts_with(AV_SER_PREFIX)
            || item_id.starts_with(AV_SSEA_PREFIX)
        {
            "系列"
        } else {
            "媒体库"
        };
        let svg = render_placeholder_svg(fallback_label, wide);
        return Ok(serve_image_bytes(
            svg.into_bytes(),
            "image/svg+xml; charset=utf-8",
            &headers,
        ));
    }

    Err(VlError::NotFound("离线海报缓存未命中".into()))
}

/// `POST /Items/{item_id}/Images/{image_type}` & `/emby/...`
pub async fn upload_item_image(
    State(st): State<EmbyState>,
    AxumPath((item_id, image_type)): AxumPath<(String, String)>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
    raw: Bytes,
) -> VlResult<Response> {
    let scope = require_space(space)?;
    let _user = require_emby_auth(&st, &headers, uri.query(), Some(scope)).await?;
    let kind = image_type.to_ascii_lowercase();
    if !matches!(
        kind.as_str(),
        "primary" | "backdrop" | "thumb" | "logo" | "banner" | "art"
    ) {
        return Err(VlError::BadRequest("unsupported image type".into()));
    }
    if raw.len() > MAX_UPLOAD_BYTES {
        return Ok((StatusCode::PAYLOAD_TOO_LARGE, "image too large").into_response());
    }
    let data = if looks_like_image(&raw) {
        raw.to_vec()
    } else {
        decode_base64_loose(&raw).map_err(|_| VlError::BadRequest("invalid base64 image".into()))?
    };
    if !looks_like_image(&data) {
        return Err(VlError::BadRequest("invalid image bytes".into()));
    }

    let level = sanitize_key(
        &query_param_ci(uri.query(), "level").unwrap_or_else(|| "primary".into()),
    )
    .to_ascii_lowercase();
    let ext = image_ext(&data);
    let safe_id = sanitize_key(&item_id);
    let custom_dir = scope.poster_dir(&st.cfg.poster_dir).join("custom");
    tokio::fs::create_dir_all(&custom_dir)
        .await
        .map_err(|e| VlError::Internal(format!("创建自定义封面目录失败: {e}")))?;
    let target = custom_dir.join(format!("{safe_id}_{kind}_{level}.{ext}"));
    tokio::fs::write(&target, &data)
        .await
        .map_err(|e| VlError::Internal(format!("写入自定义封面失败: {e}")))?;
    let tag = md5_hex(&data)[..20].to_string();
    Ok((
        StatusCode::NO_CONTENT,
        [(header::ETAG, format!("\"{tag}\""))],
    )
        .into_response())
}

/// `DELETE /Items/{item_id}/Images/{image_type}` & `POST .../Delete` (+ `/emby/...`)
pub async fn delete_item_image(
    State(st): State<EmbyState>,
    AxumPath((item_id, image_type)): AxumPath<(String, String)>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<StatusCode> {
    let scope = require_space(space)?;
    let _user = require_emby_auth(&st, &headers, uri.query(), Some(scope)).await?;
    let kind = sanitize_key(&image_type).to_ascii_lowercase();
    let level = sanitize_key(
        &query_param_ci(uri.query(), "level").unwrap_or_else(|| "primary".into()),
    )
    .to_ascii_lowercase();
    let safe_id = sanitize_key(&item_id);
    let custom_dir = scope.poster_dir(&st.cfg.poster_dir).join("custom");
    for ext in ["jpg", "png", "webp", "gif"] {
        let p = custom_dir.join(format!("{safe_id}_{kind}_{level}.{ext}"));
        let _ = tokio::fs::remove_file(p).await;
    }
    Ok(StatusCode::NO_CONTENT)
}

// =============================================================================
// 磁盘海报读取 & 空间隔离兜底
// =============================================================================

async fn find_custom_cover(
    poster_root: &Path,
    space_dir: &Path,
    scope: SpaceScope,
    safe_id: &str,
    parsed_wid: Option<Uuid>,
    kind: &str,
    level: &str,
) -> Option<(Vec<u8>, &'static str)> {
    let custom_dir = space_dir.join("custom");
    let legacy_mode_dir = match scope {
        SpaceScope::Regular => "living_room",
        SpaceScope::Midnight => "midnight_only",
        SpaceScope::Av => "av_only",
    };
    let legacy_dirs: Vec<PathBuf> = if matches!(scope, SpaceScope::Av) {
        vec![poster_root.join("custom_covers").join(legacy_mode_dir)]
    } else {
        vec![
            poster_root.join("custom_covers").join(legacy_mode_dir),
            poster_root.join("custom_covers").join("shared"),
        ]
    };

    let mut candidates: Vec<PathBuf> = Vec::with_capacity(32);
    for ext in ["jpg", "png", "webp", "gif"] {
        candidates.push(custom_dir.join(format!("{safe_id}_{kind}_{level}.{ext}")));
        candidates.push(custom_dir.join(format!("{safe_id}_{kind}.{ext}")));
        for ld in &legacy_dirs {
            candidates.push(ld.join(format!("{safe_id}__{level}.{ext}")));
            candidates.push(ld.join(format!("{safe_id}_{level}.{ext}")));
            candidates.push(ld.join(format!("{safe_id}.{ext}")));
        }
    }
    if let Some(wid) = parsed_wid {
        let wid_s = wid.to_string();
        let hex_s = wid.simple().to_string();
        for ext in ["jpg", "png", "webp", "gif"] {
            candidates.push(custom_dir.join(format!("{wid_s}_{kind}.{ext}")));
            candidates.push(custom_dir.join(format!("{hex_s}_{kind}.{ext}")));
        }
    }
    for p in candidates {
        if let Ok(bytes) = tokio::fs::read(&p).await {
            if !bytes.is_empty() {
                return Some((bytes, ext_to_ct(&p)));
            }
        }
    }
    None
}

async fn read_work_adapted_in_dir(
    dir: &Path,
    wid: Uuid,
    code: &str,
    width_hint: Option<u32>,
) -> Option<(Vec<u8>, &'static str)> {
    let wid_s = wid.to_string();
    let hex_s = wid.simple().to_string();
    let mut candidates: Vec<PathBuf> = Vec::with_capacity(6);
    if let Some(w) = width_hint {
        candidates.push(dir.join(format!("{wid_s}_primary_{code}_w{w}.jpg")));
        candidates.push(dir.join(format!("{hex_s}_primary_{code}_w{w}.jpg")));
    }
    candidates.push(dir.join(format!("{wid_s}_primary_{code}.jpg")));
    candidates.push(dir.join(format!("{hex_s}_primary_{code}.jpg")));
    for p in candidates {
        if let Ok(bytes) = tokio::fs::read(&p).await {
            if !bytes.is_empty() && looks_like_image(&bytes) {
                return Some((bytes, ext_to_ct(&p)));
            }
        }
    }
    None
}

async fn read_work_in_dir(
    dir: &Path,
    wid: Uuid,
    kind: &str,
    adapted_code: Option<&str>,
    width_hint: Option<u32>,
    allow_fallback: bool,
) -> Option<(Vec<u8>, &'static str)> {
    let wid_s = wid.to_string();
    let hex_s = wid.simple().to_string();
    let mut candidates: Vec<PathBuf> = Vec::with_capacity(44);

    // 1. AV 适配画幅图优先（含预生成缩略图）
    if let Some(code) = adapted_code {
        if let Some(w) = width_hint {
            candidates.push(dir.join(format!("{wid_s}_primary_{code}_w{w}.jpg")));
            candidates.push(dir.join(format!("{hex_s}_primary_{code}_w{w}.jpg")));
        }
        candidates.push(dir.join(format!("{wid_s}_primary_{code}.jpg")));
        candidates.push(dir.join(format!("{hex_s}_primary_{code}.jpg")));
    }

    // 2. 指定宽度预生成缩略图优先
    if let Some(w) = width_hint {
        candidates.push(dir.join(format!("{wid_s}_{kind}_w{w}.jpg")));
        candidates.push(dir.join(format!("{hex_s}_{kind}_w{w}.jpg")));
    }

    // 3. 标准原图
    for ext in ["jpg", "webp", "png"] {
        candidates.push(dir.join(format!("{wid_s}_{kind}.{ext}")));
        candidates.push(dir.join(format!("{hex_s}_{kind}.{ext}")));
    }
    // Python poster_cache.py：thumb 与 backdrop 同源
    if kind == "thumb" {
        if let Some(w) = width_hint {
            candidates.push(dir.join(format!("{wid_s}_backdrop_w{w}.jpg")));
            candidates.push(dir.join(format!("{hex_s}_backdrop_w{w}.jpg")));
        }
        for ext in ["jpg", "webp", "png"] {
            candidates.push(dir.join(format!("{wid_s}_backdrop.{ext}")));
            candidates.push(dir.join(format!("{hex_s}_backdrop.{ext}")));
        }
    }
    for ext in ["jpg", "webp", "png"] {
        candidates.push(dir.join(format!("{wid_s}.{ext}")));
        candidates.push(dir.join(format!("{hex_s}.{ext}")));
    }
    if allow_fallback {
        if kind != "primary" {
            if let Some(w) = width_hint {
                candidates.push(dir.join(format!("{wid_s}_primary_w{w}.jpg")));
                candidates.push(dir.join(format!("{hex_s}_primary_w{w}.jpg")));
            }
            for ext in ["jpg", "webp", "png"] {
                candidates.push(dir.join(format!("{wid_s}_primary.{ext}")));
                candidates.push(dir.join(format!("{hex_s}_primary.{ext}")));
            }
        } else if adapted_code.is_none() {
            // primary 缺失时复用同作品已落盘的 backdrop / 适配变体（如历史仅存了 _backdrop.jpg 或 _primary_avl169.jpg）
            for ext in ["jpg", "webp", "png"] {
                candidates.push(dir.join(format!("{wid_s}_backdrop.{ext}")));
                candidates.push(dir.join(format!("{hex_s}_backdrop.{ext}")));
            }
            for code in ["avl169", "avl32", "avp23"] {
                candidates.push(dir.join(format!("{wid_s}_primary_{code}.jpg")));
                candidates.push(dir.join(format!("{hex_s}_primary_{code}.jpg")));
            }
        }
    }

    for p in candidates {
        if let Ok(bytes) = tokio::fs::read(&p).await {
            if !bytes.is_empty() && looks_like_image(&bytes) {
                return Some((bytes, ext_to_ct(&p)));
            }
        }
    }
    None
}

/// 在已确认作品归属 `scope` 的前提下读取磁盘海报（Regular/Midnight 允许只读回退扁平目录；AV 严禁）。
async fn read_work_poster_verified(
    poster_root: &Path,
    scope: SpaceScope,
    wid: Uuid,
    kind: &str,
    adapted_code: Option<&str>,
    width_hint: Option<u32>,
) -> Option<(Vec<u8>, &'static str)> {
    let dir = scope.poster_dir(poster_root);
    if let Some(hit) = read_work_in_dir(&dir, wid, kind, adapted_code, width_hint, false).await {
        return Some(hit);
    }
    if !matches!(scope, SpaceScope::Av) {
        if let Some(hit) = read_work_in_dir(poster_root, wid, kind, None, width_hint, false).await {
            return Some(hit);
        }
    }
    if let Some(hit) = read_work_in_dir(&dir, wid, kind, adapted_code, width_hint, true).await {
        return Some(hit);
    }
    if !matches!(scope, SpaceScope::Av) {
        if let Some(hit) = read_work_in_dir(poster_root, wid, kind, None, width_hint, true).await {
            return Some(hit);
        }
    }
    None
}

// =============================================================================
// 受限上游实时补图落盘（带 10 分钟负缓存防雪崩）
// =============================================================================

async fn fetch_and_cache_work_poster(
    pool: &PgPool,
    cfg: &AppConfig,
    scope: SpaceScope,
    w: &EmbyWorkRow,
    kind: &str,
) -> Option<(Vec<u8>, &'static str)> {
    let norm_kind = if kind == "backdrop" || kind == "thumb" {
        "backdrop"
    } else {
        "primary"
    };
    let miss_key = format!("{}:{}:{norm_kind}", scope.as_str(), w.work_id);
    if let Some(ts) = miss_cache().get(&miss_key) {
        if ts.elapsed() < MISS_TTL {
            return None;
        }
    }

    let fetched = if matches!(scope, SpaceScope::Av) {
        fetch_av_upstream_poster(pool, cfg, w, norm_kind).await
    } else {
        fetch_film_upstream_poster(pool, cfg, w, norm_kind).await
    };

    if let Some((bytes, ct)) = fetched {
        let save_path = scope
            .poster_dir(&cfg.poster_dir)
            .join(format!("{}_{norm_kind}.jpg", w.work_id));
        try_atomic_write(&save_path, &bytes).await;
        return Some((bytes, ct));
    }

    miss_cache().insert(miss_key, Instant::now());
    None
}

async fn download_image_url(
    url: &str,
    extra_header: Option<(&str, &str)>,
) -> Option<(Vec<u8>, &'static str)> {
    let mut req = fetch_http().get(url);
    if let Some((k, v)) = extra_header {
        req = req.header(k, v);
    }
    let resp = req.send().await.ok()?;
    if !resp.status().is_success() {
        return None;
    }
    if let Some(cl) = resp.content_length() {
        if cl as usize > MAX_REMOTE_IMAGE_BYTES {
            return None;
        }
    }
    let bytes = resp.bytes().await.ok()?;
    if bytes.len() < 400 || bytes.len() > MAX_REMOTE_IMAGE_BYTES || !looks_like_image(&bytes) {
        return None;
    }
    let ct = match image_ext(&bytes) {
        "png" => "image/png",
        "webp" => "image/webp",
        "gif" => "image/gif",
        _ => "image/jpeg",
    };
    Some((bytes.to_vec(), ct))
}

async fn fetch_emby_source_image(
    pool: &PgPool,
    cfg: &AppConfig,
    domain: &str,
    emby_item_id: &str,
    norm_kind: &str,
) -> Option<(Vec<u8>, &'static str)> {
    if emby_item_id.trim().is_empty() {
        return None;
    }
    let rows: Vec<(String, Value, String, String)> = sqlx::query_as(
        "SELECT base_url, config_json, COALESCE(default_sync_domain, 'film'), COALESCE(role, '') \
         FROM sources \
         WHERE kind IN ('emby', 'emby_provider') AND enabled = TRUE \
         ORDER BY CASE WHEN COALESCE(default_sync_domain, 'film') = $1 THEN 0 ELSE 1 END, \
                  CASE WHEN COALESCE(role, '') = 'owned_media' THEN 0 ELSE 1 END, \
                  CASE WHEN kind = 'emby' THEN 0 ELSE 1 END \
         LIMIT 6",
    )
    .bind(domain)
    .fetch_all(pool)
    .await
    .unwrap_or_default();

    let img_t = if norm_kind == "backdrop" {
        "Backdrop"
    } else {
        "Primary"
    };
    let max_w = if norm_kind == "backdrop" { 1920 } else { 900 };

    for (base_url, cjson, row_dom, _role) in rows {
        if domain == "av" && row_dom != "av" {
            continue;
        }
        if domain != "av" && row_dom == "av" {
            continue;
        }
        let raw_tok = cjson
            .get("access_token")
            .or_else(|| cjson.get("api_key"))
            .or_else(|| cjson.get("token"))
            .and_then(Value::as_str)
            .unwrap_or("");
        let mut token = decrypt_value(Some(&cfg.secret_dir), raw_tok);
        if token.trim().is_empty() && domain != "av" && !cfg.emby_new_apikey.trim().is_empty() {
            token = cfg.emby_new_apikey.trim().to_string();
        }
        if base_url.trim().is_empty() || token.trim().is_empty() {
            continue;
        }
        let url = format!(
            "{}/emby/Items/{}/Images/{}?maxWidth={}&quality=90",
            base_url.trim_end_matches('/'),
            emby_item_id.trim(),
            img_t,
            max_w
        );
        if let Some(hit) = download_image_url(&url, Some(("X-Emby-Token", token.trim()))).await {
            return Some(hit);
        }
    }
    None
}

async fn fetch_film_upstream_poster(
    pool: &PgPool,
    cfg: &AppConfig,
    w: &EmbyWorkRow,
    norm_kind: &str,
) -> Option<(Vec<u8>, &'static str)> {
    // 1. 优先通过已入库基本盘 Emby 拉图
    let eid_opt: Option<(Option<String>,)> =
        sqlx::query_as("SELECT emby_primary_item_id FROM works WHERE work_id = $1")
            .bind(w.work_id)
            .fetch_optional(pool)
            .await
            .unwrap_or(None);
    if let Some((Some(eid),)) = eid_opt {
        if let Some(hit) = fetch_emby_source_image(pool, cfg, "film", &eid, norm_kind).await {
            return Some(hit);
        }
    }
    // 2. TMDB 相对路径或完整 HTTPS URL
    let raw_path = if norm_kind == "backdrop" {
        if !w.backdrop_path.trim().is_empty() {
            w.backdrop_path.trim()
        } else {
            w.poster_path.trim()
        }
    } else {
        w.poster_path.trim()
    };
    if !raw_path.is_empty() {
        let url = if raw_path.starts_with("https://") {
            raw_path.to_string()
        } else if raw_path.starts_with("http://") {
            format!("https://{}", &raw_path["http://".len()..])
        } else if raw_path.starts_with('/') {
            let size = if norm_kind == "backdrop" {
                "original"
            } else {
                "w780"
            };
            format!("https://image.tmdb.org/t/p/{size}{raw_path}")
        } else {
            String::new()
        };
        if !url.is_empty() {
            if let Some(hit) = download_image_url(&url, None).await {
                return Some(hit);
            }
        }
    }
    None
}

async fn fetch_av_upstream_poster(
    pool: &PgPool,
    cfg: &AppConfig,
    w: &EmbyWorkRow,
    norm_kind: &str,
) -> Option<(Vec<u8>, &'static str)> {
    // 1. AV 独立 Emby 基本盘优先（私拍/网红等抽帧封面均在 AV Emby）
    let eid_opt: Option<(Option<String>,)> =
        sqlx::query_as("SELECT emby_primary_item_id FROM works WHERE work_id = $1")
            .bind(w.work_id)
            .fetch_optional(pool)
            .await
            .unwrap_or(None);
    if let Some((Some(eid),)) = eid_opt {
        if let Some(hit) = fetch_emby_source_image(pool, cfg, "av", &eid, norm_kind).await {
            return Some(hit);
        }
    }
    // 1b. 兜底读 meta_json.av_primary_item_id（部分 AV 作品主项 ID 存在 meta_json 中）
    if let Some(meta_eid) = w.meta_json.get("av_primary_item_id").and_then(|v| {
        v.as_str()
            .map(ToOwned::to_owned)
            .or_else(|| v.as_i64().map(|n| n.to_string()))
    }) {
        let trimmed = meta_eid.trim();
        if !trimmed.is_empty() {
            if let Some(hit) = fetch_emby_source_image(pool, cfg, "av", trimmed, norm_kind).await {
                return Some(hit);
            }
        }
    }
    // 2. 兜底查 resource_versions 里的 AV 源 emby_item_id（修复旧列名 external_item_id）
    let rv_eids: Vec<(String,)> = sqlx::query_as(
        "SELECT rv.emby_item_id FROM resource_versions rv \
         JOIN sources s ON s.source_id = rv.source_id \
         WHERE rv.work_id = $1 AND s.kind IN ('emby', 'emby_provider') AND s.enabled = TRUE \
           AND COALESCE(s.default_sync_domain, 'film') = 'av' \
           AND COALESCE(rv.emby_item_id, '') <> '' \
         ORDER BY CASE WHEN COALESCE(s.role, '') = 'owned_media' THEN 0 ELSE 1 END \
         LIMIT 3",
    )
    .bind(w.work_id)
    .fetch_all(pool)
    .await
    .unwrap_or_default();
    for (eid,) in rv_eids {
        if let Some(hit) = fetch_emby_source_image(pool, cfg, "av", &eid, norm_kind).await {
            return Some(hit);
        }
    }
    // 3. 兜底 AV 元数据远程封面 URL（仅 HTTPS）
    for key in ["cover_url", "poster_url", "thumb_url", "avdb_cover_url"] {
        if let Some(u) = w.meta_json.get(key).and_then(Value::as_str) {
            let trimmed = u.trim();
            if trimmed.starts_with("https://") {
                if let Some(hit) = download_image_url(trimmed, None).await {
                    return Some(hit);
                }
            }
        }
    }
    None
}

// =============================================================================
// 媒体库 / Emby Views / 片单原生合图封面渲染（对齐 cover_levels.py）
// =============================================================================

fn cover_is_secondary(item_id: &str, level_q: &str, tag_q: &str) -> bool {
    let lv = level_q.trim().to_ascii_lowercase();
    if matches!(lv.as_str(), "primary" | "1" | "lvl1" | "level1" | "wide" | "landscape") {
        return false;
    }
    if matches!(lv.as_str(), "secondary" | "2" | "lvl2" | "level2" | "poster" | "portrait") {
        return true;
    }
    let t = tag_q.trim();
    if t.starts_with("vl1-") {
        return false;
    }
    if t.starts_with("vl2-") {
        return true;
    }
    if matches!(
        item_id,
        TRACK_ROOT_ID | MINE_ROOT_ID | SUB_ROOT_ID | COL_ROOT_ID | TV_ENT_ROOT_ID
    ) {
        return false;
    }
    if item_id.starts_with(TOP_GROUP_PREFIX)
        || item_id.starts_with(AV_GRP_PREFIX)
        || item_id.starts_with(FINE_VIEW_PREFIX)
        || item_id.starts_with("kids_")
    {
        return false;
    }
    if let Some(rest) = item_id.strip_prefix(CAT_PREFIX) {
        if !rest.is_empty() && rest.chars().all(|c| c.is_ascii_digit()) {
            return false;
        }
    }
    true
}

struct CoverSpec {
    title: String,
    subtitle: String,
    count: Option<i64>,
    sample_wids: Vec<Uuid>,
}

async fn resolve_view_cover_spec(
    pool: &PgPool,
    scope: SpaceScope,
    item_id: &str,
) -> Option<CoverSpec> {
    // 0. 儿童模式 7 大云端分类 (`kids_movies` / `kids_series` / ...) —— 仅抽儿童适龄安全海报
    if let Some((kkey, kname, ksub)) = vl_db::models::kids_category_meta(item_id) {
        let kp = vl_db::repo::auth::load_default_kids_policy(pool).await;
        let mut cqb = QueryBuilder::new("SELECT count(*)::bigint FROM works w WHERE 1=1");
        push_space_filter(&mut cqb, SpaceScope::Regular);
        vl_db::models::push_kids_work_filter(&mut cqb, &kp);
        vl_db::models::push_kids_category_filter(&mut cqb, kkey, &kp);
        let (cnt,): (i64,) = cqb.build_query_as().fetch_one(pool).await.unwrap_or((0,));

        let mut sqb = QueryBuilder::new("SELECT w.work_id FROM works w WHERE 1=1");
        push_space_filter(&mut sqb, SpaceScope::Regular);
        vl_db::models::push_kids_work_filter(&mut sqb, &kp);
        vl_db::models::push_kids_category_filter(&mut sqb, kkey, &kp);
        sqb.push(" ORDER BY COALESCE(w.rating, 0) DESC, w.last_seen_at DESC LIMIT 12");
        let rows: Vec<(Uuid,)> = sqb.build_query_as().fetch_all(pool).await.unwrap_or_default();
        return Some(CoverSpec {
            title: kname.to_string(),
            subtitle: ksub.to_string(),
            count: (cnt > 0).then_some(cnt),
            sample_wids: rows.into_iter().map(|(id,)| id).collect(),
        });
    }

    // 1. 常规顶层大类 (`top_00`..`top_06`) —— 全量精确统计，不截断
    if let Some(group_name) = top_group_from_id(item_id) {
        let mut qb = QueryBuilder::new(
            "SELECT w.work_id, COALESCE(w.primary_category, ''), COALESCE(w.media_type, 'movie') \
             FROM works w WHERE 1=1",
        );
        push_space_filter(&mut qb, scope);
        qb.push(" ORDER BY COALESCE(w.rating, 0) DESC, w.last_seen_at DESC");
        let rows: Vec<(Uuid, String, String)> =
            qb.build_query_as().fetch_all(pool).await.unwrap_or_default();
        let mut matched = Vec::new();
        let mut count = 0i64;
        for (wid, cat, mt) in rows {
            if category_top_group(&cat, &mt) == group_name {
                count += 1;
                if matched.len() < 12 {
                    matched.push(wid);
                }
            }
        }
        return Some(CoverSpec {
            title: group_name.to_string(),
            subtitle: "智能媒体库".into(),
            count: (count > 0).then_some(count),
            sample_wids: matched,
        });
    }

    // 2. AV 一级大类 (`av_grp_00`..`av_grp_05`) —— 包含子类原名 + 全别名 + version_categories + 同系列折叠去重
    if let Some((grp_name, subs)) = av_grp(item_id) {
        let mut all_aliases: std::collections::HashSet<String> = std::collections::HashSet::new();
        for &sub in subs {
            if sub == "中文字幕" {
                continue;
            }
            all_aliases.insert(sub.to_string());
            for &a in av_category_aliases(sub) {
                all_aliases.insert(a.to_string());
            }
        }
        let rows: Vec<(Uuid, String, Value, Value, bool)> = sqlx::query_as(
            "SELECT w.work_id, COALESCE(am.primary_av_category, ''), \
                    COALESCE(am.version_categories, '[]'::jsonb), \
                    COALESCE(am.av_tags, '[]'::jsonb), \
                    COALESCE(w.category_locked, FALSE) \
             FROM works w \
             JOIN av_work_meta am ON am.work_id = w.work_id \
             WHERE COALESCE(w.classification_state, 'normal') = 'av' \
               AND w.merged_into_work_id IS NULL \
               AND COALESCE(w.review_status, 'confirmed') <> 'pending' \
               AND NOT EXISTS (SELECT 1 FROM tombstones t WHERE t.work_id = w.work_id AND t.active = TRUE) \
             ORDER BY COALESCE(w.rating, 0) DESC, w.first_seen_at DESC",
        )
        .fetch_all(pool)
        .await
        .unwrap_or_default();

        let mut seen_series: std::collections::HashSet<String> = std::collections::HashSet::new();
        let mut sample_wids: Vec<Uuid> = Vec::with_capacity(12);
        let mut cnt = 0i64;
        for (wid, pcat, vcats, atags, locked) in rows {
            let mut hit = all_aliases.contains(pcat.trim());
            if !hit && !locked {
                if let Some(arr) = vcats.as_array() {
                    hit = arr
                        .iter()
                        .filter_map(Value::as_str)
                        .any(|s| all_aliases.contains(s.trim()));
                }
            }
            if !hit {
                continue;
            }
            let mut sname = String::new();
            if AV_VSER_FOLD_CATS.contains(&pcat.trim()) {
                if let Some(arr) = atags.as_array() {
                    for t in arr.iter().filter_map(Value::as_str) {
                        if let Some(rest) = t.trim().strip_prefix("系列:").map(str::trim) {
                            if !rest.is_empty()
                                && !AV_VSER_IGNORE.contains(&rest)
                                && rest.chars().count() <= 24
                            {
                                sname = rest.to_string();
                                break;
                            }
                        }
                    }
                }
            }
            if !sname.is_empty() && !seen_series.insert(sname) {
                continue;
            }
            cnt += 1;
            if sample_wids.len() < 12 {
                sample_wids.push(wid);
            }
        }
        return Some(CoverSpec {
            title: grp_name.to_string(),
            subtitle: "AV 独立影院".into(),
            count: (cnt > 0).then_some(cnt),
            sample_wids,
        });
    }

    // 3. AV 二级分类 (`av_cat_00`..) —— 包含原名 + 全别名 + 精确部数
    if let Some(cname) = av_cat_name(item_id) {
        let mut aliases: Vec<String> = vec![cname.to_string()];
        for &a in av_category_aliases(cname) {
            if !aliases.iter().any(|x| x == a) {
                aliases.push(a.to_string());
            }
        }
        let rows: Vec<(Uuid,)> = sqlx::query_as(
            "SELECT w.work_id FROM works w \
             JOIN av_work_meta am ON am.work_id = w.work_id \
             WHERE COALESCE(w.classification_state, 'normal') = 'av' \
               AND w.merged_into_work_id IS NULL \
               AND COALESCE(w.review_status, 'confirmed') <> 'pending' \
               AND NOT EXISTS (SELECT 1 FROM tombstones t WHERE t.work_id = w.work_id AND t.active = TRUE) \
               AND am.primary_av_category = ANY($1) \
             ORDER BY COALESCE(w.rating, 0) DESC, w.first_seen_at DESC LIMIT 12",
        )
        .bind(&aliases)
        .fetch_all(pool)
        .await
        .unwrap_or_default();
        let (cnt,): (i64,) = sqlx::query_as(
            "SELECT count(*)::bigint FROM works w \
             JOIN av_work_meta am ON am.work_id = w.work_id \
             WHERE COALESCE(w.classification_state, 'normal') = 'av' \
               AND w.merged_into_work_id IS NULL \
               AND COALESCE(w.review_status, 'confirmed') <> 'pending' \
               AND NOT EXISTS (SELECT 1 FROM tombstones t WHERE t.work_id = w.work_id AND t.active = TRUE) \
               AND am.primary_av_category = ANY($1)",
        )
        .bind(&aliases)
        .fetch_one(pool)
        .await
        .unwrap_or((0,));
        return Some(CoverSpec {
            title: cname.to_string(),
            subtitle: "AV 分区".into(),
            count: (cnt > 0).then_some(cnt),
            sample_wids: rows.into_iter().map(|(id,)| id).collect(),
        });
    }

    // 4. 标准分类 (`cat_00`.. 含 午夜剧场)
    if let Some(cat_name) = cat_from_id(item_id) {
        let mut qb = QueryBuilder::new("SELECT w.work_id FROM works w WHERE w.primary_category = ");
        qb.push_bind(cat_name);
        push_space_filter(&mut qb, scope);
        qb.push(" ORDER BY COALESCE(w.rating, 0) DESC, w.last_seen_at DESC LIMIT 8");
        let rows: Vec<(Uuid,)> = qb.build_query_as().fetch_all(pool).await.unwrap_or_default();
        let mut cnt_qb = QueryBuilder::new("SELECT count(*)::bigint FROM works w WHERE w.primary_category = ");
        cnt_qb.push_bind(cat_name);
        push_space_filter(&mut cnt_qb, scope);
        let (cnt,): (i64,) = cnt_qb.build_query_as().fetch_one(pool).await.unwrap_or((0,));
        return Some(CoverSpec {
            title: cat_name.to_string(),
            subtitle: "智能媒体库".into(),
            count: (cnt > 0).then_some(cnt),
            sample_wids: rows.into_iter().map(|(id,)| id).collect(),
        });
    }

    // 5. 自定义片单 (`col_{hex}`)
    if let Some(hex_part) = item_id.strip_prefix(COL_PREFIX) {
        if let Some(cid) = parse_uuid_hex(hex_part) {
            if let Ok(Some((name,))) =
                sqlx::query_as::<_, (String,)>("SELECT name FROM collections WHERE collection_id = $1")
                    .bind(cid)
                    .fetch_optional(pool)
                    .await
            {
                let mut qb = QueryBuilder::new(
                    "SELECT w.work_id FROM collection_items ci JOIN works w ON w.work_id = ci.work_id WHERE ci.collection_id = ",
                );
                qb.push_bind(cid);
                push_space_filter(&mut qb, scope);
                qb.push(" ORDER BY ci.sort_order ASC, ci.created_at ASC LIMIT 8");
                let rows: Vec<(Uuid,)> = qb.build_query_as().fetch_all(pool).await.unwrap_or_default();
                let mut cqb = QueryBuilder::new(
                    "SELECT count(*)::bigint FROM collection_items ci JOIN works w ON w.work_id = ci.work_id WHERE ci.collection_id = ",
                );
                cqb.push_bind(cid);
                push_space_filter(&mut cqb, scope);
                let (cnt,): (i64,) = cqb.build_query_as().fetch_one(pool).await.unwrap_or((0,));
                return Some(CoverSpec {
                    title: name,
                    subtitle: "精选片单".into(),
                    count: (cnt > 0).then_some(cnt),
                    sample_wids: rows.into_iter().map(|(id,)| id).collect(),
                });
            }
        }
    }

    // 6. 午夜分级 / 地区 (`mid_tier_*` / `mid_region_*`)
    if let Some(tier) = item_id.strip_prefix(MID_TIER_PREFIX) {
        let label = match tier {
            "art" => "艺术情色",
            "category3" => "经典三级",
            _ => "午夜剧场",
        };
        let mut qb = QueryBuilder::new(
            "SELECT w.work_id FROM works w WHERE COALESCE(w.meta_json->>'midnight_tier', '') = ",
        );
        qb.push_bind(tier);
        push_space_filter(&mut qb, scope);
        qb.push(" ORDER BY COALESCE(w.rating, 0) DESC, w.last_seen_at DESC LIMIT 8");
        let rows: Vec<(Uuid,)> = qb.build_query_as().fetch_all(pool).await.unwrap_or_default();
        return Some(CoverSpec {
            title: label.into(),
            subtitle: "午夜剧场".into(),
            count: None,
            sample_wids: rows.into_iter().map(|(id,)| id).collect(),
        });
    }
    if let Some(reg) = item_id.strip_prefix(MID_REGION_PREFIX) {
        let mut qb = QueryBuilder::new("SELECT w.work_id FROM works w WHERE 1=1");
        push_space_filter(&mut qb, scope);
        qb.push(" ORDER BY COALESCE(w.rating, 0) DESC, w.last_seen_at DESC LIMIT 8");
        let rows: Vec<(Uuid,)> = qb.build_query_as().fetch_all(pool).await.unwrap_or_default();
        return Some(CoverSpec {
            title: format!("午夜 · {reg}"),
            subtitle: "午夜剧场".into(),
            count: None,
            sample_wids: rows.into_iter().map(|(id,)| id).collect(),
        });
    }

    // 7. 精细视图 (`fview_*`)
    if let Some(fk) = item_id.strip_prefix(FINE_VIEW_PREFIX) {
        if let Some(&(_, label, _)) = FINE_VIEWS.iter().find(|&&(k, _, _)| k == fk) {
            let mut qb = QueryBuilder::new("SELECT w.work_id FROM works w WHERE 1=1");
            push_space_filter(&mut qb, scope);
            qb.push(" ORDER BY COALESCE(w.rating, 0) DESC, w.last_seen_at DESC LIMIT 8");
            let rows: Vec<(Uuid,)> = qb.build_query_as().fetch_all(pool).await.unwrap_or_default();
            return Some(CoverSpec {
                title: label.into(),
                subtitle: "智能视图".into(),
                count: None,
                sample_wids: rows.into_iter().map(|(id,)| id).collect(),
            });
        }
    }

    // 8. 系统根库 / 追看 / 我的 / 订阅 / 百看不厌 / 评分中心 / 历史等内置视图
    let (title, subtitle, extra_where): (&str, &str, &str) = match item_id {
        TRACK_ROOT_ID => ("追看", "观看中 · 待观看", "AND (COALESCE(w.playback_position_ticks, 0) > 0 OR COALESCE(w.meta_json->>'watch_status', '') IN ('want','watching'))"),
        MINE_ROOT_ID => ("我的", "收藏 · 百看不厌 · 评分", "AND (w.is_favorite = TRUE OR COALESCE(w.personal_rating, 0) >= 8)"),
        WATCHING_ID => ("观看中", "继续播放", "AND COALESCE(w.playback_position_ticks, 0) > 0 AND w.is_played = FALSE"),
        WATCHLIST_ID => ("待观看", "想看清单", "AND COALESCE(w.meta_json->>'watch_status', '') = 'want'"),
        REWATCH_ID => ("百看不厌", "9 分以上 · 值得重刷", "AND (COALESCE(w.rewatch_worthy, FALSE) = TRUE OR COALESCE(w.personal_rating, 0) >= 9)"),
        RATING_ID => ("评分中心", "我的观影评分", "AND COALESCE(w.personal_rating, 0) > 0"),
        HISTORY_ID => ("观看历史", "最近看过", "AND w.is_played = TRUE"),
        FAV_ROOT_ID => ("我的收藏", "挚爱珍藏", "AND w.is_favorite = TRUE"),
        SUB_ROOT_ID => ("订阅中心", "追更与订阅", ""),
        SUB_TODAY_ID => ("今日更新", "最近入库", "AND w.asset_status = 'owned'"),
        CAL_ROOT_ID => ("播出日历", "近期排期", ""),
        COL_ROOT_ID => ("我的片单", "自建与智能片单", ""),
        TV_ENT_ROOT_ID => ("剧集与综艺", "精选剧集", "AND lower(w.media_type) = 'tv'"),
        PENDING_ID => ("待审核", "人工确认", ""),
        _ => {
            if item_id.starts_with(USER_SMART_PREFIX) {
                ("智能片单", "动态规则", "")
            } else {
                ("精选媒体库", "Virtual Library", "")
            }
        }
    };

    let mut qb = QueryBuilder::new("SELECT w.work_id FROM works w WHERE 1=1 ");
    if !extra_where.is_empty() {
        qb.push(extra_where);
    }
    push_space_filter(&mut qb, scope);
    qb.push(" ORDER BY w.last_seen_at DESC, COALESCE(w.rating, 0) DESC LIMIT 8");
    let mut rows: Vec<(Uuid,)> = qb.build_query_as().fetch_all(pool).await.unwrap_or_default();
    if rows.is_empty() && !extra_where.is_empty() {
        let mut fb = QueryBuilder::new("SELECT w.work_id FROM works w WHERE 1=1");
        push_space_filter(&mut fb, scope);
        fb.push(" ORDER BY COALESCE(w.rating, 0) DESC, w.last_seen_at DESC LIMIT 8");
        rows = fb.build_query_as().fetch_all(pool).await.unwrap_or_default();
    }
    Some(CoverSpec {
        title: title.to_string(),
        subtitle: subtitle.to_string(),
        count: None,
        sample_wids: rows.into_iter().map(|(id,)| id).collect(),
    })
}

async fn get_or_render_view_cover(
    pool: &PgPool,
    cfg: &AppConfig,
    scope: SpaceScope,
    item_id: &str,
    wide: bool,
) -> Option<Vec<u8>> {
    let mut spec = resolve_view_cover_spec(pool, scope, item_id).await?;
    // 联动主映射与子片单自定义改名：若 emby_views_settings.display_names 改过名，封面大字自动同步
    if let Ok(Some(views_val)) = get_state(pool, "emby_views_settings").await {
        let mode_key = match scope {
            SpaceScope::Av => "av_only",
            SpaceScope::Midnight => "midnight_only",
            SpaceScope::Regular => "living_room",
        };
        let dn = views_val
            .get("mode_mappings")
            .and_then(|m| m.get(mode_key))
            .and_then(|m| m.get("display_names"))
            .and_then(Value::as_object)
            .or_else(|| views_val.get("display_names").and_then(Value::as_object));
        if let Some(map) = dn {
            let custom = map
                .get(item_id)
                .or_else(|| map.get(&spec.title))
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty());
            if let Some(cname) = custom {
                spec.title = cname.to_string();
            }
        }
    }
    let style_key = if wide { "primary" } else { "secondary" };
    let style = get_state(pool, "cover_style_settings")
        .await
        .ok()
        .flatten()
        .and_then(|v| v.get(style_key).and_then(Value::as_str).map(ToOwned::to_owned))
        .filter(|s| matches!(s.as_str(), "arch" | "stack"))
        .unwrap_or_else(|| "arch".to_string());

    let sig_input = format!(
        "v2|{style}|{}|{}|{}|{}|{:?}|{}",
        scope.as_str(),
        item_id,
        if wide { "wide" } else { "poster" },
        spec.title,
        spec.count,
        spec.sample_wids
            .iter()
            .take(6)
            .map(|u| u.simple().to_string())
            .collect::<Vec<_>>()
            .join(",")
    );
    let sig = &md5_hex(sig_input.as_bytes())[..14];
    let orient = if wide { "wide" } else { "poster" };
    let safe_id = sanitize_key(item_id);
    let cache_path = cfg.poster_dir.join("covers").join(format!(
        "rs_v2_{style}_{orient}_{}_{safe_id}_{sig}.jpg",
        scope.as_str()
    ));

    if let Ok(cached) = tokio::fs::read(&cache_path).await {
        if !cached.is_empty() && looks_like_image(&cached) {
            return Some(cached);
        }
    }

    // 读取最多 6 张代表作品真实海报（严守空间隔离，供去重轮换和叠影三卡使用）
    let mut poster_blobs: Vec<Vec<u8>> = Vec::with_capacity(6);
    for wid in &spec.sample_wids {
        if poster_blobs.len() >= 6 {
            break;
        }
        if let Some((bytes, _)) =
            read_work_poster_verified(&cfg.poster_dir, scope, *wid, "primary", None, None).await
        {
            if looks_like_image(&bytes) {
                poster_blobs.push(bytes);
            }
        }
    }

    let title = spec.title;
    let smart_key = item_id.to_string();
    let subtitle = spec.subtitle;
    let count = spec.count;
    let style_c = style.clone();
    let font_dirs = vec![cfg.static_dir.clone()];
    let rendered = tokio::task::spawn_blocking(move || {
        render_collection_cover_styled(
            &title,
            &smart_key,
            &subtitle,
            count,
            &poster_blobs,
            wide,
            &style_c,
            &font_dirs,
        )
    })
    .await
    .ok()
    .flatten()?;

    try_atomic_write(&cache_path, &rendered).await;
    Some(rendered)
}

// =============================================================================
// 工具函数
// =============================================================================

async fn serve_image_maybe_resized(
    bytes: Vec<u8>,
    ct: &'static str,
    width_hint: Option<u32>,
    req_headers: &HeaderMap,
) -> Response {
    if let Some(w) = width_hint {
        if ct != "image/svg+xml; charset=utf-8" && bytes.len() > 45_000 {
            let raw = bytes.clone();
            if let Ok(Some(resized)) =
                tokio::task::spawn_blocking(move || resize_thumb_jpeg(&raw, w)).await
            {
                return serve_image_bytes(resized, "image/jpeg", req_headers);
            }
        }
    }
    serve_image_bytes(bytes, ct, req_headers)
}

fn parse_aspect_code(aspect: &str, ratio: &str, tag: &str) -> Option<&'static str> {
    let a = aspect.trim().to_ascii_lowercase();
    let r = ratio.trim();
    match a.as_str() {
        "avl169" => return Some("avl169"),
        "avl32" => return Some("avl32"),
        "avp23" => return Some("avp23"),
        "landscape" | "wide" => {
            return Some(if r == "3:2" { "avl32" } else { "avl169" });
        }
        "portrait" | "tall" => return Some("avp23"),
        _ => {}
    }
    let t = tag.trim().to_ascii_lowercase();
    for code in ["avl169", "avl32", "avp23"] {
        if t.contains(code) {
            return Some(code);
        }
    }
    None
}

fn xml_escape(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for ch in s.chars() {
        match ch {
            '&' => out.push_str("&amp;"),
            '<' => out.push_str("&lt;"),
            '>' => out.push_str("&gt;"),
            '"' => out.push_str("&quot;"),
            '\'' => out.push_str("&#39;"),
            _ => out.push(ch),
        }
    }
    out
}

fn monogram_glyph(label: &str) -> String {
    let trimmed = label.trim();
    let Some(first) = trimmed.chars().next() else {
        return "?".to_string();
    };
    let is_cjk = ('\u{4e00}'..='\u{9fff}').contains(&first);
    if is_cjk {
        return first.to_string();
    }
    let initials: String = trimmed
        .split_whitespace()
        .filter_map(|w| w.chars().next())
        .take(2)
        .map(|c| c.to_ascii_uppercase())
        .collect();
    if initials.is_empty() {
        first.to_ascii_uppercase().to_string()
    } else {
        initials
    }
}

/// 生成合法轻量 SVG 占位图（含简洁首字 + 胶片图标 + XML 转义标题，杜绝破图与 XSS）。
fn render_placeholder_svg(label: &str, wide: bool) -> String {
    let (w, h) = if wide { (960, 540) } else { (600, 900) };
    let seed_hex = md5_hex(if label.is_empty() { b"vl" } else { label.as_bytes() });
    let seed = usize::from_str_radix(&seed_hex[..6], 16).unwrap_or(0);
    let (r, g, b) = MONOGRAM_PALETTE[seed % MONOGRAM_PALETTE.len()];
    let glyph = xml_escape(&monogram_glyph(label));
    let sub_label: String = label.trim().chars().take(18).collect();
    let sub_escaped = xml_escape(&sub_label);

    let (cx, cy_glyph, cy_text, font_glyph, font_sub) = if wide {
        (480, 260, 355, 112, 28)
    } else {
        (300, 420, 560, 148, 30)
    };
    let icon_y = if wide { 112 } else { 230 };

    format!(
        "<svg xmlns=\"http://www.w3.org/2000/svg\" width=\"{w}\" height=\"{h}\" viewBox=\"0 0 {w} {h}\" role=\"img\" aria-label=\"{sub_escaped}\">\
<defs><linearGradient id=\"g\" x1=\"0\" y1=\"0\" x2=\"0\" y2=\"1\">\
<stop offset=\"0%\" stop-color=\"rgb({r},{g},{b})\"/>\
<stop offset=\"100%\" stop-color=\"rgb(12,15,24)\"/>\
</linearGradient></defs>\
<rect width=\"{w}\" height=\"{h}\" fill=\"url(#g)\"/>\
<g transform=\"translate({cx},{icon_y})\" opacity=\"0.28\" fill=\"none\" stroke=\"#f5f7fa\" stroke-width=\"3\" stroke-linecap=\"round\" stroke-linejoin=\"round\">\
<rect x=\"-28\" y=\"-20\" width=\"56\" height=\"40\" rx=\"6\"/>\
<line x1=\"-14\" y1=\"-20\" x2=\"-14\" y2=\"20\"/>\
<line x1=\"14\" y1=\"-20\" x2=\"14\" y2=\"20\"/>\
<line x1=\"-28\" y1=\"0\" x2=\"28\" y2=\"0\"/>\
</g>\
<text x=\"{cx}\" y=\"{cy_glyph}\" text-anchor=\"middle\" dominant-baseline=\"middle\" fill=\"#f5f7fa\" fill-opacity=\"0.92\" font-family=\"system-ui,-apple-system,PingFang SC,Noto Sans SC,sans-serif\" font-size=\"{font_glyph}\" font-weight=\"700\">{glyph}</text>\
<text x=\"{cx}\" y=\"{cy_text}\" text-anchor=\"middle\" fill=\"#e2e8f0\" fill-opacity=\"0.72\" font-family=\"system-ui,-apple-system,PingFang SC,Noto Sans SC,sans-serif\" font-size=\"{font_sub}\" font-weight=\"500\">{sub_escaped}</text>\
</svg>"
    )
}

fn serve_image_bytes(bytes: Vec<u8>, ct: &'static str, req_headers: &HeaderMap) -> Response {
    // SVG 占位图绝不允许浏览器强缓存，避免历史失败占位把真实封面锁死 24 小时
    if ct.starts_with("image/svg+xml") {
        return (
            StatusCode::OK,
            [
                (header::CONTENT_TYPE, ct),
                (header::CACHE_CONTROL, "no-store"),
            ],
            bytes,
        )
            .into_response();
    }
    let etag = md5_hex(&bytes)[..20].to_string();
    let quoted = format!("\"{etag}\"");
    if let Some(inm) = req_headers
        .get(header::IF_NONE_MATCH)
        .and_then(|v| v.to_str().ok())
    {
        let matched = inm.trim() == "*"
            || inm.split(',').any(|part| {
                let cleaned = part.trim().trim_start_matches("W/").trim_matches('"');
                cleaned == etag
            });
        if matched {
            return (
                StatusCode::NOT_MODIFIED,
                [
                    (header::CACHE_CONTROL, CACHE_CONTROL_IMAGE),
                    (header::ETAG, quoted.as_str()),
                ],
            )
                .into_response();
        }
    }
    (
        StatusCode::OK,
        [
            (header::CONTENT_TYPE, ct),
            (header::CACHE_CONTROL, CACHE_CONTROL_IMAGE),
            (header::ETAG, quoted.as_str()),
        ],
        bytes,
    )
        .into_response()
}

fn ext_to_ct(p: &Path) -> &'static str {
    match p.extension().and_then(|s| s.to_str()).unwrap_or("jpg") {
        "png" => "image/png",
        "webp" => "image/webp",
        "gif" => "image/gif",
        _ => "image/jpeg",
    }
}

fn sanitize_key(raw: &str) -> String {
    raw.chars()
        .filter(|c| c.is_ascii_alphanumeric() || *c == '_' || *c == '-')
        .collect()
}

fn looks_like_image(b: &[u8]) -> bool {
    (b.len() >= 3 && b[0] == 0xff && b[1] == 0xd8 && b[2] == 0xff)
        || (b.len() >= 8 && &b[..8] == b"\x89PNG\r\n\x1a\n")
        || (b.len() >= 6 && (&b[..6] == b"GIF87a" || &b[..6] == b"GIF89a"))
        || (b.len() >= 4 && &b[..4] == b"RIFF")
}

fn image_ext(b: &[u8]) -> &'static str {
    if b.starts_with(b"\x89PNG") {
        "png"
    } else if b.starts_with(b"GIF") {
        "gif"
    } else if b.starts_with(b"RIFF") {
        "webp"
    } else {
        "jpg"
    }
}

fn decode_base64_loose(input: &[u8]) -> Result<Vec<u8>, ()> {
    let mut out = Vec::with_capacity(input.len() * 3 / 4);
    let mut buf: u32 = 0;
    let mut bits: u8 = 0;
    for &b in input {
        let val = match b {
            b'A'..=b'Z' => b - b'A',
            b'a'..=b'z' => b - b'a' + 26,
            b'0'..=b'9' => b - b'0' + 52,
            b'+' | b'-' => 62,
            b'/' | b'_' => 63,
            b'=' | b'\r' | b'\n' | b' ' | b'\t' => continue,
            _ => return Err(()),
        };
        buf = (buf << 6) | (val as u32);
        bits += 6;
        if bits >= 8 {
            bits -= 8;
            out.push(((buf >> bits) & 0xff) as u8);
        }
    }
    Ok(out)
}
