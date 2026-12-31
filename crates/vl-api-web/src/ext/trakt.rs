use std::net::SocketAddr;

use axum::extract::{ConnectInfo, Extension, State};
use axum::http::HeaderMap;
use axum::routing::{get, post};
use axum::{Json, Router};
use serde::Deserialize;
use serde_json::{json, Value};
use vl_core::{VlError, VlResult};
use vl_db::repo::app_state::{get_state, set_state};

use crate::WebState;

use super::common::require_admin;

const STATE_KEY: &str = "trakt_settings";

pub fn router() -> Router<WebState> {
    Router::new()
        .route("/api/v1/trakt/status", get(trakt_status))
        .route("/api/v1/trakt/config", post(save_trakt_config))
        .route("/api/v1/trakt/device/start", post(trakt_device_start))
        .route("/api/v1/trakt/device/poll", post(trakt_device_poll))
        .route("/api/v1/trakt/sync", post(trigger_trakt_sync))
        .route("/api/v1/trakt/disconnect", post(trakt_disconnect))
}

#[derive(Debug, Deserialize, Default)]
pub struct TraktConfigReq {
    #[serde(default)]
    pub client_id: String,
    #[serde(default)]
    pub client_secret: String,
    #[serde(default)]
    pub username: String,
    #[serde(default = "default_true")]
    pub auto_sync: bool,
    pub writeback_enabled: Option<bool>,
    pub sync_lists: Option<bool>,
}

fn default_true() -> bool {
    true
}

#[derive(Debug, Deserialize)]
pub struct TraktDevicePollReq {
    pub device_code: String,
}

async fn load_raw(pool: &sqlx::PgPool) -> VlResult<serde_json::Map<String, Value>> {
    Ok(get_state(pool, STATE_KEY)
        .await?
        .and_then(|v| v.as_object().cloned())
        .unwrap_or_default())
}

fn public_status(cfg: &serde_json::Map<String, Value>, secret_dir: &std::path::Path) -> Value {
    let builtin_cid = std::env::var("VL_TRAKT_CLIENT_ID")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .or_else(|| std::env::var("TRAKT_CLIENT_ID").ok())
        .unwrap_or_default();
    let cfg_cid = cfg.get("client_id").and_then(Value::as_str).unwrap_or("").trim();
    let cfg_sec_raw = cfg.get("client_secret").and_then(Value::as_str).unwrap_or("").trim();
    let cfg_sec = vl_core::vault::decrypt_value(Some(secret_dir), cfg_sec_raw);
    let builtin_sec = std::env::var("VL_TRAKT_CLIENT_SECRET")
        .ok()
        .filter(|s| !s.trim().is_empty())
        .or_else(|| std::env::var("TRAKT_CLIENT_SECRET").ok())
        .unwrap_or_default();
    let configured = !cfg_cid.is_empty() || !builtin_cid.trim().is_empty();
    let has_secret = !cfg_sec.is_empty() || !builtin_sec.trim().is_empty();
    let src = if !cfg_cid.is_empty() {
        "custom"
    } else if !builtin_cid.trim().is_empty() {
        "builtin"
    } else {
        "none"
    };
    let authorized = cfg
        .get("access_token")
        .and_then(Value::as_str)
        .map(|s| !vl_core::vault::decrypt_value(Some(secret_dir), s).is_empty())
        .unwrap_or(false);

    // 严禁回显 client_secret / access_token / refresh_token
    json!({
        "configured": configured,
        "has_secret": has_secret,
        "credential_source": src,
        "builtin_available": !builtin_cid.trim().is_empty(),
        "authorized": authorized,
        "username": cfg.get("username").and_then(Value::as_str).unwrap_or(""),
        "auto_sync": cfg.get("auto_sync").and_then(Value::as_bool).unwrap_or(true),
        "writeback_enabled": cfg.get("writeback_enabled").and_then(Value::as_bool).unwrap_or(true),
        "sync_lists": cfg.get("sync_lists").and_then(Value::as_bool).unwrap_or(false),
        "last_sync_at": cfg.get("last_sync_at").cloned().unwrap_or(Value::Null),
        "last_result": cfg.get("last_result").cloned().unwrap_or(Value::Null),
        "sync_state": { "running": false },
    })
}

async fn trakt_status(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let cfg = load_raw(&st.pool).await?;
    Ok(Json(public_status(&cfg, &st.cfg.secret_dir)))
}

async fn save_trakt_config(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<TraktConfigReq>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let mut cfg = load_raw(&st.pool).await?;
    if !body.client_id.trim().is_empty() {
        cfg.insert("client_id".into(), Value::String(body.client_id.trim().to_string()));
    }
    if !body.client_secret.trim().is_empty() {
        let enc = vl_core::vault::encrypt_value(Some(&st.cfg.secret_dir), body.client_secret.trim())
            .map_err(|e| VlError::Internal(format!("加密 Trakt Secret 失败: {e}")))?;
        cfg.insert("client_secret".into(), Value::String(enc));
    }
    cfg.insert("username".into(), Value::String(body.username.trim().to_string()));
    cfg.insert("auto_sync".into(), Value::Bool(body.auto_sync));
    if let Some(wb) = body.writeback_enabled {
        cfg.insert("writeback_enabled".into(), Value::Bool(wb));
    }
    if let Some(sl) = body.sync_lists {
        cfg.insert("sync_lists".into(), Value::Bool(sl));
    }
    set_state(&st.pool, STATE_KEY, &Value::Object(cfg.clone())).await?;
    Ok(Json(public_status(&cfg, &st.cfg.secret_dir)))
}

async fn trakt_device_start(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let cfg = load_raw(&st.pool).await?;
    let has_cid = cfg
        .get("client_id")
        .and_then(Value::as_str)
        .map(|s| !s.trim().is_empty())
        .unwrap_or(false)
        || !std::env::var("TRAKT_CLIENT_ID").unwrap_or_default().trim().is_empty();
    if !has_cid {
        return Err(VlError::BadRequest(
            "项目内置 Trakt 应用尚未注入，请在高级选项填写自己的 Client ID/Secret".into(),
        ));
    }
    Ok(Json(json!({
        "ok": false,
        "pending_connector": true,
        "detail": "Rust 版 Trakt 设备授权 OAuth 连接器待接通",
    })))
}

async fn trakt_device_poll(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<TraktDevicePollReq>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    if body.device_code.trim().is_empty() {
        return Err(VlError::BadRequest("device_code 不能为空".into()));
    }
    Ok(Json(json!({
        "status": "pending",
        "pending_connector": true,
        "detail": "Rust 版 Trakt 设备授权轮询连接器待接通",
    })))
}

async fn trigger_trakt_sync(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    Ok(Json(json!({
        "ok": false,
        "started": false,
        "running": false,
        "pending_connector": true,
        "detail": "Rust 版 Trakt 后台同步连接器待接通（AV 域永不外泄到 Trakt）",
    })))
}

async fn trakt_disconnect(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let mut cfg = load_raw(&st.pool).await?;
    for k in ["access_token", "refresh_token", "expires_at", "pending_device"] {
        cfg.remove(k);
    }
    set_state(&st.pool, STATE_KEY, &Value::Object(cfg.clone())).await?;
    Ok(Json(public_status(&cfg, &st.cfg.secret_dir)))
}
