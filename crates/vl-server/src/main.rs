use std::convert::Infallible;
use std::future::Future;
use std::net::SocketAddr;
use std::path::{Component, Path, PathBuf};
use std::pin::Pin;
use std::sync::Arc;
use std::task::{Context, Poll};
use std::time::Instant;

use axum::body::Body;
use axum::extract::Request;
use axum::http::{header, HeaderValue, Method, StatusCode, Uri};
use axum::middleware::{self, Next};
use axum::response::{IntoResponse, Response};
use axum::{Json, Router, ServiceExt};
use serde_json::json;
use tokio::sync::watch;
use tower::{Service, ServiceExt as TowerServiceExt};
use tower_http::compression::CompressionLayer;
use tower_http::services::ServeDir;
use tracing::{info, warn};
use tracing_subscriber::EnvFilter;
use vl_api_emby::{EmbyState, RequestSpace};
use vl_api_web::WebState;
use vl_core::security::redact_query_secrets;
use vl_core::{strip_space_prefix, AppConfig, PrefixMatch, VERSION};
use vl_db::{check_schema_version, create_pool};
use vl_domain::SharedCache;

/// 最外层空间前缀重写器：在 Axum Router 匹配**之前**剥离 `/regular`、`/midnight`、`/AV`
/// 并拦截已停用的 `/full` / `/全库` 返回 404（红线 1 & v3.5.80）。
#[derive(Clone)]
struct SpacePrefixService {
    inner: Router,
}

impl Service<Request<Body>> for SpacePrefixService {
    type Response = Response;
    type Error = Infallible;
    type Future = Pin<Box<dyn Future<Output = Result<Response, Infallible>> + Send>>;

    fn poll_ready(&mut self, cx: &mut Context<'_>) -> Poll<Result<(), Self::Error>> {
        Service::<Request<Body>>::poll_ready(&mut self.inner, cx)
    }

