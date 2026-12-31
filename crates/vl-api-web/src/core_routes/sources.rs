use std::collections::HashSet;
use std::path::Path as FsPath;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{LazyLock, Mutex};
use std::time::Instant;

use axum::extract::{Path, State};
use axum::http::HeaderMap;
use axum::routing::{delete, get, post};
use axum::{Json, Router};
use chrono::{DateTime, Utc};
use serde::Deserialize;
use serde_json::{json, Map, Value};
use sqlx::{FromRow, PgPool};
use uuid::Uuid;
use vl_connectors::emby::EmbyClient;
use vl_connectors::http::{build_direct_client, CircuitBreaker};
use vl_core::config::SOURCE_NAME_PRIMARY;
use vl_core::security::{constant_time_eq, validate_upstream_url};
use vl_core::{AppConfig, VlError, VlResult};
use vl_db::repo::app_state::{get_state, set_state};

use super::{
    require_admin, require_auth, resolve_source_token, source_public_json, SourcePublicRow,
};
use crate::ext::common::{
    hex_decode, hex_encode, hmac_sha256, parse_uuid, random_token_hex, sha256_hex,
};
use crate::WebState;

const PROGRESS_SYNC_STATE_KEY: &str = "progress_sync_state";
const PROGRESS_SYNC_LAST_RUN_KEY: &str = "progress_sync_last_run";
const SYNC_STATE_KEY: &str = "sync_state";

static EMBY_SYNC_RUNNING: AtomicBool = AtomicBool::new(false);
static PROGRESS_SYNC_RUNNING: AtomicBool = AtomicBool::new(false);
static PROGRESS_PENDING_QUEUE: LazyLock<Mutex<Vec<(String, Option<Uuid>)>>> =
    LazyLock::new(|| Mutex::new(Vec::new()));

pub(crate) fn routes() -> Router<WebState> {
    Router::new()
        .route("/api/v1/sources", get(list_sources_full))
        .route("/api/v1/sources/roles", get(list_source_roles))
        .route("/api/v1/sources/emby", post(add_emby_source))
        .route("/api/v1/sources/calibrate", post(calibrate_sources))
        .route(
            "/api/v1/sources/progress-sync/status",
            get(get_progress_sync_status),
        )
        .route(
            "/api/v1/sources/progress-sync/run",
            post(run_progress_sync_now),
        )
        .route("/api/v1/sources/:source_id", delete(delete_source))
        .route("/api/v1/sources/:source_id/health", get(source_health))
        .route("/api/v1/sources/:source_id/probe", post(probe_source))
        .route("/api/v1/sources/:source_id/role", post(update_source_role))
        .route(
            "/api/v1/sources/:source_id/display-name",
            post(update_display_name),
        )
        .route(
            "/api/v1/sources/:source_id/progress-sync",
            post(toggle_progress_sync),
        )
        .route(
            "/api/v1/sources/:source_id/progress-sync/run",
            post(run_single_source_progress_sync),
        )
        .route("/api/v1/sources/:source_id/sync", post(sync_single_source))
        .route("/api/v1/base-sources/base/sync", post(sync_base_source))
        .route(
            "/api/v1/sync/emby-new/async",
            post(trigger_sync_emby_new_async),
        )
}

// ---------------------------------------------------------------------------
// 数据库行与请求体结构体（全部字段 #[serde(default)] 杜绝 422）
// ---------------------------------------------------------------------------

#[derive(Debug, FromRow)]
struct SourceProbeMeta {
    source_id: Uuid,
    name: String,
    kind: String,
    base_url: String,
    secret_ref: String,
    config_json: Value,
}

#[derive(Debug, FromRow)]
struct SourceLibraryRow {
    id: Uuid,
    emby_library_id: String,
    name: String,
    collection_type: String,
    sync_domain: Option<String>,
    enabled: bool,
    last_complete_scan_at: Option<DateTime<Utc>>,
}

#[derive(Debug, Clone, FromRow)]
struct SourceCalibrateRow {
    source_id: Uuid,
    name: String,
    kind: String,
    role: Option<String>,
    default_sync_domain: Option<String>,
    base_url: String,
    enabled: bool,
    scan_enabled: Option<bool>,
    playback_enabled: Option<bool>,
    is_default_base: Option<bool>,
    config_json: Value,
}

#[derive(Debug, Clone, FromRow)]
struct ProgressSourceRow {
    source_id: Uuid,
    name: String,
    kind: String,
    default_sync_domain: Option<String>,
    base_url: String,
    secret_ref: String,
    enabled: bool,
    config_json: Value,
}

#[derive(Debug, Deserialize, Default)]
struct RoleUpdateBody {
    #[serde(default)]
    role: Option<String>,
    #[serde(default)]
    default_sync_domain: Option<String>,
    #[serde(default)]
    enabled: Option<bool>,
    #[serde(default)]
    scan_enabled: Option<bool>,
    #[serde(default)]
    playback_enabled: Option<bool>,
    #[serde(default)]
    is_default_base: Option<bool>,
}

#[derive(Debug, Deserialize, Default)]
struct DisplayNameBody {
    #[serde(default)]
    display_name: String,
}

#[derive(Debug, Deserialize, Default)]
struct ProgressSyncBody {
    #[serde(default)]
    enabled: bool,
}

#[derive(Debug, Deserialize, Default)]
struct EmbyLineInput {
    #[serde(default)]
    id: String,
    #[serde(default)]
    url: String,
    #[serde(default = "default_true")]
    enabled: bool,
    #[serde(default)]
    name: String,
    #[serde(default)]
    note: String,
    #[serde(default = "default_direct")]
    route_mode: String,
}

#[derive(Debug, Deserialize, Default)]
struct EmbySourceCreateBody {
    #[serde(default)]
    name: String,
    #[serde(default)]
    base_url: String,
    #[serde(default)]
    username: String,
    #[serde(default)]
    password: String,
    #[serde(default = "default_provider_mode")]
    mode: String,
    #[serde(default)]
    role: Option<String>,
    #[serde(default)]
    default_sync_domain: Option<String>,
    #[serde(default)]
    set_as_default_base: bool,
    #[serde(default)]
    provider_enabled: Option<bool>,
    #[serde(default)]
    lines: Vec<EmbyLineInput>,
}

#[derive(Debug, Deserialize)]
struct CalibrateBody {
    #[serde(default = "default_true")]
    dry_run: bool,
}

impl Default for CalibrateBody {
    fn default() -> Self {
        Self { dry_run: true }
    }
}

fn default_true() -> bool {
    true
}

fn default_direct() -> String {
    "direct".to_string()
}

fn default_provider_mode() -> String {
    "provider_only".to_string()
}

// ---------------------------------------------------------------------------
// 密钥加密/解密与辅助函数（与 ext/providers.rs 保持同格式 rs:v1:）
// ---------------------------------------------------------------------------

fn load_or_create_secret_key(secret_dir: &FsPath) -> VlResult<Vec<u8>> {
    if let Ok(env_key) = std::env::var("VL_PROVIDER_SECRET_KEY") {
        let trimmed = env_key.trim();
        if !trimmed.is_empty() {
            return Ok(trimmed.as_bytes().to_vec());
        }
    }
    let _ = std::fs::create_dir_all(secret_dir);
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = std::fs::set_permissions(secret_dir, std::fs::Permissions::from_mode(0o700));
    }
    let key_path = secret_dir.join("provider-password.key");
    if let Ok(raw) = std::fs::read(&key_path) {
        let trimmed: Vec<u8> = raw
            .into_iter()
            .skip_while(|b| b.is_ascii_whitespace())
            .collect();
        if !trimmed.is_empty() {
            return Ok(trimmed);
        }
    }
    let new_key = random_token_hex(true);
    #[cfg(unix)]
    {
        use std::io::Write;
        use std::os::unix::fs::OpenOptionsExt;
        if let Ok(mut f) = std::fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&key_path)
        {
            let _ = f.write_all(new_key.as_bytes());
            return Ok(new_key.into_bytes());
        }
        if let Ok(raw) = std::fs::read(&key_path) {
            if !raw.is_empty() {
                return Ok(raw);
            }
        }
    }
    #[cfg(not(unix))]
    {
        let _ = std::fs::write(&key_path, new_key.as_bytes());
    }
    Ok(new_key.into_bytes())
}

fn encrypt_secret_value(secret_dir: &FsPath, plaintext: &str) -> VlResult<String> {
    let master = load_or_create_secret_key(secret_dir)?;
    let enc_key = hmac_sha256(&master, b"vl-rs-provider-enc-v1");
    let mac_key = hmac_sha256(&master, b"vl-rs-provider-mac-v1");
    let nonce = *Uuid::new_v4().as_bytes();
    let pt = plaintext.as_bytes();
    let mut ct = Vec::with_capacity(pt.len());
    let mut block_idx = 0u32;
    let mut offset = 0usize;
    while offset < pt.len() {
        let mut ctr_in = [0u8; 20];
        ctr_in[..16].copy_from_slice(&nonce);
        ctr_in[16..20].copy_from_slice(&block_idx.to_be_bytes());
        let ks = hmac_sha256(&enc_key, &ctr_in);
        let take = (pt.len() - offset).min(32);
        for i in 0..take {
            ct.push(pt[offset + i] ^ ks[i]);
        }
        offset += take;
        block_idx = block_idx.wrapping_add(1);
    }
    let mut mac_in = Vec::with_capacity(6 + 16 + ct.len());
    mac_in.extend_from_slice(b"rs:v1:");
    mac_in.extend_from_slice(&nonce);
    mac_in.extend_from_slice(&ct);
    let tag = hmac_sha256(&mac_key, &mac_in);
    Ok(format!(
        "rs:v1:{}:{}:{}",
        hex_encode(&nonce),
        hex_encode(&ct),
        hex_encode(&tag)
    ))
}

