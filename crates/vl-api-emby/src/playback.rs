use std::collections::{HashMap, HashSet};
use std::sync::{LazyLock, Mutex};

use axum::body::{Body, Bytes};
use axum::extract::{Path, State};
use axum::http::{header, HeaderMap, HeaderValue, Method, StatusCode, Uri};
use axum::response::{IntoResponse, Response};
use axum::{Extension, Json};
use chrono::{DateTime, Duration, Utc};
use dashmap::DashMap;
use serde_json::{json, Value};
use sqlx::FromRow;
use tracing::warn;
use uuid::Uuid;
use vl_connectors::build_stream_client;
use vl_core::security::{redact_query_secrets, validate_upstream_url};
use vl_core::{AppConfig, SpaceScope, VlError, VlResult};

use crate::auth::{ensure_ticket_allows_work, require_emby_auth, require_playback_auth};
use crate::helpers::{
    fmt_emby_dt_now, load_virtual_media_source_enabled, load_work_by_id_in_space, md5_hex,
    parse_uuid_hex, player_is_movie, query_param_ci, require_space, EmbyWorkRow, AV_EP_PREFIX,
    EP_PREFIX,
};
use crate::user_data::set_progress;
use crate::{EmbyState, RequestSpace};

const PROXY_TTL_SECS: i64 = 6 * 3600;
const PROXY_CLEANUP_SCAN_LIMIT: usize = 64;

#[derive(Clone)]
struct SessionEntry {
    seen: DateTime<Utc>,
    payload: Value,
}

#[derive(Clone, Debug)]
struct ProxyEntry {
    space: SpaceScope,
    work_id: Uuid,
    source_id: Uuid,
    source_name: String,
    emby_item_id: String,
    media_source_id: String,
    base_urls: Vec<String>,
    upstream_url: String,
    candidate_urls: Vec<String>,
    token: String,
    user_id: String,
    content_type: String,
    expires_at: DateTime<Utc>,
}

#[derive(Debug, Clone, FromRow)]
struct PlaybackResourceRow {
    resource_id: Uuid,
    source_id: Uuid,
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
    source_name: String,
    source_kind: String,
    source_base_url: String,
    source_secret_ref: String,
    source_config_json: Value,
    source_enabled: bool,
    source_playback_enabled: Option<bool>,
}

static SESSION_REGISTRY: LazyLock<Mutex<HashMap<String, SessionEntry>>> =
    LazyLock::new(|| Mutex::new(HashMap::new()));

static STREAM_PROXY_REGISTRY: LazyLock<DashMap<String, ProxyEntry>> =
    LazyLock::new(DashMap::new);