    fn call(&mut self, mut req: Request<Body>) -> Self::Future {
        let raw_path = req.uri().path().to_string();
        let decoded_check = raw_path
            .replace("%E5%85%A8%E5%BA%93", "全库")
            .replace("%e5%85%a8%e5%ba%93", "全库");

        match strip_space_prefix(&decoded_check) {
            PrefixMatch::DeprecatedFull => {
                let resp = (
                    StatusCode::NOT_FOUND,
                    Json(json!({
                        "detail": "/full 与 /全库 全库入口已停用（v3.5.80），请改用 /regular、/midnight 或 /AV"
                    })),
                )
                    .into_response();
                return Box::pin(async move { Ok(resp) });
            }
            PrefixMatch::Matched { space, stripped_path } => {
                let new_paq = match req.uri().query() {
                    Some(q) => format!("{stripped_path}?{q}"),
                    None => stripped_path,
                };
                if let Ok(new_uri) = new_paq.parse::<Uri>() {
                    *req.uri_mut() = new_uri;
                }
                req.extensions_mut().insert(RequestSpace(space));
            }
            PrefixMatch::None => {}
        }

        let mut inner = self.inner.clone();
        Box::pin(async move { inner.call(req).await })
    }
}

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    tracing_subscriber::fmt()
        .with_env_filter(
            EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| EnvFilter::new("info,sqlx=warn")),
        )
        .init();

    let mut cfg = AppConfig::from_env();
    info!("启动 Virtual Library RS v{}", VERSION);

    // 密钥目录权限加固（目录 700 / 密钥文件 600）与存量密文启动自检
    let key_present = vl_core::vault::ensure_secret_permissions(&cfg.secret_dir);
    if !key_present {
        warn!(
            secret_dir = %cfg.secret_dir.display(),
            "未检测到 provider-password.key（请确认已挂载 ./data/secrets:/data/secrets；首次运行保存凭据时将自动生成）"
        );
    }

    let pool = create_pool(&cfg.database_url, cfg.db_max_connections).await?;
    match check_schema_version(&pool).await {
        Ok((alembic, schema)) => info!(?alembic, ?schema, "数据库 Schema 自检通过"),
        Err(e) => warn!("数据库 Schema 自检告警（继续运行）：{e}"),
    }

    // 启动时从 app_state['runtime_config'] 回填页面持久化的运行时配置与解密后的密钥，并扫描失密密文
    let mut broken: Vec<String> = Vec::new();
    if let Ok(Some(rt_val)) = vl_db::repo::app_state::get_state(&pool, "runtime_config").await {
        if let Some(obj) = rt_val.as_object() {
            let get_str = |k: &str| {
                obj.get(k)
                    .and_then(|v| v.as_str())
                    .map(str::trim)
                    .filter(|s| !s.is_empty())
                    .map(ToString::to_string)
            };
            if let Some(v) = get_str("emby_new_host") {
                cfg.emby_new_host = v;
            }
            if let Some(v) = get_str("mp_base_url") {
                cfg.mp_base_url = v;
            }
            if let Some(v) = get_str("emby_server_name") {
                cfg.emby_server_name = v;
            }
            if let Some(v) = get_str("emby_username") {
                cfg.emby_username = v;
            }
            if let Some(v) = get_str("mount_lan_host") {
                cfg.mount_lan_host = v;
            }
            if let Some(v) = get_str("mount_tailscale_host") {
                cfg.mount_tailscale_host = v;
            }
            if let Some(v) = obj.get("sync_interval_hours").and_then(|v| v.as_u64()) {
                if (1..=168).contains(&v) {
                    cfg.sync_interval_hours = v;
                }
            }
            if let Some(v) = obj.get("mp_sync_interval_minutes").and_then(|v| v.as_u64()) {
                if (5..=1440).contains(&v) {
                    cfg.mp_sync_interval_minutes = v;
                }
            }
            for (k, dst) in [
                ("emby_new_apikey", &mut cfg.emby_new_apikey),
                ("mp_api_token", &mut cfg.mp_api_token),
                ("emby_password", &mut cfg.emby_password),
            ] {
                if let Some(raw) = get_str(k) {
                    match vl_core::vault::inspect_secret_status(Some(&cfg.secret_dir), &raw) {
                        vl_core::vault::SecretDecodeState::Ok(plain) => {
                            *dst = plain;
                        }
                        vl_core::vault::SecretDecodeState::DecryptFailed => {
                            broken.push(format!("runtime_config({k})"));
                        }
                        vl_core::vault::SecretDecodeState::Empty => {}
                    }
                }
            }
        }
    }

    // 检查数据库中已存在的媒体源加密凭据是否能被当前密钥正常解密（失败时明确告警提示重填，绝不静默丢配置）
    if let Ok(rows) = vl_db::sqlx::query_as::<_, (String, serde_json::Value)>(
        "SELECT name, COALESCE(config_json, '{}'::jsonb) FROM sources WHERE enabled = TRUE",
    )
    .fetch_all(&pool)
    .await
    {
        for (name, cjson) in rows {
            for field in ["access_token_enc", "password_enc"] {
                if let Some(raw) = cjson.get(field).and_then(|v| v.as_str()) {
                    if matches!(
                        vl_core::vault::inspect_secret_status(Some(&cfg.secret_dir), raw),
                        vl_core::vault::SecretDecodeState::DecryptFailed
                    ) {
                        broken.push(format!("{name}({field})"));
                    }
                }
            }
        }
    }
    if !broken.is_empty() {
        tracing::error!(
            secret_dir = %cfg.secret_dir.display(),
            affected = ?broken,
            "检测到旧加密凭据无法解密（密钥丢失或不匹配）：请检查 ./data/secrets:/data/secrets 挂载，或在页面重新填写 Emby API Key"
        );
    }

    // P1 幂等启动迁移：存量「已收藏且未看过」平滑同步标为 watch_status='want'，实现想看与收藏彻底解耦
    vl_api_web::core_routes::run_p1_watch_favorite_migration(&pool).await;
    // P2A 幂等启动迁移：AI 2.0 多 Provider 表 + 存量 Gemini 映射 + 脱敏反馈工单表与 F-50 默认公告
    vl_api_web::ext::ai_providers::run_p2a_ai_providers_migration(&pool, &cfg).await;
    vl_api_web::ext::feedback::run_p2a_feedback_migration(&pool).await;
    // P2B + P3 幂等启动迁移：AI 动作卡与任务表 + Sync Delta 增量日志与冲突备份表 + 多用户儿童模式列
    vl_api_web::ext::ai_actions::run_p2b_ai_actions_migration(&pool).await;
    vl_api_web::ext::sync_delta::run_p3_sync_delta_migration(&pool).await;
    vl_db::repo::auth::run_p3_kids_mode_migration(&pool).await;

    let cache = SharedCache::new(10_000, 120);
    let (shutdown_tx, shutdown_rx) = watch::channel(false);

    let job_pool = pool.clone();
    let job_cfg = cfg.clone();
    let job_cache = cache.clone();
    let job_handle = tokio::spawn(async move {
        vl_jobs::run_scheduler(job_pool, job_cfg, job_cache, shutdown_rx).await;
    });

    let emby_state = EmbyState {
        pool: pool.clone(),
        cfg: cfg.clone(),
        cache: cache.clone(),
    };
    let web_state = WebState {
        pool,
        cfg: cfg.clone(),
        cache,
    };

    let static_dir = cfg.static_dir.clone();
    let v3_index = static_dir.join("v3").join("index.html");
    let fallback_ctx = Arc::new(FallbackCtx {
        static_dir: static_dir.clone(),
        v3_index,
    });

    let app = Router::new()
        .merge(vl_api_web::router(web_state))
        .merge(vl_api_emby::router(emby_state))
        .nest_service("/assets", ServeDir::new(static_dir.join("v3").join("assets")))
        .fallback(move |req: Request<Body>| {
            let ctx = fallback_ctx.clone();
            async move { gateway_fallback(ctx, req).await }
        })
        .layer(middleware::from_fn(security_headers_and_redacted_log))
        .layer(CompressionLayer::new());

    let addr: SocketAddr = cfg.bind_addr.parse()?;
    info!("HTTP 服务监听 http://{}", addr);
    let listener = tokio::net::TcpListener::bind(addr).await?;

    let svc = SpacePrefixService { inner: app };
    axum::serve(listener, svc.into_make_service_with_connect_info::<SocketAddr>())
        .with_graceful_shutdown(shutdown_signal(shutdown_tx))
        .await?;

    let _ = job_handle.await;
    info!("Virtual Library RS 已优雅退出");
    Ok(())
}