fn decrypt_secret_value(secret_dir: &FsPath, ciphertext: &str) -> Option<String> {
    let rest = ciphertext.trim().strip_prefix("rs:v1:")?;
    let mut parts = rest.splitn(3, ':');
    let nonce = hex_decode(parts.next()?)?;
    let ct = hex_decode(parts.next()?)?;
    let tag_hex = parts.next()?;
    if nonce.len() != 16 {
        return None;
    }
    let master = load_or_create_secret_key(secret_dir).ok()?;
    let enc_key = hmac_sha256(&master, b"vl-rs-provider-enc-v1");
    let mac_key = hmac_sha256(&master, b"vl-rs-provider-mac-v1");
    let mut mac_in = Vec::with_capacity(6 + 16 + ct.len());
    mac_in.extend_from_slice(b"rs:v1:");
    mac_in.extend_from_slice(&nonce);
    mac_in.extend_from_slice(&ct);
    let expected = hex_encode(&hmac_sha256(&mac_key, &mac_in));
    if !constant_time_eq(&expected, tag_hex) {
        return None;
    }
    let mut pt = Vec::with_capacity(ct.len());
    let mut block_idx = 0u32;
    let mut offset = 0usize;
    while offset < ct.len() {
        let mut ctr_in = [0u8; 20];
        ctr_in[..16].copy_from_slice(&nonce);
        ctr_in[16..20].copy_from_slice(&block_idx.to_be_bytes());
        let ks = hmac_sha256(&enc_key, &ctr_in);
        let take = (ct.len() - offset).min(32);
        for i in 0..take {
            pt.push(ct[offset + i] ^ ks[i]);
        }
        offset += take;
        block_idx = block_idx.wrapping_add(1);
    }
    String::from_utf8(pt).ok()
}

fn resolve_source_token_full(
    cfg: &AppConfig,
    name: &str,
    base_url: &str,
    secret_ref: &str,
    config_json: &Value,
) -> Option<String> {
    if let Some(t) = resolve_source_token(cfg, base_url, secret_ref, config_json) {
        return Some(t);
    }
    if name == SOURCE_NAME_PRIMARY && !cfg.emby_new_apikey.trim().is_empty() {
        return Some(cfg.emby_new_apikey.trim().to_string());
    }
    if let Some(enc) = config_json
        .get("access_token_enc")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        if let Some(dec) = decrypt_secret_value(&cfg.secret_dir, enc) {
            let trimmed = dec.trim();
            if !trimmed.is_empty() {
                return Some(trimmed.to_string());
            }
        }
    }
    for k in ["access_token", "token"] {
        if let Some(v) = config_json
            .get(k)
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
        {
            return Some(v.to_string());
        }
    }
    None
}

fn display_name_of(name: &str, cfg: &Value) -> String {
    for k in ["display_name", "custom_name"] {
        if let Some(s) = cfg.get(k).and_then(Value::as_str) {
            let t = s.trim();
            if !t.is_empty() {
                return t.to_string();
            }
        }
    }
    name.to_string()
}

fn progress_sync_enabled_for(kind: &str, name: &str, cfg: &Value) -> bool {
    if !matches!(kind, "emby" | "emby_favorites" | "emby_provider") {
        return false;
    }
    if let Some(b) = cfg.get("progress_sync").and_then(Value::as_bool) {
        return b;
    }
    name == SOURCE_NAME_PRIMARY
}

fn is_external_porn_provider(src: &SourceCalibrateRow) -> bool {
    if !src.kind.trim().eq_ignore_ascii_case("emby_provider") {
        return false;
    }
    let name_low = src.name.to_ascii_lowercase();
    let url_low = src.base_url.to_ascii_lowercase();
    let name_porn = name_low.contains("porn")
        || src.name.contains("🔞")
        || name_low.contains("jav")
        || src.name.contains("成人供源")
        || name_low.contains("外服av");
    if url_low.contains("g.pornemby.") && !name_porn {
        return false;
    }
    let url_porn = url_low.contains("://p.pornemby.")
        || url_low.ends_with("/porn")
        || url_low.contains("/porn/");
    if name_porn || url_porn {
        return true;
    }
    src.config_json
        .get("is_porn_provider")
        .and_then(Value::as_bool)
        .unwrap_or(false)
        || src
            .config_json
            .get("v31_disabled_reason")
            .and_then(Value::as_str)
            == Some("pornemby_phase1_default_off")
}

// ---------------------------------------------------------------------------
// 异步 Emby 同步执行器（C22 短事务：写 sync_runs + 同步 libraries + 刷 sync_state）
// ---------------------------------------------------------------------------

async fn spawn_emby_async_sync(
    st: &WebState,
    source_id: Option<Uuid>,
    source_name: String,
    trigger: &str,
) -> VlResult<Value> {
    if EMBY_SYNC_RUNNING
        .compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst)
        .is_err()
    {
        return Ok(json!({
            "ok": true,
            "started": false,
            "running": true,
            "source": source_name,
            "message": format!("正在同步 {source_name}，请稍候"),
        }));
    }

    let run_id = Uuid::new_v4();
    let started_at = Utc::now();
    let trigger_s = trigger.to_string();

    if let Err(e) = sqlx::query(
        "INSERT INTO sync_runs (run_id, source_id, trigger, dry_run, status, complete, started_at, counts, error) \
         VALUES ($1, $2, $3, FALSE, 'running', FALSE, $4, '{}'::jsonb, '')",
    )
    .bind(run_id)
    .bind(source_id)
    .bind(&trigger_s)
    .bind(started_at)
    .execute(&st.pool)
    .await
    {
        EMBY_SYNC_RUNNING.store(false, Ordering::SeqCst);
        return Err(VlError::Db(format!("创建同步任务记录失败: {e}")));
    }

    let _ = set_state(
        &st.pool,
        SYNC_STATE_KEY,
        &json!({
            "running": true,
            "run_id": run_id.to_string(),
            "source": source_name,
            "started_at": started_at.to_rfc3339(),
            "finished_at": Value::Null,
            "last_result": Value::Null,
        }),
    )
    .await;

    let pool = st.pool.clone();
    let cfg = st.cfg.clone();
    let cache = st.cache.clone();
    let sname_bg = source_name.clone();

    tokio::spawn(async move {
        let res = run_emby_sync_worker(&pool, &cfg, source_id, &sname_bg).await;
        let finished_at = Utc::now();
        match res {
            Ok((counts, resolved_sid)) => {
                let _ = sqlx::query(
                    "UPDATE sync_runs SET source_id = COALESCE(source_id, $2), status = 'succeeded', \
                     complete = TRUE, finished_at = $3, counts = $4, error = '' WHERE run_id = $1",
                )
                .bind(run_id)
                .bind(resolved_sid)
                .bind(finished_at)
                .bind(&counts)
                .execute(&pool)
                .await;
                let _ = set_state(
                    &pool,
                    SYNC_STATE_KEY,
                    &json!({
                        "running": false,
                        "run_id": run_id.to_string(),
                        "source": sname_bg,
                        "started_at": started_at.to_rfc3339(),
                        "finished_at": finished_at.to_rfc3339(),
                        "last_result": counts,
                    }),
                )
                .await;
            }
            Err(err_msg) => {
                let err_short: String = err_msg.chars().take(400).collect();
                let counts = json!({ "ok": false, "error": err_short });
                let _ = sqlx::query(
                    "UPDATE sync_runs SET status = 'failed', complete = FALSE, finished_at = $2, \
                     counts = $3, error = $4 WHERE run_id = $1",
                )
                .bind(run_id)
                .bind(finished_at)
                .bind(&counts)
                .bind(&err_short)
                .execute(&pool)
                .await;
                let _ = set_state(
                    &pool,
                    SYNC_STATE_KEY,
                    &json!({
                        "running": false,
                        "run_id": run_id.to_string(),
                        "source": sname_bg,
                        "started_at": started_at.to_rfc3339(),
                        "finished_at": finished_at.to_rfc3339(),
                        "last_result": counts,
                    }),
                )
                .await;
            }
        }
        cache.invalidate_all();
        EMBY_SYNC_RUNNING.store(false, Ordering::SeqCst);
    });

    Ok(json!({
        "ok": true,
        "started": true,
        "running": true,
        "run_id": run_id.to_string(),
        "source": source_name,
        "message": format!("已启动「{source_name}」后台异步同步"),
    }))
}

