use axum::extract::State;
use axum::http::HeaderMap;
use axum::{Extension, Json};
use serde_json::{json, Value};
use vl_core::VlResult;

use crate::auth::require_emby_auth;
use crate::helpers::{load_server_id, request_base_url, space_label, space_slug};
use crate::{EmbyState, RequestSpace};

/// `GET /System/Info/Public` & `/emby/System/Info/Public`
pub async fn system_info_public(
    State(st): State<EmbyState>,
    headers: HeaderMap,
    space: Option<Extension<RequestSpace>>,
) -> Json<Value> {
    let sid = load_server_id(&st.pool).await;
    let mut addr = request_base_url(&headers);
    let mut server_name = st.cfg.emby_server_name.clone();
    if let Some(Extension(RequestSpace(scope))) = space {
        addr = format!("{addr}/{}", space_slug(scope));
        server_name = format!("{server_name} · {}", space_label(scope));
    }
    Json(json!({
        "LocalAddress": addr,
        "WanAddress": addr,
        "ServerName": server_name,
        "Version": "4.9.1.0",
        "ProductName": "Emby Server",
        "OperatingSystem": "Linux",
        "Id": sid,
        "StartupWizardCompleted": true,
    }))
}

/// `GET /System/Info` & `/emby/System/Info`
pub async fn system_info(
    State(st): State<EmbyState>,
    headers: HeaderMap,
    uri: axum::http::Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<Json<Value>> {
    let _user = require_emby_auth(&st, &headers, uri.query(), space.as_ref().map(|e| e.0 .0)).await?;
    let Json(mut base) = system_info_public(State(st), headers, space).await;
    if let Some(obj) = base.as_object_mut() {
        obj.insert("CanSelfRestart".into(), json!(false));
        obj.insert("HasUpdateAvailable".into(), json!(false));
        obj.insert("SupportsLibraryMonitor".into(), json!(true));
    }
    Ok(Json(base))
}

/// `GET /System/Ext/ServerDomains` & `/emby/System/Ext/ServerDomains`
pub async fn system_ext_server_domains() -> Json<Value> {
    Json(json!([]))
}

/// `GET,POST /System/Ping` & `/emby/System/Ping`
pub async fn system_ping() -> (
    [(axum::http::header::HeaderName, &'static str); 1],
    &'static str,
) {
    ([(axum::http::header::CONTENT_TYPE, "text/plain")], "Emby Server")
}