struct FallbackCtx {
    static_dir: PathBuf,
    v3_index: PathBuf,
}

/// 严格校验相对静态路径，禁止 `..`、绝对前缀、空字节或路径穿越。
fn safe_relative_path(raw_path: &str) -> Option<PathBuf> {
    let trimmed = raw_path.trim_start_matches('/');
    if trimmed.is_empty() || trimmed.contains('\0') || trimmed.contains('\\') {
        return None;
    }
    let mut out = PathBuf::new();
    for comp in Path::new(trimmed).components() {
        match comp {
            Component::Normal(seg) => out.push(seg),
            Component::CurDir => {}
            _ => return None,
        }
    }
    if out.as_os_str().is_empty() {
        None
    } else {
        Some(out)
    }
}

/// 统一网关兜底：
/// - `/api/*`：所有 HTTP Method 一律返回 `404 NOT_FOUND` JSON（绝不返回 HTML 或 405）；
/// - `/emby/*`：保留无空间前缀 410 / 有空间前缀 404 JSON 语义；
/// - 其余 `GET`/`HEAD`：命中 `static_dir` 下真实静态文件则直接返回，否则 `200 OK` 返回 `v3/index.html`（SPA 刷新零 404）。
async fn gateway_fallback(ctx: Arc<FallbackCtx>, req: Request<Body>) -> Response {
    let path = req.uri().path();
    let lower = path.to_ascii_lowercase();

    // 1. /api/* 统一 JSON 404
    if lower == "/api" || lower.starts_with("/api/") {
        return (
            StatusCode::NOT_FOUND,
            Json(json!({ "detail": "接口未找到" })),
        )
            .into_response();
    }

    // 2. /emby/* 保持 410/404 语义，绝不落入 SPA HTML
    if lower == "/emby" || lower.starts_with("/emby/") {
        if req.extensions().get::<RequestSpace>().is_none() {
            return (
                StatusCode::GONE,
                Json(json!({
                    "detail": "旧地址已停用，请使用常规 (/regular)、午夜 (/midnight) 或 AV (/AV) 独立入口"
                })),
            )
                .into_response();
        }
        return (
            StatusCode::NOT_FOUND,
            Json(json!({ "detail": "Emby 接口未找到" })),
        )
            .into_response();
    }

    // 3. 非 GET/HEAD 未知路径返回 JSON 404
    let method = req.method().clone();
    if method != Method::GET && method != Method::HEAD {
        return (
            StatusCode::NOT_FOUND,
            Json(json!({ "detail": "接口未找到" })),
        )
            .into_response();
    }

    // 4. 优先检查 static_dir 下是否存在真实静态文件（根目录 `/` 及 `/v3` 路由直接走 V3 SPA 入口）
    if let Some(rel) = safe_relative_path(path) {
        let candidate = ctx.static_dir.join(&rel);
        if tokio::fs::metadata(&candidate)
            .await
            .map(|m| m.is_file())
            .unwrap_or(false)
        {
            let svc = ServeDir::new(&ctx.static_dir);
            if let Ok(resp) = svc.oneshot(req).await {
                return resp.into_response();
            }
        }
    }

    // 5. SPA 刷新兜底：200 OK + text/html; charset=utf-8 + v3/index.html
    match tokio::fs::read(&ctx.v3_index).await {
        Ok(bytes) => {
            let len = bytes.len();
            let body = if method == Method::HEAD {
                Body::empty()
            } else {
                Body::from(bytes)
            };
            let mut resp = Response::new(body);
            *resp.status_mut() = StatusCode::OK;
            let hdrs = resp.headers_mut();
            hdrs.insert(
                header::CONTENT_TYPE,
                HeaderValue::from_static("text/html; charset=utf-8"),
            );
            hdrs.insert(header::CACHE_CONTROL, HeaderValue::from_static("no-cache"));
            if let Ok(v) = HeaderValue::from_str(&len.to_string()) {
                hdrs.insert(header::CONTENT_LENGTH, v);
            }
            resp
        }
        Err(_) => (
            StatusCode::SERVICE_UNAVAILABLE,
            Json(json!({ "detail": "前端静态资源尚未就绪" })),
        )
            .into_response(),
    }
}