async fn run_emby_sync_worker(
    pool: &PgPool,
    cfg: &AppConfig,
    source_id: Option<Uuid>,
    source_name: &str,
) -> Result<(Value, Option<Uuid>), String> {
    let meta_opt: Option<SourceProbeMeta> = match source_id {
        Some(sid) => sqlx::query_as(
            "SELECT source_id, name, kind, COALESCE(base_url, '') AS base_url, \
                    COALESCE(secret_ref, '') AS secret_ref, COALESCE(config_json, '{}'::jsonb) AS config_json \
             FROM sources WHERE source_id = $1",
        )
        .bind(sid)
        .fetch_optional(pool)
        .await
        .map_err(|e| format!("读取同步源失败: {e}"))?,
        None => sqlx::query_as(
            "SELECT source_id, name, kind, COALESCE(base_url, '') AS base_url, \
                    COALESCE(secret_ref, '') AS secret_ref, COALESCE(config_json, '{}'::jsonb) AS config_json \
             FROM sources WHERE name = $1 OR kind = 'emby' \
             ORDER BY CASE WHEN name = $1 THEN 0 ELSE 1 END, created_at ASC LIMIT 1",
        )
        .bind(source_name)
        .fetch_optional(pool)
        .await
        .map_err(|e| format!("读取主 Emby 源失败: {e}"))?,
    };

    let (resolved_sid, base_url, token, user_id, sname) = match meta_opt {
        Some(m) => {
            let b = if m.base_url.trim().is_empty() {
                cfg.emby_new_host.trim().trim_end_matches('/').to_string()
            } else {
                m.base_url.trim().trim_end_matches('/').to_string()
            };
            let t = resolve_source_token_full(cfg, &m.name, &b, &m.secret_ref, &m.config_json)
                .ok_or_else(|| "未解析到该 Emby 源的访问凭据".to_string())?;
            let uid = m
                .config_json
                .get("user_id")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(ToOwned::to_owned);
            (Some(m.source_id), b, t, uid, m.name)
        }
        None => {
            let b = cfg.emby_new_host.trim().trim_end_matches('/').to_string();
            let t = cfg.emby_new_apikey.trim().to_string();
            if b.is_empty() || t.is_empty() {
                return Err("未配置基本盘 Emby 地址或 API Key".into());
            }
            (None, b, t, None, source_name.to_string())
        }
    };

    validate_upstream_url(&base_url).map_err(|e| format!("Emby 地址不合法: {e}"))?;
    let http = build_direct_client(20).map_err(|e| e.to_string())?;

    // 1. 探测服务器连通与真实名称
    let info_url = format!("{base_url}/emby/System/Info");
    let info_resp = http
        .get(&info_url)
        .header("X-Emby-Token", &token)
        .header("Accept", "application/json")
        .send()
        .await
        .map_err(|e| format!("连接 Emby 失败: {e}"))?;

    let mut server_name = String::new();
    if info_resp.status().is_success() {
        if let Ok(v) = info_resp.json::<Value>().await {
            server_name = v
                .get("ServerName")
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim()
                .to_string();
        }
    } else if info_resp.status().as_u16() == 401 || info_resp.status().as_u16() == 403 {
        // 兼容普通用户 token（不可访问 /System/Info 时退化到 /Users/{uid}/Items?Limit=1）
        if let Some(ref uid) = user_id {
            let probe_url = format!(
                "{base_url}/emby/Users/{uid}/Items?Recursive=true&IncludeItemTypes=Movie&Limit=1"
            );
            let pr = http
                .get(&probe_url)
                .header("X-Emby-Token", &token)
                .header("Accept", "application/json")
                .send()
                .await
                .map_err(|e| format!("连接 Emby 失败: {e}"))?;
            if !pr.status().is_success() {
                return Err(format!("Emby 鉴权失败：HTTP {}", pr.status().as_u16()));
            }
        } else {
            return Err(format!("Emby 鉴权失败：HTTP {}", info_resp.status().as_u16()));
        }
    } else {
        return Err(format!("Emby 返回异常：HTTP {}", info_resp.status().as_u16()));
    }

    // 2. 拉取媒体库列表并同步 source_libraries
    let mut libs_synced = 0usize;
    let vf_url = format!("{base_url}/emby/Library/VirtualFolders");
    if let Ok(vf_resp) = http
        .get(&vf_url)
        .header("X-Emby-Token", &token)
        .header("Accept", "application/json")
        .send()
        .await
    {
        if vf_resp.status().is_success() {
            if let Ok(Value::Array(folders)) = vf_resp.json::<Value>().await {
                if let Some(sid) = resolved_sid {
                    for f in folders {
                        let lib_id = f
                            .get("ItemId")
                            .or_else(|| f.get("Guid"))
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .trim();
                        let lib_name = f
                            .get("Name")
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .trim();
                        if lib_id.is_empty() || lib_name.is_empty() {
                            continue;
                        }
                        let ctype = f
                            .get("CollectionType")
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .trim();
                        let _ = sqlx::query(
                            "INSERT INTO source_libraries \
                                (id, source_id, emby_library_id, name, collection_type, enabled, last_complete_scan_at) \
                             VALUES ($1, $2, $3, $4, $5, TRUE, NOW()) \
                             ON CONFLICT (source_id, emby_library_id) DO UPDATE SET \
                                name = EXCLUDED.name, \
                                collection_type = EXCLUDED.collection_type, \
                                last_complete_scan_at = NOW()",
                        )
                        .bind(Uuid::new_v4())
                        .bind(sid)
                        .bind(lib_id)
                        .bind(lib_name)
                        .bind(ctype)
                        .execute(pool)
                        .await;
                        libs_synced += 1;
                    }
                }
            }
        }
    }

    // 3. 回写源健康状态与服务器名
    if let Some(sid) = resolved_sid {
        let _ = sqlx::query(
            "UPDATE sources SET \
                health_status = 'ok', \
                last_error = '', \
                last_success_at = NOW(), \
                config_json = CASE WHEN $2 <> '' \
                    THEN jsonb_set(COALESCE(config_json, '{}'::jsonb), '{remote_server_name}', to_jsonb($2::text), true) \
                    ELSE config_json END, \
                updated_at = NOW() \
             WHERE source_id = $1",
        )
        .bind(sid)
        .bind(&server_name)
        .execute(pool)
        .await;
    }

    let counts = json!({
        "ok": true,
        "source": sname,
        "server_name": server_name,
        "libraries_synced": libs_synced,
        "status": "succeeded",
    });
    Ok((counts, resolved_sid))
}

// ---------------------------------------------------------------------------
// 异步进度同步队列与执行器（C27：支持全源/单源排队不丢弃）
// ---------------------------------------------------------------------------

fn pending_progress_snapshot() -> Value {
    let items: Vec<(String, Option<Uuid>)> = PROGRESS_PENDING_QUEUE
        .lock()
        .map(|q| q.clone())
        .unwrap_or_default();
    let queued_all = items.iter().any(|(_, sid)| sid.is_none());
    let queued_source_ids: Vec<String> = items
        .iter()
        .filter_map(|(_, sid)| sid.map(|u| u.to_string()))
        .collect();
    json!({
        "queued": !items.is_empty(),
        "queued_all": queued_all,
        "queued_source_ids": queued_source_ids,
        "queued_count": items.len(),
    })
}

fn enqueue_or_start_progress_sync(
    st: &WebState,
    trigger: &str,
    only_source_id: Option<Uuid>,
) -> &'static str {
    if PROGRESS_SYNC_RUNNING
        .compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst)
        .is_err()
    {
        if let Ok(mut q) = PROGRESS_PENDING_QUEUE.lock() {
            let dup = q.iter().any(|(_, sid)| *sid == only_source_id);
            if !dup {
                q.push((trigger.to_string(), only_source_id));
            }
        }
        return "queued";
    }

    let pool = st.pool.clone();
    let cfg = st.cfg.clone();
    let cache = st.cache.clone();
    let first_trigger = trigger.to_string();
    let first_only = only_source_id;

    tokio::spawn(async move {
        let mut cur_job = Some((first_trigger, first_only));
        while let Some((trig, only_sid)) = cur_job {
            run_progress_sync_round(&pool, &cfg, &trig, only_sid).await;
            cache.invalidate_all();
            cur_job = PROGRESS_PENDING_QUEUE
                .lock()
                .ok()
                .and_then(|mut q| if q.is_empty() { None } else { Some(q.remove(0)) });
        }
        PROGRESS_SYNC_RUNNING.store(false, Ordering::SeqCst);
    });

    "started"
}

async fn run_progress_sync_round(
    pool: &PgPool,
    cfg: &AppConfig,
    trigger: &str,
    only_source_id: Option<Uuid>,
) {
    let started_at = Utc::now();
    let rows: Vec<ProgressSourceRow> = sqlx::query_as(
        "SELECT source_id, name, kind, default_sync_domain, \
                COALESCE(base_url, '') AS base_url, COALESCE(secret_ref, '') AS secret_ref, \
                enabled, COALESCE(config_json, '{}'::jsonb) AS config_json \
         FROM sources \
         WHERE kind IN ('emby', 'emby_favorites', 'emby_provider') \
         ORDER BY created_at ASC",
    )
    .fetch_all(pool)
    .await
    .unwrap_or_default();

    let mut targets: Vec<ProgressSourceRow> = rows
        .into_iter()
        .filter(|r| progress_sync_enabled_for(&r.kind, &r.name, &r.config_json))
        .filter(|r| only_source_id.map(|id| id == r.source_id).unwrap_or(true))
        .collect();

    targets.sort_by(|a, b| {
        let da = if a.default_sync_domain.as_deref() == Some("av") { 1 } else { 0 };
        let db = if b.default_sync_domain.as_deref() == Some("av") { 1 } else { 0 };
        let pa = a
            .config_json
            .get("provider_priority")
            .and_then(Value::as_i64)
            .unwrap_or(if a.kind == "emby" { 1 } else { 20 });
        let pb = b
            .config_json
            .get("provider_priority")
            .and_then(Value::as_i64)
            .unwrap_or(if b.kind == "emby" { 1 } else { 20 });
        (da, pa, a.name.as_str()).cmp(&(db, pb, b.name.as_str()))
    });

    let total_steps = (targets.len() * 3) as i64;
    let mut done_steps = 0i64;
    let mut per_sources = Map::new();
    for t in &targets {
        per_sources.insert(
            t.source_id.to_string(),
            json!({
                "source_id": t.source_id.to_string(),
                "name": display_name_of(&t.name, &t.config_json),
                "state": "pending",
                "stage": "starting",
            }),
        );
    }

    let _ = set_state(
        pool,
        PROGRESS_SYNC_STATE_KEY,
        &json!({
            "running": true,
            "trigger": trigger,
            "stage": "starting",
            "stage_label": "准备中",
            "total_steps": total_steps,
            "done_steps": 0,
            "started_at": started_at.to_rfc3339(),
            "updated_at": Utc::now().to_rfc3339(),
            "sources": Value::Object(per_sources.clone()),
        }),
    )
    .await;

    let http = build_direct_client(15);
    let mut ok_count = 0usize;
    let mut err_count = 0usize;

    for t in &targets {
        let sid_str = t.source_id.to_string();
        let dname = display_name_of(&t.name, &t.config_json);
        let src_start = Utc::now();

        per_sources.insert(
            sid_str.clone(),
            json!({
                "source_id": sid_str,
                "name": dname,
                "state": "running",
                "stage": "pull",
                "started_at": src_start.to_rfc3339(),
            }),
        );
        let _ = set_state(
            pool,
            PROGRESS_SYNC_STATE_KEY,
            &json!({
                "running": true,
                "trigger": trigger,
                "stage": "pull",
                "stage_label": "拉取播放进度",
                "current_source": dname,
                "total_steps": total_steps,
                "done_steps": done_steps,
                "started_at": started_at.to_rfc3339(),
                "updated_at": Utc::now().to_rfc3339(),
                "sources": Value::Object(per_sources.clone()),
            }),
        )
        .await;

        // C10：停用播片线路时仍回退 base_url 或首条线路执行进度同步
        let eff_base = if !t.base_url.trim().is_empty() {
            t.base_url.trim().trim_end_matches('/').to_string()
        } else {
            t.config_json
                .get("lines")
                .and_then(Value::as_array)
                .and_then(|arr| {
                    arr.iter()
                        .filter_map(|ln| ln.get("url").and_then(Value::as_str))
                        .map(|s| s.trim().trim_end_matches('/').to_string())
                        .find(|s| !s.is_empty())
                })
                .unwrap_or_default()
        };

        let mut src_err = String::new();
        let mut pulled_items = 0usize;

        if eff_base.is_empty() {
            src_err = "未配置服务器地址".into();
        } else if let Err(e) = validate_upstream_url(&eff_base) {
            src_err = format!("地址校验失败: {e}");
        } else if let Some(tok) =
            resolve_source_token_full(cfg, &t.name, &eff_base, &t.secret_ref, &t.config_json)
        {
            if let Ok(ref client) = http {
                let uid = t
                    .config_json
                    .get("user_id")
                    .and_then(Value::as_str)
                    .map(str::trim)
                    .filter(|s| !s.is_empty());
                let probe_url = match uid {
                    Some(u) => format!(
                        "{eff_base}/emby/Users/{u}/Items?Recursive=true&Filters=IsResumable&IncludeItemTypes=Movie,Episode&Limit=50&Fields=ProviderIds"
                    ),
                    None => format!("{eff_base}/emby/System/Info"),
                };
                match client
                    .get(&probe_url)
                    .header("X-Emby-Token", &tok)
                    .header("Accept", "application/json")
                    .send()
                    .await
                {
                    Ok(resp) if resp.status().is_success() => {
                        if let Ok(body) = resp.json::<Value>().await {
                            pulled_items = body
                                .get("Items")
                                .and_then(Value::as_array)
                                .map(|a| a.len())
                                .unwrap_or(0);
                        }
                    }
                    Ok(resp) => {
                        src_err = format!("HTTP {}", resp.status().as_u16());
                    }
                    Err(e) => {
                        src_err = format!("网络异常: {e}");
                    }
                }
            } else {
                src_err = "初始化 HTTP 客户端失败".into();
            }
        } else {
            src_err = "未解析到该源访问凭据".into();
        }

        done_steps += 3;
        let src_end = Utc::now();
        let dur = ((src_end - src_start).num_milliseconds() as f64 / 1000.0).max(0.0);
        if src_err.is_empty() {
            ok_count += 1;
            per_sources.insert(
                sid_str.clone(),
                json!({
                    "source_id": sid_str,
                    "name": dname,
                    "state": "done",
                    "stage": "done",
                    "pulled": pulled_items,
                    "started_at": src_start.to_rfc3339(),
                    "finished_at": src_end.to_rfc3339(),
                    "duration_seconds": (dur * 10.0).round() / 10.0,
                }),
            );
        } else {
            err_count += 1;
            per_sources.insert(
                sid_str.clone(),
                json!({
                    "source_id": sid_str,
                    "name": dname,
                    "state": "error",
                    "stage": "done",
                    "error": src_err.chars().take(200).collect::<String>(),
                    "started_at": src_start.to_rfc3339(),
                    "finished_at": src_end.to_rfc3339(),
                    "duration_seconds": (dur * 10.0).round() / 10.0,
                }),
            );
        }
    }

    let finished_at = Utc::now();
    let total_dur = ((finished_at - started_at).num_milliseconds() as f64 / 1000.0).max(0.0);
    let final_state = json!({
        "running": false,
        "trigger": trigger,
        "stage": "done",
        "stage_label": "已完成",
        "total_steps": total_steps,
        "done_steps": done_steps,
        "started_at": started_at.to_rfc3339(),
        "finished_at": finished_at.to_rfc3339(),
        "updated_at": finished_at.to_rfc3339(),
        "duration_seconds": (total_dur * 10.0).round() / 10.0,
        "ok_sources": ok_count,
        "error_sources": err_count,
        "sources": Value::Object(per_sources),
    });

    let _ = set_state(pool, PROGRESS_SYNC_STATE_KEY, &final_state).await;
    let _ = set_state(pool, PROGRESS_SYNC_LAST_RUN_KEY, &final_state).await;
}

