use std::collections::{HashMap, HashSet};
use std::net::SocketAddr;
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, LazyLock, Mutex};
use std::time::Instant;

use axum::extract::{ConnectInfo, Extension, Path as AxumPath, Query, State};
use axum::http::HeaderMap;
use axum::routing::{get, post};
use axum::{Json, Router};
use chrono::{DateTime, Duration, FixedOffset, Timelike, Utc};
use serde::Deserialize;
use serde_json::{json, Map, Value};
use sqlx::{FromRow, PgPool};
use tokio::sync::Semaphore;
use tokio::task::JoinSet;
use uuid::Uuid;
use vl_connectors::emby::EmbyClient;
use vl_connectors::http::{build_direct_client, CircuitBreaker};
use vl_core::config::SOURCE_NAME_PRIMARY;
use vl_core::security::{constant_time_eq, validate_upstream_url};
use vl_core::{AppConfig, VlError, VlResult};
use vl_db::repo::app_state::{get_state, set_state};

use crate::ext::common::{
    hex_decode, hex_encode, hmac_sha256, now_unix_secs, parse_uuid, require_admin, sha256_hex,
};
use crate::WebState;

const PROVIDER_SETTINGS_KEY: &str = "provider_settings";
const PROBE_MISSING_STATE_KEY: &str = "provider_probe_missing_state";

const DEFAULT_SORT_CHAIN: &[&str] = &["source_type", "hdr", "resolution", "hq", "bitrate", "server"];
const DEFAULT_WATCH_SCOPES: &[&str] = &["watchlist", "watching", "subs_missing", "missing"];
const VALID_WATCH_SCOPES: &[&str] = &["watchlist", "watching", "subs_missing", "recent", "missing"];
const ALL_SCOPE_KEYS: &[&str] = &["movie", "tv", "anime", "doc_variety", "midnight", "av"];
const REGULAR_SCOPE_KEYS: &[&str] = &["movie", "tv", "anime", "doc_variety"];

const AUTH_FAIL_THRESHOLD: i64 = 3;
const FAIL_THRESHOLD: i64 = 10;
const AUTH_BACKOFF_MINUTES: &[i64] = &[30, 120, 360, 1440];
const FAIL_BACKOFF_MINUTES: i64 = 15;

static PROBE_MISSING_RUNNING: AtomicBool = AtomicBool::new(false);
static WATCH_PROBE_RUNNING: AtomicBool = AtomicBool::new(false);
static PROVIDER_COOLDOWN: LazyLock<Mutex<HashMap<String, f64>>> =
    LazyLock::new(|| Mutex::new(HashMap::new()));

pub fn router() -> Router<WebState> {
    Router::new()
        .route("/api/v1/providers", get(get_providers_overview))
        .route("/api/v1/providers/stats", get(get_providers_stats))
        .route("/api/v1/providers/settings", post(update_providers_settings))
        .route("/api/v1/providers/reorder", post(reorder_providers))
        .route("/api/v1/providers/test-all", post(run_test_all_providers))
        .route("/api/v1/providers/probe-missing", post(run_probe_missing_works))
        .route("/api/v1/providers/watch-probe", post(run_watch_probe_now))
        .route(
            "/api/v1/providers/:source_id/display-name",
            post(update_provider_display_name),
        )
        .route("/api/v1/providers/:source_id/lines", post(update_provider_lines))
        .route(
            "/api/v1/providers/:source_id/lines/promote-fastest",
            post(promote_fastest_provider_line),
        )
        .route("/api/v1/providers/:source_id/scope", post(update_provider_scope))
        .route("/api/v1/providers/:source_id/test", post(test_provider_connectivity))
        .route("/api/v1/providers/:source_id/relogin", post(relogin_provider))
        .route(
            "/api/v1/providers/:source_id/password/clear",
            post(clear_provider_password),
        )
        .route(
            "/api/v1/providers/:source_id/circuit/reset",
            post(reset_provider_circuit),
        )
}

// ---------------------------------------------------------------------------
// 请求体与查询结构体（全部字段 #[serde(default)] 杜绝 422）
// ---------------------------------------------------------------------------

#[derive(Debug, Deserialize, Default)]
struct StatsQuery {
    #[serde(default)]
    hours: Option<i64>,
    #[serde(default)]
    fresh: Option<String>,
}

#[derive(Debug, Deserialize, Default)]
struct ProviderSettingsReq {
    #[serde(default)]
    passthrough_302: Option<bool>,
    #[serde(default)]
    stream_mode: Option<String>,
    #[serde(default)]
    smart_tailscale_mode: Option<String>,
    #[serde(default)]
    sort_strategy: Option<String>,
    #[serde(default)]
    sort_chain: Option<Vec<String>>,
    #[serde(default)]
    cache_days: Option<i64>,
    #[serde(default)]
    missing_cache_days: Option<i64>,
    #[serde(default)]
    watch_enabled: Option<bool>,
    #[serde(default)]
    watch_interval_hours: Option<i64>,
    #[serde(default)]
    watch_scopes: Option<Vec<String>>,
    #[serde(default)]
    watch_collection_ids: Option<Vec<String>>,
    #[serde(default)]
    auto_mp_subscribe: Option<bool>,
    #[serde(default)]
    auto_mp_subscribe_include_midnight: Option<bool>,
    #[serde(default)]
    auto_mp_subscribe_max_per_run: Option<i64>,
}

#[derive(Debug, Deserialize, Default)]
struct ProviderReorderReq {
    #[serde(default)]
    order: Vec<String>,
}

#[derive(Debug, Deserialize, Default)]
struct ProbeMissingQuery {
    #[serde(default)]
    limit: Option<i64>,
    #[serde(default)]
    force: Option<String>,
}

#[derive(Debug, Deserialize, Default)]
struct ProbeMissingBody {
    #[serde(default)]
    limit: Option<i64>,
    #[serde(default)]
    force: Option<bool>,
}

#[derive(Debug, Deserialize, Default)]
struct WatchProbeQuery {
    #[serde(default)]
    max_items: Option<i64>,
    #[serde(default)]
    force: Option<String>,
}

#[derive(Debug, Deserialize, Default)]
struct WatchProbeBody {
    #[serde(default)]
    max_items: Option<i64>,
    #[serde(default)]
    force: Option<bool>,
}

#[derive(Debug, Deserialize, Default)]
struct ProviderDisplayNameReq {
    #[serde(default)]
    display_name: String,
}

#[derive(Debug, Deserialize, Default)]
struct ProviderLineItem {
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
    #[serde(default)]
    route_used: String,
    #[serde(default)]
    latency_ms: Option<i64>,
    #[serde(default)]
    test_status: Option<String>,
    #[serde(default)]
    test_error: Option<String>,
}

fn default_true() -> bool {
    true
}

fn default_direct() -> String {
    "direct".to_string()
}

#[derive(Debug, Deserialize, Default)]
struct ProviderLinesReq {
    #[serde(default)]
    lines: Vec<ProviderLineItem>,
}

#[derive(Debug, Deserialize, Default)]
struct ProviderScopeReq {
    #[serde(default)]
    scope: Value,
}

#[derive(Debug, Deserialize, Default)]
struct ProviderReloginReq {
    #[serde(default)]
    username: String,
    #[serde(default)]
    password: String,
}

// ---------------------------------------------------------------------------
// 数据库行结构
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, FromRow)]
struct ProviderSourceRow {
    source_id: Uuid,
    kind: String,
    role: Option<String>,
    default_sync_domain: Option<String>,
    name: String,
    base_url: String,
    secret_ref: String,
    enabled: bool,
    config_json: Value,
    health_status: String,
    last_error: String,
}

#[derive(Debug, Clone, FromRow)]
struct CircuitRow {
    source_id: Uuid,
    state: String,
    reason: String,
    consecutive_auth_failures: i32,
    consecutive_failures: i32,
    open_count: i32,
    open_until: Option<DateTime<Utc>>,
    last_auth_error_at: Option<DateTime<Utc>>,
    last_success_at: Option<DateTime<Utc>>,
    last_error: String,
}

#[derive(Debug, Clone, FromRow)]
struct LineStatusRow {
    source_id: Uuid,
    line_key: String,
    label: String,
    last_status: i32,
    last_category: String,
    last_error: String,
    last_latency_ms: i32,
    total: i32,
    ok: i32,
    errors: i32,
    last_at: Option<DateTime<Utc>>,
    last_success_at: Option<DateTime<Utc>>,
}

#[derive(Debug, Clone, FromRow)]
struct RequestHourlyRow {
    source_id: Uuid,
    bucket_hour: DateTime<Utc>,
    endpoint: String,
    total: i32,
    ok: i32,
    auth_error: i32,
    client_error: i32,
    server_error: i32,
    network_error: i32,
    timeout_error: i32,
    latency_sum_ms: i64,
    latency_max_ms: i32,
    last_status: i32,
    last_error: String,
}

#[derive(Debug, Clone, FromRow)]
struct LineHourlyRow {
    source_id: Uuid,
    line_key: String,
    label: String,
    total: i32,
    ok: i32,
    errors: i32,
    auth_error: i32,
    server_error: i32,
    latency_sum_ms: i64,
}

// ---------------------------------------------------------------------------
// 密钥加密与凭据解析（密钥与密文分离，绝不日志打印或回显明文）
// ---------------------------------------------------------------------------

fn load_existing_secret_key_bytes(secret_dir: &Path) -> Option<Vec<u8>> {
    if let Ok(env_key) = std::env::var("VL_PROVIDER_SECRET_KEY") {
        let trimmed = env_key.trim();
        if !trimmed.is_empty() {
            return Some(trimmed.as_bytes().to_vec());
        }
    }
    let key_path = secret_dir.join("provider-password.key");
    let raw = std::fs::read(&key_path).ok()?;
    let trimmed = raw
        .iter()
        .copied()
        .skip_while(|b| b.is_ascii_whitespace())
        .collect::<Vec<u8>>();
    if trimmed.is_empty() {
        None
    } else {
        Some(trimmed)
    }
}

fn encrypt_secret_value(secret_dir: &Path, plaintext: &str) -> VlResult<String> {
    vl_core::vault::encrypt_password(Some(secret_dir), plaintext)
        .map_err(|e| VlError::Internal(format!("加密供源凭据失败: {e}")))
}

fn decrypt_secret_value(secret_dir: &Path, ciphertext: &str) -> Option<String> {
    let trimmed = ciphertext.trim();
    if trimmed.is_empty() {
        return None;
    }
    if trimmed.starts_with("gAAAAA") || trimmed.starts_with("enc:v1:") {
        let dec = vl_core::vault::decrypt_value(Some(secret_dir), trimmed);
        return if dec.is_empty() { None } else { Some(dec) };
    }
    let rest = trimmed.strip_prefix("rs:v1:")?;
    let mut parts = rest.splitn(3, ':');
    let nonce = hex_decode(parts.next()?)?;
    let ct = hex_decode(parts.next()?)?;
    let tag_hex = parts.next()?;
    if nonce.len() != 16 {
        return None;
    }
    let master = load_existing_secret_key_bytes(secret_dir)?;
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

/// 运行时解析供源 Emby Token（绝不输出日志或 HTTP 响应）。
fn resolve_provider_token(
    cfg: &AppConfig,
    name: &str,
    base_url: &str,
    secret_ref: &str,
    config_json: &Value,
) -> Option<String> {
    let trimmed_ref = secret_ref.trim();
    if trimmed_ref == "env:EMBY_NEW_APIKEY"
        || name == SOURCE_NAME_PRIMARY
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
                if !v.trim().is_empty() {
                    return Some(v.trim().to_string());
                }
            }
        }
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
    for k in ["access_token", "api_key", "token"] {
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

// ---------------------------------------------------------------------------
// 通用规范化辅助函数
// ---------------------------------------------------------------------------

fn parse_bool_query(raw: Option<&str>) -> bool {
    match raw.map(str::trim).map(str::to_ascii_lowercase).as_deref() {
        Some("1" | "true" | "yes" | "on") => true,
        _ => false,
    }
}

fn line_key_of(url: &str) -> String {
    let norm = url.trim().trim_end_matches('/');
    sha256_hex(norm.as_bytes())[..10].to_string()
}

fn mask_line_label(url: &str, name: &str) -> String {
    let n = name.trim();
    if !n.is_empty() {
        return n.chars().take(80).collect();
    }
    let trimmed = url.trim();
    let without_scheme = trimmed
        .strip_prefix("https://")
        .or_else(|| trimmed.strip_prefix("http://"))
        .unwrap_or(trimmed);
    let authority = without_scheme.split('/').next().unwrap_or("");
    if authority.is_empty() {
        return "线路".to_string();
    }
    let (host, port_suffix) = match authority.rsplit_once(':') {
        Some((h, p)) if p.chars().all(|c| c.is_ascii_digit()) && !p.is_empty() => {
            (h, format!(":{p}"))
        }
        _ => (authority, String::new()),
    };
    let parts: Vec<&str> = host.split('.').collect();
    let masked = if parts.len() >= 3 {
        format!("{}.***.{}", parts[0], parts[parts.len() - 1])
    } else if parts.len() == 2 {
        let head: String = parts[0].chars().take(2).collect();
        format!("{head}***.{}", parts[1])
    } else {
        let head: String = host.chars().take(2).collect();
        format!("{head}***")
    };
    format!("{masked}{port_suffix}")
}

fn normalize_route_mode(raw: Option<&str>) -> &'static str {
    match raw.map(str::trim).map(str::to_ascii_lowercase).as_deref() {
        Some("proxy") => "proxy",
        Some("direct_first") => "direct_first",
        Some("proxy_first") => "proxy_first",
        _ => "direct",
    }
}

fn normalize_sort_chain(raw: Option<&[String]>) -> Vec<String> {
    let mut out = Vec::new();
    if let Some(items) = raw {
        for x in items {
            let k = x.trim();
            if DEFAULT_SORT_CHAIN.contains(&k) && !out.iter().any(|s| s == k) {
                out.push(k.to_string());
            }
        }
    }
    for &k in DEFAULT_SORT_CHAIN {
        if !out.iter().any(|s| s == k) {
            out.push(k.to_string());
        }
    }
    out
}

fn normalize_source_lines(cfg: &Value, base_url: &str) -> Vec<Value> {
    let mut raw_items: Vec<Value> = Vec::new();
    if let Some(arr) = cfg.get("lines").and_then(Value::as_array) {
        if !arr.is_empty() {
            raw_items = arr.clone();
        }
    }
    if raw_items.is_empty() {
        let b = base_url.trim().trim_end_matches('/');
        if !b.is_empty() {
            raw_items.push(json!({ "url": b, "enabled": true, "note": "主线路" }));
        }
        if let Some(backups) = cfg.get("backup_endpoints").and_then(Value::as_array) {
            for bu in backups {
                if let Some(s) = bu.as_str() {
                    raw_items.push(json!({ "url": s, "enabled": true, "note": "备用线路" }));
                } else if bu.is_object() {
                    raw_items.push(bu.clone());
                }
            }
        }
    }

    let mut out = Vec::new();
    let mut seen = HashSet::new();
    for item in raw_items {
        let (url_raw, enabled, name_raw, note_raw, id_raw, lat, ts, te, rm, ru) = match &item {
            Value::String(s) => (
                s.as_str(),
                true,
                "",
                "",
                "",
                Value::Null,
                Value::Null,
                Value::Null,
                None,
                "",
            ),
            Value::Object(m) => (
                m.get("url").and_then(Value::as_str).unwrap_or(""),
                m.get("enabled").and_then(Value::as_bool).unwrap_or(true),
                m.get("name").and_then(Value::as_str).unwrap_or(""),
                m.get("note").and_then(Value::as_str).unwrap_or(""),
                m.get("id").and_then(Value::as_str).unwrap_or(""),
                m.get("latency_ms").cloned().unwrap_or(Value::Null),
                m.get("test_status").cloned().unwrap_or(Value::Null),
                m.get("test_error").cloned().unwrap_or(Value::Null),
                m.get("route_mode").and_then(Value::as_str),
                m.get("route_used").and_then(Value::as_str).unwrap_or(""),
            ),
            _ => continue,
        };
        let url = url_raw.trim().trim_end_matches('/');
        if !(url.starts_with("http://") || url.starts_with("https://")) {
            continue;
        }
        if !seen.insert(url.to_string()) {
            continue;
        }
        let line_name: String = if !name_raw.trim().is_empty() {
            name_raw.trim()
        } else {
            note_raw.trim()
        }
        .chars()
        .take(80)
        .collect();
        let line_id = if !id_raw.trim().is_empty() {
            id_raw.trim().to_string()
        } else {
            line_key_of(url)
        };
        out.push(json!({
            "id": line_id,
            "url": url,
            "enabled": enabled,
            "name": line_name,
            "note": line_name,
            "latency_ms": lat,
            "test_status": ts,
            "test_error": te,
            "route_mode": normalize_route_mode(rm),
            "route_used": ru,
        }));
    }
    out
}

