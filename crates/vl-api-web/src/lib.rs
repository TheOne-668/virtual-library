#![recursion_limit = "256"]

pub mod core_routes;
pub mod ext;

use axum::extract::{Query, State};
use axum::http::HeaderMap;
use axum::routing::{get, post};
use axum::{Json, Router};
use serde_json::{json, Value};
use vl_core::security::{constant_time_eq, extract_emby_token};
use vl_core::{AppConfig, VlError, VlResult, SCHEMA_VERSION, VERSION};
use vl_db::repo::auth::resolve_token;
use vl_db::PgPool;
use vl_domain::SharedCache;

#[derive(Clone)]
pub struct WebState {
    pub pool: PgPool,
    pub cfg: AppConfig,
    pub cache: SharedCache,
}

pub fn router(state: WebState) -> Router {
    Router::new()
        .route("/api/v1/health", get(health))
        .route("/api/v1/emby-webhook", post(emby_webhook))
        .with_state(state.clone())
        .merge(core_routes::router(state.clone()))
        .merge(ext::router(state))
}

async fn health(State(st): State<WebState>, headers: HeaderMap) -> Json<Value> {
    let db_ok = vl_db::ping(&st.pool).await;
    // 严格 1:1 对齐 v3.5.90：未登录只回最小健康信息，不泄露作品数/服务器名
    let authed = match extract_token_from_web(&headers) {
        Some(raw) => {
            (!st.cfg.api_token.is_empty() && constant_time_eq(&raw, &st.cfg.api_token))
                || matches!(resolve_token(&st.pool, &raw).await, Ok(Some(_)))
        }
        None => false,
    };
    if !authed {
        return Json(json!({
            "status": if db_ok { "ok" } else { "degraded" },
            "project": "Virtual Library",
            "version": VERSION,
            "db": db_ok,
        }));
    }
    let works: i64 = if db_ok {
        vl_db::sqlx::query_scalar("SELECT count(*)::bigint FROM works")
            .fetch_one(&st.pool)
            .await
            .unwrap_or(0)
    } else {
        0
    };
    let hb: Option<Value> = if db_ok {
        vl_db::repo::app_state::get_state(&st.pool, "worker_heartbeat")
            .await
            .ok()
            .flatten()
    } else {
        None
    };
    let src_row: Option<(String, Option<chrono::DateTime<chrono::Utc>>)> = if db_ok {
        vl_db::sqlx::query_as(
            "SELECT health_status, last_success_at FROM sources WHERE name = $1 LIMIT 1",
        )
        .bind(vl_core::config::SOURCE_NAME_PRIMARY)
        .fetch_optional(&st.pool)
        .await
        .ok()
        .flatten()
    } else {
        None
    };
    Json(json!({
        "status": if db_ok { "ok" } else { "degraded" },
        "project": "Virtual Library",
        "version": VERSION,
        "schema": SCHEMA_VERSION,
        "db": db_ok,
        "works": works,
        "emby_server": {
            "name": st.cfg.emby_server_name,
            "username": st.cfg.emby_username,
            "has_password": !st.cfg.emby_password.is_empty(),
            "virtual_media_source": st.cfg.virtual_media_source,
            "mount_lan_host": st.cfg.mount_lan_host,
            "mount_tailscale_host": st.cfg.mount_tailscale_host,
        },
        "worker_heartbeat": hb,
        "source": {
            "name": vl_core::config::SOURCE_NAME_PRIMARY,
            "health": src_row.as_ref().map(|(h, _)| h.as_str()).unwrap_or("unknown"),
            "last_success_at": src_row.and_then(|(_, t)| t.map(|dt| dt.to_rfc3339())),
        },
    }))
}

/// Emby 事件 Webhook：优先接受 `x-vl-webhook-token` 请求头，查询参数 `?token=` 兼容但在日志中脱敏。
async fn emby_webhook(
    State(st): State<WebState>,
    headers: HeaderMap,
    Query(qs): Query<std::collections::HashMap<String, String>>,
    Json(body): Json<Value>,
) -> VlResult<Json<Value>> {
    let secret = tokio::fs::read_to_string(&st.cfg.emby_webhook_secret_file)
        .await
        .map(|s| s.trim().to_string())
        .unwrap_or_default();
    let given = headers
        .get("x-vl-webhook-token")
        .and_then(|v| v.to_str().ok())
        .or_else(|| qs.get("token").map(String::as_str))
        .unwrap_or("");
    if secret.is_empty() || !constant_time_eq(given, &secret) {
        return Err(VlError::Unauthorized("invalid webhook token".into()));
    }
    let event = body
        .get("Event")
        .or_else(|| body.get("event"))
        .and_then(Value::as_str)
        .unwrap_or("unknown");
    st.cache.invalidate_all();
    tracing::info!(event = %event, "收到 Emby webhook 事件，已刷新共享缓存");
    Ok(Json(json!({ "ok": true, "event": event })))
}

fn extract_token_from_web(headers: &HeaderMap) -> Option<String> {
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