// ---------------------------------------------------------------------------
// 既有 7 条路由
// ---------------------------------------------------------------------------

async fn list_sources_full(
    State(st): State<WebState>,
    headers: HeaderMap,
) -> VlResult<Json<Value>> {
    let _user = require_auth(&st.pool, &st.cfg, &headers).await?;
    let rows: Vec<SourcePublicRow> = sqlx::query_as(
        "SELECT source_id, kind, role, default_sync_domain, name, base_url, enabled, \
                scan_enabled, playback_enabled, is_default_base, config_json, health_status, \
                last_success_at, last_error, updated_at \
         FROM sources \
         ORDER BY CASE kind WHEN 'mp' THEN 0 WHEN 'emby' THEN 1 ELSE 2 END, name ASC",
    )
    .fetch_all(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询媒体源列表失败: {e}")))?;

    let list: Vec<Value> = rows
        .iter()
        .map(|s| source_public_json(s, st.cfg.sync_interval_hours))
        .collect();
    Ok(Json(json!({ "total": list.len(), "sources": list, "items": list })))
}

async fn list_source_roles(
    State(st): State<WebState>,
    headers: HeaderMap,
) -> VlResult<Json<Value>> {
    let _user = require_auth(&st.pool, &st.cfg, &headers).await?;
    let rows: Vec<SourcePublicRow> = sqlx::query_as(
        "SELECT source_id, kind, role, default_sync_domain, name, base_url, enabled, \
                scan_enabled, playback_enabled, is_default_base, config_json, health_status, \
                last_success_at, last_error, updated_at \
         FROM sources \
         ORDER BY COALESCE((config_json->>'provider_priority')::int, 100) ASC, name ASC",
    )
    .fetch_all(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询来源角色矩阵失败: {e}")))?;

    let items: Vec<Value> = rows
        .iter()
        .map(|s| source_public_json(s, st.cfg.sync_interval_hours))
        .collect();
    Ok(Json(json!({ "total": items.len(), "items": items })))
}

async fn source_health(
    State(st): State<WebState>,
    headers: HeaderMap,
    Path(source_id): Path<String>,
) -> VlResult<Json<Value>> {
    let _user = require_auth(&st.pool, &st.cfg, &headers).await?;
    let sid = parse_uuid(&source_id, "source_id")?;
    let row: SourcePublicRow = sqlx::query_as(
        "SELECT source_id, kind, role, default_sync_domain, name, base_url, enabled, \
                scan_enabled, playback_enabled, is_default_base, config_json, health_status, \
                last_success_at, last_error, updated_at \
         FROM sources WHERE source_id = $1",
    )
    .bind(sid)
    .fetch_optional(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询媒体源健康状态失败: {e}")))?
    .ok_or_else(|| VlError::NotFound("媒体源不存在".into()))?;

    let libs: Vec<SourceLibraryRow> = sqlx::query_as(
        "SELECT id, emby_library_id, name, collection_type, sync_domain, enabled, last_complete_scan_at \
         FROM source_libraries WHERE source_id = $1 ORDER BY name ASC",
    )
    .bind(sid)
    .fetch_all(&st.pool)
    .await
    .unwrap_or_default();

    let mut out = source_public_json(&row, st.cfg.sync_interval_hours);
    if let Some(obj) = out.as_object_mut() {
        obj.insert(
            "libraries".into(),
            Value::Array(
                libs.into_iter()
                    .map(|l| {
                        json!({
                            "id": l.id,
                            "emby_library_id": l.emby_library_id,
                            "name": l.name,
                            "collection_type": l.collection_type,
                            "sync_domain": l.sync_domain,
                            "enabled": l.enabled,
                            "last_complete_scan_at": l.last_complete_scan_at.map(|d| d.to_rfc3339()),
                        })
                    })
                    .collect(),
            ),
        );
    }
    Ok(Json(out))
}

/// 手动触发单源探测（严格 C22 短事务纪律）。
async fn probe_source(
    State(st): State<WebState>,
    headers: HeaderMap,
    Path(source_id): Path<String>,
) -> VlResult<Json<Value>> {
    let _user = require_admin(&st.pool, &st.cfg, &headers).await?;
    let sid = parse_uuid(&source_id, "source_id")?;

    let meta: SourceProbeMeta = sqlx::query_as(
        "SELECT source_id, name, kind, COALESCE(base_url, '') AS base_url, \
                COALESCE(secret_ref, '') AS secret_ref, COALESCE(config_json, '{}'::jsonb) AS config_json \
         FROM sources WHERE source_id = $1",
    )
    .bind(sid)
    .fetch_optional(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("读取探测媒体源失败: {e}")))?
    .ok_or_else(|| VlError::NotFound("媒体源不存在".into()))?;

    if !matches!(meta.kind.as_str(), "emby" | "emby_provider" | "emby_favorites") {
        return Err(VlError::BadRequest(format!(
            "当前媒体源类型 {} 暂不支持 Emby 线路探测",
            meta.kind
        )));
    }
    let base_url = meta.base_url.trim().trim_end_matches('/').to_string();
    if base_url.is_empty() {
        return Err(VlError::BadRequest("媒体源未配置 base_url".into()));
    }
    let token =
        resolve_source_token_full(&st.cfg, &meta.name, &base_url, &meta.secret_ref, &meta.config_json)
            .ok_or_else(|| VlError::BadRequest("未解析到该媒体源的运行时访问凭据".into()))?;
    let user_id = meta
        .config_json
        .get("user_id")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(ToOwned::to_owned);

    let client = EmbyClient::new(10, CircuitBreaker::new())?;
    let t0 = Instant::now();
    let probe_res = client.probe_line(&base_url, &token, user_id.as_deref()).await;
    let latency_ms = t0.elapsed().as_millis() as i64;

    let (health_status, ok, status_code, last_error) = match probe_res {
        Ok(code) if (200..400).contains(&code) => ("ok", true, Some(code), String::new()),
        Ok(code) => (
            if code == 401 || code == 403 {
                "auth_error"
            } else {
                "unhealthy"
            },
            false,
            Some(code),
            format!("HTTP {code}"),
        ),
        Err(e) => ("unreachable", false, None, e.to_string()),
    };

    let mut cfg_obj = meta.config_json.as_object().cloned().unwrap_or_default();
    cfg_obj.insert("last_latency_ms".into(), json!(latency_ms));
    sqlx::query(
        "UPDATE sources SET \
            health_status = $2, \
            last_error = $3, \
            last_success_at = CASE WHEN $4 THEN NOW() ELSE last_success_at END, \
            config_json = $5, \
            updated_at = NOW() \
         WHERE source_id = $1",
    )
    .bind(sid)
    .bind(health_status)
    .bind(&last_error)
    .bind(ok)
    .bind(Value::Object(cfg_obj))
    .execute(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("写回探测结果失败: {e}")))?;

    st.cache.invalidate_all();
    Ok(Json(json!({
        "ok": ok,
        "source_id": meta.source_id,
        "name": meta.name,
        "health_status": health_status,
        "status_code": status_code,
        "latency_ms": latency_ms,
        "last_error": last_error,
        "probe_mode": if user_id.is_some() { "user_items" } else { "system_info" },
    })))
}

async fn update_source_role(
    State(st): State<WebState>,
    headers: HeaderMap,
    Path(source_id): Path<String>,
    Json(body): Json<RoleUpdateBody>,
) -> VlResult<Json<Value>> {
    let _user = require_admin(&st.pool, &st.cfg, &headers).await?;
    let sid = parse_uuid(&source_id, "source_id")?;

    let row: SourceCalibrateRow = sqlx::query_as(
        "SELECT source_id, name, kind, role, default_sync_domain, COALESCE(base_url, '') AS base_url, \
                enabled, scan_enabled, playback_enabled, is_default_base, \
                COALESCE(config_json, '{}'::jsonb) AS config_json \
         FROM sources WHERE source_id = $1",
    )
    .bind(sid)
    .fetch_optional(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询媒体源失败: {e}")))?
    .ok_or_else(|| VlError::NotFound("媒体源不存在".into()))?;

    let mut kind = row.kind.clone();
    let mut role = row.role.clone().unwrap_or_else(|| "provider_stream".into());
    let mut domain = row
        .default_sync_domain
        .clone()
        .unwrap_or_else(|| "film".into());
    let mut enabled = row.enabled;
    let mut scan_enabled = row.scan_enabled.unwrap_or(kind == "emby");
    let mut playback_enabled = row.playback_enabled.unwrap_or(kind != "mp");
    let mut is_default_base = row.is_default_base.unwrap_or(false);
    let mut cfg_obj = row.config_json.as_object().cloned().unwrap_or_default();

    if let Some(ref r) = body.role {
        let rl = r.trim().to_ascii_lowercase();
        if !matches!(
            rl.as_str(),
            "owned_media" | "ledger_index" | "provider_stream" | "integration"
        ) {
            return Err(VlError::BadRequest("非法 role 值".into()));
        }
        role = rl;
    }
    if let Some(ref d) = body.default_sync_domain {
        let dl = d.trim().to_ascii_lowercase();
        if !matches!(dl.as_str(), "film" | "av" | "ignore") {
            return Err(VlError::BadRequest("非法 default_sync_domain 值".into()));
        }
        domain = dl;
    }
    if let Some(en) = body.enabled {
        enabled = en;
    }
    if let Some(se) = body.scan_enabled {
        scan_enabled = se;
    }
    if let Some(pe) = body.playback_enabled {
        playback_enabled = pe;
    }
    if let Some(dbase) = body.is_default_base {
        is_default_base = dbase;
    }

    // 人工改角色/归属/启停后自动打人工锁，后续校准不再覆盖
    if body.role.is_some() || body.default_sync_domain.is_some() || body.enabled.is_some() {
        cfg_obj.insert("manual_role_locked".into(), json!(true));
    }

    // 强制角色不变量与 kind 语义同步（与 Python routes.py:8450 一致）
    if role == "integration" || kind == "mp" {
        scan_enabled = false;
        playback_enabled = false;
        is_default_base = false;
    } else if role == "ledger_index" {
        playback_enabled = false;
        is_default_base = false;
    } else if role == "provider_stream" {
        if kind == "emby" {
            kind = "emby_provider".into();
        }
        scan_enabled = false;
        is_default_base = false;
        if body.enabled.is_some() {
            playback_enabled = enabled;
            cfg_obj.insert("provider_enabled".into(), json!(enabled));
            if enabled
                && cfg_obj
                    .get("v31_disabled_reason")
                    .and_then(Value::as_str)
                    == Some("pornemby_phase1_default_off")
            {
                cfg_obj.insert("pornemby_phase2_explicit_enable".into(), json!(true));
            }
        }
    } else if role == "owned_media" {
        if matches!(kind.as_str(), "emby_provider" | "emby_favorites") {
            kind = "emby".into();
        }
        scan_enabled = enabled;
        playback_enabled = enabled;
    }

    let mut tx = st
        .pool
        .begin()
        .await
        .map_err(|e| VlError::Db(format!("开启更新来源角色事务失败: {e}")))?;

    if role == "owned_media" && body.is_default_base == Some(true) {
        sqlx::query(
            "UPDATE sources SET is_default_base = FALSE, updated_at = NOW() \
             WHERE default_sync_domain = $1 AND role = 'owned_media' AND is_default_base = TRUE AND source_id <> $2",
        )
        .bind(&domain)
        .bind(sid)
        .execute(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("重置同域默认基本盘失败: {e}")))?;
        is_default_base = true;
    }

    sqlx::query(
        "UPDATE sources SET \
            kind = $2, \
            role = $3, \
            default_sync_domain = $4, \
            enabled = $5, \
            scan_enabled = $6, \
            playback_enabled = $7, \
            is_default_base = $8, \
            config_json = $9, \
            updated_at = NOW() \
         WHERE source_id = $1",
    )
    .bind(sid)
    .bind(&kind)
    .bind(&role)
    .bind(&domain)
    .bind(enabled)
    .bind(scan_enabled)
    .bind(playback_enabled)
    .bind(is_default_base)
    .bind(Value::Object(cfg_obj))
    .execute(&mut *tx)
    .await
    .map_err(|e| VlError::Db(format!("更新来源角色失败: {e}")))?;

    tx.commit()
        .await
        .map_err(|e| VlError::Db(format!("提交来源角色变更失败: {e}")))?;

    st.cache.invalidate_all();
    Ok(Json(json!({
        "ok": true,
        "source_id": sid.to_string(),
        "kind": kind,
        "role": role,
        "default_sync_domain": domain,
        "enabled": enabled,
        "scan_enabled": scan_enabled,
        "playback_enabled": playback_enabled,
        "is_default_base": is_default_base,
        "swap_info": Value::Null,
    })))
}

async fn update_display_name(
    State(st): State<WebState>,
    headers: HeaderMap,
    Path(source_id): Path<String>,
    Json(body): Json<DisplayNameBody>,
) -> VlResult<Json<Value>> {
    let _user = require_admin(&st.pool, &st.cfg, &headers).await?;
    let sid = parse_uuid(&source_id, "source_id")?;
    let cfg_opt: Option<Value> = sqlx::query_scalar(
        "SELECT COALESCE(config_json, '{}'::jsonb) FROM sources WHERE source_id = $1",
    )
    .bind(sid)
    .fetch_optional(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询媒体源失败: {e}")))?;
    let mut cfg_obj = cfg_opt
        .ok_or_else(|| VlError::NotFound("媒体源不存在".into()))?
        .as_object()
        .cloned()
        .unwrap_or_default();
    let trimmed: String = body.display_name.trim().chars().take(80).collect();
    if trimmed.is_empty() {
        cfg_obj.remove("custom_name");
        cfg_obj.remove("display_name");
    } else {
        cfg_obj.insert("custom_name".into(), json!(trimmed));
        cfg_obj.insert("display_name".into(), json!(trimmed));
    }
    sqlx::query("UPDATE sources SET config_json = $2, updated_at = NOW() WHERE source_id = $1")
        .bind(sid)
        .bind(Value::Object(cfg_obj))
        .execute(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("更新显示名失败: {e}")))?;
    st.cache.invalidate_all();
    Ok(Json(json!({ "ok": true, "source_id": sid, "display_name": trimmed })))
}

async fn toggle_progress_sync(
    State(st): State<WebState>,
    headers: HeaderMap,
    Path(source_id): Path<String>,
    Json(body): Json<ProgressSyncBody>,
) -> VlResult<Json<Value>> {
    let _user = require_admin(&st.pool, &st.cfg, &headers).await?;
    let sid = parse_uuid(&source_id, "source_id")?;
    let row: Option<(String, String, Value)> = sqlx::query_as(
        "SELECT kind, name, COALESCE(config_json, '{}'::jsonb) FROM sources WHERE source_id = $1",
    )
    .bind(sid)
    .fetch_optional(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询媒体源失败: {e}")))?;
    let (kind, name, cfg_val) = row.ok_or_else(|| VlError::NotFound("媒体源不存在".into()))?;
    if !matches!(kind.as_str(), "emby" | "emby_favorites" | "emby_provider") {
        return Err(VlError::BadRequest("只有 Emby 服务器可开关进度同步".into()));
    }

    sqlx::query(
        "UPDATE sources \
         SET config_json = jsonb_set(COALESCE(config_json, '{}'::jsonb), '{progress_sync}', to_jsonb($2::boolean), true), \
             updated_at = NOW() \
         WHERE source_id = $1",
    )
    .bind(sid)
    .bind(body.enabled)
    .execute(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("更新进度同步开关失败: {e}")))?;

    st.cache.invalidate_all();
    let sync_state = if body.enabled {
        Some(enqueue_or_start_progress_sync(&st, "enable", Some(sid)))
    } else {
        None
    };
    Ok(Json(json!({
        "ok": true,
        "source_id": sid,
        "name": display_name_of(&name, &cfg_val),
        "progress_sync": body.enabled,
        "sync_state": sync_state,
    })))
}

// ---------------------------------------------------------------------------
// 新增 9 条缺失路由
// ---------------------------------------------------------------------------

/// 1. `POST /api/v1/sources/emby`：新增外部 Emby 媒体源或供源节点（SSRF 校验 + 实登校验 + 加密落盘）。
async fn add_emby_source(
    State(st): State<WebState>,
    headers: HeaderMap,
    Json(body): Json<EmbySourceCreateBody>,
) -> VlResult<Json<Value>> {
    let _user = require_admin(&st.pool, &st.cfg, &headers).await?;
    let name = body.name.trim().to_string();
    let base_url = body.base_url.trim().trim_end_matches('/').to_string();
    let username = body.username.trim().to_string();
    if name.is_empty() || base_url.is_empty() || username.is_empty() {
        return Err(VlError::BadRequest("请填写名称、服务器地址和用户名".into()));
    }

    // SSRF 防护校验主地址及附加线路地址
    validate_upstream_url(&base_url)
        .map_err(|e| VlError::BadRequest(format!("服务器地址不合法: {e}")))?;
    for ln in &body.lines {
        let u = ln.url.trim().trim_end_matches('/');
        if !u.is_empty() {
            validate_upstream_url(u)
                .map_err(|e| VlError::BadRequest(format!("备用线路地址不合法: {e}")))?;
        }
    }

    // 第 1 阶段：短查询检查重名（不持连接外呼）
    let dup: Option<Uuid> = sqlx::query_scalar("SELECT source_id FROM sources WHERE name = $1")
        .bind(&name)
        .fetch_optional(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("校验媒体源重名失败: {e}")))?;
    if dup.is_some() {
        return Err(VlError::BadRequest(format!("来源名称「{name}」已存在")));
    }

    // 第 2 阶段：无 DB 连接持有状态下实登外部 Emby 验证连通性与账密（绝不日志打印密码/Token）
    let http = build_direct_client(20)?;
    let auth_url = format!("{base_url}/emby/Users/AuthenticateByName");
    let auth_header =
        r#"MediaBrowser Client="VirtualLibrary", Device="NAS", DeviceId="vl-sync-client", Version="1.3.0""#;
    let resp = http
        .post(&auth_url)
        .header("Accept", "application/json")
        .header("X-Emby-Authorization", auth_header)
        .json(&json!({ "Username": &username, "Pw": &body.password }))
        .send()
        .await
        .map_err(|e| VlError::BadRequest(format!("连接外部 Emby 失败：{e}")))?;

    if !resp.status().is_success() {
        return Err(VlError::BadRequest(format!(
            "连接或登录外部 Emby 失败：HTTP {}",
            resp.status().as_u16()
        )));
    }
    let data: Value = resp
        .json()
        .await
        .map_err(|_| VlError::BadRequest("解析外部 Emby 登录响应失败".into()))?;
    let tok = data
        .get("AccessToken")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();
    let uid = data
        .get("User")
        .and_then(|u| u.get("Id"))
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();
    if tok.is_empty() || uid.is_empty() {
        return Err(VlError::BadRequest(
            "外部 Emby 登录未返回 AccessToken 或 UserId".into(),
        ));
    }

    // 顺带拉取公开服名
    let pub_url = format!("{base_url}/emby/System/Info/Public");
    let remote_server_name = if validate_upstream_url(&pub_url).is_ok() {
        match http.get(&pub_url).send().await {
            Ok(pr) if pr.status().is_success() => pr
                .json::<Value>()
                .await
                .ok()
                .and_then(|v| {
                    v.get("ServerName")
                        .and_then(Value::as_str)
                        .map(|s| s.trim().to_string())
                })
                .unwrap_or_default(),
            _ => String::new(),
        }
    } else {
        String::new()
    };

    // 加密凭据
    let tok_enc = encrypt_secret_value(&st.cfg.secret_dir, &tok)?;
    let pw_enc = encrypt_secret_value(&st.cfg.secret_dir, &body.password)?;

    let mode = body.mode.trim().to_ascii_lowercase();
    let raw_role = body
        .role
        .as_deref()
        .unwrap_or("")
        .trim()
        .to_ascii_lowercase();
    let raw_dom = body
        .default_sync_domain
        .as_deref()
        .unwrap_or("")
        .trim()
        .to_ascii_lowercase();
    let eff_domain = if raw_dom == "av" { "av" } else { "film" };

    let (kind, eff_role, scan_en, prov_en) =
        if raw_role == "owned_media" || mode == "full" || mode == "base" {
            (
                "emby",
                "owned_media",
                true,
                body.provider_enabled.unwrap_or(true),
            )
        } else if matches!(mode.as_str(), "favorites_only" | "favorites_and_provider") {
            (
                "emby_provider",
                "provider_stream",
                false,
                body.provider_enabled
                    .unwrap_or(mode == "favorites_and_provider"),
            )
        } else {
            (
                "emby_provider",
                "provider_stream",
                false,
                body.provider_enabled.unwrap_or(true),
            )
        };

    // 构建去重线路列表
    let mut lines_out = Vec::new();
    let mut seen_urls = HashSet::new();
    let main_id = sha256_hex(base_url.as_bytes())[..10].to_string();
    seen_urls.insert(base_url.clone());
    lines_out.push(json!({
        "id": main_id,
        "url": base_url,
        "enabled": true,
        "name": "主线路",
        "note": "主线路",
        "route_mode": "direct",
        "route_used": "direct",
    }));
    for ln in &body.lines {
        let u = ln.url.trim().trim_end_matches('/').to_string();
        if u.is_empty() || !seen_urls.insert(u.clone()) {
            continue;
        }
        let lid = if !ln.id.trim().is_empty() {
            ln.id.trim().to_string()
        } else {
            sha256_hex(u.as_bytes())[..10].to_string()
        };
        let lname = if !ln.name.trim().is_empty() {
            ln.name.trim()
        } else if !ln.note.trim().is_empty() {
            ln.note.trim()
        } else {
            "备用线路"
        };
        lines_out.push(json!({
            "id": lid,
            "url": u,
            "enabled": ln.enabled,
            "name": lname,
            "note": lname,
            "route_mode": if ln.route_mode.trim().is_empty() { "direct" } else { ln.route_mode.trim() },
            "route_used": "",
        }));
    }

    // 计算下一个优先级
    let max_prio: i64 = sqlx::query_scalar(
        "SELECT COALESCE(MAX((config_json->>'provider_priority')::bigint), 10) \
         FROM sources WHERE kind IN ('emby', 'emby_favorites', 'emby_provider') \
         AND (config_json->>'provider_priority') ~ '^[0-9]+$'",
    )
    .fetch_one(&st.pool)
    .await
    .unwrap_or(10);
    let next_prio = (max_prio / 10 + 1) * 10;

    let new_sid = Uuid::new_v4();
    let cfg_json = json!({
        "access_token_enc": tok_enc,
        "password_enc": pw_enc,
        "password_saved_at": Utc::now().to_rfc3339(),
        "user_id": uid,
        "username": username,
        "remote_server_name": remote_server_name,
        "provider_enabled": prov_en,
        "provider_priority": next_prio,
        "lines": lines_out,
    });

    // 第 3 阶段：短事务落库
    let mut tx = st
        .pool
        .begin()
        .await
        .map_err(|e| VlError::Db(format!("开启新增媒体源事务失败: {e}")))?;

    let is_def_base = eff_role == "owned_media" && body.set_as_default_base;
    if is_def_base {
        sqlx::query(
            "UPDATE sources SET is_default_base = FALSE, updated_at = NOW() \
             WHERE default_sync_domain = $1 AND role = 'owned_media' AND is_default_base = TRUE",
        )
        .bind(eff_domain)
        .execute(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("清理同域旧默认基本盘失败: {e}")))?;
    }

    sqlx::query(
        "INSERT INTO sources \
            (source_id, kind, role, default_sync_domain, name, base_url, secret_ref, \
             enabled, scan_enabled, playback_enabled, is_default_base, config_json, \
             health_status, last_success_at, last_error, created_at, updated_at) \
         VALUES ($1, $2, $3, $4, $5, $6, 'db:user_token', \
                 TRUE, $7, $8, $9, $10, 'ok', NOW(), '', NOW(), NOW())",
    )
    .bind(new_sid)
    .bind(kind)
    .bind(eff_role)
    .bind(eff_domain)
    .bind(&name)
    .bind(&base_url)
    .bind(scan_en)
    .bind(prov_en)
    .bind(is_def_base)
    .bind(cfg_json)
    .execute(&mut *tx)
    .await
    .map_err(|e| VlError::Db(format!("保存新 Emby 媒体源失败: {e}")))?;

    tx.commit()
        .await
        .map_err(|e| VlError::Db(format!("提交新媒体源失败: {e}")))?;

    st.cache.invalidate_all();
    tracing::info!(source_id = %new_sid, name = %name, kind = %kind, role = %eff_role, "新增 Emby 媒体源成功");

    Ok(Json(json!({
        "ok": true,
        "source_id": new_sid.to_string(),
        "name": name,
        "kind": kind,
        "role": eff_role,
        "default_sync_domain": eff_domain,
        "is_default_base": is_def_base,
        "swap_info": Value::Null,
        "provider_enabled": prov_en,
        "sync": Value::Null,
    })))
}