fn normalize_category_scope(raw: &Value) -> Vec<String> {
    let mut raw_tokens: Vec<String> = Vec::new();
    match raw {
        Value::String(s) => {
            for part in s.split(',') {
                let p = part.trim().to_ascii_lowercase();
                if !p.is_empty() {
                    raw_tokens.push(p);
                }
            }
        }
        Value::Array(arr) => {
            for v in arr {
                if let Some(s) = v.as_str() {
                    let p = s.trim().to_ascii_lowercase();
                    if !p.is_empty() {
                        raw_tokens.push(p);
                    }
                }
            }
        }
        _ => {}
    }
    if raw_tokens.is_empty() {
        return vec!["all".to_string()];
    }
    let has_explicit_av = raw_tokens.iter().any(|s| s == "av");
    if raw_tokens.iter().any(|s| s == "all") && !has_explicit_av {
        return vec!["all".to_string()];
    }

    let mut out = Vec::new();
    for tok in raw_tokens {
        match tok.as_str() {
            "regular" | "film" => {
                for &k in REGULAR_SCOPE_KEYS {
                    if !out.iter().any(|x| x == k) {
                        out.push(k.to_string());
                    }
                }
            }
            "all" => {
                for &k in REGULAR_SCOPE_KEYS {
                    if !out.iter().any(|x| x == k) {
                        out.push(k.to_string());
                    }
                }
                if !out.iter().any(|x| x == "midnight") {
                    out.push("midnight".to_string());
                }
            }
            k if ALL_SCOPE_KEYS.contains(&k) => {
                if !out.iter().any(|x| x == k) {
                    out.push(k.to_string());
                }
            }
            _ => {}
        }
    }
    if out.is_empty() {
        vec!["all".to_string()]
    } else {
        out
    }
}

fn source_custom_name(cfg: &Value) -> String {
    for key in ["display_name", "custom_name"] {
        if let Some(s) = cfg.get(key).and_then(Value::as_str) {
            let t = s.trim();
            if !t.is_empty() {
                return t.chars().take(80).collect();
            }
        }
    }
    String::new()
}

fn display_source_name(name: &str, cfg: &Value) -> String {
    let custom = source_custom_name(cfg);
    if !custom.is_empty() {
        return custom;
    }
    let n = name.trim();
    if n == "基本盘 Emby" {
        let server = cfg
            .get("server_name")
            .or_else(|| cfg.get("remote_server_name"))
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        if !server.is_empty() && !matches!(server, "基本盘 Emby" | "基本盘源（未设置）" | "未配置") {
            return format!("基本盘 Emby（{server}）");
        }
    }
    n.to_string()
}

fn line_source_name(name: &str, cfg: &Value) -> String {
    let custom = source_custom_name(cfg);
    if !custom.is_empty() {
        return custom;
    }
    let n = name.trim();
    if n == "基本盘 Emby" {
        let server = cfg
            .get("server_name")
            .or_else(|| cfg.get("remote_server_name"))
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        if !server.is_empty() && !matches!(server, "基本盘 Emby" | "基本盘源（未设置）" | "未配置") {
            return server.to_string();
        }
    }
    n.to_string()
}

fn is_provider_in_cooldown(source_id: &str) -> bool {
    let now = now_unix_secs();
    if let Ok(mut map) = PROVIDER_COOLDOWN.lock() {
        if let Some(&until) = map.get(source_id) {
            if until > now {
                return true;
            }
            map.remove(source_id);
        }
    }
    false
}

fn clear_provider_cooldown(source_id: &str) {
    if let Ok(mut map) = PROVIDER_COOLDOWN.lock() {
        map.remove(source_id);
    }
}

fn normalize_provider_settings(raw: Option<Value>) -> Value {
    let obj = raw.as_ref().and_then(Value::as_object);
    let strat = match obj.and_then(|m| m.get("sort_strategy")).and_then(Value::as_str) {
        Some(s @ ("server_first" | "quality_first" | "hybrid" | "custom")) => s,
        _ => "hybrid",
    };
    let raw_chain: Option<Vec<String>> = obj
        .and_then(|m| m.get("sort_chain"))
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(Value::as_str)
                .map(ToOwned::to_owned)
                .collect()
        })
        .filter(|v: &Vec<String>| !v.is_empty());
    let chain = match raw_chain {
        Some(c) => normalize_sort_chain(Some(&c)),
        None => {
            if matches!(strat, "quality_first" | "hybrid") {
                DEFAULT_SORT_CHAIN.iter().map(|s| (*s).to_string()).collect()
            } else {
                vec![
                    "server".into(),
                    "source_type".into(),
                    "hdr".into(),
                    "resolution".into(),
                    "hq".into(),
                    "bitrate".into(),
                ]
            }
        }
    };
    let mut sm = match obj.and_then(|m| m.get("stream_mode")).and_then(Value::as_str) {
        Some(s @ ("proxy" | "redirect_302" | "smart")) => s,
        _ => "smart",
    };
    let smart_applied = obj
        .and_then(|m| m.get("smart_stream_default_applied"))
        .and_then(Value::as_bool)
        .unwrap_or(false);
    if !smart_applied && sm == "proxy" {
        sm = "smart";
    }
    let mut stm = match obj
        .and_then(|m| m.get("smart_tailscale_mode"))
        .and_then(Value::as_str)
    {
        Some(s @ ("auto" | "proxy" | "redirect_302")) => s,
        _ => "auto",
    };
    let ts_applied = obj
        .and_then(|m| m.get("smart_tailscale_auto_applied"))
        .and_then(Value::as_bool)
        .unwrap_or(false);
    if !ts_applied && stm == "redirect_302" {
        stm = "auto";
    }
    let watch_scopes: Vec<String> = obj
        .and_then(|m| m.get("watch_scopes"))
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(Value::as_str)
                .filter(|s| VALID_WATCH_SCOPES.contains(s))
                .map(ToOwned::to_owned)
                .collect()
        })
        .unwrap_or_else(|| DEFAULT_WATCH_SCOPES.iter().map(|s| (*s).to_string()).collect());
    let watch_collection_ids: Vec<String> = obj
        .and_then(|m| m.get("watch_collection_ids"))
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(ToOwned::to_owned)
                .collect()
        })
        .unwrap_or_default();

    json!({
        "passthrough_302": obj.and_then(|m| m.get("passthrough_302")).and_then(Value::as_bool).unwrap_or(true),
        "stream_mode": sm,
        "smart_tailscale_mode": stm,
        "smart_tailscale_auto_applied": true,
        "smart_stream_default_applied": true,
        "sort_strategy": strat,
        "sort_chain": chain,
        "cache_days": obj.and_then(|m| m.get("cache_days")).and_then(Value::as_i64).unwrap_or(30).clamp(1, 365),
        "missing_cache_days": obj.and_then(|m| m.get("missing_cache_days")).and_then(Value::as_i64).unwrap_or(7).clamp(1, 60),
        "watch_enabled": obj.and_then(|m| m.get("watch_enabled")).and_then(Value::as_bool).unwrap_or(true),
        "watch_interval_hours": obj.and_then(|m| m.get("watch_interval_hours")).and_then(Value::as_i64).unwrap_or(168).clamp(0, 720),
        "watch_scopes": watch_scopes,
        "watch_collection_ids": watch_collection_ids,
        "auto_mp_subscribe": obj.and_then(|m| m.get("auto_mp_subscribe")).and_then(Value::as_bool).unwrap_or(false),
        "auto_mp_subscribe_include_midnight": obj.and_then(|m| m.get("auto_mp_subscribe_include_midnight")).and_then(Value::as_bool).unwrap_or(false),
        "auto_mp_subscribe_max_per_run": obj.and_then(|m| m.get("auto_mp_subscribe_max_per_run")).and_then(Value::as_i64).unwrap_or(3).clamp(1, 20),
        "last_watch_probe_at": obj.and_then(|m| m.get("last_watch_probe_at")).cloned().unwrap_or(Value::Null),
        "last_watch_summary": obj.and_then(|m| m.get("last_watch_summary")).filter(|v| v.is_object()).cloned().unwrap_or_else(|| json!({})),
    })
}

async fn load_provider_settings(pool: &PgPool) -> VlResult<Value> {
    let raw = get_state(pool, PROVIDER_SETTINGS_KEY).await?;
    Ok(normalize_provider_settings(raw))
}

async fn list_provider_sources(pool: &PgPool, cfg: &AppConfig) -> VlResult<Vec<Value>> {
    let mut rows: Vec<ProviderSourceRow> = sqlx::query_as(
        "SELECT source_id, kind, role, default_sync_domain, name, \
                COALESCE(base_url, '') AS base_url, COALESCE(secret_ref, '') AS secret_ref, \
                enabled, COALESCE(config_json, '{}'::jsonb) AS config_json, \
                COALESCE(health_status, 'unknown') AS health_status, \
                COALESCE(last_error, '') AS last_error \
         FROM sources \
         WHERE kind IN ('emby', 'emby_favorites', 'emby_provider')",
    )
    .fetch_all(pool)
    .await
    .map_err(|e| VlError::Db(format!("查询供源池列表失败: {e}")))?;

    rows.sort_by(|a, b| {
        let pa = a
            .config_json
            .get("provider_priority")
            .and_then(Value::as_i64)
            .unwrap_or(if a.kind == "emby" {
                1
            } else if a.kind == "emby_provider" {
                20
            } else {
                50
            });
        let pb = b
            .config_json
            .get("provider_priority")
            .and_then(Value::as_i64)
            .unwrap_or(if b.kind == "emby" {
                1
            } else if b.kind == "emby_provider" {
                20
            } else {
                50
            });
        let ka = if a.kind == "emby" { 0 } else { 1 };
        let kb = if b.kind == "emby" { 0 } else { 1 };
        (pa, ka, a.name.as_str()).cmp(&(pb, kb, b.name.as_str()))
    });

    // 线路级状态（表不存在时优雅降级）
    let line_rows: Vec<(Uuid, String, String)> = sqlx::query_as(
        "SELECT source_id, line_key, COALESCE(last_category, '') FROM provider_line_status",
    )
    .fetch_all(pool)
    .await
    .unwrap_or_default();
    let mut line_cats: HashMap<Uuid, HashMap<String, String>> = HashMap::new();
    for (sid, lk, cat) in line_rows {
        line_cats.entry(sid).or_default().insert(lk, cat);
    }

    // 熔断状态（表不存在时优雅降级）
    let circuit_rows: Vec<(Uuid, String, Option<DateTime<Utc>>)> = sqlx::query_as(
        "SELECT source_id, COALESCE(state, 'closed'), open_until FROM provider_circuit_state",
    )
    .fetch_all(pool)
    .await
    .unwrap_or_default();
    let mut circuit_map: HashMap<Uuid, (String, Option<DateTime<Utc>>)> = HashMap::new();
    for (sid, st, until) in circuit_rows {
        circuit_map.insert(sid, (st, until));
    }

    // 读取运行时覆盖中的 emby_new_apikey（兼容页面重填/旧库迁移密文检测）
    let rt_emby_key_state = match get_state(pool, "runtime_config").await.ok().flatten() {
        Some(v) => match v.get("emby_new_apikey").and_then(Value::as_str) {
            Some(raw) => vl_core::vault::inspect_secret_status(Some(&cfg.secret_dir), raw),
            None => vl_core::vault::SecretDecodeState::Empty,
        },
        None => vl_core::vault::SecretDecodeState::Empty,
    };

    let now = Utc::now();
    let mut out = Vec::with_capacity(rows.len());
    for (i, r) in rows.iter().enumerate() {
        let idx = (i + 1) as i64;
        let sid_str = r.source_id.to_string();
        let default_en = matches!(r.kind.as_str(), "emby" | "emby_provider");
        let provider_enabled = r
            .config_json
            .get("provider_enabled")
            .and_then(Value::as_bool)
            .unwrap_or(default_en);
        let lines = normalize_source_lines(&r.config_json, &r.base_url);
        let enabled_urls: Vec<&str> = lines
            .iter()
            .filter(|ln| ln.get("enabled").and_then(Value::as_bool).unwrap_or(false))
            .filter_map(|ln| ln.get("url").and_then(Value::as_str))
            .collect();
        let eff_base = if let Some(first) = enabled_urls.first() {
            (*first).to_string()
        } else if r
            .config_json
            .get("lines")
            .and_then(Value::as_array)
            .map(|a| !a.is_empty())
            .unwrap_or(false)
        {
            String::new()
        } else {
            r.base_url.trim().trim_end_matches('/').to_string()
        };
        let is_primary_emby = r.secret_ref.trim() == "env:EMBY_NEW_APIKEY"
            || r.name == SOURCE_NAME_PRIMARY
            || (r.kind == "emby"
                && !cfg.emby_new_host.is_empty()
                && eff_base
                    .trim_end_matches('/')
                    .eq_ignore_ascii_case(cfg.emby_new_host.trim_end_matches('/')));
        let tok_present = resolve_provider_token(
            cfg,
            &r.name,
            if eff_base.is_empty() {
                &r.base_url
            } else {
                &eff_base
            },
            &r.secret_ref,
            &r.config_json,
        )
        .is_some()
            || (is_primary_emby
                && matches!(rt_emby_key_state, vl_core::vault::SecretDecodeState::Ok(_)));
        let public_url = r
            .config_json
            .get("public_url")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .trim_end_matches('/')
            .to_string();
        let effective_public_url = if !public_url.is_empty() {
            public_url.clone()
        } else {
            eff_base.clone()
        };
        let needs_public_url = effective_public_url.contains("host.docker.internal")
            || effective_public_url.contains("127.0.0.1")
            || effective_public_url.contains("localhost");
        let (circ_state, circ_open) = match circuit_map.get(&r.source_id) {
            Some((st, until)) => {
                let open = st == "open" && until.map(|u| u > now).unwrap_or(true);
                (st.as_str(), open || st == "half_open")
            }
            None => ("closed", false),
        };
        let in_cooldown = is_provider_in_cooldown(&sid_str) || circ_open;
        let health = if in_cooldown {
            "cooldown"
        } else if r.health_status.trim().is_empty() {
            "unknown"
        } else {
            r.health_status.as_str()
        };

        let per_line = line_cats.get(&r.source_id);
        let bad_line_count = lines
            .iter()
            .filter(|ln| {
                if !ln.get("enabled").and_then(Value::as_bool).unwrap_or(false) {
                    return false;
                }
                let u = ln.get("url").and_then(Value::as_str).unwrap_or("");
                let key = line_key_of(u);
                if let Some(cat) = per_line.and_then(|m| m.get(&key)) {
                    if !cat.is_empty() && cat != "ok" {
                        return true;
                    }
                }
                ln.get("test_status").and_then(Value::as_str) == Some("error")
            })
            .count();

        let role_label = match r.kind.as_str() {
            "emby" => "全量主源",
            "emby_provider" => "纯供源池",
            "emby_favorites" => "供源池（旧仅拉收藏）",
            other => other,
        };
        let priority = r
            .config_json
            .get("provider_priority")
            .and_then(Value::as_i64)
            .unwrap_or(idx * 10);
        let progress_sync = r
            .config_json
            .get("progress_sync")
            .and_then(Value::as_bool)
            .unwrap_or(r.name == SOURCE_NAME_PRIMARY);
        let has_saved_password = r
            .config_json
            .get("password_enc")
            .and_then(Value::as_str)
            .map(|s| !s.trim().is_empty())
            .unwrap_or(false);
        let scope = normalize_category_scope(
            r.config_json
                .get("category_scope")
                .unwrap_or(&Value::Null),
        );
        let manual_locked = r
            .config_json
            .get("manual_role_locked")
            .and_then(Value::as_bool)
            .unwrap_or(false)
            || r.config_json
                .get("manual_scope_locked")
                .and_then(Value::as_bool)
                .unwrap_or(false);

        let raw_tok_enc = r
            .config_json
            .get("access_token_enc")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        let raw_pw_enc = r
            .config_json
            .get("password_enc")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        let tok_decrypt_failed = !tok_present
            && ((!raw_tok_enc.is_empty()
                && decrypt_secret_value(&cfg.secret_dir, raw_tok_enc).is_none())
                || (is_primary_emby
                    && matches!(
                        rt_emby_key_state,
                        vl_core::vault::SecretDecodeState::DecryptFailed
                    )));
        let pw_decrypt_failed = !raw_pw_enc.is_empty()
            && decrypt_secret_value(&cfg.secret_dir, raw_pw_enc).is_none();
        let secret_decrypt_failed = tok_decrypt_failed || pw_decrypt_failed;
        let secret_error = if secret_decrypt_failed {
            Some("密钥丢失，需要重新填写 Emby API Key".to_string())
        } else {
            None
        };
        let eff_last_error = if secret_decrypt_failed && r.last_error.trim().is_empty() {
            "密钥丢失，需要重新填写 Emby API Key".to_string()
        } else {
            r.last_error.clone()
        };

        out.push(json!({
            "source_id": sid_str,
            "name": display_source_name(&r.name, &r.config_json),
            "line_name": line_source_name(&r.name, &r.config_json),
            "custom_name": source_custom_name(&r.config_json),
            "kind": r.kind,
            "role": r.role.as_deref().unwrap_or(""),
            "default_sync_domain": r.default_sync_domain.as_deref().unwrap_or("film"),
            "role_label": role_label,
            "base_url": eff_base,
            "public_url": public_url,
            "effective_public_url": effective_public_url,
            "needs_public_url": needs_public_url,
            "configured": !eff_base.is_empty() && tok_present,
            "secret_decrypt_failed": secret_decrypt_failed,
            "secret_error": secret_error,
            "enabled": r.enabled,
            "provider_enabled": provider_enabled,
            "provider_priority": priority,
            "rank": idx,
            "health": health,
            "health_status": r.health_status,
            "in_cooldown": in_cooldown,
            "circuit_state": circ_state,
            "backup_endpoint_count": enabled_urls.len().saturating_sub(1),
            "lines": lines,
            "line_count": lines.len(),
            "enabled_line_count": enabled_urls.len(),
            "bad_line_count": bad_line_count,
            "category_scope": scope,
            "manual_locked": manual_locked,
            "last_latency_ms": r.config_json.get("last_latency_ms").cloned().unwrap_or(Value::Null),
            "last_error": eff_last_error,
            "username": r.config_json.get("username").and_then(Value::as_str).unwrap_or(""),
            "has_saved_password": has_saved_password,
            "remote_server_name": r.config_json.get("remote_server_name").and_then(Value::as_str).unwrap_or(""),
            "progress_sync": progress_sync,
        }));
    }
    Ok(out)
}

