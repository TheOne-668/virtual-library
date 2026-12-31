use std::net::SocketAddr;

use axum::extract::{ConnectInfo, Extension, State};
use axum::http::HeaderMap;
use axum::routing::{get, post};
use axum::{Json, Router};
use serde::Deserialize;
use serde_json::{json, Value};
use uuid::Uuid;
use vl_core::security::{constant_time_eq, validate_upstream_url};
use vl_core::{VlError, VlResult, VERSION};
use vl_db::repo::app_state::{get_state, set_state};
use vl_db::repo::works::hash_token_sha256;

use crate::WebState;

use super::common::{now_unix_secs, random_token_hex, require_admin, resolve_request_auth};

const STATE_KEY: &str = "setup_wizard";
const TOKEN_KEY: &str = "setup_install_token";
const TOKEN_TTL_SECS: f64 = 72.0 * 3600.0;

pub fn router() -> Router<WebState> {
    Router::new()
        .route("/api/v1/setup/status", get(setup_status))
        .route("/api/v1/setup/test-proxy", post(test_proxy))
        .route("/api/v1/setup/test-emby", post(test_emby))
        .route("/api/v1/setup/test-moviepilot", post(test_moviepilot))
        .route("/api/v1/setup/test-tmdb", post(test_tmdb))
        .route("/api/v1/setup/complete", post(complete_setup))
        .route("/api/v1/setup/sync-status", get(sync_status))
        .route("/api/v1/setup/license/status", get(get_license_status))
}

#[derive(Debug, Deserialize, Default)]
pub struct TestReq {
    #[serde(default)]
    pub base_url: String,
    #[serde(default)]
    pub api_key: String,
}

#[derive(Debug, Deserialize, Default)]
pub struct ProxyReq {
    #[serde(default)]
    pub http_proxy: String,
    #[serde(default)]
    pub https_proxy: String,
    #[serde(default)]
    pub no_proxy: String,
}

#[derive(Debug, Deserialize, Default)]
pub struct CompleteReq {
    #[serde(default)]
    pub values: Value,
    #[serde(default = "default_true")]
    pub start_sync: bool,
}

fn default_true() -> bool {
    true
}

async fn wizard_window_open(pool: &sqlx::PgPool) -> VlResult<bool> {
    let row = get_state(pool, STATE_KEY).await?;
    let done = row
        .as_ref()
        .and_then(|v| v.get("completed"))
        .and_then(Value::as_bool)
        .unwrap_or(false);
    if done {
        return Ok(false);
    }
    let (works,): (i64,) = sqlx::query_as("SELECT count(*)::bigint FROM works")
        .fetch_one(pool)
        .await
        .map_err(|e| VlError::Db(format!("统计作品数失败: {e}")))?;
    if works == 0 {
        return Ok(true);
    }
    let imported = get_state(pool, "initial_snapshot_imported").await?;
    if imported.is_none() {
        return Ok(false);
    }
    let members: Option<(i64,)> = sqlx::query_as(
        "SELECT count(m.id)::bigint FROM work_source_membership m \
         JOIN base_sources b ON b.id = m.base_source_id \
         WHERE b.source_key = 'initial-snapshot'",
    )
    .fetch_optional(pool)
    .await
    .map_err(|e| VlError::Db(format!("统计初始源成员数失败: {e}")))?;
    Ok(works <= members.map(|(n,)| n).unwrap_or(0))
}

fn env_setup_token() -> String {
    let tok = std::env::var("VL_SETUP_TOKEN").unwrap_or_default();
    let t = tok.trim();
    if t.len() >= 16 {
        t.to_string()
    } else {
        String::new()
    }
}

async fn ensure_setup_token(st: &WebState) -> VlResult<Value> {
    if let Some(rec) = get_state(&st.pool, TOKEN_KEY).await? {
        let exp = rec.get("expires_at").and_then(Value::as_f64).unwrap_or(0.0);
        if exp > now_unix_secs() {
            return Ok(rec);
        }
        return Ok(rec);
    }
    let token = random_token_hex(true);
    let now = now_unix_secs();
    let rec = json!({
        "hash": hash_token_sha256(&token),
        "created_at": now,
        "expires_at": now + TOKEN_TTL_SECS,
    });
    set_state(&st.pool, TOKEN_KEY, &rec).await?;
    let _ = tokio::fs::create_dir_all(&st.cfg.secret_dir).await;
    let tf = st.cfg.secret_dir.join("setup-token.txt");
    let _ = tokio::fs::write(&tf, format!("{token}\n")).await;
    tracing::warn!("首次安装向导 token 已生成（72h 有效），已写入 {:?}", tf);
    Ok(rec)
}