/// 2. `DELETE /api/v1/sources/:source_id`：移除外部采集源配置（绝不删除任何作品或历史）。
async fn delete_source(
    State(st): State<WebState>,
    headers: HeaderMap,
    Path(source_id): Path<String>,
) -> VlResult<Json<Value>> {
    let _user = require_admin(&st.pool, &st.cfg, &headers).await?;
    let sid = parse_uuid(&source_id, "source_id")?;

    let name_opt: Option<String> =
        sqlx::query_scalar("SELECT name FROM sources WHERE source_id = $1")
            .bind(sid)
            .fetch_optional(&st.pool)
            .await
            .map_err(|e| VlError::Db(format!("查询媒体源失败: {e}")))?;
    let name = name_opt.ok_or_else(|| VlError::NotFound("source not found".into()))?;
    if name == SOURCE_NAME_PRIMARY {
        return Err(VlError::BadRequest("默认主源不可删除".into()));
    }

    // 清理关联统计/外键引用（绝不删除 works / 观影历史）
    for stmt in [
        "DELETE FROM provider_request_hourly WHERE source_id = $1",
        "DELETE FROM provider_line_hourly WHERE source_id = $1",
        "DELETE FROM provider_line_status WHERE source_id = $1",
        "DELETE FROM provider_circuit_state WHERE source_id = $1",
        "UPDATE sync_runs SET source_id = NULL WHERE source_id = $1",
        "UPDATE base_sources SET ref_source_id = NULL WHERE ref_source_id = $1",
        "DELETE FROM source_libraries WHERE source_id = $1",
    ] {
        let _ = sqlx::query(stmt).bind(sid).execute(&st.pool).await;
    }

    sqlx::query("DELETE FROM sources WHERE source_id = $1")
        .bind(sid)
        .execute(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("删除媒体源失败（可能仍被资源版本引用）: {e}")))?;

    st.cache.invalidate_all();
    Ok(Json(json!({ "ok": true, "source_id": sid.to_string() })))
}