/// `GET /Sessions` & `/emby/Sessions`
pub async fn list_sessions(
    State(st): State<EmbyState>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<Json<Value>> {
    let scope = require_space(space)?;
    let _user = require_emby_auth(&st, &headers, uri.query(), Some(scope)).await?;
    let now = Utc::now();
    let mut reg = SESSION_REGISTRY.lock().unwrap_or_else(|e| e.into_inner());
    reg.retain(|_, v| (now - v.seen).num_seconds() <= 1800);
    let out: Vec<Value> = reg.values().map(|v| v.payload.clone()).collect();
    Ok(Json(Value::Array(out)))
}

/// `POST /Sessions/Playing`, `/Progress`, `/Stopped`, `/Ping` (+ `/emby/...`)
pub async fn session_playing(
    State(st): State<EmbyState>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
    body_bytes: Bytes,
) -> VlResult<StatusCode> {
    let scope = require_space(space)?;
    let (user, ticket) = require_playback_auth(&st, &headers, uri.query(), scope).await?;
    let body: Value = serde_json::from_slice(&body_bytes).unwrap_or_else(|_| json!({}));

    let path_low = uri.path().trim_end_matches('/').to_ascii_lowercase();
    let event = if path_low.ends_with("/progress") {
        "progress"
    } else if path_low.ends_with("/stopped") {
        "stopped"
    } else if path_low.ends_with("/ping") {
        "ping"
    } else {
        "start"
    };

    let item_id_raw = body
        .get("ItemId")
        .or_else(|| body.get("itemId"))
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim();
    let item_id = item_id_raw.strip_prefix(AV_EP_PREFIX).unwrap_or(item_id_raw);
    let pos = body
        .get("PositionTicks")
        .and_then(|v| v.as_i64().or_else(|| v.as_f64().map(|f| f as i64)))
        .unwrap_or(0)
        .max(0);
    let is_paused = body.get("IsPaused").and_then(|v| v.as_bool()).unwrap_or(false);
    let device_id = body
        .get("DeviceId")
        .and_then(|v| v.as_str())
        .or_else(|| headers.get("x-emby-device-id").and_then(|v| v.to_str().ok()))
        .unwrap_or("");
    let client = body
        .get("Client")
        .and_then(|v| v.as_str())
        .or_else(|| headers.get("x-emby-client").and_then(|v| v.to_str().ok()))
        .unwrap_or("Vidora");
    let device_name = body
        .get("DeviceName")
        .and_then(|v| v.as_str())
        .or_else(|| headers.get("x-emby-device-name").and_then(|v| v.to_str().ok()))
        .unwrap_or("");
    let sid = body
        .get("PlaySessionId")
        .or_else(|| body.get("SessionId"))
        .and_then(|v| v.as_str())
        .filter(|s| !s.is_empty())
        .map(ToOwned::to_owned)
        .unwrap_or_else(|| md5_hex(format!("{}|{device_id}|{client}", user.user_id).as_bytes()));

    // 受限票据必须绑定目标作品，且不写入全局会话表避免污染管理视图
    if let Some(ref claims) = ticket {
        if item_id.is_empty() || event == "ping" {
            return Ok(StatusCode::NO_CONTENT);
        }
        let (w, _ep, _rt) = resolve_work_for_playback(&st, scope, item_id).await?;
        ensure_ticket_allows_work(Some(claims), scope, w.work_id)?;
        if claims.user_id.is_some() {
            let _ = set_progress(&st, scope, &user, item_id, pos, None).await;
        }
        return Ok(StatusCode::NO_CONTENT);
    }

    let now = Utc::now();
    {
        let mut reg = SESSION_REGISTRY.lock().unwrap_or_else(|e| e.into_inner());
        reg.retain(|_, v| (now - v.seen).num_seconds() <= 1800);
        if event == "stopped" {
            reg.remove(&sid);
        } else {
            let payload = json!({
                "Id": sid,
                "UserId": user.user_id.simple().to_string(),
                "UserName": user.username,
                "Client": client,
                "DeviceName": device_name,
                "DeviceId": device_id,
                "LastActivityDate": fmt_emby_dt_now(now),
                "PlayState": {
                    "PositionTicks": pos,
                    "IsPaused": is_paused,
                    "IsMuted": false,
                    "RepeatMode": "RepeatNone",
                },
                "NowPlayingItem": if item_id.is_empty() { Value::Null } else { json!({ "Id": item_id }) },
            });
            reg.insert(sid, SessionEntry { seen: now, payload });
        }
    }

    if item_id.is_empty() || event == "ping" {
        return Ok(StatusCode::NO_CONTENT);
    }

    if event == "start" {
        if pos > 0 {
            let _ = set_progress(&st, scope, &user, item_id, pos, None).await;
        }
        return Ok(StatusCode::NO_CONTENT);
    }

    if pos == 0 {
        let _ = set_progress(&st, scope, &user, item_id, 0, None).await;
        return Ok(StatusCode::NO_CONTENT);
    }

    // progress / stopped: >= 90% 自动标已看，否则更新断点
    if let Some(ep_hex) = item_id.strip_prefix(EP_PREFIX) {
        if let Some(eid) = parse_uuid_hex(ep_hex) {
            let row: Option<(Uuid, Value)> =
                sqlx::query_as("SELECT work_id, COALESCE(meta_json, '{}'::jsonb) FROM episodes WHERE episode_id = $1")
                    .bind(eid)
                    .fetch_optional(&st.pool)
                    .await
                    .unwrap_or(None);
            if let Some((wid, em)) = row {
                if load_work_by_id_in_space(&st.pool, scope, wid, true).await?.is_some() {
                    let rt = em.get("runtime_ticks").and_then(|v| v.as_i64()).unwrap_or(0);
                    if rt > 0 && pos >= (rt * 9 / 10) && user.is_admin() {
                        let _ = sqlx::query(
                            "UPDATE episodes SET is_played = TRUE, playback_position_ticks = 0, \
                             last_played_at = NOW(), last_played_source = 'vidora' WHERE episode_id = $1",
                        )
                        .bind(eid)
                        .execute(&st.pool)
                        .await;
                    } else {
                        let _ = set_progress(&st, scope, &user, item_id, pos, None).await;
                    }
                }
            }
        }
    } else if let Some(wid) = parse_uuid_hex(item_id) {
        if let Some(w) = load_work_by_id_in_space(&st.pool, scope, wid, true).await? {
            if player_is_movie(&w) {
                let rt = w
                    .meta_json
                    .get("runtime_ticks")
                    .and_then(|v| v.as_i64())
                    .unwrap_or(0);
                if rt > 0 && pos >= (rt * 9 / 10) && user.is_admin() {
                    let _ = sqlx::query(
                        "UPDATE works SET is_played = TRUE, playback_position_ticks = 0, \
                         last_played_at = NOW(), last_played_source = 'vidora', \
                         rewatch_count = COALESCE(rewatch_count, 0) + 1, updated_at = NOW() \
                         WHERE work_id = $1",
                    )
                    .bind(wid)
                    .execute(&st.pool)
                    .await;
                    let _ = sqlx::query(
                        "INSERT INTO watch_events (id, work_id, kind, detail, created_at) \
                         VALUES ($1, $2, 'played', '{\"source\":\"vidora\"}'::jsonb, NOW())",
                    )
                    .bind(Uuid::new_v4())
                    .bind(wid)
                    .execute(&st.pool)
                    .await;
                    st.cache.invalidate_all();
                } else {
                    let _ = set_progress(&st, scope, &user, item_id, pos, None).await;
                }
            }
        }
    }
    Ok(StatusCode::NO_CONTENT)
}

/// `POST /Sessions/Capabilities/Full` & `/Sessions/Capabilities` (+ `/emby/...`)
pub async fn session_capabilities(
    State(st): State<EmbyState>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<StatusCode> {
    let scope = require_space(space)?;
    let _user = require_emby_auth(&st, &headers, uri.query(), Some(scope)).await?;
    Ok(StatusCode::NO_CONTENT)
}

/// `GET/POST /Users/{user_id}/Items/{item_id}/PlaybackInfo` (+ `/emby/...`)
pub async fn playback_info_for_user(
    st: State<EmbyState>,
    Path((_user_id, item_id)): Path<(String, String)>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<Json<Value>> {
    playback_info(st, Path(item_id), headers, uri, space).await
}

/// `GET/POST /Items/{item_id}/PlaybackInfo` (+ `/emby/...`)
pub async fn playback_info(
    State(st): State<EmbyState>,
    Path(item_id): Path<String>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<Json<Value>> {
    let scope = require_space(space)?;
    let (_user, ticket) = require_playback_auth(&st, &headers, uri.query(), scope).await?;
    let play_session_id = Uuid::new_v4().simple().to_string();

    let (w, episode_id, rt) = resolve_work_for_playback(&st, scope, &item_id).await?;
    ensure_ticket_allows_work(ticket.as_ref(), scope, w.work_id)?;

    let vms = load_virtual_media_source_enabled(&st.pool, &st.cfg).await;
    let rows = load_playback_resources(&st.pool, w.work_id, episode_id).await;
    let mut media_sources = Vec::new();

    for rv in &rows {
        let Some(entry) = build_proxy_entry(&st.cfg, scope, w.work_id, rv) else {
            continue;
        };
        let stream_key = register_proxy_entry(entry);
        let ms_id = format!("local_{}", rv.resource_id.simple());
        let container = if rv.container.trim().is_empty() {
            "mkv"
        } else {
            rv.container.trim()
        };
        let name = if rv.file_name.trim().is_empty() {
            if rv.source_name.trim().is_empty() {
                format!("播放线路 · {}", container.to_ascii_uppercase())
            } else {
                format!("{} · {}", rv.source_name.trim(), container.to_ascii_uppercase())
            }
        } else {
            rv.file_name.trim().to_string()
        };
        let direct_url = format!("{}/emby/StreamProxy/{stream_key}", scope.emby_prefix());
        let streams = if rv.width > 0 {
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
        };

        media_sources.push(json!({
            "Protocol": "Http",
            "Id": ms_id,
            "StreamKey": stream_key,
            "Path": format!("/virtual/{item_id}/{name}"),
            "Name": name,
            "Type": "Default",
            "Container": container,
            "Size": rv.size_bytes.max(0),
            "Bitrate": rv.bitrate.max(0),
            "IsRemote": false,
            "SupportsTranscoding": false,
            "SupportsDirectStream": true,
            "SupportsDirectPlay": true,
            "DirectStreamUrl": direct_url,
            "RunTimeTicks": rt,
            "MediaStreams": streams,
        }));
    }

    if media_sources.is_empty() && vms {
        warn!(
            item_id = %item_id,
            work_id = %w.work_id,
            space = %scope.as_str(),
            "未解析到可用上游播放线路（resource_versions/sources 为空或凭据缺失）"
        );
        media_sources.push(json!({
            "Protocol": "Http",
            "Id": format!("unavail_{}", w.work_id.simple()),
            "Path": format!("/virtual/{item_id}/unavailable"),
            "Name": format!("[暂无可用线路] {}", w.canonical_title),
            "Type": "Default",
            "Container": "mkv",
            "IsRemote": false,
            "SupportsTranscoding": false,
            "SupportsDirectStream": false,
            "SupportsDirectPlay": false,
            "RunTimeTicks": rt,
            "MediaStreams": [],
        }));
    }

    Ok(Json(json!({
        "MediaSources": media_sources,
        "PlaySessionId": play_session_id,
    })))
}

/// `GET,HEAD /Videos/{item_id}/{stream_seg}`（覆盖 `stream`, `stream.{ext}`, `original.{ext}`）
pub async fn video_stream(
    State(st): State<EmbyState>,
    method: Method,
    Path((item_id, stream_seg)): Path<(String, String)>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<Response> {
    let seg_l = stream_seg.to_ascii_lowercase();
    if !(seg_l == "stream" || seg_l.starts_with("stream.") || seg_l.starts_with("original.")) {
        return Err(VlError::NotFound("invalid stream path".into()));
    }
    let scope = require_space(space)?;
    let (_user, ticket) = require_playback_auth(&st, &headers, uri.query(), scope).await?;
    let (w, episode_id, _rt) = resolve_work_for_playback(&st, scope, &item_id).await?;
    ensure_ticket_allows_work(ticket.as_ref(), scope, w.work_id)?;

    let requested_ms = query_param_ci(uri.query(), "MediaSourceId")
        .or_else(|| query_param_ci(uri.query(), "StreamKey"))
        .unwrap_or_default();
    let requested_ms = requested_ms.trim();

    if !requested_ms.is_empty() && requested_ms.starts_with("sp_") {
        if let Some(entry) = get_valid_proxy_entry(requested_ms, scope) {
            if entry.work_id != w.work_id {
                return Err(VlError::NotFound("proxy stream expired".into()));
            }
            return proxy_upstream_stream(&entry, &entry.candidate_urls, method, &headers).await;
        }
    }

    let rows = load_playback_resources(&st.pool, w.work_id, episode_id).await;
    let selected = if let Some(rid_hex) = requested_ms.strip_prefix("local_") {
        let rid = parse_uuid_hex(rid_hex).ok_or_else(|| VlError::NotFound("stream not found".into()))?;
        rows.into_iter().find(|r| r.resource_id == rid)
    } else {
        rows.into_iter()
            .find(|r| build_proxy_entry(&st.cfg, scope, w.work_id, r).is_some())
    };

    let Some(rv) = selected else {
        return Err(VlError::NotFound("no playable stream found".into()));
    };
    let Some(entry) = build_proxy_entry(&st.cfg, scope, w.work_id, &rv) else {
        warn!(
            work_id = %w.work_id,
            resource_id = %rv.resource_id,
            source_id = %rv.source_id,
            source = %rv.source_name,
            space = %scope.as_str(),
            "选中播放资源缺少可用上游地址或凭据"
        );
        return Err(VlError::NotFound("stream source unavailable".into()));
    };

    proxy_upstream_stream(&entry, &entry.candidate_urls, method, &headers).await
}

/// `GET,HEAD /StreamProxy/{key}` & `/StreamProxy/{key}/{filename}` (+ `/emby/...`)
pub async fn stream_proxy_root(
    st: State<EmbyState>,
    method: Method,
    Path(key): Path<String>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<Response> {
    stream_proxy_file(st, method, Path((key, String::new())), headers, uri, space).await
}

pub async fn stream_proxy_file(
    State(st): State<EmbyState>,
    method: Method,
    Path((key, _filename)): Path<(String, String)>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<Response> {
    let scope = require_space(space)?;
    let (_user, ticket) = require_playback_auth(&st, &headers, uri.query(), scope).await?;

    let entry = get_valid_proxy_entry(&key, scope)
        .ok_or_else(|| VlError::NotFound("proxy stream expired".into()))?;
    ensure_ticket_allows_work(ticket.as_ref(), scope, entry.work_id)?;

    proxy_upstream_stream(&entry, &entry.candidate_urls, method, &headers).await
}

/// `GET,HEAD /Videos/{item_id}/{media_source_id}/Subtitles/{index}/Stream.{fmt}` (+ `/emby/...`)
pub async fn subtitle_stream(
    State(st): State<EmbyState>,
    method: Method,
    Path((item_id, media_source_id, index, stream_seg)): Path<(String, String, i32, String)>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<Response> {
    let seg_l = stream_seg.to_ascii_lowercase();
    if !seg_l.starts_with("stream.") {
        return Err(VlError::NotFound("invalid subtitle stream path".into()));
    }
    let fmt_raw = seg_l.strip_prefix("stream.").unwrap_or("");
    let fmt: String = fmt_raw
        .chars()
        .filter(|c| c.is_ascii_alphanumeric())
        .take(12)
        .collect();
    if fmt.is_empty() {
        return Err(VlError::NotFound("invalid subtitle format".into()));
    }

    let scope = require_space(space)?;
    let (_user, ticket) = require_playback_auth(&st, &headers, uri.query(), scope).await?;
    let (w, episode_id, _rt) = resolve_work_for_playback(&st, scope, &item_id).await?;
    ensure_ticket_allows_work(ticket.as_ref(), scope, w.work_id)?;

    // 1. 优先命中进程内 stream_key 注册表（严格校验 space + work_id 归属）
    let entry_opt = if let Some(e) = get_valid_proxy_entry(&media_source_id, scope) {
        if e.work_id != w.work_id {
            return Err(VlError::NotFound("subtitle unavailable".into()));
        }
        Some(e)
    } else if let Some(rid_hex) = media_source_id.strip_prefix("local_") {
        // M1 强校验：local_ ResourceVersion 必须属于本作品且属当前空间
        let rid =
            parse_uuid_hex(rid_hex).ok_or_else(|| VlError::NotFound("item not found".into()))?;
        let rv = load_playback_resource_by_id(&st.pool, rid)
            .await
            .filter(|(owner, _)| *owner == Some(w.work_id))
            .map(|(_, r)| r)
            .ok_or_else(|| VlError::NotFound("item not found".into()))?;
        build_proxy_entry(&st.cfg, scope, w.work_id, &rv)
    } else {
        let rows = load_playback_resources(&st.pool, w.work_id, episode_id).await;
        let matched = rows
            .iter()
            .find(|r| !media_source_id.is_empty() && r.media_source_id == media_source_id)
            .or_else(|| rows.first());
        matched.and_then(|rv| build_proxy_entry(&st.cfg, scope, w.work_id, rv))
    };

    let Some(mut entry) = entry_opt else {
        return Err(VlError::NotFound("subtitle unavailable".into()));
    };

    let remote_ms = if entry.media_source_id.trim().is_empty() {
        entry.emby_item_id.clone()
    } else {
        entry.media_source_id.clone()
    };
    let sub_urls: Vec<String> = entry
        .base_urls
        .iter()
        .filter_map(|base| {
            let mut qs = Vec::new();
            if !entry.user_id.trim().is_empty() {
                qs.push(format!("UserId={}", percent_encode(entry.user_id.trim())));
            }
            if !entry.token.trim().is_empty() {
                qs.push(format!("api_key={}", percent_encode(entry.token.trim())));
            }
            let suffix = if qs.is_empty() {
                String::new()
            } else {
                format!("?{}", qs.join("&"))
            };
            let u = format!(
                "{}/emby/Videos/{}/{}/Subtitles/{}/Stream.{}{}",
                base.trim_end_matches('/'),
                percent_encode(entry.emby_item_id.trim()),
                percent_encode(remote_ms.trim()),
                index,
                fmt,
                suffix
            );
            validate_upstream_url(&u).ok().map(|_| u)
        })
        .collect();

    if sub_urls.is_empty() {
        return Err(VlError::NotFound("subtitle unavailable".into()));
    }
    entry.content_type = subtitle_content_type(&fmt).to_string();
    proxy_upstream_stream(&entry, &sub_urls, method, &headers).await
}

fn register_proxy_entry(entry: ProxyEntry) -> String {
    let now = Utc::now();
    let mut expired = Vec::new();
    for item in STREAM_PROXY_REGISTRY.iter().take(PROXY_CLEANUP_SCAN_LIMIT) {
        if item.value().expires_at <= now {
            expired.push(item.key().clone());
        }
    }
    for k in expired {
        STREAM_PROXY_REGISTRY.remove(&k);
    }
    let key = format!(
        "sp_{}{}",
        Uuid::new_v4().simple(),
        &Uuid::new_v4().simple().to_string()[..12]
    );
    STREAM_PROXY_REGISTRY.insert(key.clone(), entry);
    key
}

fn get_valid_proxy_entry(key: &str, scope: SpaceScope) -> Option<ProxyEntry> {
    let entry = STREAM_PROXY_REGISTRY.get(key)?.clone();
    if entry.expires_at <= Utc::now() {
        STREAM_PROXY_REGISTRY.remove(key);
        return None;
    }
    if entry.space != scope {
        return None;
    }
    Some(entry)
}

async fn proxy_upstream_stream(
    entry: &ProxyEntry,
    candidate_urls: &[String],
    method: Method,
    req_headers: &HeaderMap,
) -> VlResult<Response> {
    let client = build_stream_client()?;
    let upstream_method = if method == Method::HEAD {
        reqwest::Method::HEAD
    } else {
        reqwest::Method::GET
    };
    let range_val = req_headers.get(header::RANGE).and_then(|v| v.to_str().ok());
    let if_range_val = req_headers
        .get(header::IF_RANGE)
        .and_then(|v| v.to_str().ok());

    let mut urls: Vec<&String> = candidate_urls.iter().collect();
    if urls.is_empty() && !entry.upstream_url.is_empty() {
        urls.push(&entry.upstream_url);
    }

    let mut last_status: Option<StatusCode> = None;
    let mut last_err: Option<String> = None;

    for raw_url in urls {
        if let Err(reason) = validate_upstream_url(raw_url) {
            warn!(
                work_id = %entry.work_id,
                source_id = %entry.source_id,
                source = %entry.source_name,
                space = %entry.space.as_str(),
                reason = %reason,
                "上游播放地址被 SSRF 策略拦截"
            );
            last_err = Some("upstream url rejected".into());
            continue;
        }

        let mut req = client.request(upstream_method.clone(), raw_url);
        if let Some(rv) = range_val {
            req = req.header(header::RANGE, rv);
        }
        if let Some(ir) = if_range_val {
            req = req.header(header::IF_RANGE, ir);
        }
        if !entry.token.trim().is_empty() {
            req = req.header("X-Emby-Token", entry.token.trim());
        }

        let resp = match req.send().await {
            Ok(r) => r,
            Err(e) => {
                let origin = safe_url_origin(raw_url);
                let safe_err = redact_query_secrets(&e.to_string());
                warn!(
                    work_id = %entry.work_id,
                    source_id = %entry.source_id,
                    source = %entry.source_name,
                    origin = %origin,
                    space = %entry.space.as_str(),
                    error = %safe_err,
                    "上游流代理请求失败"
                );
                last_err = Some(safe_err);
                continue;
            }
        };

        let status = StatusCode::from_u16(resp.status().as_u16())
            .unwrap_or(StatusCode::BAD_GATEWAY);

        if status == StatusCode::NOT_FOUND {
            last_status = Some(status);
            continue;
        }
        if status.is_server_error() {
            let origin = safe_url_origin(raw_url);
            warn!(
                work_id = %entry.work_id,
                source_id = %entry.source_id,
                source = %entry.source_name,
                origin = %origin,
                space = %entry.space.as_str(),
                status = status.as_u16(),
                "上游流代理返回 5xx，尝试切换备用线路"
            );
            last_status = Some(status);
            continue;
        }
        if !status.is_success() && status != StatusCode::PARTIAL_CONTENT && status != StatusCode::NOT_MODIFIED {
            let origin = safe_url_origin(raw_url);
            warn!(
                work_id = %entry.work_id,
                source_id = %entry.source_id,
                source = %entry.source_name,
                origin = %origin,
                space = %entry.space.as_str(),
                status = status.as_u16(),
                "上游流代理返回非预期状态码"
            );
            last_status = Some(status);
            continue;
        }

        let mut builder = Response::builder().status(status);
        let resp_headers = resp.headers();

        if let Some(ct) = resp_headers.get(header::CONTENT_TYPE) {
            builder = builder.header(header::CONTENT_TYPE, ct.clone());
        } else if let Ok(ct) = HeaderValue::from_str(&entry.content_type) {
            builder = builder.header(header::CONTENT_TYPE, ct);
        }
        if let Some(cl) = resp_headers.get(header::CONTENT_LENGTH) {
            builder = builder.header(header::CONTENT_LENGTH, cl.clone());
        }
        if let Some(cr) = resp_headers.get(header::CONTENT_RANGE) {
            builder = builder.header(header::CONTENT_RANGE, cr.clone());
        }
        if let Some(ar) = resp_headers.get(header::ACCEPT_RANGES) {
            builder = builder.header(header::ACCEPT_RANGES, ar.clone());
        } else if status == StatusCode::PARTIAL_CONTENT {
            builder = builder.header(header::ACCEPT_RANGES, HeaderValue::from_static("bytes"));
        }
        builder = builder.header(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));

        let body = if method == Method::HEAD {
            Body::empty()
        } else {
            Body::from_stream(resp.bytes_stream())
        };

        return builder
            .body(body)
            .map_err(|e| VlError::Internal(format!("构造流响应失败: {e}")));
    }

    if last_status == Some(StatusCode::NOT_FOUND) {
        return Ok((
            StatusCode::NOT_FOUND,
            Json(json!({ "detail": "upstream media not found" })),
        )
            .into_response());
    }

    let detail = match last_status {
        Some(code) => format!("upstream stream error: HTTP {}", code.as_u16()),
        None => last_err.unwrap_or_else(|| "upstream stream unreachable".into()),
    };
    Ok((StatusCode::BAD_GATEWAY, Json(json!({ "detail": detail }))).into_response())
}

fn build_proxy_entry(
    cfg: &AppConfig,
    scope: SpaceScope,
    work_id: Uuid,
    rv: &PlaybackResourceRow,
) -> Option<ProxyEntry> {
    if !rv.source_enabled || rv.source_playback_enabled == Some(false) {
        return None;
    }
    if rv.source_kind.eq_ignore_ascii_case("mp") {
        return None;
    }
    let emby_item_id = rv.emby_item_id.trim();
    if emby_item_id.is_empty() {
        return None;
    }

    let base_urls = extract_source_base_urls(&rv.source_base_url, &rv.source_config_json);
    if base_urls.is_empty() {
        return None;
    }

    let token = resolve_source_token(
        cfg,
        &base_urls[0],
        &rv.source_secret_ref,
        &rv.source_config_json,
    )
    .unwrap_or_default();
    let user_id = rv
        .source_config_json
        .get("user_id")
        .and_then(Value::as_str)
        .map(str::trim)
        .unwrap_or("")
        .to_string();

    let candidate_urls: Vec<String> = base_urls
        .iter()
        .filter_map(|base| {
            let u = build_upstream_stream_url(
                base,
                emby_item_id,
                &rv.media_source_id,
                &token,
                &user_id,
            );
            validate_upstream_url(&u).ok().map(|_| u)
        })
        .collect();
    let primary_url = candidate_urls.first()?.clone();

    Some(ProxyEntry {
        space: scope,
        work_id,
        source_id: rv.source_id,
        source_name: rv.source_name.clone(),
        emby_item_id: emby_item_id.to_string(),
        media_source_id: rv.media_source_id.trim().to_string(),
        base_urls,
        upstream_url: primary_url,
        candidate_urls,
        token,
        user_id,
        content_type: container_to_content_type(&rv.container).to_string(),
        expires_at: Utc::now() + Duration::seconds(PROXY_TTL_SECS),
    })
}

fn extract_source_base_urls(base_url: &str, config_json: &Value) -> Vec<String> {
    let mut out = Vec::new();
    let mut seen = HashSet::new();

    let mut push_url = |raw: &str| {
        let trimmed = raw.trim().trim_end_matches('/');
        if trimmed.is_empty() {
            return;
        }
        if validate_upstream_url(trimmed).is_err() {
            return;
        }
        if seen.insert(trimmed.to_ascii_lowercase()) {
            out.push(trimmed.to_string());
        }
    };

    if let Some(lines) = config_json.get("lines").and_then(Value::as_array) {
        for item in lines {
            if let Some(s) = item.as_str() {
                push_url(s);
            } else if let Some(obj) = item.as_object() {
                let enabled = obj.get("enabled").and_then(Value::as_bool).unwrap_or(true);
                if enabled {
                    if let Some(u) = obj.get("url").and_then(Value::as_str) {
                        push_url(u);
                    }
                }
            }
        }
    }

    push_url(base_url);

    if let Some(backups) = config_json.get("backup_endpoints").and_then(Value::as_array) {
        for b in backups {
            if let Some(u) = b.as_str() {
                push_url(u);
            }
        }
    }

    out
}

fn resolve_source_token(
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
        if !cfg.emby_new_apikey.trim().is_empty() {
            return Some(cfg.emby_new_apikey.trim().to_string());
        }
    }
    if let Some(env_name) = trimmed_ref.strip_prefix("env:") {
        let env_name = env_name.trim();
        if !env_name.is_empty() {
            if let Ok(v) = std::env::var(env_name) {
                let v = v.trim();
                if !v.is_empty() {
                    return Some(v.to_string());
                }
            }
        }
    }
    for key in ["api_key", "token", "access_token", "emby_api_key"] {
        if let Some(v) = config_json
            .get(key)
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
        {
            return Some(v.to_string());
        }
    }
    None
}

fn build_upstream_stream_url(
    base: &str,
    emby_item_id: &str,
    media_source_id: &str,
    token: &str,
    user_id: &str,
) -> String {
    let mut qs = vec!["static=true".to_string()];
    let ms = media_source_id.trim();
    if !ms.is_empty() {
        qs.push(format!("MediaSourceId={}", percent_encode(ms)));
    }
    let uid = user_id.trim();
    if !uid.is_empty() {
        qs.push(format!("UserId={}", percent_encode(uid)));
    }
    let tok = token.trim();
    if !tok.is_empty() {
        qs.push(format!("api_key={}", percent_encode(tok)));
    }
    format!(
        "{}/emby/Videos/{}/stream?{}",
        base.trim_end_matches('/'),
        percent_encode(emby_item_id.trim()),
        qs.join("&")
    )
}

async fn load_playback_resources(
    pool: &sqlx::PgPool,
    work_id: Uuid,
    episode_id: Option<Uuid>,
) -> Vec<PlaybackResourceRow> {
    if let Some(eid) = episode_id {
        let ep_rows: Vec<PlaybackResourceRow> = sqlx::query_as(
            "SELECT rv.resource_id, rv.source_id, \
                    COALESCE(rv.emby_item_id, '') AS emby_item_id, \
                    COALESCE(rv.media_source_id, '') AS media_source_id, \
                    COALESCE(rv.file_name, '') AS file_name, \
                    COALESCE(rv.container, 'mkv') AS container, \
                    COALESCE(rv.size_bytes, 0) AS size_bytes, \
                    COALESCE(rv.bitrate, 0) AS bitrate, \
                    COALESCE(rv.width, 0) AS width, \
                    COALESCE(rv.height, 0) AS height, \
                    COALESCE(rv.video_codec, '') AS video_codec, \
                    COALESCE(rv.dynamic_range, 'SDR') AS dynamic_range, \
                    COALESCE(s.name, '') AS source_name, \
                    COALESCE(s.kind, '') AS source_kind, \
                    COALESCE(s.base_url, '') AS source_base_url, \
                    COALESCE(s.secret_ref, '') AS source_secret_ref, \
                    COALESCE(s.config_json, '{}'::jsonb) AS source_config_json, \
                    COALESCE(s.enabled, TRUE) AS source_enabled, \
                    s.playback_enabled AS source_playback_enabled \
             FROM resource_episode_links rel \
             JOIN resource_versions rv ON rv.resource_id = rel.resource_id \
             JOIN sources s ON s.source_id = rv.source_id \
             WHERE rel.episode_id = $1 AND rv.availability = 'current' \
             ORDER BY rv.bitrate DESC, rv.size_bytes DESC",
        )
        .bind(eid)
        .fetch_all(pool)
        .await
        .unwrap_or_default();
        return ep_rows;
    }

    sqlx::query_as(
        "SELECT rv.resource_id, rv.source_id, \
                COALESCE(rv.emby_item_id, '') AS emby_item_id, \
                COALESCE(rv.media_source_id, '') AS media_source_id, \
                COALESCE(rv.file_name, '') AS file_name, \
                COALESCE(rv.container, 'mkv') AS container, \
                COALESCE(rv.size_bytes, 0) AS size_bytes, \
                COALESCE(rv.bitrate, 0) AS bitrate, \
                COALESCE(rv.width, 0) AS width, \
                COALESCE(rv.height, 0) AS height, \
                COALESCE(rv.video_codec, '') AS video_codec, \
                COALESCE(rv.dynamic_range, 'SDR') AS dynamic_range, \
                COALESCE(s.name, '') AS source_name, \
                COALESCE(s.kind, '') AS source_kind, \
                COALESCE(s.base_url, '') AS source_base_url, \
                COALESCE(s.secret_ref, '') AS source_secret_ref, \
                COALESCE(s.config_json, '{}'::jsonb) AS source_config_json, \
                COALESCE(s.enabled, TRUE) AS source_enabled, \
                s.playback_enabled AS source_playback_enabled \
         FROM resource_versions rv \
         JOIN sources s ON s.source_id = rv.source_id \
         WHERE rv.work_id = $1 AND rv.availability = 'current' \
         ORDER BY rv.bitrate DESC, rv.size_bytes DESC",
    )
    .bind(work_id)
    .fetch_all(pool)
    .await
    .unwrap_or_default()
}

async fn load_playback_resource_by_id(
    pool: &sqlx::PgPool,
    resource_id: Uuid,
) -> Option<(Option<Uuid>, PlaybackResourceRow)> {
    #[derive(FromRow)]
    struct OwnedRow {
        work_id: Option<Uuid>,
        resource_id: Uuid,
        source_id: Uuid,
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
        source_name: String,
        source_kind: String,
        source_base_url: String,
        source_secret_ref: String,
        source_config_json: Value,
        source_enabled: bool,
        source_playback_enabled: Option<bool>,
    }

    let r: OwnedRow = sqlx::query_as(
        "SELECT rv.work_id, rv.resource_id, rv.source_id, \
                COALESCE(rv.emby_item_id, '') AS emby_item_id, \
                COALESCE(rv.media_source_id, '') AS media_source_id, \
                COALESCE(rv.file_name, '') AS file_name, \
                COALESCE(rv.container, 'mkv') AS container, \
                COALESCE(rv.size_bytes, 0) AS size_bytes, \
                COALESCE(rv.bitrate, 0) AS bitrate, \
                COALESCE(rv.width, 0) AS width, \
                COALESCE(rv.height, 0) AS height, \
                COALESCE(rv.video_codec, '') AS video_codec, \
                COALESCE(rv.dynamic_range, 'SDR') AS dynamic_range, \
                COALESCE(s.name, '') AS source_name, \
                COALESCE(s.kind, '') AS source_kind, \
                COALESCE(s.base_url, '') AS source_base_url, \
                COALESCE(s.secret_ref, '') AS source_secret_ref, \
                COALESCE(s.config_json, '{}'::jsonb) AS source_config_json, \
                COALESCE(s.enabled, TRUE) AS source_enabled, \
                s.playback_enabled AS source_playback_enabled \
         FROM resource_versions rv \
         JOIN sources s ON s.source_id = rv.source_id \
         WHERE rv.resource_id = $1 AND rv.availability = 'current'",
    )
    .bind(resource_id)
    .fetch_optional(pool)
    .await
    .unwrap_or(None)?;

    let owner = r.work_id;
    let row = PlaybackResourceRow {
        resource_id: r.resource_id,
        source_id: r.source_id,
        emby_item_id: r.emby_item_id,
        media_source_id: r.media_source_id,
        file_name: r.file_name,
        container: r.container,
        size_bytes: r.size_bytes,
        bitrate: r.bitrate,
        width: r.width,
        height: r.height,
        video_codec: r.video_codec,
        dynamic_range: r.dynamic_range,
        source_name: r.source_name,
        source_kind: r.source_kind,
        source_base_url: r.source_base_url,
        source_secret_ref: r.source_secret_ref,
        source_config_json: r.source_config_json,
        source_enabled: r.source_enabled,
        source_playback_enabled: r.source_playback_enabled,
    };
    Some((owner, row))
}

fn container_to_content_type(container: &str) -> &'static str {
    match container.trim().to_ascii_lowercase().as_str() {
        "mp4" | "m4v" => "video/mp4",
        "mkv" => "video/x-matroska",
        "webm" => "video/webm",
        "mov" => "video/quicktime",
        "ts" | "m2ts" => "video/mp2t",
        "avi" => "video/x-msvideo",
        "flv" => "video/x-flv",
        "wmv" => "video/x-ms-wmv",
        "m3u8" => "application/vnd.apple.mpegurl",
        _ => "application/octet-stream",
    }
}

fn subtitle_content_type(fmt: &str) -> &'static str {
    match fmt {
        "vtt" => "text/vtt; charset=utf-8",
        "srt" => "application/x-subrip; charset=utf-8",
        "ass" | "ssa" => "text/x-ssa; charset=utf-8",
        _ => "text/plain; charset=utf-8",
    }
}

fn percent_encode(input: &str) -> String {
    let mut out = String::with_capacity(input.len());
    for &b in input.as_bytes() {
        if b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.' | b'~') {
            out.push(b as char);
        } else {
            const HEX: &[u8; 16] = b"0123456789ABCDEF";
            out.push('%');
            out.push(HEX[(b >> 4) as usize] as char);
            out.push(HEX[(b & 0x0f) as usize] as char);
        }
    }
    out
}

fn safe_url_origin(raw: &str) -> String {
    let no_q = raw.split('?').next().unwrap_or(raw);
    if let Some((scheme, rest)) = no_q.split_once("://") {
        let authority = rest.split('/').next().unwrap_or(rest);
        let host = authority.rsplit('@').next().unwrap_or(authority);
        format!("{scheme}://{host}")
    } else {
        "<invalid-url>".into()
    }
}

async fn resolve_work_for_playback(
    st: &EmbyState,
    scope: vl_core::SpaceScope,
    item_id: &str,
) -> VlResult<(EmbyWorkRow, Option<Uuid>, i64)> {
    let clean = item_id.strip_prefix(AV_EP_PREFIX).unwrap_or(item_id);
    if let Some(ep_hex) = clean.strip_prefix(EP_PREFIX) {
        let eid = parse_uuid_hex(ep_hex).ok_or_else(|| VlError::NotFound("item not found".into()))?;
        let ep_row: Option<(Uuid, Value)> =
            sqlx::query_as("SELECT work_id, COALESCE(meta_json, '{}'::jsonb) FROM episodes WHERE episode_id = $1")
                .bind(eid)
                .fetch_optional(&st.pool)
                .await
                .map_err(|e| VlError::Db(format!("查询单集失败: {e}")))?;
        let Some((wid, em)) = ep_row else {
            return Err(VlError::NotFound("item not found".into()));
        };
        let w = load_work_by_id_in_space(&st.pool, scope, wid, true)
            .await?
            .ok_or_else(|| VlError::NotFound("item not found".into()))?;
        let rt = em.get("runtime_ticks").and_then(|v| v.as_i64()).unwrap_or(0);
        return Ok((w, Some(eid), rt));
    }
    let wid = parse_uuid_hex(clean).ok_or_else(|| VlError::NotFound("item not found".into()))?;
    if let Some(w) = load_work_by_id_in_space(&st.pool, scope, wid, true).await? {
        let rt = w
            .meta_json
            .get("runtime_ticks")
            .and_then(|v| v.as_i64())
            .unwrap_or(0);
        return Ok((w, None, rt));
    }
    let ep_row: Option<(Uuid, Value)> =
        sqlx::query_as("SELECT work_id, COALESCE(meta_json, '{}'::jsonb) FROM episodes WHERE episode_id = $1")
            .bind(wid)
            .fetch_optional(&st.pool)
            .await
            .unwrap_or(None);
    if let Some((pwid, em)) = ep_row {
        let w = load_work_by_id_in_space(&st.pool, scope, pwid, true)
            .await?
            .ok_or_else(|| VlError::NotFound("item not found".into()))?;
        let rt = em.get("runtime_ticks").and_then(|v| v.as_i64()).unwrap_or(0);
        return Ok((w, Some(wid), rt));
    }
    Err(VlError::NotFound("item not found".into()))
}