async fn require_setup_admin(
    st: &WebState,
    headers: &HeaderMap,
    conn: Option<&ConnectInfo<SocketAddr>>,
) -> VlResult<()> {
    let (auth, _, _, _) = resolve_request_auth(&st.pool, &st.cfg, headers, conn).await?;
    if let Some(ref a) = auth {
        if a.explicit_session && !a.is_admin() {
            return Err(VlError::Forbidden("仅管理员可操作".into()));
        }
    }
    if wizard_window_open(&st.pool).await? {
        if let Some(ref a) = auth {
            if a.explicit_session && a.is_admin() {
                return Ok(());
            }
        }
        let supplied = headers
            .get("x-setup-token")
            .and_then(|v| v.to_str().ok())
            .unwrap_or("")
            .trim();
        let env_tok = env_setup_token();
        if !env_tok.is_empty() {
            if !supplied.is_empty() && constant_time_eq(supplied, &env_tok) {
                return Ok(());
            }
            return Err(VlError::Unauthorized(
                "需要首次安装 token：请在容器日志或 secrets/setup-token.txt 查看".into(),
            ));
        }
        let rec = ensure_setup_token(st).await?;
        let exp = rec.get("expires_at").and_then(Value::as_f64).unwrap_or(0.0);
        if exp <= now_unix_secs() {
            return Err(VlError::Unauthorized(
                "安装 token 已过期：请重启容器换发新 token 后重试".into(),
            ));
        }
        let expect_hash = rec.get("hash").and_then(Value::as_str).unwrap_or("");
        if !supplied.is_empty() && constant_time_eq(&hash_token_sha256(supplied), expect_hash) {
            return Ok(());
        }
        return Err(VlError::Unauthorized(
            "需要首次安装 token：请在容器日志或 secrets/setup-token.txt 查看".into(),
        ));
    }
    let _ = require_admin(&st.pool, &st.cfg, headers, conn).await?;
    Ok(())
}

async fn build_setup_state(st: &WebState) -> VlResult<Value> {
    let row = get_state(&st.pool, STATE_KEY).await?;
    let mut done = row
        .as_ref()
        .and_then(|v| v.get("completed"))
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let (works,): (i64,) = sqlx::query_as("SELECT count(*)::bigint FROM works")
        .fetch_one(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("统计作品数失败: {e}")))?;
    let initial_works: i64 = sqlx::query_as::<_, (i64,)>(
        "SELECT count(m.id)::bigint FROM work_source_membership m \
         JOIN base_sources b ON b.id = m.base_source_id \
         WHERE b.source_key = 'initial-snapshot' AND b.visible = TRUE AND b.deleted_at IS NULL",
    )
    .fetch_optional(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("统计初始源作品数失败: {e}")))?
    .map(|(n,)| n)
    .unwrap_or(0);

    let tmdb_row = get_state(&st.pool, "tmdb_settings").await?;
    let tmdb_db_ok = tmdb_row
        .as_ref()
        .and_then(|v| v.get("api_key"))
        .and_then(Value::as_str)
        .map(|s| !s.trim().is_empty())
        .unwrap_or(false);

    let open = wizard_window_open(&st.pool).await?;
    if !done && works > 0 && !open {
        done = true;
    }
    let token_required = !done && open;
    let mut token_expired = false;
    if token_required && env_setup_token().is_empty() {
        let rec = ensure_setup_token(st).await?;
        token_expired = rec.get("expires_at").and_then(Value::as_f64).unwrap_or(0.0) <= now_unix_secs();
    }

    let emby_ok = !st.cfg.emby_new_host.trim().is_empty() && !st.cfg.emby_new_apikey.trim().is_empty();
    let proxy_ok = std::env::var("HTTP_PROXY").ok().map(|s| !s.trim().is_empty()).unwrap_or(false)
        || std::env::var("HTTPS_PROXY").ok().map(|s| !s.trim().is_empty()).unwrap_or(false);

    Ok(json!({
        "completed": done,
        "needs_setup": !done,
        "setup_token_required": token_required,
        "setup_token_expired": token_expired,
        "version": VERSION,
        "works": works,
        "initial_works": initial_works,
        "configured": {
            "emby": emby_ok,
            "moviepilot": !st.cfg.mp_api_token.trim().is_empty(),
            "tmdb": tmdb_db_ok || !st.cfg.tmdb_api_key.trim().is_empty(),
            "api_token_generated": !st.cfg.api_token.trim().is_empty(),
            "proxy": proxy_ok,
        },
    }))
}

async fn setup_status(State(st): State<WebState>) -> VlResult<Json<Value>> {
    Ok(Json(build_setup_state(&st).await?))
}