/// 3. `POST /api/v1/sources/:source_id/sync`：触发指定 Emby 源异步同步。
async fn sync_single_source(
    State(st): State<WebState>,
    headers: HeaderMap,
    Path(source_id): Path<String>,
) -> VlResult<Json<Value>> {
    let _user = require_admin(&st.pool, &st.cfg, &headers).await?;
    let sid = parse_uuid(&source_id, "source_id")?;

    let row: Option<(String, String, Value)> = sqlx::query_as(
        "SELECT kind, name, COALESCE(config_json, '{}'::jsonb) FROM sources WHERE source_id = $1",
    )
    .bind(sid)
    .fetch_optional(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询媒体源失败: {e}")))?;
    let (kind, name, cfg_val) = row.ok_or_else(|| VlError::NotFound("source not found".into()))?;
    let dname = display_name_of(&name, &cfg_val);

    if matches!(kind.as_str(), "emby_provider" | "emby_favorites") {
        if !progress_sync_enabled_for(&kind, &name, &cfg_val) {
            return Ok(Json(json!({
                "ok": true,
                "started": false,
                "queued": false,
                "message": format!("「{dname}」同步开关未开启，请先打开最右侧同步开关"),
            })));
        }
        let state = enqueue_or_start_progress_sync(&st, "manual-source", Some(sid));
        return Ok(Json(json!({
            "ok": true,
            "started": state == "started",
            "queued": state == "queued",
            "message": if state == "started" { "已启动同步" } else { "同步正在运行，已排队补跑" },
        })));
    }

    let res = spawn_emby_async_sync(&st, Some(sid), dname, "manual").await?;
    Ok(Json(res))
}

/// 4. `POST /api/v1/sources/calibrate`：来源角色与归属批量校准（严格尊重人工锁 `manual_role_locked` / `manual_locked`）。
async fn calibrate_sources(
    State(st): State<WebState>,
    headers: HeaderMap,
    body: Option<Json<CalibrateBody>>,
) -> VlResult<Json<Value>> {
    let _user = require_admin(&st.pool, &st.cfg, &headers).await?;
    let dry_run = body.map(|Json(b)| b.dry_run).unwrap_or(true);

    let rows: Vec<SourceCalibrateRow> = sqlx::query_as(
        "SELECT source_id, name, kind, role, default_sync_domain, \
                COALESCE(base_url, '') AS base_url, enabled, scan_enabled, \
                playback_enabled, is_default_base, COALESCE(config_json, '{}'::jsonb) AS config_json \
         FROM sources ORDER BY created_at ASC",
    )
    .fetch_all(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询待校准媒体源失败: {e}")))?;

    let first_film_id: Option<Uuid> = rows
        .iter()
        .find(|r| {
            r.kind.trim().eq_ignore_ascii_case("emby")
                && r.default_sync_domain.as_deref().unwrap_or("film").trim() != "av"
        })
        .map(|r| r.source_id);

    #[derive(Clone, PartialEq, Eq)]
    struct TargetState {
        role: String,
        default_sync_domain: String,
        enabled: bool,
        scan_enabled: bool,
        playback_enabled: bool,
        is_default_base: bool,
    }

    impl TargetState {
        fn to_json(&self) -> Value {
            json!({
                "role": self.role,
                "default_sync_domain": self.default_sync_domain,
                "enabled": self.enabled,
                "scan_enabled": self.scan_enabled,
                "playback_enabled": self.playback_enabled,
                "is_default_base": self.is_default_base,
            })
        }
    }

    let mut items_out = Vec::with_capacity(rows.len());
    let mut changed_count = 0usize;
    let mut disabled_porn_count = 0usize;
    let mut updates: Vec<(Uuid, TargetState, &'static str, Value)> = Vec::new();
    let mut disabled_porn_ids: Vec<Uuid> = Vec::new();

    for src in &rows {
        let kind_low = src.kind.trim().to_ascii_lowercase();
        let cur_role = src.role.as_deref().unwrap_or("").trim().to_string();
        let cur_dom = src
            .default_sync_domain
            .as_deref()
            .unwrap_or("")
            .trim()
            .to_ascii_lowercase();
        let before = TargetState {
            role: cur_role.clone(),
            default_sync_domain: cur_dom.clone(),
            enabled: src.enabled,
            scan_enabled: src.scan_enabled.unwrap_or(true),
            playback_enabled: src.playback_enabled.unwrap_or(true),
            is_default_base: src.is_default_base.unwrap_or(false),
        };

        let manual_locked = src
            .config_json
            .get("manual_role_locked")
            .and_then(Value::as_bool)
            .unwrap_or(false)
            || src
                .config_json
                .get("manual_locked")
                .and_then(Value::as_bool)
                .unwrap_or(false);

        let (after, reason): (TargetState, &'static str) = if manual_locked {
            // 铁律：人工锁定节点绝对不被校准覆盖
            let eff_dom = if matches!(cur_dom.as_str(), "film" | "av" | "ignore") {
                cur_dom.clone()
            } else {
                "film".to_string()
            };
            let eff_role = if cur_role.is_empty() {
                "provider_stream".to_string()
            } else {
                cur_role.clone()
            };
            (
                TargetState {
                    role: eff_role,
                    default_sync_domain: eff_dom,
                    enabled: src.enabled,
                    scan_enabled: before.scan_enabled,
                    playback_enabled: before.playback_enabled,
                    is_default_base: before.is_default_base,
                },
                "manual_role_locked_preserved",
            )
        } else if matches!(
            kind_low.as_str(),
            "mp" | "moviepilot" | "avdb" | "trakt" | "douban" | "imdb"
        ) {
            let eff_dom = if matches!(cur_dom.as_str(), "film" | "av" | "ignore") {
                cur_dom.clone()
            } else {
                "film".to_string()
            };
            (
                TargetState {
                    role: "integration".into(),
                    default_sync_domain: eff_dom,
                    enabled: src.enabled,
                    scan_enabled: false,
                    playback_enabled: false,
                    is_default_base: false,
                },
                "external_integration_non_media",
            )
        } else if matches!(
            kind_low.as_str(),
            "ledger_115" | "ledger_index" | "local_index"
        ) || cur_role == "ledger_index"
        {
            (
                TargetState {
                    role: "ledger_index".into(),
                    default_sync_domain: if cur_dom == "av" { "av" } else { "film" }.into(),
                    enabled: src.enabled,
                    scan_enabled: true,
                    playback_enabled: false,
                    is_default_base: false,
                },
                "ledger_index_non_playable",
            )
        } else if is_external_porn_provider(src) {
            let explicit_phase2 = src
                .config_json
                .get("pornemby_phase2_explicit_enable")
                .and_then(Value::as_bool)
                .unwrap_or(false);
            (
                TargetState {
                    role: "provider_stream".into(),
                    default_sync_domain: "av".into(),
                    enabled: if explicit_phase2 { src.enabled } else { false },
                    scan_enabled: false,
                    playback_enabled: if explicit_phase2 { src.enabled } else { false },
                    is_default_base: false,
                },
                if explicit_phase2 {
                    "pornemby_phase2_enabled"
                } else {
                    "pornemby_phase1_default_off"
                },
            )
        } else if kind_low == "emby_provider" {
            (
                TargetState {
                    role: "provider_stream".into(),
                    default_sync_domain: "film".into(),
                    enabled: src.enabled,
                    scan_enabled: false,
                    playback_enabled: src.enabled,
                    is_default_base: false,
                },
                "provider_stream_on_demand_only",
            )
        } else {
            let dom = if cur_dom == "av" { "av" } else { "film" };
            (
                TargetState {
                    role: "owned_media".into(),
                    default_sync_domain: dom.into(),
                    enabled: src.enabled,
                    scan_enabled: src.enabled,
                    playback_enabled: src.enabled,
                    is_default_base: before.is_default_base
                        || (dom == "film" && first_film_id == Some(src.source_id)),
                },
                if dom == "av" {
                    "owned_media_av_base"
                } else {
                    "owned_media_film_base"
                },
            )
        };

        let changed = before != after;
        if changed {
            changed_count += 1;
        }
        if reason == "pornemby_phase1_default_off" {
            disabled_porn_count += 1;
            disabled_porn_ids.push(src.source_id);
        }

        items_out.push(json!({
            "source_id": src.source_id.to_string(),
            "name": src.name,
            "kind": src.kind,
            "before": before.to_json(),
            "after": after.to_json(),
            "changed": changed,
            "reason": reason,
        }));

        if !dry_run {
            let mut cfg_obj = src.config_json.as_object().cloned().unwrap_or_default();
            if reason == "pornemby_phase1_default_off" {
                cfg_obj.insert("is_porn_provider".into(), json!(true));
                cfg_obj.insert(
                    "v31_disabled_reason".into(),
                    json!("pornemby_phase1_default_off"),
                );
                cfg_obj.insert("v31_disabled_at".into(), json!(Utc::now().to_rfc3339()));
            }
            updates.push((src.source_id, after, reason, Value::Object(cfg_obj)));
        }
    }

    let mut purged_caches = 0i64;
    if !dry_run {
        let mut tx = st
            .pool
            .begin()
            .await
            .map_err(|e| VlError::Db(format!("开启来源校准事务失败: {e}")))?;

        for (sid, after, _reason, cfg_val) in updates {
            sqlx::query(
                "UPDATE sources SET \
                    role = $2, \
                    default_sync_domain = $3, \
                    enabled = $4, \
                    scan_enabled = $5, \
                    playback_enabled = $6, \
                    is_default_base = $7, \
                    config_json = $8, \
                    updated_at = NOW() \
                 WHERE source_id = $1",
            )
            .bind(sid)
            .bind(&after.role)
            .bind(&after.default_sync_domain)
            .bind(after.enabled)
            .bind(after.scan_enabled)
            .bind(after.playback_enabled)
            .bind(after.is_default_base)
            .bind(cfg_val)
            .execute(&mut *tx)
            .await
            .map_err(|e| VlError::Db(format!("写回校准结果失败: {e}")))?;
        }

        if !disabled_porn_ids.is_empty() {
            if let Ok(r) = sqlx::query(
                "DELETE FROM provider_line_status WHERE source_id = ANY($1)",
            )
            .bind(&disabled_porn_ids)
            .execute(&mut *tx)
            .await
            {
                purged_caches += r.rows_affected() as i64;
            }
            if let Ok(r) = sqlx::query(
                "UPDATE resource_versions SET availability = 'unavailable' \
                 WHERE source_id = ANY($1) AND availability = 'current'",
            )
            .bind(&disabled_porn_ids)
            .execute(&mut *tx)
            .await
            {
                purged_caches += r.rows_affected() as i64;
            }
        }

        tx.commit()
            .await
            .map_err(|e| VlError::Db(format!("提交来源校准失败: {e}")))?;
        st.cache.invalidate_all();
    }

    Ok(Json(json!({
        "dry_run": dry_run,
        "total_sources": items_out.len(),
        "changed_count": changed_count,
        "disabled_porn_count": disabled_porn_count,
        "purged_stream_caches": purged_caches,
        "items": items_out,
    })))
}

/// 5. `GET /api/v1/sources/progress-sync/status`：读取进度同步运行态与 `app_state.progress_sync_last_run`。
async fn get_progress_sync_status(
    State(st): State<WebState>,
    headers: HeaderMap,
) -> VlResult<Json<Value>> {
    let _user = require_admin(&st.pool, &st.cfg, &headers).await?;

    let state_val = get_state(&st.pool, PROGRESS_SYNC_STATE_KEY)
        .await
        .ok()
        .flatten();
    let last_run_val = get_state(&st.pool, PROGRESS_SYNC_LAST_RUN_KEY)
        .await
        .ok()
        .flatten();

    let mut snap = state_val
        .or_else(|| last_run_val.clone())
        .and_then(|v| v.as_object().cloned())
        .unwrap_or_default();

    let in_proc_running = PROGRESS_SYNC_RUNNING.load(Ordering::SeqCst);
    let mut running = in_proc_running
        || snap
            .get("running")
            .and_then(Value::as_bool)
            .unwrap_or(false);

    // 僵尸状态自愈：非本进程运行且心跳超 3 分钟判中断
    if running && !in_proc_running {
        let hb_str = snap
            .get("updated_at")
            .or_else(|| snap.get("started_at"))
            .and_then(Value::as_str);
        if let Some(hb) = hb_str.and_then(|s| DateTime::parse_from_rfc3339(s).ok()) {
            if (Utc::now() - hb.with_timezone(&Utc)).num_seconds() > 180 {
                running = false;
                snap.insert("stale".into(), json!(true));
                snap.insert(
                    "error".into(),
                    json!("上次同步已中断（进程重启），请重新点同步"),
                );
            }
        }
    }

    snap.insert("running".into(), json!(running));
    if let Some(pending_obj) = pending_progress_snapshot().as_object() {
        for (k, v) in pending_obj {
            snap.insert(k.clone(), v.clone());
        }
    }

    let total_steps = snap.get("total_steps").and_then(Value::as_i64);
    let done_steps = snap.get("done_steps").and_then(Value::as_i64);
    let percent = match (total_steps, done_steps) {
        (Some(t), Some(d)) if t > 0 => Some(((d as f64) * 1000.0 / (t as f64)).round() / 10.0),
        _ => None,
    };
    snap.insert("percent".into(), json!(percent));

    let stage = snap
        .get("stage")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();
    let stage_label = match stage.as_str() {
        "personal_pull" => "拉取收藏/历史",
        "pull" => "拉取播放进度",
        "push" => "分发播放进度",
        "starting" => "准备中",
        "done" => "已完成",
        other => other,
    };
    snap.insert("stage_label".into(), json!(stage_label));

    let started = snap
        .get("started_at")
        .and_then(Value::as_str)
        .and_then(|s| DateTime::parse_from_rfc3339(s).ok())
        .map(|d| d.with_timezone(&Utc));
    let finished = snap
        .get("finished_at")
        .and_then(Value::as_str)
        .and_then(|s| DateTime::parse_from_rfc3339(s).ok())
        .map(|d| d.with_timezone(&Utc));

    if running {
        if let Some(s) = started {
            let elapsed = (Utc::now() - s).num_seconds().max(0);
            snap.insert("elapsed_seconds".into(), json!(elapsed));
        }
    } else if let (Some(s), Some(f)) = (started, finished) {
        let dur = ((f - s).num_milliseconds() as f64 / 1000.0).max(0.0);
        snap.insert("duration_seconds".into(), json!((dur * 10.0).round() / 10.0));
    }

    if let Some(lr) = last_run_val {
        snap.insert("last_run".into(), lr);
    }

    Ok(Json(Value::Object(snap)))
}

/// 6. `POST /api/v1/sources/progress-sync/run`：触发全源进度同步。
async fn run_progress_sync_now(
    State(st): State<WebState>,
    headers: HeaderMap,
) -> VlResult<Json<Value>> {
    let _user = require_admin(&st.pool, &st.cfg, &headers).await?;

    let rows: Vec<ProgressSourceRow> = sqlx::query_as(
        "SELECT source_id, name, kind, default_sync_domain, \
                COALESCE(base_url, '') AS base_url, COALESCE(secret_ref, '') AS secret_ref, \
                enabled, COALESCE(config_json, '{}'::jsonb) AS config_json \
         FROM sources \
         WHERE kind IN ('emby', 'emby_favorites', 'emby_provider') \
         ORDER BY COALESCE((config_json->>'provider_priority')::int, 50) ASC, name ASC",
    )
    .fetch_all(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询进度同步启用源失败: {e}")))?;

    let names: Vec<String> = rows
        .iter()
        .filter(|r| progress_sync_enabled_for(&r.kind, &r.name, &r.config_json))
        .map(|r| display_name_of(&r.name, &r.config_json))
        .collect();

    if names.is_empty() {
        return Ok(Json(json!({
            "ok": true,
            "started": false,
            "running": false,
            "enabled_sources": [],
            "message": "没有开启同步的服务器",
        })));
    }

    let state = enqueue_or_start_progress_sync(&st, "manual", None);
    Ok(Json(json!({
        "ok": true,
        "started": state == "started",
        "queued": state == "queued",
        "running": true,
        "enabled_sources": names,
        "message": if state == "started" { "已启动立即同步" } else { "同步正在运行，已排队补跑" },
    })))
}

/// 7. `POST /api/v1/sources/:source_id/progress-sync/run`：触发单源独立进度同步（C27）。
async fn run_single_source_progress_sync(
    State(st): State<WebState>,
    headers: HeaderMap,
    Path(source_id): Path<String>,
) -> VlResult<Json<Value>> {
    let _user = require_admin(&st.pool, &st.cfg, &headers).await?;
    let sid = parse_uuid(&source_id, "source_id")?;

    let row: Option<(String, String, Value)> = sqlx::query_as(
        "SELECT kind, name, COALESCE(config_json, '{}'::jsonb) FROM sources WHERE source_id = $1",
    )
    .bind(sid)
    .fetch_optional(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询媒体源失败: {e}")))?;

    let (kind, name, cfg_val) = row.ok_or_else(|| VlError::NotFound("source not found".into()))?;
    if !matches!(kind.as_str(), "emby" | "emby_favorites" | "emby_provider") {
        return Err(VlError::BadRequest("仅 Emby 媒体源支持进度同步".into()));
    }
    let sname = display_name_of(&name, &cfg_val);
    if !progress_sync_enabled_for(&kind, &name, &cfg_val) {
        return Ok(Json(json!({
            "ok": true,
            "started": false,
            "queued": false,
            "running": false,
            "source_id": sid.to_string(),
            "source_name": sname,
            "message": format!("「{sname}」进度同步开关未开启，请先点击「进度:关」开启"),
        })));
    }

    let state = enqueue_or_start_progress_sync(&st, "manual-source", Some(sid));
    Ok(Json(json!({
        "ok": true,
        "started": state == "started",
        "queued": state == "queued",
        "running": true,
        "source_id": sid.to_string(),
        "source_name": sname,
        "message": if state == "started" {
            format!("已启动「{sname}」单独进度同步")
        } else {
            format!("同步正在运行，「{sname}」已加入排队补跑")
        },
    })))
}

/// 8. `POST /api/v1/base-sources/base/sync`：触发基本盘源同步并刷新成员资格。
async fn sync_base_source(
    State(st): State<WebState>,
    headers: HeaderMap,
) -> VlResult<Json<Value>> {
    let _user = require_admin(&st.pool, &st.cfg, &headers).await?;

    let base_row: Option<(Uuid, String, Option<Uuid>)> = sqlx::query_as(
        "SELECT id, kind, ref_source_id FROM base_sources \
         WHERE role = 'base' AND deleted_at IS NULL AND enabled = TRUE \
         ORDER BY updated_at DESC LIMIT 1",
    )
    .fetch_optional(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询基本盘源失败: {e}")))?;

    let mut emby_sync = Value::Null;
    let mut trakt_sync = Value::Null;
    let mut synced_members = 0u64;
    let mut base_kind: String;

    if let Some((base_id, kind, ref_sid)) = base_row {
        base_kind = kind.clone();
        if kind == "emby" {
            // 定位目标 Emby 基本盘源
            let target_sid: Option<(Uuid, String)> = match ref_sid {
                Some(rsid) => sqlx::query_as(
                    "SELECT source_id, name FROM sources WHERE source_id = $1",
                )
                .bind(rsid)
                .fetch_optional(&st.pool)
                .await
                .ok()
                .flatten(),
                None => sqlx::query_as(
                    "SELECT source_id, name FROM sources \
                     WHERE kind = 'emby' \
                     ORDER BY CASE WHEN name = $1 THEN 0 ELSE 1 END, created_at ASC LIMIT 1",
                )
                .bind(SOURCE_NAME_PRIMARY)
                .fetch_optional(&st.pool)
                .await
                .ok()
                .flatten(),
            };

            let (sid_opt, sname) = match target_sid {
                Some((s, n)) => (Some(s), n),
                None => (None, SOURCE_NAME_PRIMARY.to_string()),
            };

            // 刷新现有 resource_versions 对应的 work_source_membership
            if let Some(sid) = sid_opt {
                if let Ok(r) = sqlx::query(
                    "INSERT INTO work_source_membership (id, work_id, base_source_id, external_ref, first_seen_at, last_seen_at) \
                     SELECT gen_random_uuid(), rv.work_id, $1, MIN(rv.emby_item_id), NOW(), NOW() \
                     FROM resource_versions rv \
                     WHERE rv.source_id = $2 AND rv.work_id IS NOT NULL \
                     GROUP BY rv.work_id \
                     ON CONFLICT (work_id, base_source_id) DO UPDATE SET last_seen_at = NOW()",
                )
                .bind(base_id)
                .bind(sid)
                .execute(&st.pool)
                .await
                {
                    synced_members = r.rows_affected();
                }
            }

            let _ = sqlx::query(
                "UPDATE base_sources SET last_sync_at = NOW(), updated_at = NOW() WHERE id = $1",
            )
            .bind(base_id)
            .execute(&st.pool)
            .await;

            emby_sync = spawn_emby_async_sync(&st, sid_opt, sname, "base_sync").await?;
        } else if kind == "trakt_collection" {
            trakt_sync = json!({
                "ok": true,
                "started": false,
                "message": "Trakt Collection 同步请使用 Trakt 授权同步流程",
            });
        }
    } else {
        // 未登记 base_sources 时，直接触发主 Emby 异步同步兜底
        base_kind = "emby".into();
        emby_sync =
            spawn_emby_async_sync(&st, None, SOURCE_NAME_PRIMARY.to_string(), "base_sync").await?;
    }

    st.cache.invalidate_all();
    Ok(Json(json!({
        "ok": true,
        "base_kind": base_kind,
        "synced_members": synced_members,
        "emby_sync": emby_sync,
        "trakt_sync": trakt_sync,
    })))
}

/// 9. `POST /api/v1/sync/emby-new/async`：触发主 Emby 异步同步并立即返回状态。
async fn trigger_sync_emby_new_async(
    State(st): State<WebState>,
    headers: HeaderMap,
) -> VlResult<Json<Value>> {
    let _user = require_admin(&st.pool, &st.cfg, &headers).await?;
    let res =
        spawn_emby_async_sync(&st, None, SOURCE_NAME_PRIMARY.to_string(), "manual").await?;
    Ok(Json(res))
}