// ---------------------------------------------------------------------------
// 供源统计记录与看板聚合
// ---------------------------------------------------------------------------

fn classify_probe(status_code: Option<u16>, error: &str) -> &'static str {
    if let Some(code) = status_code {
        if (200..400).contains(&code) {
            return "ok";
        }
        if code == 401 || code == 403 {
            return "auth_error";
        }
        if (400..500).contains(&code) {
            return "client_error";
        }
        return "server_error";
    }
    let low = error.to_ascii_lowercase();
    if low.contains("timeout") || low.contains("timed out") {
        "timeout_error"
    } else {
        "network_error"
    }
}

fn truncate_utc_hour(dt: DateTime<Utc>) -> DateTime<Utc> {
    dt.with_minute(0)
        .and_then(|d| d.with_second(0))
        .and_then(|d| d.with_nanosecond(0))
        .unwrap_or(dt)
}

async fn record_provider_probe_stats(
    pool: &PgPool,
    source_id: Uuid,
    endpoint: &str,
    status_code: Option<u16>,
    latency_ms: i64,
    error: &str,
    line_url: &str,
    line_name: &str,
) {
    let now = Utc::now();
    let bucket = truncate_utc_hour(now);
    let cat = classify_probe(status_code, error);
    let lat = latency_ms.max(0);
    let code_i32 = status_code.map(|c| c as i32).unwrap_or(0);
    let err_short: String = if cat == "ok" {
        String::new()
    } else if !error.is_empty() {
        error.chars().take(240).collect()
    } else if let Some(c) = status_code {
        format!("HTTP {c}")
    } else {
        cat.to_string()
    };

    let ok_inc = i32::from(cat == "ok");
    let auth_inc = i32::from(cat == "auth_error");
    let client_inc = i32::from(cat == "client_error");
    let server_inc = i32::from(cat == "server_error");
    let net_inc = i32::from(cat == "network_error");
    let to_inc = i32::from(cat == "timeout_error");

    // 1. 小时桶统计（表不存在时静默忽略）
    let _ = sqlx::query(
        "INSERT INTO provider_request_hourly \
            (source_id, bucket_hour, endpoint, total, ok, auth_error, client_error, \
             server_error, network_error, timeout_error, latency_sum_ms, latency_max_ms, \
             last_status, last_error, updated_at) \
         VALUES ($1, $2, $3, 1, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, NOW()) \
         ON CONFLICT (source_id, bucket_hour, endpoint) DO UPDATE SET \
            total = provider_request_hourly.total + 1, \
            ok = provider_request_hourly.ok + EXCLUDED.ok, \
            auth_error = provider_request_hourly.auth_error + EXCLUDED.auth_error, \
            client_error = provider_request_hourly.client_error + EXCLUDED.client_error, \
            server_error = provider_request_hourly.server_error + EXCLUDED.server_error, \
            network_error = provider_request_hourly.network_error + EXCLUDED.network_error, \
            timeout_error = provider_request_hourly.timeout_error + EXCLUDED.timeout_error, \
            latency_sum_ms = provider_request_hourly.latency_sum_ms + EXCLUDED.latency_sum_ms, \
            latency_max_ms = GREATEST(provider_request_hourly.latency_max_ms, EXCLUDED.latency_max_ms), \
            last_status = CASE WHEN EXCLUDED.last_status <> 0 THEN EXCLUDED.last_status ELSE provider_request_hourly.last_status END, \
            last_error = CASE WHEN EXCLUDED.last_error <> '' THEN EXCLUDED.last_error ELSE provider_request_hourly.last_error END, \
            updated_at = NOW()",
    )
    .bind(source_id)
    .bind(bucket)
    .bind(&endpoint[..endpoint.len().min(32)])
    .bind(ok_inc)
    .bind(auth_inc)
    .bind(client_inc)
    .bind(server_inc)
    .bind(net_inc)
    .bind(to_inc)
    .bind(lat)
    .bind(lat.min(i32::MAX as i64) as i32)
    .bind(code_i32)
    .bind(&err_short)
    .execute(pool)
    .await;

    // 2. 逐线状态与逐线小时桶
    if !line_url.trim().is_empty() {
        let lkey = line_key_of(line_url);
        let label = mask_line_label(line_url, line_name);
        let err_inc = i32::from(cat != "ok");
        let _ = sqlx::query(
            "INSERT INTO provider_line_status \
                (source_id, line_key, label, last_status, last_category, last_error, \
                 last_latency_ms, total, ok, errors, last_at, last_success_at, updated_at) \
             VALUES ($1, $2, $3, $4, $5, $6, $7, 1, $8, $9, NOW(), \
                     CASE WHEN $8 > 0 THEN NOW() ELSE NULL END, NOW()) \
             ON CONFLICT (source_id, line_key) DO UPDATE SET \
                label = EXCLUDED.label, \
                last_status = EXCLUDED.last_status, \
                last_category = EXCLUDED.last_category, \
                last_error = EXCLUDED.last_error, \
                last_latency_ms = EXCLUDED.last_latency_ms, \
                total = provider_line_status.total + 1, \
                ok = provider_line_status.ok + EXCLUDED.ok, \
                errors = provider_line_status.errors + EXCLUDED.errors, \
                last_at = NOW(), \
                last_success_at = CASE WHEN EXCLUDED.ok > 0 THEN NOW() ELSE provider_line_status.last_success_at END, \
                updated_at = NOW()",
        )
        .bind(source_id)
        .bind(&lkey)
        .bind(&label)
        .bind(code_i32)
        .bind(cat)
        .bind(&err_short)
        .bind(lat.min(i32::MAX as i64) as i32)
        .bind(ok_inc)
        .bind(err_inc)
        .execute(pool)
        .await;

        let _ = sqlx::query(
            "INSERT INTO provider_line_hourly \
                (source_id, bucket_hour, line_key, label, total, ok, errors, \
                 auth_error, server_error, latency_sum_ms, updated_at) \
             VALUES ($1, $2, $3, $4, 1, $5, $6, $7, $8, $9, NOW()) \
             ON CONFLICT (source_id, bucket_hour, line_key) DO UPDATE SET \
                label = EXCLUDED.label, \
                total = provider_line_hourly.total + 1, \
                ok = provider_line_hourly.ok + EXCLUDED.ok, \
                errors = provider_line_hourly.errors + EXCLUDED.errors, \
                auth_error = provider_line_hourly.auth_error + EXCLUDED.auth_error, \
                server_error = provider_line_hourly.server_error + EXCLUDED.server_error, \
                latency_sum_ms = provider_line_hourly.latency_sum_ms + EXCLUDED.latency_sum_ms, \
                updated_at = NOW()",
        )
        .bind(source_id)
        .bind(bucket)
        .bind(&lkey)
        .bind(&label)
        .bind(ok_inc)
        .bind(err_inc)
        .bind(auth_inc)
        .bind(server_inc)
        .bind(lat)
        .execute(pool)
        .await;
    }

    // 3. 熔断器状态机
    if cat == "ok" {
        let _ = sqlx::query(
            "INSERT INTO provider_circuit_state \
                (source_id, state, reason, consecutive_auth_failures, consecutive_failures, \
                 open_count, open_until, probe_started_at, last_success_at, last_error, updated_at) \
             VALUES ($1, 'closed', '', 0, 0, 0, NULL, NULL, NOW(), '', NOW()) \
             ON CONFLICT (source_id) DO UPDATE SET \
                state = 'closed', reason = '', consecutive_auth_failures = 0, \
                consecutive_failures = 0, open_count = 0, open_until = NULL, \
                probe_started_at = NULL, last_success_at = NOW(), last_error = '', updated_at = NOW()",
        )
        .bind(source_id)
        .execute(pool)
        .await;
    } else if cat == "auth_error" {
        let prev: Option<(String, i32, i32, i32)> = sqlx::query_as(
            "SELECT COALESCE(state, 'closed'), COALESCE(consecutive_auth_failures, 0), \
                    COALESCE(consecutive_failures, 0), COALESCE(open_count, 0) \
             FROM provider_circuit_state WHERE source_id = $1",
        )
        .bind(source_id)
        .fetch_optional(pool)
        .await
        .ok()
        .flatten();
        let (prev_state, prev_auth, prev_fail, prev_open) =
            prev.unwrap_or(("closed".to_string(), 0, 0, 0));
        let new_auth = prev_auth + 1;
        let new_fail = prev_fail + 1;
        let (new_state, new_reason, new_open_count, open_until) =
            if (new_auth as i64) >= AUTH_FAIL_THRESHOLD {
                let oc = (prev_open + 1).max(1);
                let idx = ((oc - 1) as usize).min(AUTH_BACKOFF_MINUTES.len() - 1);
                let mins = AUTH_BACKOFF_MINUTES[idx];
                ("open", "auth", oc, Some(now + Duration::minutes(mins)))
            } else {
                (prev_state.as_str(), "", prev_open, None)
            };
        let auth_err_msg = format!("HTTP {code_i32} 供源授权失效（token 无效）");
        let _ = sqlx::query(
            "INSERT INTO provider_circuit_state \
                (source_id, state, reason, consecutive_auth_failures, consecutive_failures, \
                 open_count, open_until, probe_started_at, last_auth_error_at, last_error, updated_at) \
             VALUES ($1, $2, $3, $4, $5, $6, $7, NULL, NOW(), $8, NOW()) \
             ON CONFLICT (source_id) DO UPDATE SET \
                state = EXCLUDED.state, \
                reason = CASE WHEN EXCLUDED.reason <> '' THEN EXCLUDED.reason ELSE provider_circuit_state.reason END, \
                consecutive_auth_failures = EXCLUDED.consecutive_auth_failures, \
                consecutive_failures = EXCLUDED.consecutive_failures, \
                open_count = EXCLUDED.open_count, \
                open_until = COALESCE(EXCLUDED.open_until, provider_circuit_state.open_until), \
                probe_started_at = NULL, \
                last_auth_error_at = NOW(), \
                last_error = EXCLUDED.last_error, \
                updated_at = NOW()",
        )
        .bind(source_id)
        .bind(new_state)
        .bind(new_reason)
        .bind(new_auth)
        .bind(new_fail)
        .bind(new_open_count)
        .bind(open_until)
        .bind(&auth_err_msg)
        .execute(pool)
        .await;
    } else {
        let prev: Option<(String, i32, i32)> = sqlx::query_as(
            "SELECT COALESCE(state, 'closed'), COALESCE(consecutive_failures, 0), COALESCE(open_count, 0) \
             FROM provider_circuit_state WHERE source_id = $1",
        )
        .bind(source_id)
        .fetch_optional(pool)
        .await
        .ok()
        .flatten();
        let (prev_state, prev_fail, prev_open) = prev.unwrap_or(("closed".to_string(), 0, 0));
        let new_fail = prev_fail + 1;
        let trip = ((new_fail as i64) >= FAIL_THRESHOLD && prev_state == "closed")
            || prev_state == "half_open";
        let new_state = if trip { "open" } else { prev_state.as_str() };
        let new_reason = if trip {
            if cat == "server_error" {
                "server"
            } else {
                "network"
            }
        } else {
            ""
        };
        let new_open = if trip { prev_open + 1 } else { prev_open };
        let open_until = if trip {
            Some(now + Duration::minutes(FAIL_BACKOFF_MINUTES))
        } else {
            None
        };
        let _ = sqlx::query(
            "INSERT INTO provider_circuit_state \
                (source_id, state, reason, consecutive_auth_failures, consecutive_failures, \
                 open_count, open_until, probe_started_at, last_error, updated_at) \
             VALUES ($1, $2, $3, 0, $4, $5, $6, NULL, $7, NOW()) \
             ON CONFLICT (source_id) DO UPDATE SET \
                state = EXCLUDED.state, \
                reason = CASE WHEN EXCLUDED.reason <> '' THEN EXCLUDED.reason ELSE provider_circuit_state.reason END, \
                consecutive_failures = EXCLUDED.consecutive_failures, \
                open_count = EXCLUDED.open_count, \
                open_until = COALESCE(EXCLUDED.open_until, provider_circuit_state.open_until), \
                probe_started_at = NULL, \
                last_error = EXCLUDED.last_error, \
                updated_at = NOW()",
        )
        .bind(source_id)
        .bind(new_state)
        .bind(new_reason)
        .bind(new_fail)
        .bind(new_open)
        .bind(open_until)
        .bind(&err_short)
        .execute(pool)
        .await;
    }
}

#[derive(Debug, Default, Clone)]
struct BucketCounters {
    total: i64,
    ok: i64,
    auth_error: i64,
    client_error: i64,
    server_error: i64,
    network_error: i64,
    timeout_error: i64,
    latency_sum_ms: i64,
    latency_max_ms: i64,
}

impl BucketCounters {
    fn add_row(&mut self, r: &RequestHourlyRow) {
        self.total += r.total as i64;
        self.ok += r.ok as i64;
        self.auth_error += r.auth_error as i64;
        self.client_error += r.client_error as i64;
        self.server_error += r.server_error as i64;
        self.network_error += r.network_error as i64;
        self.timeout_error += r.timeout_error as i64;
        self.latency_sum_ms += r.latency_sum_ms;
        if (r.latency_max_ms as i64) > self.latency_max_ms {
            self.latency_max_ms = r.latency_max_ms as i64;
        }
    }