/// 基础安全响应头 + 查询串密钥脱敏访问日志（`?token=` / `?api_key=` 绝不落明文）。
async fn security_headers_and_redacted_log(req: Request<Body>, next: Next) -> Response {
    let method = req.method().clone();
    let safe_uri = redact_query_secrets(&req.uri().to_string());
    let start = Instant::now();
    let mut resp = next.run(req).await;
    let ms = start.elapsed().as_millis();
    let status = resp.status().as_u16();
    info!(%method, uri = %safe_uri, status, elapsed_ms = ms, "http");

    let headers = resp.headers_mut();
    headers.insert(
        header::X_CONTENT_TYPE_OPTIONS,
        HeaderValue::from_static("nosniff"),
    );
    headers.insert(
        header::X_FRAME_OPTIONS,
        HeaderValue::from_static("SAMEORIGIN"),
    );
    headers.insert(
        header::REFERRER_POLICY,
        HeaderValue::from_static("strict-origin-when-cross-origin"),
    );
    resp
}

async fn shutdown_signal(tx: watch::Sender<bool>) {
    let ctrl_c = async {
        let _ = tokio::signal::ctrl_c().await;
    };
    #[cfg(unix)]
    let terminate = async {
        if let Ok(mut sig) = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate()) {
            sig.recv().await;
        }
    };
    #[cfg(not(unix))]
    let terminate = std::future::pending::<()>();

    tokio::select! {
        _ = ctrl_c => {},
        _ = terminate => {},
    }
    let _ = tx.send(true);
}