async fn test_proxy(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<ProxyReq>,
) -> VlResult<Json<Value>> {
    require_setup_admin(&st, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let http_p = body.http_proxy.trim();
    let https_p = body.https_proxy.trim();
    if !http_p.is_empty() {
        validate_upstream_url(http_p).map_err(|e| VlError::BadRequest(format!("HTTP 代理{e}")))?;
    }
    if !https_p.is_empty() {
        validate_upstream_url(https_p).map_err(|e| VlError::BadRequest(format!("HTTPS 代理{e}")))?;
    }
    let has_proxy = !http_p.is_empty() || !https_p.is_empty();
    let mut rc = get_state(&st.pool, "runtime_config")
        .await?
        .and_then(|v| v.as_object().cloned())
        .unwrap_or_default();
    rc.insert("http_proxy".into(), Value::String(http_p.to_string()));
    rc.insert(
        "https_proxy".into(),
        Value::String(if https_p.is_empty() { http_p.to_string() } else { https_p.to_string() }),
    );
    rc.insert("no_proxy".into(), Value::String(body.no_proxy.trim().to_string()));
    set_state(&st.pool, "runtime_config", &Value::Object(rc)).await?;

    Ok(Json(json!({
        "ok": true,
        "saved": true,
        "proxy": has_proxy,
        "probe_status": Value::Null,
        "pending_connector": has_proxy,
    })))
}

async fn test_emby(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<TestReq>,
) -> VlResult<Json<Value>> {
    require_setup_admin(&st, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let base = body.base_url.trim().trim_end_matches('/');
    validate_upstream_url(base).map_err(|e| VlError::BadRequest(format!("Emby 地址{e}")))?;
    let key = body.api_key.trim();
    if key.is_empty() {
        return Err(VlError::BadRequest("请填写 Emby API Key（Emby 后台 → API 密钥新建）".into()));
    }
    let client = vl_connectors::build_direct_client(10)?;
    let info_url = format!("{base}/System/Info");
    let resp = client
        .get(&info_url)
        .header("X-Emby-Token", key)
        .send()
        .await
        .map_err(|e| VlError::BadRequest(format!("连不上 Emby：{e}")))?;
    let code = resp.status().as_u16();
    if code == 401 || code == 403 {
        return Err(VlError::BadRequest("Emby API Key 无效或权限不足，请重新生成后粘贴".into()));
    }
    if code >= 400 {
        return Err(VlError::BadRequest(format!("Emby 返回异常状态码：{code}")));
    }
    let info: Value = resp
        .json()
        .await
        .map_err(|e| VlError::BadRequest(format!("解析 Emby 响应失败：{e}")))?;
    Ok(Json(json!({
        "ok": true,
        "server_name": info.get("ServerName").and_then(Value::as_str).unwrap_or(""),
        "version": info.get("Version").and_then(Value::as_str).unwrap_or(""),
        "libraries": Value::Null,
    })))
}

async fn test_moviepilot(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<TestReq>,
) -> VlResult<Json<Value>> {
    require_setup_admin(&st, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let base = body.base_url.trim().trim_end_matches('/');
    validate_upstream_url(base).map_err(|e| VlError::BadRequest(format!("MoviePilot 地址{e}")))?;
    let token = body.api_key.trim();
    if token.is_empty() {
        return Err(VlError::BadRequest("请填写 MoviePilot API Token".into()));
    }
    let client = vl_connectors::build_direct_client(10)?;
    let url = format!("{base}/api/v1/subscribe/");
    let resp = client
        .get(&url)
        .header("X-API-KEY", token)
        .send()
        .await
        .map_err(|e| VlError::BadRequest(format!("连不上 MoviePilot：{e}")))?;
    let code = resp.status().as_u16();
    if code == 401 || code == 403 {
        return Err(VlError::BadRequest("MoviePilot Token 无效".into()));
    }
    if code >= 400 {
        return Err(VlError::BadRequest(format!("MoviePilot 返回异常状态码：{code}")));
    }
    let data: Value = resp
        .json()
        .await
        .map_err(|e| VlError::BadRequest(format!("解析 MoviePilot 响应失败：{e}")))?;
    let count = data
        .get("data")
        .and_then(Value::as_array)
        .or_else(|| data.as_array())
        .map(|a| a.len());
    Ok(Json(json!({ "ok": true, "subscriptions": count })))
}

async fn test_tmdb(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<TestReq>,
) -> VlResult<Json<Value>> {
    require_setup_admin(&st, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let key = body.api_key.trim();
    if key.is_empty() {
        return Err(VlError::BadRequest("请填写 TMDB API Key".into()));
    }
    let client = vl_connectors::build_direct_client(10)?;
    let resp = client
        .get("https://api.themoviedb.org/3/configuration")
        .query(&[("api_key", key)])
        .send()
        .await
        .map_err(|e| VlError::BadRequest(format!("TMDB 连通失败（可能需要代理）：{e}")))?;
    let code = resp.status().as_u16();
    if code == 401 || code == 403 {
        return Err(VlError::BadRequest("TMDB API Key 无效".into()));
    }
    if code >= 400 {
        return Err(VlError::BadRequest(format!("TMDB 返回异常状态码：{code}")));
    }
    Ok(Json(json!({ "ok": true })))
}

async fn complete_setup(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<CompleteReq>,
) -> VlResult<Json<Value>> {
    require_setup_admin(&st, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let vals = body.values.as_object();
    let host_in = vals.and_then(|o| o.get("emby_new_host")).and_then(Value::as_str).unwrap_or("").trim();
    let key_in = vals.and_then(|o| o.get("emby_new_apikey")).and_then(Value::as_str).unwrap_or("").trim();
    let host = if host_in.is_empty() { st.cfg.emby_new_host.as_str() } else { host_in };
    let key = if key_in.is_empty() { st.cfg.emby_new_apikey.as_str() } else { key_in };
    let emby_filled = !host_in.is_empty() || !key_in.is_empty();
    let emby_configured = !host.trim().is_empty() && !key.trim().is_empty();

    if emby_filled && !(!host_in.is_empty() && !key_in.is_empty()) && !emby_configured {
        return Err(VlError::BadRequest(
            "基本盘 Emby 地址和 API Key 要么都填、要么都留空跳过（跳过后可在设置页补）".into(),
        ));
    }
    if emby_configured {
        validate_upstream_url(host).map_err(|e| VlError::BadRequest(format!("Emby 地址{e}")))?;
    }

    let mut warnings = Vec::new();
    if !emby_configured {
        warnings.push("未配置基本盘 Emby：已跳过。当前只能看内置初始源的影视资源，之后可在「设置与维护 → 基本盘 Emby」补填。");
    }
    let proxy_filled = vals
        .and_then(|o| o.get("http_proxy").or_else(|| o.get("https_proxy")))
        .and_then(Value::as_str)
        .map(|s| !s.trim().is_empty())
        .unwrap_or(false)
        || std::env::var("HTTP_PROXY").ok().map(|s| !s.trim().is_empty()).unwrap_or(false);
    if !proxy_filled {
        warnings.push("未配置网络代理：已跳过。TMDB 元数据、海报、Trakt 等外网资源信息获取可能受影响。");
    }

    if let Some(obj) = vals {
        let mut rc = get_state(&st.pool, "runtime_config")
            .await?
            .and_then(|v| v.as_object().cloned())
            .unwrap_or_default();
        for (k, v) in obj {
            rc.insert(k.clone(), v.clone());
        }
        set_state(&st.pool, "runtime_config", &Value::Object(rc)).await?;
    }

    set_state(
        &st.pool,
        STATE_KEY,
        &json!({
            "completed": true,
            "version": VERSION,
            "emby_configured": emby_configured,
            "proxy_configured": proxy_filled,
        }),
    )
    .await?;

    // 向导完成即销毁一次性安装 token
    sqlx::query("DELETE FROM app_state WHERE key = $1")
        .bind(TOKEN_KEY)
        .execute(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("销毁安装 token 失败: {e}")))?;
    let _ = tokio::fs::remove_file(st.cfg.secret_dir.join("setup-token.txt")).await;

    let sync = json!({
        "started": false,
        "reason": if emby_configured && body.start_sync {
            "首轮同步调度器待主服务接线触发"
        } else if !emby_configured {
            "未配置基本盘 Emby，已跳过首次同步"
        } else {
            "未要求同步"
        }
    });

    let status = build_setup_state(&st).await?;
    Ok(Json(json!({
        "ok": true,
        "sync": sync,
        "warnings": warnings,
        "emby_configured": emby_configured,
        "proxy_configured": proxy_filled,
        "base_registered": false,
        "server_name": "",
        "status": status,
    })))
}

async fn sync_status(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
) -> VlResult<Json<Value>> {
    require_setup_admin(&st, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let row: Option<(Uuid, String, bool, Value, String)> = sqlx::query_as(
        "SELECT run_id, status, complete, counts, COALESCE(error, '') \
         FROM sync_runs ORDER BY started_at DESC LIMIT 1",
    )
    .fetch_optional(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询同步状态失败: {e}")))?;

    match row {
        Some((run_id, status, complete, counts, error)) => Ok(Json(json!({
            "running": status == "running",
            "run_id": run_id.to_string(),
            "status": status,
            "complete": complete,
            "counts": counts,
            "error": error,
        }))),
        None => Ok(Json(json!({
            "running": false,
            "status": "idle",
        }))),
    }
}

async fn get_license_status() -> Json<Value> {
    Json(json!({
        "enforcement": false,
        "edition": "open-source",
        "phase": "active",
        "valid_until": Value::Null,
        "note": "Virtual Library 全部功能可用，无需激活。",
    }))
}