    fn to_json(&self) -> Value {
        json!({
            "total": self.total,
            "ok": self.ok,
            "auth_error": self.auth_error,
            "client_error": self.client_error,
            "server_error": self.server_error,
            "network_error": self.network_error,
            "timeout_error": self.timeout_error,
            "latency_sum_ms": self.latency_sum_ms,
            "latency_max_ms": self.latency_max_ms,
        })
    }
}

fn round1(num: f64) -> f64 {
    (num * 10.0).round() / 10.0
}

fn window_start_utc(hours: i64, now: DateTime<Utc>, cst: FixedOffset) -> DateTime<Utc> {
    if hours <= 24 {
        truncate_utc_hour(now) - Duration::hours((hours.max(1)) - 1)
    } else {
        let days = ((hours as f64) / 24.0).round().max(1.0) as i64;
        let now_cst = now.with_timezone(&cst);
        let start_date = now_cst.date_naive() - Duration::days(days - 1);
        start_date
            .and_hms_opt(0, 0, 0)
            .and_then(|ndt| ndt.and_local_timezone(cst).single())
            .map(|dt| dt.with_timezone(&Utc))
            .unwrap_or_else(|| truncate_utc_hour(now) - Duration::hours(hours))
    }
}

fn zero_filled_series(
    series: &HashMap<String, BucketCounters>,
    window_start: DateTime<Utc>,
    now: DateTime<Utc>,
    cst: FixedOffset,
    hourly: bool,
) -> Vec<Value> {
    let mut keys = Vec::new();
    if hourly {
        let mut b = truncate_utc_hour(window_start);
        let cur = truncate_utc_hour(now);
        while b <= cur {
            keys.push(b.with_timezone(&cst).format("%m-%d %H:00").to_string());
            b += Duration::hours(1);
        }
    } else {
        let mut d = window_start.with_timezone(&cst).date_naive();
        let today = now.with_timezone(&cst).date_naive();
        while d <= today {
            keys.push(d.format("%m-%d").to_string());
            d += Duration::days(1);
        }
    }
    keys.into_iter()
        .map(|k| {
            let v = series.get(&k);
            let total = v.map(|c| c.total).unwrap_or(0);
            let ok = v.map(|c| c.ok).unwrap_or(0);
            let auth_error = v.map(|c| c.auth_error).unwrap_or(0);
            json!({
                "label": k,
                "total": total,
                "ok": ok,
                "auth_error": auth_error,
                "errors": total - ok,
            })
        })
        .collect()
}

async fn build_provider_stats(pool: &PgPool, hours_raw: i64) -> VlResult<Value> {
    let hours = hours_raw.clamp(1, 24 * 30);
    let cst = FixedOffset::east_opt(8 * 3600).expect("valid +08:00 offset");
    let now = Utc::now();
    let since = window_start_utc(hours, now, cst);
    let since_24h = window_start_utc(24, now, cst);
    let cur_bucket = truncate_utc_hour(now);
    let query_from = since.min(since_24h);

    let sources: Vec<ProviderSourceRow> = sqlx::query_as(
        "SELECT source_id, kind, role, default_sync_domain, name, \
                COALESCE(base_url, '') AS base_url, COALESCE(secret_ref, '') AS secret_ref, \
                enabled, COALESCE(config_json, '{}'::jsonb) AS config_json, \
                COALESCE(health_status, 'unknown') AS health_status, \
                COALESCE(last_error, '') AS last_error \
         FROM sources \
         WHERE kind IN ('emby_provider', 'emby_favorites', 'emby', 'mp')",
    )
    .fetch_all(pool)
    .await
    .map_err(|e| VlError::Db(format!("查询供源统计源列表失败: {e}")))?;

    let req_rows: Vec<RequestHourlyRow> = sqlx::query_as(
        "SELECT source_id, bucket_hour, endpoint, total, ok, auth_error, client_error, \
                server_error, network_error, timeout_error, latency_sum_ms, latency_max_ms, \
                last_status, COALESCE(last_error, '') AS last_error \
         FROM provider_request_hourly \
         WHERE bucket_hour >= $1 AND bucket_hour <= $2",
    )
    .bind(query_from)
    .bind(cur_bucket)
    .fetch_all(pool)
    .await
    .unwrap_or_default();

    let line_hourly_rows: Vec<LineHourlyRow> = sqlx::query_as(
        "SELECT source_id, line_key, COALESCE(label, '') AS label, \
                total, ok, errors, auth_error, server_error, latency_sum_ms \
         FROM provider_line_hourly \
         WHERE bucket_hour >= $1 AND bucket_hour <= $2",
    )
    .bind(since)
    .bind(cur_bucket)
    .fetch_all(pool)
    .await
    .unwrap_or_default();

    let data_since_bucket: Option<DateTime<Utc>> =
        sqlx::query_scalar("SELECT MIN(bucket_hour) FROM provider_request_hourly")
            .fetch_optional(pool)
            .await
            .ok()
            .flatten()
            .flatten();

    let circuit_rows: Vec<CircuitRow> = sqlx::query_as(
        "SELECT source_id, COALESCE(state, 'closed') AS state, COALESCE(reason, '') AS reason, \
                COALESCE(consecutive_auth_failures, 0) AS consecutive_auth_failures, \
                COALESCE(consecutive_failures, 0) AS consecutive_failures, \
                COALESCE(open_count, 0) AS open_count, \
                open_until, last_auth_error_at, last_success_at, \
                COALESCE(last_error, '') AS last_error \
         FROM provider_circuit_state",
    )
    .fetch_all(pool)
    .await
    .unwrap_or_default();
    let circuits: HashMap<Uuid, CircuitRow> = circuit_rows
        .into_iter()
        .map(|r| (r.source_id, r))
        .collect();

    let line_status_rows: Vec<LineStatusRow> = sqlx::query_as(
        "SELECT source_id, line_key, COALESCE(label, '') AS label, \
                COALESCE(last_status, 0) AS last_status, \
                COALESCE(last_category, '') AS last_category, \
                COALESCE(last_error, '') AS last_error, \
                COALESCE(last_latency_ms, 0) AS last_latency_ms, \
                COALESCE(total, 0) AS total, COALESCE(ok, 0) AS ok, COALESCE(errors, 0) AS errors, \
                last_at, last_success_at \
         FROM provider_line_status",
    )
    .fetch_all(pool)
    .await
    .unwrap_or_default();
    let mut line_states: HashMap<Uuid, HashMap<String, LineStatusRow>> = HashMap::new();
    for r in line_status_rows {
        line_states
            .entry(r.source_id)
            .or_default()
            .insert(r.line_key.clone(), r);
    }

    #[derive(Default)]
    struct LineWinAgg {
        total: i64,
        ok: i64,
        errors: i64,
        auth_error: i64,
        server_error: i64,
    }
    let mut line_window: HashMap<Uuid, HashMap<String, LineWinAgg>> = HashMap::new();
    for r in line_hourly_rows {
        let agg = line_window
            .entry(r.source_id)
            .or_default()
            .entry(r.line_key)
            .or_default();
        agg.total += r.total as i64;
        agg.ok += r.ok as i64;
        agg.errors += r.errors as i64;
        agg.auth_error += r.auth_error as i64;
        agg.server_error += r.server_error as i64;
    }

    struct PerSourceAgg {
        row: ProviderSourceRow,
        provider_enabled: bool,
        sort_group: i64,
        provider_priority: i64,
        window: BucketCounters,
        last_24h: BucketCounters,
        hourly: HashMap<String, BucketCounters>,
        daily: HashMap<String, BucketCounters>,
        endpoints: HashMap<String, BucketCounters>,
        last_status: i32,
        last_error: String,
        last_bucket: Option<DateTime<Utc>>,
    }

    let mut per: HashMap<Uuid, PerSourceAgg> = HashMap::new();
    for src in sources {
        let prov_en = if src.kind == "emby_provider" {
            src.config_json
                .get("provider_enabled")
                .and_then(Value::as_bool)
                .unwrap_or(false)
        } else {
            src.enabled
        };
        let sort_group = if src.kind == "mp" {
            0
        } else if src.kind == "emby" {
            1
        } else {
            2
        };
        let prio = src
            .config_json
            .get("provider_priority")
            .and_then(Value::as_i64)
            .unwrap_or(if src.kind == "emby" {
                1
            } else if src.kind == "emby_provider" {
                20
            } else {
                50
            });
        let last_err = src.last_error.clone();
        per.insert(
            src.source_id,
            PerSourceAgg {
                row: src,
                provider_enabled: prov_en,
                sort_group,
                provider_priority: prio,
                window: BucketCounters::default(),
                last_24h: BucketCounters::default(),
                hourly: HashMap::new(),
                daily: HashMap::new(),
                endpoints: HashMap::new(),
                last_status: 0,
                last_error: last_err,
                last_bucket: None,
            },
        );
    }

    for r in &req_rows {
        let Some(agg) = per.get_mut(&r.source_id) else {
            continue;
        };
        let b = r.bucket_hour;
        if b >= since && b <= cur_bucket {
            agg.window.add_row(r);
            let cst_b = b.with_timezone(&cst);
            let hkey = cst_b.format("%m-%d %H:00").to_string();
            let dkey = cst_b.format("%m-%d").to_string();
            agg.hourly.entry(hkey).or_default().add_row(r);
            agg.daily.entry(dkey).or_default().add_row(r);
            agg.endpoints.entry(r.endpoint.clone()).or_default().add_row(r);
            if agg.last_bucket.map(|lb| b >= lb).unwrap_or(true) {
                agg.last_bucket = Some(b);
                if r.last_status != 0 {
                    agg.last_status = r.last_status;
                }
                if !r.last_error.is_empty() {
                    agg.last_error = r.last_error.clone();
                }
            }
        }
        if b >= since_24h && b <= cur_bucket {
            agg.last_24h.add_row(r);
        }
    }

    let mut out_sources_sortable: Vec<(i64, i64, String, Value)> = Vec::new();
    let mut alerts: Vec<Value> = Vec::new();
    let mut grand_total = 0i64;
    let mut grand_ok = 0i64;
    let mut grand_auth = 0i64;
    let mut grand_errors = 0i64;

    for (sid, agg) in per {
        let sid_str = sid.to_string();
        let total = agg.window.total;
        let errors = total - agg.window.ok;
        grand_total += total;
        grand_ok += agg.window.ok;
        grand_auth += agg.window.auth_error;
        grand_errors += errors;

        let mut peak_label = String::new();
        let mut peak_total = 0i64;
        let mut h_keys: Vec<(&String, &BucketCounters)> = agg.hourly.iter().collect();
        h_keys.sort_by(|a, b| a.0.cmp(b.0));
        for (label, c) in h_keys {
            if c.total > peak_total {
                peak_total = c.total;
                peak_label = label.clone();
            }
        }

        let circ = circuits.get(&sid);
        let circ_state = circ.map(|c| c.state.as_str()).unwrap_or("closed");
        let circ_reason = circ.map(|c| c.reason.as_str()).unwrap_or("");
        let circ_auth_fails = circ.map(|c| c.consecutive_auth_failures as i64).unwrap_or(0);
        let circ_fails = circ.map(|c| c.consecutive_failures as i64).unwrap_or(0);
        let circ_open_count = circ.map(|c| c.open_count as i64).unwrap_or(0);
        let circ_last_err = circ
            .map(|c| c.last_error.as_str())
            .filter(|s| !s.is_empty())
            .unwrap_or(agg.last_error.as_str());

        let circuit_json = json!({
            "state": circ_state,
            "reason": circ_reason,
            "consecutive_auth_failures": circ_auth_fails,
            "consecutive_failures": circ_fails,
            "open_count": circ_open_count,
            "open_until": circ.and_then(|c| c.open_until).map(|d| d.with_timezone(&cst).to_rfc3339()),
            "last_auth_error_at": circ.and_then(|c| c.last_auth_error_at).map(|d| d.with_timezone(&cst).to_rfc3339()),
            "last_success_at": circ.and_then(|c| c.last_success_at).map(|d| d.with_timezone(&cst).to_rfc3339()),
            "last_error": circ_last_err,
        });

        let cfg_lines = normalize_source_lines(&agg.row.config_json, &agg.row.base_url);
        let states_for_src = line_states.get(&sid);
        let win_for_src = line_window.get(&sid);
        let mut seen_keys = HashSet::new();
        let mut lines_out = Vec::new();
        let mut bad_lines_info: Vec<(String, String, String)> = Vec::new();

        for ln in &cfg_lines {
            let url = ln.get("url").and_then(Value::as_str).unwrap_or("");
            let lname = ln
                .get("name")
                .or_else(|| ln.get("note"))
                .and_then(Value::as_str)
                .unwrap_or("");
            let enabled = ln.get("enabled").and_then(Value::as_bool).unwrap_or(true);
            let lkey = line_key_of(url);
            if !seen_keys.insert(lkey.clone()) {
                continue;
            }
            let st_opt = states_for_src.and_then(|m| m.get(&lkey));
            let wc_opt = win_for_src.and_then(|m| m.get(&lkey));
            let cat = st_opt.map(|s| s.last_category.as_str()).unwrap_or("");
            let state = if !enabled {
                "disabled"
            } else if cat.is_empty() {
                "unknown"
            } else {
                cat
            };
            let state_text = if !enabled {
                "已禁用"
            } else {
                match cat {
                    "ok" => "正常",
                    "auth_error" => "401 授权失效",
                    "server_error" => "5xx 服务端错误",
                    "timeout_error" => "超时",
                    "network_error" => "网络错误",
                    "client_error" => "4xx 错误",
                    _ => "未实测",
                }
            };
            let bad = enabled && !cat.is_empty() && cat != "ok";
            let label = mask_line_label(url, lname);
            let last_at = st_opt
                .and_then(|s| s.last_at)
                .map(|d| d.with_timezone(&cst).format("%m-%d %H:%M").to_string())
                .unwrap_or_default();
            let last_success_at = st_opt
                .and_then(|s| s.last_success_at)
                .map(|d| d.with_timezone(&cst).format("%m-%d %H:%M").to_string())
                .unwrap_or_default();
            if bad {
                bad_lines_info.push((label.clone(), state_text.to_string(), last_success_at.clone()));
            }
            lines_out.push(json!({
                "label": label,
                "enabled": enabled,
                "state": state,
                "state_text": state_text,
                "bad": bad,
                "last_status": st_opt.map(|s| s.last_status).unwrap_or(0),
                "last_error": st_opt.map(|s| s.last_error.as_str()).unwrap_or(""),
                "latency_ms": st_opt.map(|s| s.last_latency_ms).unwrap_or(0),
                "total": wc_opt.map(|w| w.total).unwrap_or(0),
                "ok": wc_opt.map(|w| w.ok).unwrap_or(0),
                "errors": wc_opt.map(|w| w.errors).unwrap_or(0),
                "auth_error": wc_opt.map(|w| w.auth_error).unwrap_or(0),
                "server_error": wc_opt.map(|w| w.server_error).unwrap_or(0),
                "cumulative_total": st_opt.map(|s| s.total).unwrap_or(0),
                "cumulative_ok": st_opt.map(|s| s.ok).unwrap_or(0),
                "cumulative_errors": st_opt.map(|s| s.errors).unwrap_or(0),
                "removed": false,
                "last_at": last_at,
                "last_success_at": last_success_at,
            }));
        }

        if let Some(wmap) = win_for_src {
            let mut rem_total = 0i64;
            let mut rem_ok = 0i64;
            let mut rem_errors = 0i64;
            let mut rem_auth = 0i64;
            let mut rem_srv = 0i64;
            let mut cum_total = 0i64;
            let mut cum_ok = 0i64;
            let mut cum_errors = 0i64;
            for (k, w) in wmap {
                if seen_keys.contains(k) {
                    continue;
                }
                rem_total += w.total;
                rem_ok += w.ok;
                rem_errors += w.errors;
                rem_auth += w.auth_error;
                rem_srv += w.server_error;
                if let Some(st) = states_for_src.and_then(|m| m.get(k)) {
                    cum_total += st.total as i64;
                    cum_ok += st.ok as i64;
                    cum_errors += st.errors as i64;
                }
            }
            if rem_total > 0 {
                lines_out.push(json!({
                    "label": "已移除线路",
                    "enabled": false,
                    "state": "removed",
                    "state_text": "历史计数",
                    "bad": false,
                    "last_status": 0,
                    "last_error": "",
                    "latency_ms": 0,
                    "total": rem_total,
                    "ok": rem_ok,
                    "errors": rem_errors,
                    "auth_error": rem_auth,
                    "server_error": rem_srv,
                    "cumulative_total": cum_total,
                    "cumulative_ok": cum_ok,
                    "cumulative_errors": cum_errors,
                    "removed": true,
                    "last_at": "",
                    "last_success_at": "",
                }));
            }
        }

        let lines_window_total: i64 = lines_out
            .iter()
            .filter_map(|x| x.get("total").and_then(Value::as_i64))
            .sum();
        let lines_window_ok: i64 = lines_out
            .iter()
            .filter_map(|x| x.get("ok").and_then(Value::as_i64))
            .sum();
        let lines_window_errors: i64 = lines_out
            .iter()
            .filter_map(|x| x.get("errors").and_then(Value::as_i64))
            .sum();

        let err_rate = if total > 0 {
            round1((errors as f64) * 100.0 / (total as f64))
        } else {
            0.0
        };
        let auth_rate = if total > 0 {
            round1((agg.window.auth_error as f64) * 100.0 / (total as f64))
        } else {
            0.0
        };
        let avg_lat = if total > 0 {
            agg.window.latency_sum_ms / total
        } else {
            0
        };
        let l24_err_rate = if agg.last_24h.total > 0 {
            round1(((agg.last_24h.total - agg.last_24h.ok) as f64) * 100.0 / (agg.last_24h.total as f64))
        } else {
            0.0
        };
        let mut l24_obj = agg.last_24h.to_json();
        if let Some(m) = l24_obj.as_object_mut() {
            m.insert("error_rate".into(), json!(l24_err_rate));
        }

        let ep_map: Map<String, Value> = agg
            .endpoints
            .iter()
            .map(|(k, v)| (k.clone(), v.to_json()))
            .collect();

        let disp_name = display_source_name(&agg.row.name, &agg.row.config_json);
        let recovered = circ
            .and_then(|c| c.last_success_at.zip(c.last_auth_error_at))
            .map(|(s, a)| s > a)
            .unwrap_or(false);

        if matches!(circ_state, "open" | "half_open") && circ_reason == "auth" {
            let until_txt = circ
                .and_then(|c| c.open_until)
                .map(|d| d.with_timezone(&cst).format("%m-%d %H:%M").to_string())
                .unwrap_or_else(|| "-".to_string());
            alerts.push(json!({
                "level": "critical",
                "source_id": sid_str,
                "name": disp_name,
                "message": format!("token 失效已熔断（连续 401 {circ_auth_fails} 次），预计 {until_txt} 后自动探测；换好 token 后可在看板手动重置"),
            }));
        } else if agg.last_24h.auth_error >= AUTH_FAIL_THRESHOLD && circ_auth_fails > 0 && !recovered {
            alerts.push(json!({
                "level": "warning",
                "source_id": sid_str,
                "name": disp_name,
                "message": format!("近 24 小时 401/403 共 {} 次，token 可能已失效", agg.last_24h.auth_error),
            }));
        }

        if !bad_lines_info.is_empty()
            && !(matches!(circ_state, "open" | "half_open") && circ_reason == "auth")
        {
            let parts: Vec<String> = bad_lines_info
                .iter()
                .take(4)
                .map(|(lbl, st, ls)| {
                    if ls.is_empty() {
                        format!("{lbl} {st}（无成功记录）")
                    } else {
                        format!("{lbl} {st}（最近成功 {ls}）")
                    }
                })
                .collect();
            alerts.push(json!({
                "level": "warning",
                "source_id": sid_str,
                "name": disp_name,
                "message": format!("问题线路：{}", parts.join("；")),
            }));
        }

        if agg.last_24h.total >= 20
            && l24_err_rate > 50.0
            && !recovered
            && agg.row.health_status != "ok"
        {
            alerts.push(json!({
                "level": "warning",
                "source_id": sid_str,
                "name": disp_name,
                "message": format!("近 24 小时错误率 {l24_err_rate}%（{} 次请求）", agg.last_24h.total),
            }));
        }

        let item = json!({
            "source_id": sid_str,
            "name": disp_name,
            "kind": agg.row.kind,
            "provider_enabled": agg.provider_enabled,
            "provider_priority": agg.provider_priority,
            "sort_group": agg.sort_group,
            "health_status": agg.row.health_status,
            "total": total,
            "ok": agg.window.ok,
            "errors": errors,
            "auth_error": agg.window.auth_error,
            "client_error": agg.window.client_error,
            "server_error": agg.window.server_error,
            "network_error": agg.window.network_error,
            "timeout_error": agg.window.timeout_error,
            "error_rate": err_rate,
            "auth_rate": auth_rate,
            "avg_latency_ms": avg_lat,
            "max_latency_ms": agg.window.latency_max_ms,
            "last_24h": l24_obj,
            "peak_hour": peak_label,
            "peak_hour_total": peak_total,
            "hourly": zero_filled_series(&agg.hourly, since, now, cst, true),
            "daily": zero_filled_series(&agg.daily, since, now, cst, false),
            "endpoints": Value::Object(ep_map),
            "last_status": agg.last_status,
            "lines": lines_out,
            "bad_line_count": bad_lines_info.len(),
            "lines_window_total": lines_window_total,
            "unassigned_total": (total - lines_window_total).max(0),
            "unassigned_ok": agg.window.ok - lines_window_ok,
            "unassigned_errors": errors - lines_window_errors,
            "last_error": circ_last_err,
            "circuit": circuit_json,
        });
        out_sources_sortable.push((agg.sort_group, agg.provider_priority, disp_name, item));
    }

    out_sources_sortable.sort_by(|a, b| (a.0, a.1, a.2.as_str()).cmp(&(b.0, b.1, b.2.as_str())));
    let out_sources: Vec<Value> = out_sources_sortable.into_iter().map(|x| x.3).collect();

    let total_err_rate = if grand_total > 0 {
        round1((grand_errors as f64) * 100.0 / (grand_total as f64))
    } else {
        0.0
    };
    let window_label = if hours <= 24 {
        "近 24 小时"
    } else if hours <= 168 {
        "近 7 天"
    } else {
        "近 30 天"
    };

    Ok(json!({
        "hours": hours,
        "window_label": window_label,
        "window_start": since.with_timezone(&cst).to_rfc3339(),
        "data_since": data_since_bucket.map(|d| d.with_timezone(&cst).to_rfc3339()),
        "generated_at": now.with_timezone(&cst).to_rfc3339(),
        "timezone": "Asia/Shanghai",
        "scope_note": "供源 API 请求（聚合/搜索/测速/重登），不含播放取流与取流预检；窗口按整小时桶对齐（24h=24桶、7/30天按日桶），逐线为本时段计数，未归线为历史数据/无线路请求；小时桶持久化，保留 90 天",
        "circuit_policy": {
            "auth_fail_threshold": AUTH_FAIL_THRESHOLD,
            "auth_backoff_minutes": AUTH_BACKOFF_MINUTES,
            "fail_threshold": FAIL_THRESHOLD,
            "fail_backoff_minutes": FAIL_BACKOFF_MINUTES,
        },
        "totals": {
            "total": grand_total,
            "ok": grand_ok,
            "auth_error": grand_auth,
            "errors": grand_errors,
            "error_rate": total_err_rate,
        },
        "alerts": alerts,
        "sources": out_sources,
    }))
}

// ---------------------------------------------------------------------------
// 线路测速核心（严格 C22 短事务纪律：无 DB 连接持有状态下执行并发外呼）
// ---------------------------------------------------------------------------

struct LineProbeResult {
    line_id: String,
    url: String,
    name: String,
    ok: bool,
    status_code: Option<u16>,
    latency_ms: i64,
    error: String,
}

async fn test_providers_latency_inner(
    pool: &PgPool,
    cfg: &AppConfig,
    only_source_id: Option<Uuid>,
) -> VlResult<(usize, usize, Vec<Value>)> {
    // 第 1 阶段：短查询，读取待测速的供源清单
    let rows: Vec<ProviderSourceRow> = match only_source_id {
        Some(sid) => sqlx::query_as(
            "SELECT source_id, kind, role, default_sync_domain, name, \
                    COALESCE(base_url, '') AS base_url, COALESCE(secret_ref, '') AS secret_ref, \
                    enabled, COALESCE(config_json, '{}'::jsonb) AS config_json, \
                    COALESCE(health_status, 'unknown') AS health_status, \
                    COALESCE(last_error, '') AS last_error \
             FROM sources WHERE source_id = $1 AND kind IN ('emby', 'emby_favorites', 'emby_provider')",
        )
        .bind(sid)
        .fetch_all(pool)
        .await
        .map_err(|e| VlError::Db(format!("查询待测速供源失败: {e}")))?,
        None => sqlx::query_as(
            "SELECT source_id, kind, role, default_sync_domain, name, \
                    COALESCE(base_url, '') AS base_url, COALESCE(secret_ref, '') AS secret_ref, \
                    enabled, COALESCE(config_json, '{}'::jsonb) AS config_json, \
                    COALESCE(health_status, 'unknown') AS health_status, \
                    COALESCE(last_error, '') AS last_error \
             FROM sources WHERE kind IN ('emby', 'emby_favorites', 'emby_provider')",
        )
        .fetch_all(pool)
        .await
        .map_err(|e| VlError::Db(format!("查询供源清单失败: {e}")))?,
    };

    let total_servers = rows.len();
    struct ProbeJob {
        source_id: Uuid,
        token: String,
        user_id: Option<String>,
        lines: Vec<(String, String, String)>, // (id, url, name)
    }

    let mut jobs = Vec::new();
    for r in &rows {
        let norm_lines = normalize_source_lines(&r.config_json, &r.base_url);
        let enabled_lines: Vec<(String, String, String)> = norm_lines
            .iter()
            .filter(|ln| ln.get("enabled").and_then(Value::as_bool).unwrap_or(false))
            .filter_map(|ln| {
                let id = ln.get("id").and_then(Value::as_str)?.to_string();
                let url = ln.get("url").and_then(Value::as_str)?.to_string();
                let name = ln
                    .get("name")
                    .or_else(|| ln.get("note"))
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_string();
                Some((id, url, name))
            })
            .collect();
        if enabled_lines.is_empty() {
            continue;
        }
        let Some(token) = resolve_provider_token(cfg, &r.name, &r.base_url, &r.secret_ref, &r.config_json) else {
            continue;
        };
        let user_id = r
            .config_json
            .get("user_id")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(ToOwned::to_owned);
        jobs.push(ProbeJob {
            source_id: r.source_id,
            token,
            user_id,
            lines: enabled_lines,
        });
    }

    // 第 2 阶段：无 DB 连接持有状态下并发测试所有供源（最大并发 8，服内逐线串行）
    let sem = Arc::new(Semaphore::new(8));
    let mut set = JoinSet::new();
    for job in jobs {
        let permit = sem.clone();
        set.spawn(async move {
            let _guard = permit.acquire_owned().await.ok();
            let client = EmbyClient::new(6, CircuitBreaker::new());
            let mut results = Vec::new();
            for (lid, url, lname) in job.lines {
                let t0 = Instant::now();
                let (ok, code, err_msg) = match &client {
                    Ok(c) => match c.probe_line(&url, &job.token, job.user_id.as_deref()).await {
                        Ok(st) if (200..400).contains(&st) => (true, Some(st), String::new()),
                        Ok(st @ (401 | 403)) => (
                            false,
                            Some(st),
                            format!("HTTP {st} 供源授权失效（token 无效）"),
                        ),
                        Ok(st) => (false, Some(st), format!("HTTP {st}")),
                        Err(e) => (false, None, e.to_string()),
                    },
                    Err(e) => (false, None, e.to_string()),
                };
                let lat = t0.elapsed().as_millis() as i64;
                let stop_auth = matches!(code, Some(401 | 403));
                results.push(LineProbeResult {
                    line_id: lid,
                    url,
                    name: lname,
                    ok,
                    status_code: code,
                    latency_ms: lat,
                    error: err_msg,
                });
                if stop_auth {
                    break;
                }
            }
            (job.source_id, results)
        });
    }

    let mut results_by_source: HashMap<Uuid, Vec<LineProbeResult>> = HashMap::new();
    while let Some(joined) = set.join_next().await {
        if let Ok((sid, res)) = joined {
            results_by_source.insert(sid, res);
        }
    }

    // 第 3 阶段：逐源短事务回写测速结果与统计表
    let mut ok_servers = 0usize;
    for r in &rows {
        let Some(res_list) = results_by_source.get(&r.source_id) else {
            continue;
        };
        for item in res_list {
            record_provider_probe_stats(
                pool,
                r.source_id,
                "test",
                item.status_code,
                item.latency_ms,
                &item.error,
                &item.url,
                &item.name,
            )
            .await;
        }

        // 重读最新 config_json 防覆盖并发修改（SYNC-13）
        let fresh_cfg: Value =
            sqlx::query_scalar("SELECT COALESCE(config_json, '{}'::jsonb) FROM sources WHERE source_id = $1")
                .bind(r.source_id)
                .fetch_optional(pool)
                .await
                .ok()
                .flatten()
                .unwrap_or_else(|| r.config_json.clone());
        let mut cfg_obj = fresh_cfg.as_object().cloned().unwrap_or_default();
        let mut lines = normalize_source_lines(&Value::Object(cfg_obj.clone()), &r.base_url);

        let by_id: HashMap<&str, &LineProbeResult> = res_list
            .iter()
            .map(|x| (x.line_id.as_str(), x))
            .collect();
        let mut any_ok = false;
        let mut best_lat: Option<i64> = None;
        let mut last_err = String::new();

        for ln in &mut lines {
            let Some(lid) = ln.get("id").and_then(Value::as_str) else {
                continue;
            };
            let Some(pr) = by_id.get(lid) else {
                continue;
            };
            if let Some(m) = ln.as_object_mut() {
                m.insert("route_used".into(), json!("direct"));
                m.insert(
                    "latency_ms".into(),
                    if pr.ok { json!(pr.latency_ms) } else { Value::Null },
                );
                m.insert("test_status".into(), json!(if pr.ok { "ok" } else { "error" }));
                let short_err = if pr.ok {
                    String::new()
                } else if let Some(c) = pr.status_code {
                    format!("HTTP {c}")
                } else if pr.error.to_ascii_lowercase().contains("timeout") {
                    "超时".to_string()
                } else {
                    pr.error.chars().take(48).collect()
                };
                m.insert("test_error".into(), json!(short_err));
            }
            if pr.ok {
                any_ok = true;
                best_lat = Some(match best_lat {
                    Some(prev) => prev.min(pr.latency_ms),
                    None => pr.latency_ms,
                });
            } else {
                last_err = pr.error.clone();
            }
        }

        cfg_obj.insert("lines".into(), Value::Array(lines));
        if let Some(lat) = best_lat {
            cfg_obj.insert("last_latency_ms".into(), json!(lat));
        }

        let health_status = if any_ok {
            clear_provider_cooldown(&r.source_id.to_string());
            ok_servers += 1;
            "ok"
        } else {
            "error"
        };
        let err_out = if any_ok {
            String::new()
        } else if last_err.is_empty() {
            "全部启用线路不可达".to_string()
        } else {
            last_err.chars().take(240).collect()
        };

        let _ = sqlx::query(
            "UPDATE sources SET \
                config_json = $2, \
                health_status = $3, \
                last_error = $4, \
                last_success_at = CASE WHEN $5 THEN NOW() ELSE last_success_at END, \
                updated_at = NOW() \
             WHERE source_id = $1",
        )
        .bind(r.source_id)
        .bind(Value::Object(cfg_obj))
        .bind(health_status)
        .bind(&err_out)
        .bind(any_ok)
        .execute(pool)
        .await;
    }

    let providers = list_provider_sources(pool, cfg).await?;
    Ok((total_servers, ok_servers, providers))
}

// ---------------------------------------------------------------------------
// 缺源探测 / 定向盯源后台任务（通过 Emby ProviderId 温和核查）
// ---------------------------------------------------------------------------

#[derive(Debug, FromRow)]
struct ProbeWorkTarget {
    work_id: Uuid,
    canonical_title: String,
    media_type: String,
    tmdb_id: String,
    imdb_id: String,
    classification_state: Option<String>,
    primary_category: String,
    meta_json: Value,
}

async fn probe_single_work_against_providers(
    http: &reqwest::Client,
    providers: &[(Uuid, String, String, String, Option<String>, String)], // (sid, name, base_url, token, uid, domain)
    w: &ProbeWorkTarget,
) -> (bool, Vec<String>) {
    let is_av = w
        .classification_state
        .as_deref()
        .map(|s| s.eq_ignore_ascii_case("av"))
        .unwrap_or(false)
        || w.primary_category == "AV";
    let provider_query = if !w.tmdb_id.trim().is_empty() {
        format!("tmdb.{}", w.tmdb_id.trim())
    } else if !w.imdb_id.trim().is_empty() {
        format!("imdb.{}", w.imdb_id.trim())
    } else {
        return (false, Vec::new());
    };
    let item_type = if w.media_type.eq_ignore_ascii_case("movie") {
        "Movie"
    } else {
        "Series"
    };

    let mut hit_sources = Vec::new();
    for (_sid, pname, base_url, token, uid, domain) in providers {
        // AV 与影视严格隔离
        if is_av && domain != "av" {
            continue;
        }
        if !is_av && domain == "av" {
            continue;
        }
        let path = match uid.as_deref() {
            Some(u) => format!(
                "{}/emby/Users/{u}/Items?Recursive=true&IncludeItemTypes={item_type}&AnyProviderIdEquals={provider_query}&Limit=1",
                base_url.trim_end_matches('/')
            ),
            None => format!(
                "{}/emby/Items?Recursive=true&IncludeItemTypes={item_type}&AnyProviderIdEquals={provider_query}&Limit=1",
                base_url.trim_end_matches('/')
            ),
        };
        if validate_upstream_url(&path).is_err() {
            continue;
        }
        if let Ok(resp) = http
            .get(&path)
            .header("X-Emby-Token", token)
            .header("Accept", "application/json")
            .send()
            .await
        {
            if resp.status().is_success() {
                if let Ok(body) = resp.json::<Value>().await {
                    let count = body
                        .get("Items")
                        .and_then(Value::as_array)
                        .map(|a| a.len())
                        .unwrap_or(0);
                    if count > 0 {
                        hit_sources.push(pname.clone());
                    }
                }
            }
        }
    }
    (!hit_sources.is_empty(), hit_sources)
}

async fn load_active_probe_providers(
    pool: &PgPool,
    cfg: &AppConfig,
) -> Vec<(Uuid, String, String, String, Option<String>, String)> {
    let rows: Vec<ProviderSourceRow> = sqlx::query_as(
        "SELECT source_id, kind, role, default_sync_domain, name, \
                COALESCE(base_url, '') AS base_url, COALESCE(secret_ref, '') AS secret_ref, \
                enabled, COALESCE(config_json, '{}'::jsonb) AS config_json, \
                COALESCE(health_status, 'unknown') AS health_status, \
                COALESCE(last_error, '') AS last_error \
         FROM sources \
         WHERE kind IN ('emby', 'emby_favorites', 'emby_provider') AND enabled = TRUE",
    )
    .fetch_all(pool)
    .await
    .unwrap_or_default();

    let mut out = Vec::new();
    for r in rows {
        let prov_en = r
            .config_json
            .get("provider_enabled")
            .and_then(Value::as_bool)
            .unwrap_or(r.kind == "emby" || r.kind == "emby_provider");
        if !prov_en {
            continue;
        }
        let lines = normalize_source_lines(&r.config_json, &r.base_url);
        let Some(first_url) = lines
            .iter()
            .filter(|ln| ln.get("enabled").and_then(Value::as_bool).unwrap_or(false))
            .filter_map(|ln| ln.get("url").and_then(Value::as_str))
            .next()
            .map(ToOwned::to_owned)
        else {
            continue;
        };
        let Some(tok) = resolve_provider_token(cfg, &r.name, &first_url, &r.secret_ref, &r.config_json)
        else {
            continue;
        };
        let uid = r
            .config_json
            .get("user_id")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(ToOwned::to_owned);
        let domain = r
            .default_sync_domain
            .as_deref()
            .unwrap_or("film")
            .to_ascii_lowercase();
        let dname = display_source_name(&r.name, &r.config_json);
        out.push((r.source_id, dname, first_url, tok, uid, domain));
    }
    out
}

async fn update_work_provider_availability(
    pool: &PgPool,
    work_id: Uuid,
    available: bool,
    hit_sources: &[String],
) {
    let cur_meta: Value =
        sqlx::query_scalar("SELECT COALESCE(meta_json, '{}'::jsonb) FROM works WHERE work_id = $1")
            .bind(work_id)
            .fetch_optional(pool)
            .await
            .ok()
            .flatten()
            .unwrap_or_else(|| json!({}));
    let mut obj = cur_meta.as_object().cloned().unwrap_or_default();
    obj.insert(
        "provider_availability".into(),
        json!(if available { "available" } else { "missing" }),
    );
    obj.insert("provider_line_count".into(), json!(hit_sources.len()));
    obj.insert("provider_sources".into(), json!(hit_sources));
    obj.insert("provider_playable".into(), json!(available));
    let mut pcache = obj
        .get("provider_streams_cache")
        .and_then(Value::as_object)
        .cloned()
        .unwrap_or_default();
    pcache.insert("checked_at".into(), json!(Utc::now().to_rfc3339()));
    obj.insert("provider_streams_cache".into(), Value::Object(pcache));

    let _ = sqlx::query("UPDATE works SET meta_json = $2, updated_at = NOW() WHERE work_id = $1")
        .bind(work_id)
        .bind(Value::Object(obj))
        .execute(pool)
        .await;
}

// ---------------------------------------------------------------------------
// 15 条路由处理器
// ---------------------------------------------------------------------------

/// 1. `GET /api/v1/providers`
async fn get_providers_overview(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let settings = load_provider_settings(&st.pool).await?;
    let providers = list_provider_sources(&st.pool, &st.cfg).await?;
    Ok(Json(json!({
        "settings": settings,
        "providers": providers,
    })))
}

/// 2. `GET /api/v1/providers/stats`
async fn get_providers_stats(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Query(q): Query<StatsQuery>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let hours = q.hours.unwrap_or(24).clamp(1, 720);
    let _fresh = parse_bool_query(q.fresh.as_deref());
    let stats = build_provider_stats(&st.pool, hours).await?;
    Ok(Json(stats))
}

/// 3. `POST /api/v1/providers/settings`
async fn update_providers_settings(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<ProviderSettingsReq>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let mut cur = load_provider_settings(&st.pool)
        .await?
        .as_object()
        .cloned()
        .unwrap_or_default();

    if let Some(v) = body.passthrough_302 {
        cur.insert("passthrough_302".into(), json!(v));
    }
    if let Some(ref sm) = body.stream_mode {
        if matches!(sm.as_str(), "proxy" | "redirect_302" | "smart") {
            cur.insert("stream_mode".into(), json!(sm));
        }
    }
    if let Some(ref stm) = body.smart_tailscale_mode {
        if matches!(stm.as_str(), "auto" | "proxy" | "redirect_302") {
            cur.insert("smart_tailscale_mode".into(), json!(stm));
        }
    }
    cur.insert("smart_tailscale_auto_applied".into(), json!(true));
    cur.insert("smart_stream_default_applied".into(), json!(true));

    if let Some(ref chain) = body.sort_chain {
        if !chain.is_empty() {
            cur.insert("sort_chain".into(), json!(normalize_sort_chain(Some(chain))));
            let strat = match body.sort_strategy.as_deref() {
                Some(s @ ("server_first" | "quality_first" | "hybrid")) => s,
                _ => "custom",
            };
            cur.insert("sort_strategy".into(), json!(strat));
        }
    } else if let Some(ref strat) = body.sort_strategy {
        if matches!(strat.as_str(), "server_first" | "quality_first" | "hybrid") {
            cur.insert("sort_strategy".into(), json!(strat));
            let chain: Vec<&str> = if matches!(strat.as_str(), "quality_first" | "hybrid") {
                DEFAULT_SORT_CHAIN.to_vec()
            } else {
                vec!["server", "source_type", "hdr", "resolution", "hq", "bitrate"]
            };
            cur.insert("sort_chain".into(), json!(chain));
        }
    }

    if let Some(v) = body.cache_days {
        cur.insert("cache_days".into(), json!(v.clamp(1, 365)));
    }
    if let Some(v) = body.missing_cache_days {
        cur.insert("missing_cache_days".into(), json!(v.clamp(1, 60)));
    }
    if let Some(v) = body.watch_enabled {
        cur.insert("watch_enabled".into(), json!(v));
    }
    if let Some(v) = body.watch_interval_hours {
        cur.insert("watch_interval_hours".into(), json!(v.clamp(0, 720)));
    }
    if let Some(ref scopes) = body.watch_scopes {
        let valid: Vec<&str> = scopes
            .iter()
            .map(String::as_str)
            .filter(|s| VALID_WATCH_SCOPES.contains(s))
            .collect();
        cur.insert("watch_scopes".into(), json!(valid));
    }
    if let Some(ref cids) = body.watch_collection_ids {
        let clean: Vec<&str> = cids
            .iter()
            .map(String::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .collect();
        cur.insert("watch_collection_ids".into(), json!(clean));
    }
    if let Some(v) = body.auto_mp_subscribe {
        cur.insert("auto_mp_subscribe".into(), json!(v));
    }
    if let Some(v) = body.auto_mp_subscribe_include_midnight {
        cur.insert("auto_mp_subscribe_include_midnight".into(), json!(v));
    }
    if let Some(v) = body.auto_mp_subscribe_max_per_run {
        cur.insert("auto_mp_subscribe_max_per_run".into(), json!(v.clamp(1, 20)));
    }

    let saved = Value::Object(cur);
    set_state(&st.pool, PROVIDER_SETTINGS_KEY, &saved).await?;
    st.cache.invalidate_all();
    Ok(Json(json!({ "ok": true, "settings": saved })))
}

/// 4. `POST /api/v1/providers/reorder`
async fn reorder_providers(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<ProviderReorderReq>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let mut tx = st
        .pool
        .begin()
        .await
        .map_err(|e| VlError::Db(format!("开启供源排序事务失败: {e}")))?;

    for (idx, raw_id) in body.order.iter().enumerate() {
        let Ok(sid) = Uuid::parse_str(raw_id.trim()) else {
            continue;
        };
        let prio = ((idx + 1) * 10) as i32;
        sqlx::query(
            "UPDATE sources \
             SET config_json = jsonb_set(COALESCE(config_json, '{}'::jsonb), '{provider_priority}', to_jsonb($2::int), true), \
                 updated_at = NOW() \
             WHERE source_id = $1",
        )
        .bind(sid)
        .bind(prio)
        .execute(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("更新供源排序失败: {e}")))?;
    }
    tx.commit()
        .await
        .map_err(|e| VlError::Db(format!("提交供源排序失败: {e}")))?;

    st.cache.invalidate_all();
    let providers = list_provider_sources(&st.pool, &st.cfg).await?;
    Ok(Json(json!({ "ok": true, "providers": providers })))
}

/// 5. `POST /api/v1/providers/test-all`
async fn run_test_all_providers(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let (total_servers, ok_servers, providers) =
        test_providers_latency_inner(&st.pool, &st.cfg, None).await?;
    st.cache.invalidate_all();
    Ok(Json(json!({
        "ok": true,
        "total_servers": total_servers,
        "ok_servers": ok_servers,
        "providers": providers,
    })))
}

/// 6. `POST /api/v1/providers/probe-missing`
async fn run_probe_missing_works(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Query(q): Query<ProbeMissingQuery>,
    body: Option<Json<ProbeMissingBody>>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let b = body.map(|Json(v)| v).unwrap_or_default();
    let limit = b.limit.or(q.limit).unwrap_or(120).clamp(1, 300);
    let force = b.force.unwrap_or_else(|| parse_bool_query(q.force.as_deref()));

    if PROBE_MISSING_RUNNING
        .compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst)
        .is_err()
    {
        let prev = get_state(&st.pool, PROBE_MISSING_STATE_KEY)
            .await
            .ok()
            .flatten()
            .unwrap_or_else(|| json!({}));
        return Ok(Json(json!({
            "ok": true,
            "started": false,
            "running": true,
            "checked": prev.get("checked").and_then(Value::as_i64).unwrap_or(0),
            "available": prev.get("available").and_then(Value::as_i64).unwrap_or(0),
            "missing": prev.get("missing").and_then(Value::as_i64).unwrap_or(0),
            "missing_titles": [],
            "message": "缺源探测已在后台运行中",
        })));
    }

    let targets: Vec<ProbeWorkTarget> = sqlx::query_as(
        "SELECT w.work_id, w.canonical_title, w.media_type, \
                COALESCE(w.tmdb_id, '') AS tmdb_id, COALESCE(w.imdb_id, '') AS imdb_id, \
                w.classification_state, COALESCE(w.primary_category, '') AS primary_category, \
                COALESCE(w.meta_json, '{}'::jsonb) AS meta_json \
         FROM works w \
         WHERE w.merged_into_work_id IS NULL \
           AND NOT EXISTS ( \
               SELECT 1 FROM tombstones t \
               WHERE t.work_id = w.work_id AND t.active = TRUE AND t.scope = 'work' \
           ) \
           AND (w.asset_status <> 'owned' OR COALESCE(w.meta_json->>'provider_availability', '') = 'missing') \
           AND ($1::bool OR COALESCE(w.meta_json->>'provider_availability', '') NOT IN ('available', 'missing')) \
         ORDER BY w.updated_at DESC \
         LIMIT $2",
    )
    .bind(force)
    .bind(limit)
    .fetch_all(&st.pool)
    .await
    .map_err(|e| {
        PROBE_MISSING_RUNNING.store(false, Ordering::SeqCst);
        VlError::Db(format!("查询待探测缺源作品失败: {e}"))
    })?;

    let target_count = targets.len();
    let _ = set_state(
        &st.pool,
        PROBE_MISSING_STATE_KEY,
        &json!({
            "running": true,
            "started_at": Utc::now().to_rfc3339(),
            "total": target_count,
            "checked": 0,
            "available": 0,
            "missing": 0,
        }),
    )
    .await;

    let pool = st.pool.clone();
    let cfg = st.cfg.clone();
    let cache = st.cache.clone();
    tokio::spawn(async move {
        let providers = load_active_probe_providers(&pool, &cfg).await;
        let http = build_direct_client(6);
        let mut available_cnt = 0usize;
        let mut missing_cnt = 0usize;
        let mut missing_titles: Vec<String> = Vec::new();

        if let Ok(client) = http {
            for w in &targets {
                let (ok, hits) = probe_single_work_against_providers(&client, &providers, w).await;
                update_work_provider_availability(&pool, w.work_id, ok, &hits).await;
                if ok {
                    available_cnt += 1;
                } else {
                    missing_cnt += 1;
                    if missing_titles.len() < 30 {
                        missing_titles.push(w.canonical_title.clone());
                    }
                }
            }
        }

        let _ = set_state(
            &pool,
            PROBE_MISSING_STATE_KEY,
            &json!({
                "running": false,
                "finished_at": Utc::now().to_rfc3339(),
                "total": target_count,
                "checked": targets.len(),
                "available": available_cnt,
                "missing": missing_cnt,
                "missing_titles": missing_titles,
            }),
        )
        .await;
        cache.invalidate_all();
        PROBE_MISSING_RUNNING.store(false, Ordering::SeqCst);
    });

    Ok(Json(json!({
        "ok": true,
        "started": true,
        "running": true,
        "checked": target_count,
        "available": 0,
        "missing": 0,
        "missing_titles": [],
        "message": format!("已启动后台缺源探测（共 {target_count} 部待核查）"),
    })))
}

/// 7. `POST /api/v1/providers/watch-probe`
async fn run_watch_probe_now(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Query(q): Query<WatchProbeQuery>,
    body: Option<Json<WatchProbeBody>>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let b = body.map(|Json(v)| v).unwrap_or_default();
    let max_items = b.max_items.or(q.max_items).unwrap_or(80).clamp(1, 300);
    let force = b.force.unwrap_or_else(|| parse_bool_query(q.force.as_deref()));

    let ps = load_provider_settings(&st.pool).await?;
    let scopes: HashSet<String> = ps
        .get("watch_scopes")
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(Value::as_str)
                .map(ToOwned::to_owned)
                .collect()
        })
        .unwrap_or_default();
    let col_ids: Vec<Uuid> = ps
        .get("watch_collection_ids")
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(Value::as_str)
                .filter_map(|s| Uuid::parse_str(s.trim()).ok())
                .collect()
        })
        .unwrap_or_default();

    if WATCH_PROBE_RUNNING
        .compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst)
        .is_err()
    {
        return Ok(Json(json!({
            "ok": true,
            "started": false,
            "running": true,
            "total_watched": 0,
            "checked": 0,
            "skipped_fresh": 0,
            "newly_available": 0,
            "still_missing": 0,
            "auto_subscribed": 0,
            "message": "活跃盯源巡检正在后台运行中",
        })));
    }

    // 筛选待巡检候选作品（待观看/观看中/订阅未入库/缺源橙点/近期新入库/勾选片单）
    let mut target_map: HashMap<Uuid, ProbeWorkTarget> = HashMap::new();
    let recent_cut = Utc::now() - Duration::days(14);
    let want_missing = scopes.contains("missing");
    let want_recent = scopes.contains("recent");
    let want_watch = scopes.contains("watchlist") || scopes.contains("watching");
    let want_subs = scopes.contains("subs_missing");

    if want_missing || want_recent || want_watch || want_subs {
        let rows: Vec<ProbeWorkTarget> = sqlx::query_as(
            "SELECT w.work_id, w.canonical_title, w.media_type, \
                    COALESCE(w.tmdb_id, '') AS tmdb_id, COALESCE(w.imdb_id, '') AS imdb_id, \
                    w.classification_state, COALESCE(w.primary_category, '') AS primary_category, \
                    COALESCE(w.meta_json, '{}'::jsonb) AS meta_json \
             FROM works w \
             WHERE w.merged_into_work_id IS NULL \
               AND NOT EXISTS ( \
                   SELECT 1 FROM tombstones t \
                   WHERE t.work_id = w.work_id AND t.active = TRUE AND t.scope = 'work' \
               ) \
               AND ( \
                   ($1::bool AND COALESCE(w.meta_json->>'provider_availability', '') = 'missing') \
                   OR ($2::bool AND w.first_seen_at >= $5) \
                   OR ($3::bool AND (w.is_favorite = TRUE OR COALESCE(w.playback_position_ticks, 0) > 0)) \
                   OR ($4::bool AND w.asset_status <> 'owned' AND EXISTS ( \
                       SELECT 1 FROM subscription_intents si WHERE si.work_id = w.work_id AND si.status <> 'ended' \
                   )) \
               ) \
             ORDER BY (CASE WHEN COALESCE(w.meta_json->>'provider_availability', '') = 'missing' THEN 0 ELSE 1 END), \
                      w.updated_at DESC \
             LIMIT $6",
        )
        .bind(want_missing)
        .bind(want_recent)
        .bind(want_watch)
        .bind(want_subs)
        .bind(recent_cut)
        .bind(max_items)
        .fetch_all(&st.pool)
        .await
        .unwrap_or_default();
        for r in rows {
            target_map.insert(r.work_id, r);
        }
    }

    if !col_ids.is_empty() && (target_map.len() as i64) < max_items {
        let col_rows: Vec<ProbeWorkTarget> = sqlx::query_as(
            "SELECT DISTINCT w.work_id, w.canonical_title, w.media_type, \
                    COALESCE(w.tmdb_id, '') AS tmdb_id, COALESCE(w.imdb_id, '') AS imdb_id, \
                    w.classification_state, COALESCE(w.primary_category, '') AS primary_category, \
                    COALESCE(w.meta_json, '{}'::jsonb) AS meta_json \
             FROM collection_items ci \
             JOIN works w ON w.work_id = ci.work_id \
             WHERE ci.collection_id = ANY($1) \
               AND w.merged_into_work_id IS NULL \
               AND NOT EXISTS ( \
                   SELECT 1 FROM tombstones t \
                   WHERE t.work_id = w.work_id AND t.active = TRUE AND t.scope = 'work' \
               ) \
             LIMIT $2",
        )
        .bind(&col_ids)
        .bind(max_items)
        .fetch_all(&st.pool)
        .await
        .unwrap_or_default();
        for r in col_rows {
            if (target_map.len() as i64) >= max_items {
                break;
            }
            target_map.entry(r.work_id).or_insert(r);
        }
    }

    let targets: Vec<ProbeWorkTarget> = target_map.into_values().collect();
    let total_watched = targets.len();
    let init_summary = json!({
        "total_watched": total_watched,
        "checked": 0,
        "skipped_fresh": 0,
        "newly_available": 0,
        "still_missing": 0,
        "auto_subscribed": 0,
        "running": true,
    });
    if let Some(mut ps_obj) = ps.as_object().cloned() {
        ps_obj.insert("last_watch_probe_at".into(), json!(Utc::now().to_rfc3339()));
        ps_obj.insert("last_watch_summary".into(), init_summary.clone());
        let _ = set_state(&st.pool, PROVIDER_SETTINGS_KEY, &Value::Object(ps_obj)).await;
    }

    let pool = st.pool.clone();
    let cfg = st.cfg.clone();
    let cache = st.cache.clone();
    tokio::spawn(async move {
        let providers = load_active_probe_providers(&pool, &cfg).await;
        let http = build_direct_client(6);
        let mut checked = 0usize;
        let mut skipped_fresh = 0usize;
        let mut newly_available = 0usize;
        let mut still_missing = 0usize;
        let now = Utc::now();

        if let Ok(client) = http {
            for w in &targets {
                let was_missing = w
                    .meta_json
                    .get("provider_availability")
                    .and_then(Value::as_str)
                    == Some("missing");
                if !force {
                    let max_age_days = if was_missing { 1 } else { 7 };
                    let fresh = w
                        .meta_json
                        .get("provider_streams_cache")
                        .and_then(|c| c.get("checked_at"))
                        .and_then(Value::as_str)
                        .and_then(|s| DateTime::parse_from_rfc3339(s).ok())
                        .map(|dt| (now - dt.with_timezone(&Utc)) < Duration::days(max_age_days))
                        .unwrap_or(false);
                    if fresh {
                        skipped_fresh += 1;
                        continue;
                    }
                }
                let (ok, hits) = probe_single_work_against_providers(&client, &providers, w).await;
                update_work_provider_availability(&pool, w.work_id, ok, &hits).await;
                checked += 1;
                if ok && was_missing {
                    newly_available += 1;
                } else if !ok {
                    still_missing += 1;
                }
            }
        }

        let summary = json!({
            "total_watched": total_watched,
            "checked": checked,
            "skipped_fresh": skipped_fresh,
            "newly_available": newly_available,
            "still_missing": still_missing,
            "auto_subscribed": 0,
        });
        if let Ok(cur_ps) = load_provider_settings(&pool).await {
            if let Some(mut ps_obj) = cur_ps.as_object().cloned() {
                ps_obj.insert("last_watch_probe_at".into(), json!(Utc::now().to_rfc3339()));
                ps_obj.insert("last_watch_summary".into(), summary);
                let _ = set_state(&pool, PROVIDER_SETTINGS_KEY, &Value::Object(ps_obj)).await;
            }
        }
        cache.invalidate_all();
        WATCH_PROBE_RUNNING.store(false, Ordering::SeqCst);
    });

    Ok(Json(json!({
        "ok": true,
        "started": true,
        "running": true,
        "total_watched": total_watched,
        "checked": 0,
        "skipped_fresh": 0,
        "newly_available": 0,
        "still_missing": 0,
        "auto_subscribed": 0,
        "message": format!("已触发活跃盯源巡检（共 {total_watched} 部候选）"),
    })))
}

/// 8. `POST /api/v1/providers/:source_id/display-name`
async fn update_provider_display_name(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    AxumPath(source_id): AxumPath<String>,
    Json(body): Json<ProviderDisplayNameReq>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let sid = parse_uuid(&source_id, "source_id")?;

    let row: Option<(String, Value)> = sqlx::query_as(
        "SELECT name, COALESCE(config_json, '{}'::jsonb) FROM sources WHERE source_id = $1",
    )
    .bind(sid)
    .fetch_optional(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询媒体源失败: {e}")))?;

    let (raw_name, cfg_val) = row.ok_or_else(|| VlError::NotFound("source not found".into()))?;
    let mut cfg_obj = cfg_val.as_object().cloned().unwrap_or_default();
    let trimmed: String = body.display_name.trim().chars().take(80).collect();
    if trimmed.is_empty() {
        cfg_obj.remove("display_name");
        cfg_obj.remove("custom_name");
    } else {
        cfg_obj.insert("display_name".into(), json!(trimmed));
        cfg_obj.insert("custom_name".into(), json!(trimmed));
    }
    let updated_cfg = Value::Object(cfg_obj);
    sqlx::query("UPDATE sources SET config_json = $2, updated_at = NOW() WHERE source_id = $1")
        .bind(sid)
        .bind(&updated_cfg)
        .execute(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("保存显示名称失败: {e}")))?;

    let shown = display_source_name(&raw_name, &updated_cfg);
    st.cache.invalidate_all();
    let providers = list_provider_sources(&st.pool, &st.cfg).await?;
    Ok(Json(json!({
        "ok": true,
        "source_id": sid.to_string(),
        "name": shown,
        "display_name": trimmed,
        "providers": providers,
    })))
}

/// 9. `POST /api/v1/providers/:source_id/lines`
async fn update_provider_lines(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    AxumPath(source_id): AxumPath<String>,
    Json(body): Json<ProviderLinesReq>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let sid = parse_uuid(&source_id, "source_id")?;

    let row: Option<(String, Value)> = sqlx::query_as(
        "SELECT COALESCE(base_url, ''), COALESCE(config_json, '{}'::jsonb) FROM sources WHERE source_id = $1",
    )
    .bind(sid)
    .fetch_optional(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询媒体源失败: {e}")))?;
    let (cur_base, cur_cfg) = row.ok_or_else(|| VlError::NotFound("source not found".into()))?;

    let old_lines = normalize_source_lines(&cur_cfg, &cur_base);
    let old_by_url: HashMap<String, Value> = old_lines
        .into_iter()
        .filter_map(|ln| {
            let u = ln.get("url").and_then(Value::as_str)?.to_string();
            Some((u, ln))
        })
        .collect();

    let mut new_lines = Vec::new();
    let mut seen = HashSet::new();
    for item in body.lines {
        let u = item.url.trim().trim_end_matches('/').to_string();
        if u.is_empty() {
            continue;
        }
        validate_upstream_url(&u).map_err(|e| VlError::BadRequest(format!("线路地址不合法: {e}")))?;
        if !seen.insert(u.clone()) {
            continue;
        }
        let old = old_by_url.get(&u);
        let line_name: String = if !item.name.trim().is_empty() {
            item.name.trim()
        } else {
            item.note.trim()
        }
        .chars()
        .take(80)
        .collect();
        let line_id = if !item.id.trim().is_empty() {
            item.id.trim().to_string()
        } else {
            line_key_of(&u)
        };
        let route_used = if !item.route_used.trim().is_empty() {
            item.route_used.trim().to_string()
        } else {
            old.and_then(|o| o.get("route_used"))
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string()
        };
        let latency_ms = item
            .latency_ms
            .map(|v| json!(v))
            .or_else(|| old.and_then(|o| o.get("latency_ms")).cloned())
            .unwrap_or(Value::Null);
        let test_status = item
            .test_status
            .filter(|s| !s.trim().is_empty())
            .map(|s| json!(s))
            .or_else(|| old.and_then(|o| o.get("test_status")).cloned())
            .unwrap_or(Value::Null);
        let test_error = item
            .test_error
            .filter(|s| !s.trim().is_empty())
            .map(|s| json!(s))
            .or_else(|| old.and_then(|o| o.get("test_error")).cloned())
            .unwrap_or(Value::Null);

        new_lines.push(json!({
            "id": line_id,
            "url": u,
            "enabled": item.enabled,
            "name": line_name,
            "note": line_name,
            "route_mode": normalize_route_mode(Some(&item.route_mode)),
            "route_used": route_used,
            "latency_ms": latency_ms,
            "test_status": test_status,
            "test_error": test_error,
        }));
    }

    if new_lines.is_empty() {
        return Err(VlError::BadRequest("至少保留一条有效线路（可禁用）".into()));
    }

    let enabled_urls: Vec<String> = new_lines
        .iter()
        .filter(|ln| ln.get("enabled").and_then(Value::as_bool).unwrap_or(false))
        .filter_map(|ln| ln.get("url").and_then(Value::as_str).map(ToOwned::to_owned))
        .collect();
    let new_base = enabled_urls.first().cloned().unwrap_or(cur_base);
    let backups: Vec<String> = if enabled_urls.len() > 1 {
        enabled_urls[1..].to_vec()
    } else {
        Vec::new()
    };

    let mut cfg_obj = cur_cfg.as_object().cloned().unwrap_or_default();
    cfg_obj.insert("lines".into(), Value::Array(new_lines));
    cfg_obj.insert("backup_endpoints".into(), json!(backups));

    sqlx::query(
        "UPDATE sources SET base_url = $2, config_json = $3, updated_at = NOW() WHERE source_id = $1",
    )
    .bind(sid)
    .bind(&new_base)
    .bind(Value::Object(cfg_obj))
    .execute(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("保存供源线路失败: {e}")))?;

    st.cache.invalidate_all();
    let providers = list_provider_sources(&st.pool, &st.cfg).await?;
    Ok(Json(json!({ "ok": true, "providers": providers })))
}

/// 10. `POST /api/v1/providers/:source_id/lines/promote-fastest`
async fn promote_fastest_provider_line(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    AxumPath(source_id): AxumPath<String>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let sid = parse_uuid(&source_id, "source_id")?;

    let row: Option<(String, Value)> = sqlx::query_as(
        "SELECT COALESCE(base_url, ''), COALESCE(config_json, '{}'::jsonb) FROM sources WHERE source_id = $1",
    )
    .bind(sid)
    .fetch_optional(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询媒体源失败: {e}")))?;
    let (mut base_url, mut cfg_val) =
        row.ok_or_else(|| VlError::NotFound("source not found".into()))?;

    let mut lines = normalize_source_lines(&cfg_val, &base_url);
    let has_measured = lines.iter().any(|ln| {
        ln.get("enabled").and_then(Value::as_bool).unwrap_or(false)
            && ln.get("latency_ms").and_then(Value::as_i64).is_some()
    });

    // 若尚未测速，先自动实时测速一次再择优置顶
    if !has_measured {
        let _ = test_providers_latency_inner(&st.pool, &st.cfg, Some(sid)).await?;
        if let Some((nb, nc)) = sqlx::query_as::<_, (String, Value)>(
            "SELECT COALESCE(base_url, ''), COALESCE(config_json, '{}'::jsonb) FROM sources WHERE source_id = $1",
        )
        .bind(sid)
        .fetch_optional(&st.pool)
        .await
        .ok()
        .flatten()
        {
            base_url = nb;
            cfg_val = nc;
            lines = normalize_source_lines(&cfg_val, &base_url);
        }
    }

    let fastest_idx = lines
        .iter()
        .enumerate()
        .filter(|(_, ln)| ln.get("enabled").and_then(Value::as_bool).unwrap_or(false))
        .filter_map(|(idx, ln)| ln.get("latency_ms").and_then(Value::as_i64).map(|ms| (idx, ms)))
        .min_by_key(|(_, ms)| *ms)
        .map(|(idx, _)| idx)
        .ok_or_else(|| VlError::BadRequest("请先执行测速获取可用节点延迟".into()))?;

    let fastest = lines.remove(fastest_idx);
    lines.insert(0, fastest.clone());

    let enabled_urls: Vec<String> = lines
        .iter()
        .filter(|ln| ln.get("enabled").and_then(Value::as_bool).unwrap_or(false))
        .filter_map(|ln| ln.get("url").and_then(Value::as_str).map(ToOwned::to_owned))
        .collect();
    let new_base = fastest
        .get("url")
        .and_then(Value::as_str)
        .unwrap_or(&base_url)
        .to_string();
    let backups: Vec<String> = if enabled_urls.len() > 1 {
        enabled_urls[1..].to_vec()
    } else {
        Vec::new()
    };

    let mut cfg_obj = cfg_val.as_object().cloned().unwrap_or_default();
    cfg_obj.insert("lines".into(), Value::Array(lines));
    cfg_obj.insert("backup_endpoints".into(), json!(backups));

    sqlx::query(
        "UPDATE sources SET base_url = $2, config_json = $3, updated_at = NOW() WHERE source_id = $1",
    )
    .bind(sid)
    .bind(&new_base)
    .bind(Value::Object(cfg_obj))
    .execute(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("保存最快线路排序失败: {e}")))?;

    st.cache.invalidate_all();
    let providers = list_provider_sources(&st.pool, &st.cfg).await?;
    Ok(Json(json!({
        "ok": true,
        "fastest": fastest,
        "providers": providers,
    })))
}

/// 11. `POST /api/v1/providers/:source_id/scope`
async fn update_provider_scope(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    AxumPath(source_id): AxumPath<String>,
    Json(body): Json<ProviderScopeReq>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let sid = parse_uuid(&source_id, "source_id")?;

    let cfg_opt: Option<Value> = sqlx::query_scalar(
        "SELECT COALESCE(config_json, '{}'::jsonb) FROM sources WHERE source_id = $1",
    )
    .bind(sid)
    .fetch_optional(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询媒体源失败: {e}")))?;
    let mut cfg_obj = cfg_opt
        .ok_or_else(|| VlError::NotFound("source not found".into()))?
        .as_object()
        .cloned()
        .unwrap_or_default();

    let norm = normalize_category_scope(&body.scope);
    cfg_obj.insert("category_scope".into(), json!(norm));
    // 加人工锁：校准不再覆盖人工设定的适用空间与角色
    cfg_obj.insert("manual_role_locked".into(), json!(true));
    cfg_obj.insert("manual_scope_locked".into(), json!(true));

    sqlx::query("UPDATE sources SET config_json = $2, updated_at = NOW() WHERE source_id = $1")
        .bind(sid)
        .bind(Value::Object(cfg_obj))
        .execute(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("保存供源适用范围失败: {e}")))?;

    st.cache.invalidate_all();
    let providers = list_provider_sources(&st.pool, &st.cfg).await?;
    Ok(Json(json!({
        "ok": true,
        "scope": norm,
        "manual_locked": true,
        "providers": providers,
    })))
}

/// 12. `POST /api/v1/providers/:source_id/test`
async fn test_provider_connectivity(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    AxumPath(source_id): AxumPath<String>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let sid = parse_uuid(&source_id, "source_id")?;

    let exists: Option<(String, String)> = sqlx::query_as(
        "SELECT kind, COALESCE(last_error, '') FROM sources WHERE source_id = $1",
    )
    .bind(sid)
    .fetch_optional(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询媒体源失败: {e}")))?;
    if exists.is_none() {
        return Err(VlError::NotFound("source not found".into()));
    }

    clear_provider_cooldown(&sid.to_string());
    let (_total, _ok_cnt, providers) =
        test_providers_latency_inner(&st.pool, &st.cfg, Some(sid)).await?;
    st.cache.invalidate_all();

    let sid_str = sid.to_string();
    let me = providers
        .iter()
        .find(|p| p.get("source_id").and_then(Value::as_str) == Some(sid_str.as_str()));
    let lines = me
        .and_then(|p| p.get("lines"))
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    let ok_lats: Vec<i64> = lines
        .iter()
        .filter(|ln| ln.get("test_status").and_then(Value::as_str) == Some("ok"))
        .filter_map(|ln| ln.get("latency_ms").and_then(Value::as_i64))
        .collect();
    let any_ok = lines
        .iter()
        .any(|ln| ln.get("test_status").and_then(Value::as_str) == Some("ok"));
    let best = ok_lats.into_iter().min();
    let err = if any_ok {
        String::new()
    } else {
        me.and_then(|p| p.get("last_error"))
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .unwrap_or("全部启用线路不可达")
            .to_string()
    };

    Ok(Json(json!({
        "ok": any_ok,
        "latency_ms": best,
        "error": err,
        "lines": lines,
    })))
}

/// 13. `POST /api/v1/providers/:source_id/relogin`
async fn relogin_provider(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    AxumPath(source_id): AxumPath<String>,
    Json(body): Json<ProviderReloginReq>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let sid = parse_uuid(&source_id, "source_id")?;

    // 第 1 阶段：短查询加载目标源与启用线路
    let row: Option<(String, String, Value)> = sqlx::query_as(
        "SELECT name, COALESCE(base_url, ''), COALESCE(config_json, '{}'::jsonb) \
         FROM sources WHERE source_id = $1",
    )
    .bind(sid)
    .fetch_optional(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询媒体源失败: {e}")))?;
    let (raw_name, base_url, cfg_val) =
        row.ok_or_else(|| VlError::NotFound("source not found".into()))?;

    let uname = if !body.username.trim().is_empty() {
        body.username.trim().to_string()
    } else {
        cfg_val
            .get("username")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .to_string()
    };
    if uname.is_empty() {
        return Err(VlError::BadRequest(
            "该源未记录用户名，请在重新登录时填写用户名".into(),
        ));
    }

    let lines = normalize_source_lines(&cfg_val, &base_url);
    let mut try_lines: Vec<(String, String)> = lines
        .iter()
        .filter(|ln| ln.get("enabled").and_then(Value::as_bool).unwrap_or(false))
        .filter_map(|ln| {
            let u = ln.get("url").and_then(Value::as_str)?.to_string();
            let n = ln
                .get("name")
                .or_else(|| ln.get("note"))
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string();
            Some((u, n))
        })
        .collect();
    if try_lines.is_empty() && !base_url.trim().is_empty() {
        try_lines.push((base_url.trim().trim_end_matches('/').to_string(), "主线路".into()));
    }
    if try_lines.is_empty() {
        return Err(VlError::BadRequest("该源无可用线路".into()));
    }

    // 第 2 阶段：无 DB 连接持有状态下执行 Emby AuthenticateByName（绝不日志打印密码或 Token）
    let http = build_direct_client(20)?;
    let auth_header =
        r#"MediaBrowser Client="VirtualLibrary", Device="NAS", DeviceId="vl-sync-client", Version="1.3.0""#;
    let mut login_result: Option<(String, String, String)> = None;
    let mut last_err = String::new();

    for (line_url, line_name) in try_lines.iter().take(3) {
        let auth_url = format!("{}/emby/Users/AuthenticateByName", line_url.trim_end_matches('/'));
        if let Err(reason) = validate_upstream_url(&auth_url) {
            last_err = format!("线路地址校验失败: {reason}");
            continue;
        }
        let t0 = Instant::now();
        let resp = http
            .post(&auth_url)
            .header("Accept", "application/json")
            .header("X-Emby-Authorization", auth_header)
            .json(&json!({ "Username": &uname, "Pw": &body.password }))
            .send()
            .await;
        let lat = t0.elapsed().as_millis() as i64;
        match resp {
            Ok(r) => {
                let code = r.status().as_u16();
                if code == 401 || code == 403 {
                    record_provider_probe_stats(
                        &st.pool,
                        sid,
                        "relogin",
                        Some(code),
                        lat,
                        &format!("HTTP {code}"),
                        line_url,
                        line_name,
                    )
                    .await;
                    let _ = sqlx::query(
                        "UPDATE sources SET health_status = 'error', last_error = $2, updated_at = NOW() WHERE source_id = $1",
                    )
                    .bind(sid)
                    .bind(format!("重新登录失败：HTTP {code}"))
                    .execute(&st.pool)
                    .await;
                    return Err(VlError::BadRequest(format!(
                        "登录被拒（HTTP {code}），请核对用户名与密码"
                    )));
                }
                if code >= 400 {
                    record_provider_probe_stats(
                        &st.pool,
                        sid,
                        "relogin",
                        Some(code),
                        lat,
                        &format!("HTTP {code}"),
                        line_url,
                        line_name,
                    )
                    .await;
                    last_err = format!("HTTP {code}");
                    continue;
                }
                match r.json::<Value>().await {
                    Ok(data) => {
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
                            last_err = "Emby 登录未返回 AccessToken 或 UserId".to_string();
                            continue;
                        }
                        record_provider_probe_stats(
                            &st.pool,
                            sid,
                            "relogin",
                            Some(200),
                            lat,
                            "",
                            line_url,
                            line_name,
                        )
                        .await;
                        // 顺带拉取公开服务器名
                        let pub_url = format!(
                            "{}/emby/System/Info/Public",
                            line_url.trim_end_matches('/')
                        );
                        let sname = if validate_upstream_url(&pub_url).is_ok() {
                            http.get(&pub_url)
                                .send()
                                .await
                                .ok()
                                .and_then(|pr| Some(pr))
                        } else {
                            None
                        };
                        let server_name = match sname {
                            Some(pr) => pr
                                .json::<Value>()
                                .await
                                .ok()
                                .and_then(|v| {
                                    v.get("ServerName")
                                        .and_then(Value::as_str)
                                        .map(|s| s.trim().to_string())
                                })
                                .unwrap_or_default(),
                            None => String::new(),
                        };
                        login_result = Some((tok, uid, server_name));
                        break;
                    }
                    Err(_) => {
                        last_err = "解析 Emby 登录响应失败".to_string();
                    }
                }
            }
            Err(e) => {
                let msg = format!("网络异常: {e}");
                record_provider_probe_stats(
                    &st.pool,
                    sid,
                    "relogin",
                    None,
                    lat,
                    &msg,
                    line_url,
                    line_name,
                )
                .await;
                last_err = "连接供源服登录失败".to_string();
            }
        }
    }

    let Some((tok, uid, server_name)) = login_result else {
        let _ = sqlx::query(
            "UPDATE sources SET health_status = 'error', last_error = $2, updated_at = NOW() WHERE source_id = $1",
        )
        .bind(sid)
        .bind(format!("重新登录失败：{last_err}"))
        .execute(&st.pool)
        .await;
        return Err(VlError::BadRequest(format!("连接供源服登录失败：{last_err}")));
    };

    // 第 3 阶段：加密保存新 Token 与密码（密钥与密文分离），绝不留明文
    let tok_enc = encrypt_secret_value(&st.cfg.secret_dir, &tok)?;
    let pw_enc = encrypt_secret_value(&st.cfg.secret_dir, &body.password)?;

    let fresh_cfg: Value = sqlx::query_scalar(
        "SELECT COALESCE(config_json, '{}'::jsonb) FROM sources WHERE source_id = $1",
    )
    .bind(sid)
    .fetch_optional(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("重读媒体源配置失败: {e}")))?
    .ok_or_else(|| VlError::NotFound("source not found".into()))?;

    let mut cfg_obj = fresh_cfg.as_object().cloned().unwrap_or_default();
    cfg_obj.insert("access_token_enc".into(), json!(tok_enc));
    cfg_obj.remove("access_token");
    cfg_obj.insert("user_id".into(), json!(uid));
    cfg_obj.insert("username".into(), json!(uname));
    if !server_name.is_empty() {
        cfg_obj.insert("remote_server_name".into(), json!(server_name));
    }
    cfg_obj.insert("password_enc".into(), json!(pw_enc));
    cfg_obj.insert("password_saved_at".into(), json!(Utc::now().to_rfc3339()));
    cfg_obj.remove("last_auto_relogin_at");

    let updated_cfg = Value::Object(cfg_obj);
    sqlx::query(
        "UPDATE sources SET config_json = $2, health_status = 'ok', last_error = '', \
         last_success_at = NOW(), updated_at = NOW() WHERE source_id = $1",
    )
    .bind(sid)
    .bind(&updated_cfg)
    .execute(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("写回重登凭据失败: {e}")))?;

    // 重置熔断
    let _ = sqlx::query(
        "INSERT INTO provider_circuit_state \
            (source_id, state, reason, consecutive_auth_failures, consecutive_failures, \
             open_count, open_until, probe_started_at, last_success_at, last_error, updated_at) \
         VALUES ($1, 'closed', '', 0, 0, 0, NULL, NULL, NOW(), '', NOW()) \
         ON CONFLICT (source_id) DO UPDATE SET \
            state = 'closed', reason = '', consecutive_auth_failures = 0, \
            consecutive_failures = 0, open_count = 0, open_until = NULL, \
            probe_started_at = NULL, last_success_at = NOW(), last_error = '', updated_at = NOW()",
    )
    .bind(sid)
    .execute(&st.pool)
    .await;
    clear_provider_cooldown(&sid.to_string());

    // 重登成功后立即测速验证
    let (_t, _ok_s, providers) = test_providers_latency_inner(&st.pool, &st.cfg, Some(sid)).await?;
    st.cache.invalidate_all();

    let sid_str = sid.to_string();
    let me = providers
        .iter()
        .find(|p| p.get("source_id").and_then(Value::as_str) == Some(sid_str.as_str()));
    let lines_out = me
        .and_then(|p| p.get("lines"))
        .cloned()
        .unwrap_or_else(|| json!([]));
    let test_ok = lines_out
        .as_array()
        .map(|arr| {
            arr.iter()
                .any(|ln| ln.get("test_status").and_then(Value::as_str) == Some("ok"))
        })
        .unwrap_or(true);
    let best_lat = lines_out
        .as_array()
        .and_then(|arr| {
            arr.iter()
                .filter(|ln| ln.get("test_status").and_then(Value::as_str) == Some("ok"))
                .filter_map(|ln| ln.get("latency_ms").and_then(Value::as_i64))
                .min()
        });

    tracing::info!(source_id = %sid, source_name = %raw_name, "供源重新登录成功并已加密刷新令牌");
    Ok(Json(json!({
        "ok": true,
        "name": display_source_name(&raw_name, &updated_cfg),
        "password_saved": true,
        "test": {
            "ok": test_ok,
            "latency_ms": best_lat,
            "error": "",
            "lines": lines_out,
        },
        "providers": providers,
    })))
}

/// 14. `POST /api/v1/providers/:source_id/password/clear`
async fn clear_provider_password(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    AxumPath(source_id): AxumPath<String>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let sid = parse_uuid(&source_id, "source_id")?;

    let cfg_opt: Option<Value> = sqlx::query_scalar(
        "SELECT COALESCE(config_json, '{}'::jsonb) FROM sources WHERE source_id = $1",
    )
    .bind(sid)
    .fetch_optional(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询媒体源失败: {e}")))?;
    let mut cfg_obj = cfg_opt
        .ok_or_else(|| VlError::NotFound("source not found".into()))?
        .as_object()
        .cloned()
        .unwrap_or_default();

    cfg_obj.remove("password_enc");
    cfg_obj.remove("password_saved_at");
    cfg_obj.remove("last_auto_relogin_at");

    sqlx::query("UPDATE sources SET config_json = $2, updated_at = NOW() WHERE source_id = $1")
        .bind(sid)
        .bind(Value::Object(cfg_obj))
        .execute(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("清除已存密码失败: {e}")))?;

    st.cache.invalidate_all();
    let providers = list_provider_sources(&st.pool, &st.cfg).await?;
    Ok(Json(json!({ "ok": true, "providers": providers })))
}

/// 15. `POST /api/v1/providers/:source_id/circuit/reset`
async fn reset_provider_circuit(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    AxumPath(source_id): AxumPath<String>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let sid = parse_uuid(&source_id, "source_id")?;

    let exists: Option<Uuid> =
        sqlx::query_scalar("SELECT source_id FROM sources WHERE source_id = $1")
            .bind(sid)
            .fetch_optional(&st.pool)
            .await
            .map_err(|e| VlError::Db(format!("查询媒体源失败: {e}")))?;
    if exists.is_none() {
        return Err(VlError::NotFound("source not found".into()));
    }

    let _ = sqlx::query(
        "INSERT INTO provider_circuit_state \
            (source_id, state, reason, consecutive_auth_failures, consecutive_failures, \
             open_count, open_until, probe_started_at, last_error, updated_at) \
         VALUES ($1, 'closed', '', 0, 0, 0, NULL, NULL, '', NOW()) \
         ON CONFLICT (source_id) DO UPDATE SET \
            state = 'closed', \
            reason = '', \
            consecutive_auth_failures = 0, \
            consecutive_failures = 0, \
            open_count = 0, \
            open_until = NULL, \
            probe_started_at = NULL, \
            updated_at = NOW()",
    )
    .bind(sid)
    .execute(&st.pool)
    .await;

    clear_provider_cooldown(&sid.to_string());
    st.cache.invalidate_all();

    let stats = build_provider_stats(&st.pool, 24).await?;
    Ok(Json(json!({ "ok": true, "stats": stats })))
}
