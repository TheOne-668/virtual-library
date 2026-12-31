use std::collections::HashMap;
use std::convert::Infallible;
use std::net::SocketAddr;
use std::sync::atomic::{AtomicU32, Ordering};
use std::sync::LazyLock;
use std::time::{Duration, Instant};

use axum::extract::{ConnectInfo, Extension, Path, State};
use axum::http::HeaderMap;
use axum::response::sse::{Event, KeepAlive, Sse};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use axum::{Json, Router};
use chrono::{DateTime, Utc};
use futures_util::stream;
use reqwest::redirect::Policy;
use reqwest::Client;
use serde::Deserialize;
use serde_json::{json, Value};
use sqlx::{FromRow, QueryBuilder};
use tokio::sync::mpsc;
use tracing::{debug, warn};
use uuid::Uuid;
use vl_connectors::{build_direct_client, CircuitBreaker};
use vl_core::security::validate_upstream_url;
use vl_core::{SpaceScope, VlError, VlResult};
use vl_db::repo::app_state::{get_state, set_state};

use crate::WebState;

use super::ai_actions;
use super::ai_providers::{self, ResolvedAiProvider};
use super::common::{
    enforce_space_access, parse_space_strict, parse_uuid, require_admin, require_auth,
};
use super::feedback;

const STATE_KEY: &str = "gemini_settings";
const DEFAULT_GEMINI_BASE_URL: &str = "https://generativelanguage.googleapis.com";
const DEFAULT_GEMINI_MODEL: &str = "gemini-2.5-flash";
const GEMINI_CIRCUIT_KEY: &str = "gemini_api";
const GEMINI_CIRCUIT_THRESHOLD: u32 = 3;
const GEMINI_CIRCUIT_COOLDOWN_SECS: u64 = 45;
const PRESET_GEMINI_MODELS: &[&str] = &[
    "gemini-2.5-flash",
    "gemini-2.5-pro",
    "gemini-2.0-flash",
];

const VALID_FILM_CATEGORIES: &[&str] = &[
    "华语电影",
    "日韩电影",
    "欧美电影",
    "动画电影",
    "国产剧",
    "日韩剧",
    "欧美剧",
    "国漫",
    "日漫",
    "欧美动漫",
    "综艺",
    "纪录片",
    "儿童片",
    "演唱会",
    "午夜剧场",
    "其他电影",
    "其他剧集",
];

const VALID_AV_CATEGORIES: &[&str] = &[
    "日系 AV",
    "日本有码",
    "中文字幕",
    "无码流出",
    "无码破解",
    "原生无码",
    "日系素人",
    "FC2",
    "国产成人",
    "国产传媒",
    "成人短剧",
    "探花约拍",
    "网红博主",
    "国产剧情",
    "私拍自拍",
    "主播直播",
    "中文主播",
    "韩国 BJ",
    "欧美主播",
    "欧美成人",
    "欧美厂牌",
    "欧美素人",
    "里番动漫",
    "2D 里番",
    "3D 动漫",
    "特色专区",
    "VR专区",
    "R18综艺",
    "院线三级",
    "其他精选",
];

const VALID_STATUS_FILTERS: &[&str] = &[
    "all",
    "fav",
    "played",
    "unplayed",
    "watching",
    "unrated_played",
    "no_source",
    "stale",
];
const VALID_SUB_GROUPS: &[&str] = &["", "movie", "tv", "anime", "variety", "doc", "kids", "concert"];
const VALID_REGIONS: &[&str] = &["", "cn", "hktw", "western", "kr", "jp", "sea", "other"];
const VALID_DECADES: &[&str] = &["", "2020s", "2010s", "2000s", "90s", "classic"];
const VALID_QUALITY_TIERS: &[&str] = &["", "4k", "hdr_dv", "1080p", "low_res"];
const VALID_MIDNIGHT_TIERS: &[&str] = &["", "art", "adult"];
const VALID_SORT_BY: &[&str] = &[
    "recent",
    "featured",
    "my_rating",
    "rewatch",
    "rating",
    "year",
    "played",
    "title",
    "random",
];
const VALID_SORT_ORDER: &[&str] = &["desc", "asc"];

static GEMINI_CIRCUIT: LazyLock<CircuitBreaker> = LazyLock::new(CircuitBreaker::new);
static GEMINI_FAILS: AtomicU32 = AtomicU32::new(0);

pub fn router() -> Router<WebState> {
    Router::new()
        .route("/api/v1/ai/status", get(ai_status))
        .route("/api/v1/ai/config", post(ai_save_config))
        .route("/api/v1/ai/test", post(ai_test_connection))
        .route("/api/v1/ai/recommend", post(ai_recommend))
        .route("/api/v1/ai/recommend/save-playlist", post(ai_save_playlist))
        .route("/api/v1/ai/semantic-search", post(ai_semantic_search))
        .route("/api/v1/ai/insights", post(ai_viewing_insights))
        .route("/api/v1/ai/chat", post(ai_chat))
        .route("/api/v1/ai/translate-subtitles", post(ai_translate_subtitles))
        .route(
            "/api/v1/ai/works/:work_id/suggest-metadata",
            post(ai_suggest_work_metadata),
        )
}

#[derive(Debug, Deserialize, Default)]
pub struct GeminiConfigReq {
    pub api_key: Option<String>,
    #[serde(default)]
    pub clear_api_key: bool,
    pub base_url: Option<String>,
    pub model: Option<String>,
    pub enabled: Option<bool>,
}

#[derive(Debug, Deserialize, Default)]
pub struct GeminiTestReq {
    pub api_key: Option<String>,
    pub base_url: Option<String>,
    pub model: Option<String>,
}

#[derive(Debug, Deserialize)]
pub struct AiRecommendReq {
    pub prompt: String,
    #[serde(default = "default_exclude")]
    pub adult_mode: String,
    #[serde(default = "default_limit")]
    pub limit: i64,
    #[serde(default = "default_true")]
    pub playable_only: bool,
    #[serde(default)]
    pub unplayed_only: bool,
    #[serde(default)]
    pub provider_id: Option<String>,
}

#[derive(Debug, Deserialize)]
pub struct AiSavePlaylistReq {
    pub name: String,
    #[serde(default)]
    pub description: String,
    #[serde(default)]
    pub work_ids: Vec<String>,
    #[serde(default = "default_exclude")]
    pub adult_mode: String,
}

#[derive(Debug, Deserialize)]
pub struct AiSemanticSearchReq {
    pub query: String,
    #[serde(default = "default_exclude")]
    pub adult_mode: String,
    #[serde(default)]
    pub provider_id: Option<String>,
}

#[derive(Debug, Deserialize, Default)]
pub struct AiInsightsReq {
    #[serde(default = "default_exclude")]
    pub adult_mode: String,
    #[serde(default)]
    pub provider_id: Option<String>,
}

#[derive(Debug, Deserialize)]
pub struct AiChatMessage {
    pub role: String,
    pub content: String,
}

#[derive(Debug, Deserialize)]
pub struct AiChatReq {
    #[serde(default)]
    pub messages: Vec<AiChatMessage>,
    #[serde(default = "default_exclude")]
    pub adult_mode: String,
    #[serde(default)]
    pub provider_id: Option<String>,
    #[serde(default)]
    pub stream: bool,
}

#[derive(Debug, Deserialize)]
pub struct SubtitleLineItem {
    pub index: i64,
    pub text: String,
}

#[derive(Debug, Deserialize)]
pub struct AiTranslateSubtitlesReq {
    #[serde(default)]
    pub items: Vec<SubtitleLineItem>,
    #[serde(default = "default_target_lang")]
    pub target_lang: String,
    #[serde(default)]
    pub source_lang: Option<String>,
    #[serde(default)]
    pub context_title: Option<String>,
    #[serde(default)]
    pub provider_id: Option<String>,
}

fn default_target_lang() -> String {
    "zh-CN".into()
}

fn default_exclude() -> String {
    "exclude".into()
}
fn default_limit() -> i64 {
    8
}
fn default_true() -> bool {
    true
}

struct GeminiCfgState {
    /// 仅在服务端内存用于出站请求头 `x-goog-api-key`；严禁回显或写入日志！
    effective_key: String,
    has_key: bool,
    key_source: &'static str,
    base_url: String,
    model: String,
    enabled: bool,
    last_tested_at: String,
    last_test_ok: Value,
    last_test_error: String,
    last_latency_ms: Value,
}

#[derive(Debug, Clone, FromRow)]
struct AiWorkRow {
    work_id: Uuid,
    media_type: String,
    canonical_title: String,
    original_title: String,
    year: Option<i32>,
    overview: String,
    rating: Option<f64>,
    genres: Value,
    origin_country: Value,
    primary_category: String,
    sub_category: String,
    asset_status: String,
    best_quality: String,
    is_favorite: bool,
    is_played: bool,
    last_played_at: Option<DateTime<Utc>>,
    personal_rating: Option<f64>,
    personal_note_text: String,
    personal_tags: Value,
    rewatch_worthy: bool,
    meta_json: Value,
}

#[derive(Debug, Clone, FromRow)]
struct AiAvMetaRow {
    work_id: Uuid,
    canonical_code: String,
    actresses: Value,
    studio: String,
    series_name: String,
    creator_group: String,
    release_date: String,
    duration_seconds: i32,
    primary_av_category: String,
    version_categories: Value,
    av_tags: Value,
    has_zh_sub: bool,
    is_playable: bool,
}

#[derive(Debug, Clone, FromRow)]
struct AiSuggestWorkRow {
    work_id: Uuid,
    media_type: String,
    canonical_title: String,
    original_title: String,
    year: Option<i32>,
    overview: String,
    genres: Value,
    origin_country: Value,
    primary_category: String,
    classification_state: String,
    review_status: String,
    tmdb_id: String,
    imdb_id: String,
    meta_json: Value,
}

fn normalize_base_url(raw: &str) -> String {
    let trimmed = raw.trim().trim_end_matches('/');
    if trimmed.is_empty() {
        return DEFAULT_GEMINI_BASE_URL.to_string();
    }
    if trimmed.starts_with("http://") || trimmed.starts_with("https://") {
        trimmed.to_string()
    } else {
        format!("https://{trimmed}")
    }
}

fn normalize_model_name(raw: &str) -> String {
    let m = raw.trim();
    let stripped = m.strip_prefix("models/").unwrap_or(m).trim();
    if stripped.is_empty() {
        DEFAULT_GEMINI_MODEL.to_string()
    } else {
        stripped.to_string()
    }
}

fn build_generate_url(base_url: &str, model: &str) -> VlResult<String> {
    let base = normalize_base_url(base_url);
    let m = normalize_model_name(model);
    if !m
        .chars()
        .all(|c| c.is_ascii_alphanumeric() || matches!(c, '-' | '_' | '.'))
        || m.contains("..")
    {
        return Err(VlError::BadRequest("Gemini 模型名称包含非法字符".into()));
    }
    let url = if base.ends_with("/v1beta") || base.ends_with("/v1") {
        format!("{base}/models/{m}:generateContent")
    } else {
        format!("{base}/v1beta/models/{m}:generateContent")
    };
    validate_upstream_url(&url).map_err(VlError::BadRequest)?;
    Ok(url)
}

fn reset_gemini_circuit() {
    GEMINI_FAILS.store(0, Ordering::Relaxed);
    GEMINI_CIRCUIT.record_success(GEMINI_CIRCUIT_KEY);
}

fn record_gemini_failure() {
    let fails = GEMINI_FAILS.fetch_add(1, Ordering::Relaxed) + 1;
    if fails >= GEMINI_CIRCUIT_THRESHOLD {
        GEMINI_CIRCUIT.record_failure(
            GEMINI_CIRCUIT_KEY,
            Duration::from_secs(GEMINI_CIRCUIT_COOLDOWN_SECS),
        );
    }
}

fn has_proxy_env() -> bool {
    [
        "HTTPS_PROXY",
        "https_proxy",
        "HTTP_PROXY",
        "http_proxy",
        "ALL_PROXY",
        "all_proxy",
    ]
    .iter()
    .any(|k| std::env::var(k).ok().map(|v| !v.trim().is_empty()).unwrap_or(false))
}

fn build_gemini_client(timeout_secs: u64) -> VlResult<Client> {
    let timeout_secs = timeout_secs.max(5);
    if has_proxy_env() {
        let redirect = Policy::custom(|attempt| {
            if attempt.previous().len() >= 5 {
                return attempt.error("重定向跳数超过上限 (5)");
            }
            if let Err(reason) = validate_upstream_url(attempt.url().as_str()) {
                return attempt.error(format!("重定向目标被 SSRF 策略拦截: {reason}"));
            }
            attempt.follow()
        });
        return Client::builder()
            .timeout(Duration::from_secs(timeout_secs))
            .redirect(redirect)
            .user_agent(format!("VirtualLibrary-RS/{}", vl_core::VERSION))
            .build()
            .map_err(|e| VlError::Internal(format!("构造 Gemini 代理客户端失败: {e}")));
    }
    build_direct_client(timeout_secs)
}

fn sanitize_error_text(text: &str, secret_key: &str) -> String {
    let mut cleaned = text.to_string();
    let trimmed_key = secret_key.trim();
    if !trimmed_key.is_empty() {
        cleaned = cleaned.replace(trimmed_key, "***");
    }
    cleaned.chars().take(240).collect()
}

fn relaxed_safety_settings() -> Value {
    json!([
        { "category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": "BLOCK_NONE" },
        { "category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_NONE" },
        { "category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "BLOCK_NONE" },
        { "category": "HARM_CATEGORY_DANGEROUS_CONTENT", "threshold": "BLOCK_NONE" },
    ])
}

async fn load_gemini_cfg(pool: &sqlx::PgPool, secret_dir: &std::path::Path) -> VlResult<GeminiCfgState> {
    let raw = get_state(pool, STATE_KEY).await?.unwrap_or_else(|| json!({}));
    let obj = raw.as_object();
    let stored_raw = obj
        .and_then(|o| o.get("api_key"))
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    let stored_key = vl_core::vault::decrypt_value(Some(secret_dir), stored_raw);
    let env_key = std::env::var("VL_GEMINI_API_KEY")
        .unwrap_or_default()
        .trim()
        .to_string();
    let effective_key = if !stored_key.is_empty() {
        stored_key.clone()
    } else {
        env_key.clone()
    };
    let has_key = !effective_key.is_empty();
    let key_source = if !stored_key.is_empty() {
        "page"
    } else if !env_key.is_empty() {
        "env"
    } else {
        "none"
    };
    let base_url = obj
        .and_then(|o| o.get("base_url"))
        .and_then(Value::as_str)
        .filter(|s| !s.trim().is_empty())
        .map(|s| s.trim().to_string())
        .or_else(|| {
            std::env::var("VL_GEMINI_BASE_URL")
                .ok()
                .filter(|s| !s.trim().is_empty())
        })
        .unwrap_or_default();
    let model = obj
        .and_then(|o| o.get("model"))
        .and_then(Value::as_str)
        .filter(|s| !s.trim().is_empty())
        .map(normalize_model_name)
        .or_else(|| {
            std::env::var("VL_GEMINI_MODEL")
                .ok()
                .filter(|s| !s.trim().is_empty())
                .map(|s| normalize_model_name(&s))
        })
        .unwrap_or_else(|| DEFAULT_GEMINI_MODEL.to_string());
    let enabled = obj
        .and_then(|o| o.get("enabled"))
        .and_then(Value::as_bool)
        .unwrap_or(true);
    Ok(GeminiCfgState {
        effective_key,
        has_key,
        key_source,
        base_url,
        model,
        enabled,
        last_tested_at: obj
            .and_then(|o| o.get("last_tested_at"))
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string(),
        last_test_ok: obj
            .and_then(|o| o.get("last_test_ok"))
            .cloned()
            .unwrap_or(Value::Null),
        last_test_error: obj
            .and_then(|o| o.get("last_test_error"))
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string(),
        last_latency_ms: obj
            .and_then(|o| o.get("last_latency_ms"))
            .cloned()
            .unwrap_or(Value::Null),
    })
}

fn public_status_json(cfg: &GeminiCfgState, include_config: bool) -> Value {
    let mut obj = json!({
        "configured": cfg.has_key,
        "enabled": cfg.enabled,
        "ready": cfg.has_key && cfg.enabled,
        "model": cfg.model,
    });
    if include_config {
        obj["key_source"] = json!(cfg.key_source);
        obj["base_url"] = json!(cfg.base_url);
        obj["default_base_url"] = json!(DEFAULT_GEMINI_BASE_URL);
        obj["default_model"] = json!(DEFAULT_GEMINI_MODEL);
        obj["preset_models"] = json!(PRESET_GEMINI_MODELS);
        obj["last_tested_at"] = json!(cfg.last_tested_at);
        obj["last_test_ok"] = cfg.last_test_ok.clone();
        obj["last_test_error"] = json!(cfg.last_test_error);
        obj["last_latency_ms"] = cfg.last_latency_ms.clone();
    }
    obj
}

fn not_ready_response(cfg: &GeminiCfgState, extra: Option<(&str, Value)>) -> Option<Json<Value>> {
    if !cfg.has_key {
        let mut v = json!({
            "ok": false,
            "configured": false,
            "enabled": cfg.enabled,
            "ready": false,
            "pending_connector": false,
            "error": "尚未配置 Gemini API Key，请前往「同步与配置 → Gemini AI」填写",
            "detail": "尚未配置 Gemini API Key，请前往「同步与配置 → Gemini AI」填写",
        });
        if let Some((k, val)) = extra {
            v[k] = val;
        }
        return Some(Json(v));
    }
    if !cfg.enabled {
        let mut v = json!({
            "ok": false,
            "configured": true,
            "enabled": false,
            "ready": false,
            "pending_connector": false,
            "error": "Gemini AI 助手当前已停用，请在「同步与配置 → Gemini AI」重新启用",
            "detail": "Gemini AI 助手当前已停用，请在「同步与配置 → Gemini AI」重新启用",
        });
        if let Some((k, val)) = extra {
            v[k] = val;
        }
        return Some(Json(v));
    }
    None
}

fn friendly_gemini_http_error(status: reqwest::StatusCode, body_text: &str, api_key: &str) -> VlError {
    let code = status.as_u16();
    let mut detail = String::new();
    if let Ok(parsed) = serde_json::from_str::<Value>(body_text) {
        if let Some(msg) = parsed
            .get("error")
            .and_then(|e| e.get("message"))
            .and_then(Value::as_str)
        {
            detail = sanitize_error_text(msg.trim(), api_key);
        }
    }
    if detail.is_empty() {
        detail = sanitize_error_text(body_text.trim(), api_key);
    }
    let low = detail.to_ascii_lowercase();
    let short: String = detail.chars().take(120).collect();

    if matches!(code, 401 | 403) || low.contains("api key not valid") || low.contains("api_key_invalid")
    {
        if low.contains("location is not supported") || low.contains("user location") {
            return VlError::Forbidden(
                "当前出口地区不支持 Gemini API，请将 VL 代理切换至美/日/新/台等支持地区".into(),
            );
        }
        let suffix = if short.is_empty() {
            String::new()
        } else {
            format!("：{short}")
        };
        return VlError::Unauthorized(format!("Gemini API Key 无效或无权限（HTTP {code}）{suffix}"));
    }
    if code == 400 && (low.contains("location is not supported") || low.contains("user location")) {
        return VlError::Forbidden(
            "当前出口地区不支持 Gemini API，请将 VL 代理切换至美/日/新/台等支持地区".into(),
        );
    }
    if code == 404 {
        let suffix = if short.is_empty() {
            String::new()
        } else {
            format!("：{short}")
        };
        return VlError::NotFound(format!("模型不存在或接口地址错误（HTTP 404）{suffix}"));
    }
    if code == 429 {
        return VlError::Upstream(
            "Gemini API 请求频率或免费配额已达上限（HTTP 429），请稍后再试".into(),
        );
    }
    let suffix = if short.is_empty() {
        String::new()
    } else {
        format!("：{short}")
    };
    VlError::Upstream(format!("Gemini 接口返回异常（HTTP {code}）{suffix}"))
}

fn extract_text_from_response(data: &Value) -> VlResult<String> {
    let candidates = data.get("candidates").and_then(Value::as_array);
    let Some(cands) = candidates.filter(|c| !c.is_empty()) else {
        let reason = data
            .get("promptFeedback")
            .and_then(|fb| fb.get("blockReason"))
            .and_then(Value::as_str)
            .unwrap_or("");
        if !reason.is_empty() {
            return Err(VlError::BadRequest(format!(
                "请求被 Gemini 安全策略拦截（{reason}）"
            )));
        }
        return Ok(String::new());
    };
    let first = &cands[0];
    let parts = first
        .get("content")
        .and_then(|c| c.get("parts"))
        .and_then(Value::as_array);
    let mut texts = Vec::new();
    if let Some(list) = parts {
        for p in list {
            let is_thought = p.get("thought").and_then(Value::as_bool).unwrap_or(false);
            if !is_thought {
                if let Some(t) = p.get("text").and_then(Value::as_str) {
                    texts.push(t);
                }
            }
        }
        if texts.is_empty() {
            for p in list {
                if let Some(t) = p.get("text").and_then(Value::as_str) {
                    texts.push(t);
                }
            }
        }
    }
    if texts.is_empty() {
        let finish_reason = first
            .get("finishReason")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .to_ascii_uppercase();
        if matches!(
            finish_reason.as_str(),
            "SAFETY" | "PROHIBITED_CONTENT" | "BLOCKLIST" | "SPII"
        ) {
            return Err(VlError::BadRequest(format!(
                "回复被 Gemini 安全策略拦截（{finish_reason}），可换个中性措辞重试或切换兼容中转模型"
            )));
        }
    }
    Ok(texts.join("\n").trim().to_string())
}

fn parse_json_payload(raw_text: &str) -> VlResult<Value> {
    let mut txt = raw_text.trim();
    if txt.is_empty() {
        return Err(VlError::Upstream("Gemini 返回为空，请稍后重试".into()));
    }
    // 1. 剥离 Markdown 代码围栏 ```json ... ```
    if let Some(start_fence) = txt.find("```") {
        let after_open = &txt[start_fence + 3..];
        let content_start = after_open
            .find('\n')
            .map(|i| i + 1)
            .unwrap_or(0);
        let body = &after_open[content_start..];
        if let Some(end_fence) = body.rfind("```") {
            txt = body[..end_fence].trim();
        }
    }
    if let Ok(v) = serde_json::from_str::<Value>(txt) {
        if v.is_object() {
            return Ok(v);
        }
    }
    // 2. 提取最外层 {...}
    if let (Some(start), Some(end)) = (txt.find('{'), txt.rfind('}')) {
        if end > start {
            if let Ok(v) = serde_json::from_str::<Value>(&txt[start..=end]) {
                if v.is_object() {
                    return Ok(v);
                }
            }
        }
    }
    Err(VlError::Upstream(
        "Gemini 返回内容不是有效的 JSON 结构，请重试或更换模型".into(),
    ))
}

async fn call_gemini_raw(
    api_key: &str,
    base_url: &str,
    model: &str,
    payload: &Value,
    timeout_secs: u64,
    bypass_circuit: bool,
) -> VlResult<Value> {
    if api_key.trim().is_empty() {
        return Err(VlError::BadRequest("尚未配置 Gemini API Key".into()));
    }
    if !bypass_circuit && GEMINI_CIRCUIT.is_open(GEMINI_CIRCUIT_KEY) {
        return Err(VlError::Upstream(
            "Gemini 上游连续异常已触发保护熔断（45 秒冷却），请稍后重试".into(),
        ));
    }
    let url = build_generate_url(base_url, model)?;
    let client = build_gemini_client(timeout_secs)?;
    debug!(
        model = %normalize_model_name(model),
        proxied = has_proxy_env(),
        "发起 Gemini REST 调用（密钥仅通过请求头传输）"
    );
    let resp = client
        .post(&url)
        .header("Content-Type", "application/json")
        .header("x-goog-api-key", api_key.trim())
        .json(payload)
        .send()
        .await
        .map_err(|e| {
            record_gemini_failure();
            if e.is_timeout() {
                VlError::Upstream("连接 Gemini 超时，请检查 VL 网络代理是否通畅".into())
            } else {
                warn!("Gemini 上游连接失败（已隐藏敏感信息）");
                VlError::Upstream("无法连接 Gemini 接口，请检查网络与代理设置".into())
            }
        })?;

    let status = resp.status();
    let body_text = resp.text().await.unwrap_or_default();
    if status.is_server_error() {
        record_gemini_failure();
        return Err(friendly_gemini_http_error(status, &body_text, api_key));
    }
    if !status.is_success() {
        return Err(friendly_gemini_http_error(status, &body_text, api_key));
    }
    reset_gemini_circuit();
    serde_json::from_str::<Value>(&body_text)
        .map_err(|_| VlError::Upstream("Gemini 响应体不是有效 JSON".into()))
}

async fn call_gemini_json(
    api_key: &str,
    base_url: &str,
    model: &str,
    system_instruction: &str,
    user_prompt: &str,
    history: &[(String, String)],
    max_output_tokens: i64,
    relaxed_safety: bool,
    timeout_secs: u64,
) -> VlResult<Value> {
    let mut contents: Vec<Value> = Vec::new();
    for (role_raw, text) in history {
        let txt = text.trim();
        if txt.is_empty() {
            continue;
        }
        let role = if matches!(role_raw.trim().to_ascii_lowercase().as_str(), "assistant" | "model") {
            "model"
        } else {
            "user"
        };
        if let Some(last) = contents.last_mut() {
            if last.get("role").and_then(Value::as_str) == Some(role) {
                if let Some(parts) = last.get_mut("parts").and_then(Value::as_array_mut) {
                    parts.push(json!({ "text": txt }));
                }
                continue;
            }
        }
        contents.push(json!({
            "role": role,
            "parts": [{ "text": txt }],
        }));
    }
    if let Some(last) = contents.last_mut() {
        if last.get("role").and_then(Value::as_str) == Some("user") {
            if let Some(parts) = last.get_mut("parts").and_then(Value::as_array_mut) {
                parts.push(json!({ "text": user_prompt }));
            }
        } else {
            contents.push(json!({
                "role": "user",
                "parts": [{ "text": user_prompt }],
            }));
        }
    } else {
        contents.push(json!({
            "role": "user",
            "parts": [{ "text": user_prompt }],
        }));
    }

    let mut payload = json!({
        "systemInstruction": { "parts": [{ "text": system_instruction }] },
        "contents": contents,
        "generationConfig": {
            "maxOutputTokens": max_output_tokens,
            "responseMimeType": "application/json",
        },
    });
    if relaxed_safety {
        payload["safetySettings"] = relaxed_safety_settings();
    }

    let raw = call_gemini_raw(api_key, base_url, model, &payload, timeout_secs, false).await?;
    let text = extract_text_from_response(&raw)?;
    parse_json_payload(&text)
}

fn push_ai_space_filter(qb: &mut QueryBuilder<'_, sqlx::Postgres>, space: SpaceScope) {
    qb.push(" AND w.merged_into_work_id IS NULL");
    qb.push(" AND COALESCE(w.review_status, 'confirmed') <> 'pending'");
    qb.push(
        " AND NOT EXISTS (SELECT 1 FROM tombstones t \
         WHERE t.work_id = w.work_id AND t.active = TRUE AND t.scope = 'work')",
    );
    match space {
        SpaceScope::Av => {
            qb.push(" AND (w.classification_state = 'av' OR upper(COALESCE(w.primary_category, '')) = 'AV')");
        }
        SpaceScope::Midnight => {
            qb.push(" AND (w.classification_state = 'midnight' OR COALESCE(w.primary_category, '') = '午夜剧场')");
            qb.push(" AND COALESCE(w.classification_state, 'normal') <> 'av'");
            qb.push(" AND upper(COALESCE(w.primary_category, '')) <> 'AV'");
        }
        SpaceScope::Regular => {
            qb.push(" AND COALESCE(w.classification_state, 'normal') NOT IN ('midnight', 'av')");
            qb.push(" AND COALESCE(w.primary_category, '') <> '午夜剧场'");
            qb.push(" AND upper(COALESCE(w.primary_category, '')) <> 'AV'");
        }
    }
}

async fn load_scoped_works(
    pool: &sqlx::PgPool,
    space: SpaceScope,
    kids_policy: Option<&Value>,
) -> VlResult<Vec<AiWorkRow>> {
    let mut qb = QueryBuilder::new(
        "SELECT w.work_id, COALESCE(w.media_type, 'movie') AS media_type, \
         COALESCE(w.canonical_title, '') AS canonical_title, \
         COALESCE(w.original_title, '') AS original_title, \
         w.year, COALESCE(w.overview, '') AS overview, \
         w.rating, COALESCE(w.genres, '[]'::jsonb) AS genres, \
         COALESCE(w.origin_country, '[]'::jsonb) AS origin_country, \
         COALESCE(w.primary_category, '') AS primary_category, \
         COALESCE(w.sub_category, '') AS sub_category, \
         COALESCE(w.asset_status, 'owned') AS asset_status, \
         COALESCE(w.best_quality, '') AS best_quality, \
         COALESCE(w.is_favorite, FALSE) AS is_favorite, \
         COALESCE(w.is_played, FALSE) AS is_played, \
         w.last_played_at, w.personal_rating, \
         COALESCE(NULLIF(w.personal_review, ''), COALESCE(w.personal_note, '')) AS personal_note_text, \
         COALESCE(w.personal_tags, '[]'::jsonb) AS personal_tags, \
         COALESCE(w.rewatch_worthy, FALSE) AS rewatch_worthy, \
         COALESCE(w.meta_json, '{}'::jsonb) AS meta_json \
         FROM works w WHERE 1=1",
    );
    push_ai_space_filter(&mut qb, space);
    if let Some(kp) = kids_policy {
        vl_db::models::push_kids_work_filter(&mut qb, kp);
    }
    qb.push(" ORDER BY w.last_seen_at DESC LIMIT 2000");
    qb.build_query_as()
        .fetch_all(pool)
        .await
        .map_err(|e| VlError::Db(format!("加载当前空间作品失败: {e}")))
}

async fn load_av_meta_map(
    pool: &sqlx::PgPool,
    wids: &[Uuid],
) -> VlResult<HashMap<Uuid, AiAvMetaRow>> {
    if wids.is_empty() {
        return Ok(HashMap::new());
    }
    let rows: Vec<AiAvMetaRow> = sqlx::query_as(
        "SELECT work_id, COALESCE(canonical_code, '') AS canonical_code, \
         COALESCE(actresses, '[]'::jsonb) AS actresses, \
         COALESCE(studio, '') AS studio, \
         COALESCE(series_name, '') AS series_name, \
         COALESCE(creator_group, '') AS creator_group, \
         COALESCE(release_date, '') AS release_date, \
         COALESCE(duration_seconds, 0) AS duration_seconds, \
         COALESCE(primary_av_category, '') AS primary_av_category, \
         COALESCE(version_categories, '[]'::jsonb) AS version_categories, \
         COALESCE(av_tags, '[]'::jsonb) AS av_tags, \
         COALESCE(has_zh_sub, FALSE) AS has_zh_sub, \
         COALESCE(is_playable, FALSE) AS is_playable \
         FROM av_work_meta WHERE work_id = ANY($1)",
    )
    .bind(wids)
    .fetch_all(pool)
    .await
    .map_err(|e| VlError::Db(format!("加载 AV 元信息失败: {e}")))?;
    Ok(rows.into_iter().map(|r| (r.work_id, r)).collect())
}

fn json_str_list(val: &Value, max_items: usize) -> Vec<String> {
    val.as_array()
        .map(|arr| {
            arr.iter()
                .filter_map(|v| v.as_str().map(str::trim))
                .filter(|s| !s.is_empty())
                .take(max_items)
                .map(ToString::to_string)
                .collect()
        })
        .unwrap_or_default()
}

fn truncate_chars(s: &str, max_chars: usize) -> String {
    s.chars().take(max_chars).collect()
}

fn display_av_code(am: Option<&AiAvMetaRow>) -> String {
    let Some(m) = am else { return String::new() };
    let code = m.canonical_code.trim();
    if code.is_empty() || code.to_ascii_uppercase().starts_with("FP:") {
        return String::new();
    }
    truncate_chars(code, 40)
}

fn work_runtime_minutes(w: &AiWorkRow) -> Option<i64> {
    let ticks = w
        .meta_json
        .get("runtime_ticks")
        .or_else(|| w.meta_json.get("RunTimeTicks"))
        .and_then(Value::as_i64);
    if let Some(t) = ticks {
        if t > 0 {
            return Some((t / 600_000_000).max(1));
        }
    }
    let mins = w
        .meta_json
        .get("runtime_minutes")
        .or_else(|| w.meta_json.get("runtime"))
        .and_then(Value::as_i64);
    mins.filter(|&m| m > 0)
}

fn av_is_playable(w: &AiWorkRow, am: Option<&AiAvMetaRow>) -> bool {
    w.asset_status == "owned" || am.map(|m| m.is_playable).unwrap_or(false)
}

fn extract_prompt_tokens(prompt: &str) -> Vec<String> {
    let stop = [
        "想看", "推荐", "一部", "几部", "一些", "今晚", "今天", "给我", "帮我", "电影", "剧集",
        "可以", "直接", "播放", "库里", "有的", "类似", "风格",
    ];
    let mut out = Vec::new();
    let mut buf = String::new();
    let mut buf_is_ascii: Option<bool> = None;

    let flush = |buf: &mut String, out: &mut Vec<String>| {
        if out.len() >= 12 || buf.is_empty() {
            buf.clear();
            return;
        }
        let char_len = buf.chars().count();
        if char_len >= 2 {
            let chunk: String = if buf.is_ascii() {
                buf.clone()
            } else {
                buf.chars().take(4).collect()
            };
            if !stop.contains(&chunk.as_str()) && !out.contains(&chunk) {
                out.push(chunk);
            }
        }
        buf.clear();
    };

    for ch in prompt.to_lowercase().chars() {
        let is_ascii_alnum = ch.is_ascii_alphanumeric();
        let is_cjk = ('\u{4e00}'..='\u{9fff}').contains(&ch);
        if is_ascii_alnum || is_cjk {
            if let Some(prev) = buf_is_ascii {
                if prev != is_ascii_alnum {
                    flush(&mut buf, &mut out);
                }
            }
            buf_is_ascii = Some(is_ascii_alnum);
            buf.push(ch);
            if !is_ascii_alnum && buf.chars().count() >= 4 {
                flush(&mut buf, &mut out);
            }
        } else {
            flush(&mut buf, &mut out);
            buf_is_ascii = None;
        }
        if out.len() >= 12 {
            break;
        }
    }
    flush(&mut buf, &mut out);
    out
}

fn score_candidate(w: &AiWorkRow, prompt_lower: &str, tokens: &[String], am: Option<&AiAvMetaRow>) -> f64 {
    let mut score = 0.0;
    if w.asset_status == "owned" || am.map(|m| m.is_playable).unwrap_or(false) {
        score += 3.0;
    }
    if let Some(r) = w.rating {
        score += r.clamp(0.0, 10.0) * 0.45;
    }
    if w.is_favorite {
        score += 1.2;
    }
    if !w.is_played {
        score += 0.8;
    }

    let mut hay_parts = vec![
        w.canonical_title.clone(),
        w.original_title.clone(),
        w.primary_category.clone(),
        w.sub_category.clone(),
        json_str_list(&w.genres, 6).join(" "),
        json_str_list(&w.personal_tags, 6).join(" "),
        truncate_chars(&w.overview, 120),
    ];
    if let Some(m) = am {
        let code = display_av_code(Some(m));
        if !code.is_empty() {
            if prompt_lower.contains(&code.to_lowercase()) {
                score += 12.0;
            }
            hay_parts.push(code);
        }
        hay_parts.push(m.primary_av_category.clone());
        hay_parts.push(m.studio.clone());
        hay_parts.push(m.series_name.clone());
        hay_parts.push(m.creator_group.clone());
        hay_parts.push(json_str_list(&m.actresses, 6).join(" "));
        hay_parts.push(json_str_list(&m.av_tags, 8).join(" "));
        hay_parts.push(json_str_list(&m.version_categories, 6).join(" "));
        if m.has_zh_sub
            && ["中字", "中文", "字幕"]
                .iter()
                .any(|k| prompt_lower.contains(k))
        {
            score += 3.2;
        }
        if ["无码", "破解", "流出"]
            .iter()
            .any(|k| prompt_lower.contains(k))
            && ["无码", "破解", "流出"]
                .iter()
                .any(|k| m.primary_av_category.contains(k))
        {
            score += 3.5;
        }
    }
    let hay = hay_parts.join(" ").to_lowercase();
    for tok in tokens {
        if hay.contains(tok.as_str()) {
            score += 4.5;
        }
    }
    if let Some(rm) = work_runtime_minutes(w) {
        if ["两小时内", "2小时内", "90分钟", "短一点", "不太长", "轻松"]
            .iter()
            .any(|k| prompt_lower.contains(k))
        {
            if rm <= 120 {
                score += 2.8;
            } else if rm >= 150 {
                score -= 2.0;
            }
        }
    }
    let q_low = w.best_quality.to_ascii_lowercase();
    if ["4k", "2160", "杜比", "hdr", "视听"]
        .iter()
        .any(|k| prompt_lower.contains(k))
        && (q_low.contains("2160") || q_low.contains("4k") || q_low.contains("dv") || q_low.contains("hdr"))
    {
        score += 3.5;
    }
    if ["电影", "影片", "大片"].iter().any(|k| prompt_lower.contains(k)) && w.media_type == "movie" {
        score += 2.0;
    }
    if ["剧", "美剧", "日剧", "韩剧", "国剧", "动漫", "番"]
        .iter()
        .any(|k| prompt_lower.contains(k))
        && w.media_type == "tv"
    {
        score += 2.0;
    }
    if let Some(y) = w.year {
        if ["最新", "今年", "近几年", "新片", "最近"]
            .iter()
            .any(|k| prompt_lower.contains(k))
            && y >= 2022
        {
            score += 2.5;
        }
        if ["老片", "经典", "90年代", "怀旧"]
            .iter()
            .any(|k| prompt_lower.contains(k))
            && y <= 2005
        {
            score += 2.5;
        }
    }
    score
}

fn work_brief_line(idx: usize, w: &AiWorkRow, am: Option<&AiAvMetaRow>, is_av: bool) -> Value {
    if is_av {
        let year = w.year.or_else(|| {
            am.and_then(|m| m.release_date.get(..4))
                .and_then(|s| s.parse::<i32>().ok())
        });
        let dur = am
            .filter(|m| m.duration_seconds > 0)
            .map(|m| (m.duration_seconds / 60).max(1) as i64)
            .or_else(|| work_runtime_minutes(w));
        let mut item = json!({
            "idx": idx,
            "t": truncate_chars(&w.canonical_title, 70),
            "cat": am.filter(|m| !m.primary_av_category.is_empty()).map(|m| m.primary_av_category.as_str()).unwrap_or(&w.primary_category),
            "y": year,
            "r": w.rating.map(|r| (r * 10.0).round() / 10.0),
            "pr": w.personal_rating.map(|r| (r * 10.0).round() / 10.0),
            "p": w.is_played,
            "f": w.is_favorite,
            "lib": av_is_playable(w, am),
            "zh": am.map(|m| m.has_zh_sub).unwrap_or(false),
            "q": truncate_chars(&w.best_quality, 20),
        });
        let code = display_av_code(am);
        if !code.is_empty() {
            item["code"] = json!(code);
        }
        if let Some(m) = am {
            let act = json_str_list(&m.actresses, 4);
            if !act.is_empty() {
                item["act"] = json!(act);
            }
            let ser = if !m.series_name.trim().is_empty() {
                m.series_name.trim()
            } else {
                m.creator_group.trim()
            };
            if !ser.is_empty() {
                item["ser"] = json!(truncate_chars(ser, 40));
            }
            if !m.studio.trim().is_empty() {
                item["st"] = json!(truncate_chars(m.studio.trim(), 32));
            }
            let tags = json_str_list(&m.av_tags, 5);
            if !tags.is_empty() {
                item["tags"] = json!(tags);
            }
        }
        if let Some(min) = dur {
            item["min"] = json!(min);
        }
        return item;
    }

    let mut item = json!({
        "idx": idx,
        "t": truncate_chars(&w.canonical_title, 60),
        "mt": if w.media_type == "tv" { "剧" } else { "影" },
        "cat": w.primary_category,
        "y": w.year,
        "g": json_str_list(&w.genres, 4),
        "r": w.rating.map(|r| (r * 10.0).round() / 10.0),
        "pr": w.personal_rating.map(|r| (r * 10.0).round() / 10.0),
        "p": w.is_played,
        "f": w.is_favorite,
        "lib": w.asset_status == "owned",
        "q": truncate_chars(&w.best_quality, 24),
    });
    if let Some(min) = work_runtime_minutes(w) {
        item["min"] = json!(min);
    }
    let ov: String = w.overview.split_whitespace().collect::<Vec<_>>().join(" ");
    if !ov.is_empty() {
        item["ov"] = json!(truncate_chars(&ov, 70));
    }
    item
}

fn work_meta_card(space: SpaceScope, w: &AiWorkRow, am: Option<&AiAvMetaRow>, is_av: bool) -> Value {
    let hex_id = w.work_id.simple().to_string();
    let dur = if is_av {
        am.filter(|m| m.duration_seconds > 0)
            .map(|m| (m.duration_seconds / 60).max(1) as i64)
            .or_else(|| work_runtime_minutes(w))
    } else {
        work_runtime_minutes(w)
    };
    let cat = if is_av {
        am.filter(|m| !m.primary_av_category.is_empty())
            .map(|m| m.primary_av_category.as_str())
            .unwrap_or(&w.primary_category)
    } else {
        &w.primary_category
    };
    json!({
        "work_id": w.work_id.to_string(),
        "emby_id": hex_id,
        // C29 铁律：统一通过 SpaceScope::image_url 拼接空间前缀，AV 绝不下发无前缀路径
        "poster_url": space.image_url(&hex_id, "Primary", Some("raw=1")),
        "media_type": w.media_type,
        "title": w.canonical_title,
        "original_title": w.original_title,
        "year": w.year,
        "rating": w.rating.map(|r| (r * 10.0).round() / 10.0),
        "personal_rating": w.personal_rating,
        "category": cat,
        "best_quality": w.best_quality,
        "in_library": if is_av { av_is_playable(w, am) } else { w.asset_status == "owned" },
        "is_played": w.is_played,
        "is_favorite": w.is_favorite,
        "runtime_minutes": dur,
        "overview": truncate_chars(&w.overview, 140),
    })
}

fn sanitize_semantic_filters(raw: &Value, space: SpaceScope) -> Value {
    let Some(obj) = raw.as_object() else {
        return json!({});
    };
    let is_av = matches!(space, SpaceScope::Av);
    let mut out = serde_json::Map::new();

    if let Some(q) = obj.get("q").and_then(Value::as_str).map(str::trim) {
        if !q.is_empty() {
            out.insert("q".into(), json!(truncate_chars(q, 80)));
        }
    }
    if let Some(st) = obj.get("status").and_then(Value::as_str).map(str::trim) {
        if st != "all" && VALID_STATUS_FILTERS.contains(&st) {
            out.insert("status".into(), json!(st));
        }
    }
    if !is_av {
        if let Some(sg) = obj.get("sub_group").and_then(Value::as_str).map(str::trim) {
            if !sg.is_empty() && VALID_SUB_GROUPS.contains(&sg) {
                out.insert("sub_group".into(), json!(sg));
            }
        }
    }
    if let Some(cat) = obj.get("category").and_then(Value::as_str).map(str::trim) {
        if is_av {
            if VALID_AV_CATEGORIES.contains(&cat) {
                out.insert("category".into(), json!(cat));
            }
        } else if VALID_FILM_CATEGORIES.contains(&cat) {
            if (space == SpaceScope::Regular && cat != "午夜剧场")
                || (space == SpaceScope::Midnight && cat == "午夜剧场")
            {
                out.insert("category".into(), json!(cat));
            }
        }
    }
    if !is_av {
        if let Some(reg) = obj.get("region").and_then(Value::as_str).map(str::trim) {
            if !reg.is_empty() && VALID_REGIONS.contains(&reg) {
                out.insert("region".into(), json!(reg));
            }
        }
    }
    if let Some(dec) = obj.get("decade").and_then(Value::as_str).map(str::trim) {
        if !dec.is_empty() && VALID_DECADES.contains(&dec) {
            out.insert("decade".into(), json!(dec));
        }
    }
    if let Some(y) = obj.get("year").and_then(Value::as_i64) {
        if (1900..=2100).contains(&y) {
            out.insert("year".into(), json!(y));
        }
    }
    if let Some(mr) = obj.get("min_rating").and_then(Value::as_f64) {
        let rounded = (mr * 10.0).round() / 10.0;
        if (1.0..=10.0).contains(&rounded) {
            out.insert("min_rating".into(), json!(rounded));
        }
    }
    if let Some(qt) = obj.get("quality_tier").and_then(Value::as_str).map(str::trim) {
        if !qt.is_empty() && VALID_QUALITY_TIERS.contains(&qt) {
            out.insert("quality_tier".into(), json!(qt));
        }
    }
    if space == SpaceScope::Midnight {
        if let Some(mt) = obj.get("midnight_tier").and_then(Value::as_str).map(str::trim) {
            if !mt.is_empty() && VALID_MIDNIGHT_TIERS.contains(&mt) {
                out.insert("midnight_tier".into(), json!(mt));
            }
        }
    }
    if obj.get("only_zh_sub").and_then(Value::as_bool) == Some(true) {
        out.insert("only_zh_sub".into(), json!(true));
    }
    if obj.get("favorite_only").and_then(Value::as_bool) == Some(true) {
        out.insert("favorite_only".into(), json!(true));
    }
    if let Some(sb) = obj.get("sort_by").and_then(Value::as_str).map(str::trim) {
        if VALID_SORT_BY.contains(&sb) {
            out.insert("sort_by".into(), json!(sb));
        }
    }
    if let Some(so) = obj.get("sort_order").and_then(Value::as_str).map(str::trim) {
        if VALID_SORT_ORDER.contains(&so) {
            out.insert("sort_order".into(), json!(so));
        }
    }
    Value::Object(out)
}

fn space_label(space: SpaceScope) -> &'static str {
    match space {
        SpaceScope::Av => "AV 独立空间",
        SpaceScope::Midnight => "午夜影视空间",
        SpaceScope::Regular => "常规影视空间",
    }
}

/// 兼容 Web `adult_mode` 与 Vela `X-Vela-Space`（`regular|midnight|av` / `standard|extended|private_vault`）。
fn resolve_space_from_req(headers: &HeaderMap, adult_mode: &str, allow_av: bool) -> VlResult<SpaceScope> {
    if let Some(hdr) = headers
        .get("x-vela-space")
        .and_then(|v| v.to_str().ok())
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        let mapped = match hdr.to_ascii_lowercase().as_str() {
            "av" | "private_vault" | "only" => "only",
            "midnight" | "extended" | "include" => "include",
            _ => "exclude",
        };
        return parse_space_strict(Some(mapped), allow_av);
    }
    parse_space_strict(Some(adult_mode), allow_av)
}

async fn resolve_provider_or_not_ready(
    st: &WebState,
    requested_id: Option<&str>,
    prefer_translate: bool,
    extra: Option<(&str, Value)>,
) -> Result<ResolvedAiProvider, Json<Value>> {
    match ai_providers::resolve_provider(&st.pool, &st.cfg, requested_id, prefer_translate).await {
        Ok(p) => Ok(p),
        Err(err) => {
            let msg = err.to_string();
            let mut v = json!({
                "ok": false,
                "configured": false,
                "enabled": false,
                "ready": false,
                "pending_connector": false,
                "error": msg,
                "detail": msg,
            });
            if let Some((k, val)) = extra {
                v[k] = val;
            }
            Err(Json(v))
        }
    }
}

async fn ai_status(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
) -> VlResult<Json<Value>> {
    let auth = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let cfg = load_gemini_cfg(&st.pool, &st.cfg.secret_dir).await?;
    let any_ready = ai_providers::any_ai_provider_ready(&st.pool).await;
    let mut out = public_status_json(&cfg, auth.is_admin());
    if any_ready {
        out["configured"] = json!(true);
        out["enabled"] = json!(true);
        out["ready"] = json!(true);
    }
    Ok(Json(out))
}

async fn ai_save_config(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<GeminiConfigReq>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let mut cur = get_state(&st.pool, STATE_KEY)
        .await?
        .and_then(|v| v.as_object().cloned())
        .unwrap_or_default();

    if body.clear_api_key {
        cur.insert("api_key".into(), Value::String(String::new()));
    } else if let Some(ref k) = body.api_key {
        let trimmed = k.trim();
        if !trimmed.is_empty() {
            let enc = vl_core::vault::encrypt_value(Some(&st.cfg.secret_dir), trimmed)
                .map_err(|e| VlError::Internal(format!("加密 Gemini API Key 失败: {e}")))?;
            cur.insert("api_key".into(), Value::String(enc));
        }
    }
    if let Some(ref u) = body.base_url {
        let cleaned = u.trim().trim_end_matches('/');
        if !cleaned.is_empty() {
            let normalized = normalize_base_url(cleaned);
            validate_upstream_url(&normalized).map_err(VlError::BadRequest)?;
            cur.insert("base_url".into(), Value::String(normalized));
        } else {
            cur.insert("base_url".into(), Value::String(String::new()));
        }
    }
    if let Some(ref m) = body.model {
        let cleaned = m.trim();
        if !cleaned.is_empty() {
            let norm = normalize_model_name(cleaned);
            if !norm
                .chars()
                .all(|c| c.is_ascii_alphanumeric() || matches!(c, '-' | '_' | '.'))
                || norm.contains("..")
            {
                return Err(VlError::BadRequest("Gemini 模型名称包含非法字符".into()));
            }
            cur.insert("model".into(), Value::String(norm));
        }
    }
    if let Some(en) = body.enabled {
        cur.insert("enabled".into(), Value::Bool(en));
    } else if !cur.contains_key("enabled") {
        cur.insert("enabled".into(), Value::Bool(true));
    }

    set_state(&st.pool, STATE_KEY, &Value::Object(cur)).await?;
    reset_gemini_circuit();

    let cfg = load_gemini_cfg(&st.pool, &st.cfg.secret_dir).await?;
    ai_providers::sync_legacy_gemini_to_provider(
        &st.pool,
        &st.cfg,
        &cfg.effective_key,
        &cfg.base_url,
        &cfg.model,
        cfg.enabled,
    )
    .await;
    st.cache.invalidate_all();

    let mut resp = public_status_json(&cfg, true);
    resp["ok"] = json!(true);
    Ok(Json(resp))
}

async fn ai_test_connection(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<GeminiTestReq>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let cfg = load_gemini_cfg(&st.pool, &st.cfg.secret_dir).await?;
    let eff_key = body
        .api_key
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(ToString::to_string)
        .unwrap_or_else(|| cfg.effective_key.clone());

    if eff_key.is_empty() {
        return Ok(Json(json!({
            "ok": false,
            "configured": false,
            "pending_connector": false,
            "error": "尚未配置 Gemini API Key",
        })));
    }

    let eff_base = body
        .base_url
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(normalize_base_url)
        .unwrap_or_else(|| normalize_base_url(&cfg.base_url));
    let eff_model = body
        .model
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(normalize_model_name)
        .unwrap_or_else(|| cfg.model.clone());

    // 先校验 URL 防 SSRF（不发请求）
    validate_upstream_url(&eff_base).map_err(VlError::BadRequest)?;
    let _ = build_generate_url(&eff_base, &eff_model)?;

    let payload = json!({
        "contents": [{ "role": "user", "parts": [{ "text": "请仅回复 JSON：{\"ok\": true}" }] }],
        "generationConfig": {
            "maxOutputTokens": 64,
            "responseMimeType": "application/json",
        },
    });
    let now_iso = Utc::now().to_rfc3339();
    let t0 = Instant::now();
    let call_res = call_gemini_raw(&eff_key, &eff_base, &eff_model, &payload, 25, true).await;

    let mut cur = get_state(&st.pool, STATE_KEY)
        .await?
        .and_then(|v| v.as_object().cloned())
        .unwrap_or_default();

    match call_res {
        Ok(raw) => {
            let latency_ms = t0.elapsed().as_millis() as i64;
            let text = extract_text_from_response(&raw).unwrap_or_default();
            let preview = truncate_chars(&sanitize_error_text(&text, &eff_key), 80);
            cur.insert("last_tested_at".into(), Value::String(now_iso));
            cur.insert("last_test_ok".into(), Value::Bool(true));
            cur.insert("last_test_error".into(), Value::String(String::new()));
            cur.insert("last_latency_ms".into(), json!(latency_ms));
            let _ = set_state(&st.pool, STATE_KEY, &Value::Object(cur)).await;
            Ok(Json(json!({
                "ok": true,
                "configured": true,
                "pending_connector": false,
                "model": eff_model,
                "base_url": eff_base,
                "latency_ms": latency_ms,
                "reply_preview": preview,
            })))
        }
        Err(err) => {
            let safe_err = sanitize_error_text(&err.to_string(), &eff_key);
            cur.insert("last_tested_at".into(), Value::String(now_iso));
            cur.insert("last_test_ok".into(), Value::Bool(false));
            cur.insert("last_test_error".into(), Value::String(safe_err.clone()));
            cur.insert("last_latency_ms".into(), Value::Null);
            let _ = set_state(&st.pool, STATE_KEY, &Value::Object(cur)).await;
            Err(err)
        }
    }
}

async fn ai_recommend(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<AiRecommendReq>,
) -> VlResult<Json<Value>> {
    let auth = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let space = resolve_space_from_req(&headers, &body.adult_mode, true)?;
    enforce_space_access(&auth, space)?;
    let prompt = body.prompt.trim();
    if prompt.is_empty() {
        return Err(VlError::BadRequest("prompt 不能为空".into()));
    }
    let provider = match resolve_provider_or_not_ready(
        &st,
        body.provider_id.as_deref(),
        false,
        Some(("items", json!([]))),
    )
    .await
    {
        Ok(p) => p,
        Err(resp) => return Ok(resp),
    };

    let is_av = matches!(space, SpaceScope::Av);
    let limit = body.limit.clamp(3, 15) as usize;

    // 短事务读取当前空间候选集，随后立即释放数据库连接再调用外网 AI
    let scoped = load_scoped_works(
        &st.pool,
        space,
        auth.user.is_kids.then_some(&auth.user.kids_policy),
    )
    .await?;
    let av_map = if is_av {
        let wids: Vec<Uuid> = scoped.iter().map(|w| w.work_id).collect();
        load_av_meta_map(&st.pool, &wids).await?
    } else {
        HashMap::new()
    };

    if scoped.is_empty() {
        return Ok(Json(json!({
            "ok": true,
            "configured": true,
            "pending_connector": false,
            "space": space.as_str(),
            "adult_mode": space.adult_mode(),
            "summary": "当前空间片库暂无可用作品。",
            "suggested_playlist_name": "",
            "picks": [],
            "items": [],
            "candidate_count": 0,
            "model": provider.model,
            "provider_id": provider.provider_id,
            "vendor": provider.vendor,
        })));
    }

    // 口味画像（最多 15 部）
    let mut liked: Vec<&AiWorkRow> = scoped
        .iter()
        .filter(|w| {
            w.personal_rating.map(|r| r >= 8.0).unwrap_or(false)
                || w.rewatch_worthy
                || (is_av && w.is_favorite)
        })
        .collect();
    liked.sort_by(|a, b| {
        let ka = (
            a.personal_rating.unwrap_or(0.0),
            a.rewatch_worthy as u8,
            a.is_favorite as u8,
            a.rating.unwrap_or(0.0),
        );
        let kb = (
            b.personal_rating.unwrap_or(0.0),
            b.rewatch_worthy as u8,
            b.is_favorite as u8,
            b.rating.unwrap_or(0.0),
        );
        kb.partial_cmp(&ka).unwrap_or(std::cmp::Ordering::Equal)
    });

    let taste_profile: Vec<Value> = liked
        .into_iter()
        .take(15)
        .map(|w| {
            let am = av_map.get(&w.work_id);
            let mut entry = json!({
                "title": truncate_chars(&w.canonical_title, 55),
                "year": w.year,
                "category": if is_av {
                    am.filter(|m| !m.primary_av_category.is_empty())
                        .map(|m| m.primary_av_category.as_str())
                        .unwrap_or(&w.primary_category)
                } else {
                    &w.primary_category
                },
                "my_rating": w.personal_rating,
                "rewatch": w.rewatch_worthy,
            });
            if let Some(m) = am {
                let code = display_av_code(Some(m));
                if !code.is_empty() {
                    entry["code"] = json!(code);
                }
                let act = json_str_list(&m.actresses, 3);
                if !act.is_empty() {
                    entry["actresses"] = json!(act);
                }
                let ser = if !m.series_name.trim().is_empty() {
                    m.series_name.trim()
                } else {
                    m.creator_group.trim()
                };
                if !ser.is_empty() {
                    entry["series"] = json!(truncate_chars(ser, 40));
                }
                let tags = json_str_list(&m.av_tags, 4);
                if !tags.is_empty() {
                    entry["tags"] = json!(tags);
                }
            } else {
                entry["genres"] = json!(json_str_list(&w.genres, 3));
                let tags = json_str_list(&w.personal_tags, 4);
                if !tags.is_empty() {
                    entry["tags"] = json!(tags);
                }
            }
            if !w.personal_note_text.trim().is_empty() {
                entry["note"] = json!(truncate_chars(w.personal_note_text.trim(), 60));
            }
            entry
        })
        .collect();

    let mut pool: Vec<&AiWorkRow> = scoped.iter().collect();
    if body.playable_only {
        let owned: Vec<&AiWorkRow> = pool
            .iter()
            .copied()
            .filter(|w| {
                if is_av {
                    av_is_playable(w, av_map.get(&w.work_id))
                } else {
                    w.asset_status == "owned"
                }
            })
            .collect();
        if !owned.is_empty() {
            pool = owned;
        }
    }
    if body.unplayed_only {
        let unplayed: Vec<&AiWorkRow> = pool.iter().copied().filter(|w| !w.is_played).collect();
        if !unplayed.is_empty() {
            pool = unplayed;
        }
    }

    let p_low = prompt.to_lowercase();
    let tokens = extract_prompt_tokens(prompt);
    pool.sort_by(|a, b| {
        let sa = score_candidate(a, &p_low, &tokens, av_map.get(&a.work_id));
        let sb = score_candidate(b, &p_low, &tokens, av_map.get(&b.work_id));
        sb.partial_cmp(&sa).unwrap_or(std::cmp::Ordering::Equal)
    });

    let mut idx_to_meta = HashMap::new();
    let mut candidate_lines = Vec::new();
    for (i, w) in pool.into_iter().take(95).enumerate() {
        let idx = i + 1;
        let am = av_map.get(&w.work_id);
        candidate_lines.push(work_brief_line(idx, w, am, is_av));
        idx_to_meta.insert(idx, work_meta_card(space, w, am, is_av));
    }

    let pick_target = limit.min(candidate_lines.len());
    let sys_prompt = if is_av {
        format!(
            "你是 Virtual Library 私人媒体资料库的 AV 独立空间编目与选片助手。\n\
             请结合用户的收藏评分偏好与本次检索要求，严格仅从提供的候选目录列表（idx 编号）中挑选最匹配的作品。\n\
             候选字段说明：code=番号，cat=分类，act=女优/主播，ser=系列/主播组，st=片商，tags=标签，zh=是否中文字幕，lib=是否可播，p=已看，f=收藏。\n\
             严格要求：\n\
             1. 绝不允许编造候选列表之外的作品，只能返回候选列表中存在的整数 idx；\n\
             2. 挑选 {pick_target} 部；\n\
             3. 推荐理由使用简洁、客观、自然的简体中文（25~60字）；\n\
             4. 严格输出 JSON：{{\"summary\": \"一句话总结\", \"suggested_playlist_name\": \"片单名\", \"picks\": [{{\"idx\": 1, \"match_tag\": \"亮点\", \"reason\": \"理由\"}}]}}"
        )
    } else {
        format!(
            "你是 Virtual Library（个人虚拟影院）的私人选片顾问，当前服务于{}。\n\
             请结合用户的个人观影口味画像与本次选片需求，严格仅从提供的候选片库列表（idx 编号）中挑选最契合的作品。\n\
             严格要求：\n\
             1. 绝不允许编造候选列表之外的影片，只能返回候选列表中存在的整数 idx；\n\
             2. 挑选 {pick_target} 部；\n\
             3. 推荐理由用自然中文、简短切中要点（25~60字）；\n\
             4. 严格输出 JSON：{{\"summary\": \"一句话总结\", \"suggested_playlist_name\": \"片单名\", \"picks\": [{{\"idx\": 1, \"match_tag\": \"亮点\", \"reason\": \"理由\"}}]}}",
            space_label(space)
        )
    };

    let user_payload = serde_json::to_string(&json!({
        "user_request": truncate_chars(prompt, 500),
        "constraints": {
            "playable_only": body.playable_only,
            "unplayed_only": body.unplayed_only,
            "limit": limit,
        },
        "user_taste_profile": taste_profile,
        "candidates": candidate_lines,
    }))
    .unwrap_or_default();

    let res = ai_providers::invoke_ai_json(
        &st.pool,
        &st.cfg,
        &provider,
        &sys_prompt,
        &user_payload,
        &[],
        2048,
        45,
    )
    .await?;

    let mut picks = Vec::new();
    let mut seen = std::collections::HashSet::new();
    if let Some(raw_picks) = res.get("picks").and_then(Value::as_array) {
        for p in raw_picks {
            let Some(idx) = p.get("idx").and_then(Value::as_u64).map(|v| v as usize) else {
                continue;
            };
            if !seen.insert(idx) {
                continue;
            }
            let Some(mut card) = idx_to_meta.get(&idx).cloned() else {
                continue;
            };
            let reason = p.get("reason").and_then(Value::as_str).unwrap_or("").trim();
            let tag = p.get("match_tag").and_then(Value::as_str).unwrap_or("").trim();
            card["reason"] = json!(truncate_chars(reason, 160));
            card["match_tag"] = json!(truncate_chars(tag, 24));
            picks.push(card);
            if picks.len() >= limit {
                break;
            }
        }
    }

    let summary = res
        .get("summary")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or("已为你从当前片库挑选出最契合的作品。");
    let playlist_name = res
        .get("suggested_playlist_name")
        .and_then(Value::as_str)
        .map(str::trim)
        .unwrap_or("");

    Ok(Json(json!({
        "ok": true,
        "configured": true,
        "pending_connector": false,
        "space": space.as_str(),
        "adult_mode": space.adult_mode(),
        "summary": truncate_chars(summary, 240),
        "suggested_playlist_name": truncate_chars(playlist_name, 48),
        "picks": &picks,
        "items": &picks,
        "candidate_count": candidate_lines.len(),
        "model": provider.model,
        "provider_id": provider.provider_id,
        "vendor": provider.vendor,
    })))
}

async fn ai_save_playlist(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<AiSavePlaylistReq>,
) -> VlResult<Json<Value>> {
    let auth = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let space = parse_space_strict(Some(&body.adult_mode), true)?;
    enforce_space_access(&auth, space)?;

    let name = body.name.trim();
    if name.is_empty() || name.chars().count() > 64 {
        return Err(VlError::BadRequest("片单名称长度须在 1-64 字符之间".into()));
    }
    if body.work_ids.is_empty() {
        return Err(VlError::BadRequest("work_ids 不能为空".into()));
    }

    let mut parsed_ids = Vec::new();
    for raw in body.work_ids.iter().take(50) {
        if let Ok(id) = Uuid::parse_str(raw.trim()) {
            if !parsed_ids.contains(&id) {
                parsed_ids.push(id);
            }
        }
    }
    if parsed_ids.is_empty() {
        return Err(VlError::BadRequest("未提供有效的 work_id".into()));
    }

    // 严格校验作品属于当前空间，杜绝 AI 跨空间保存片单
    let valid_wids: Vec<Uuid> = match space {
        SpaceScope::Av => {
            sqlx::query_scalar(
                "SELECT work_id FROM works WHERE work_id = ANY($1) AND classification_state = 'av' AND merged_into_work_id IS NULL",
            )
            .bind(&parsed_ids)
            .fetch_all(&st.pool)
            .await
        }
        SpaceScope::Midnight => {
            sqlx::query_scalar(
                "SELECT work_id FROM works WHERE work_id = ANY($1) AND (classification_state = 'midnight' OR primary_category = '午夜剧场') AND COALESCE(classification_state, 'normal') <> 'av' AND merged_into_work_id IS NULL",
            )
            .bind(&parsed_ids)
            .fetch_all(&st.pool)
            .await
        }
        SpaceScope::Regular => {
            sqlx::query_scalar(
                "SELECT work_id FROM works WHERE work_id = ANY($1) AND COALESCE(classification_state, 'normal') NOT IN ('midnight', 'av') AND COALESCE(primary_category, '') <> '午夜剧场' AND upper(COALESCE(primary_category, '')) <> 'AV' AND merged_into_work_id IS NULL",
            )
            .bind(&parsed_ids)
            .fetch_all(&st.pool)
            .await
        }
    }
    .map_err(|e| VlError::Db(format!("校验作品空间失败: {e}")))?;

    if valid_wids.is_empty() {
        return Err(VlError::BadRequest("所选作品不属于当前空间".into()));
    }

    let owner_uid: Option<Uuid> = if auth.is_super() {
        None
    } else {
        Some(auth.user.user_id)
    };
    let cid = Uuid::new_v4();
    let mut tx = st
        .pool
        .begin()
        .await
        .map_err(|e| VlError::Db(format!("开启 AI 片单保存事务失败: {e}")))?;

    sqlx::query(
        "INSERT INTO collections (collection_id, owner_user_id, name, description, kind, rule_json, created_at, updated_at) \
         VALUES ($1, $2, $3, $4, 'manual', '{}'::jsonb, NOW(), NOW())",
    )
    .bind(cid)
    .bind(owner_uid)
    .bind(name)
    .bind(body.description.trim())
    .execute(&mut *tx)
    .await
    .map_err(|e| VlError::Db(format!("创建 AI 推荐片单失败: {e}")))?;

    for (idx, wid) in valid_wids.iter().enumerate() {
        sqlx::query(
            "INSERT INTO collection_items (id, collection_id, work_id, sort_order, note, created_at) \
             VALUES ($1, $2, $3, $4, '', NOW()) \
             ON CONFLICT (collection_id, work_id) DO NOTHING",
        )
        .bind(Uuid::new_v4())
        .bind(cid)
        .bind(*wid)
        .bind(idx as i32)
        .execute(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("写入 AI 推荐片单成员失败: {e}")))?;
    }

    tx.commit()
        .await
        .map_err(|e| VlError::Db(format!("提交 AI 片单保存事务失败: {e}")))?;

    st.cache.invalidate_all();
    Ok(Json(json!({
        "ok": true,
        "collection_id": cid.to_string(),
        "name": name,
        "space": space.as_str(),
        "added_count": valid_wids.len(),
    })))
}

async fn ai_semantic_search(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<AiSemanticSearchReq>,
) -> VlResult<Json<Value>> {
    let auth = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let space = resolve_space_from_req(&headers, &body.adult_mode, true)?;
    enforce_space_access(&auth, space)?;
    let query_text = body.query.trim();
    if query_text.is_empty() {
        return Err(VlError::BadRequest("query 不能为空".into()));
    }
    let provider = match resolve_provider_or_not_ready(
        &st,
        body.provider_id.as_deref(),
        false,
        Some(("filters", json!({}))),
    )
    .await
    {
        Ok(p) => p,
        Err(resp) => return Ok(resp),
    };

    let is_av = matches!(space, SpaceScope::Av);
    let sys_prompt = if is_av {
        format!(
            "你是 Virtual Library 私人媒体资料库（AV 独立空间）的自然语言筛选解析器。\n\
             请将用户的自然语言检索条件精准转译为结构化筛选字段 JSON，只填写用户明确表达的条件，未提及字段请省略。\n\
             允许字段：\n\
             - q: string（女优/主播/番号/片商/系列或题材词）\n\
             - status: 'all'|'fav'|'played'|'unplayed'|'watching'|'unrated_played'|'no_source'\n\
             - category: 仅限 {}\n\
             - decade: ''|'2020s'|'2010s'|'2000s'|'90s'|'classic'\n\
             - year: integer\n\
             - min_rating: number(1~10)\n\
             - quality_tier: ''|'4k'|'hdr_dv'|'1080p'|'low_res'\n\
             - only_zh_sub: boolean\n\
             - favorite_only: boolean\n\
             - sort_by: 'recent'|'featured'|'my_rating'|'rewatch'|'rating'|'year'|'played'|'title'|'random'\n\
             - sort_order: 'desc'|'asc'\n\
             严格返回 JSON：{{\"explanation\": \"一句话说明\", \"tags\": [\"条件1\"], \"filters\": {{}}}}",
            VALID_AV_CATEGORIES.join("、")
        )
    } else {
        let midnight_line = if space == SpaceScope::Midnight {
            "- midnight_tier: ''|'art'(艺术情色)|'adult'(感官三级)\n"
        } else {
            ""
        };
        format!(
            "你是 Virtual Library 的自然语言筛选解析器，当前空间为{}。\n\
             请将用户的自然语言找片需求精准转译为结构化筛选字段 JSON，只填写用户明确表达的条件，未提及字段请省略。\n\
             允许字段：\n\
             - q: string（片名/演员/导演/题材词）\n\
             - status: 'all'|'fav'|'played'|'unplayed'|'watching'|'unrated_played'|'no_source'|'stale'\n\
             - sub_group: ''|'movie'|'tv'|'anime'|'variety'|'doc'|'kids'|'concert'\n\
             - category: 仅限 {}\n\
             - region: ''|'cn'|'hktw'|'western'|'kr'|'jp'|'sea'|'other'\n\
             - decade: ''|'2020s'|'2010s'|'2000s'|'90s'|'classic'\n\
             - year: integer\n\
             - min_rating: number(1~10)\n\
             - quality_tier: ''|'4k'|'hdr_dv'|'1080p'|'low_res'\n\
             {midnight_line}\
             - only_zh_sub: boolean\n\
             - favorite_only: boolean\n\
             - sort_by: 'recent'|'featured'|'my_rating'|'rewatch'|'rating'|'year'|'played'|'title'|'random'\n\
             - sort_order: 'desc'|'asc'\n\
             严格返回 JSON：{{\"explanation\": \"一句话说明\", \"tags\": [\"条件1\"], \"filters\": {{}}}}",
            space_label(space),
            VALID_FILM_CATEGORIES.join("、")
        )
    };

    let res = ai_providers::invoke_ai_json(
        &st.pool,
        &st.cfg,
        &provider,
        &sys_prompt,
        &truncate_chars(query_text, 300),
        &[],
        768,
        35,
    )
    .await?;

    let filters = sanitize_semantic_filters(res.get("filters").unwrap_or(&Value::Null), space);
    let tags: Vec<String> = res
        .get("tags")
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .take(8)
                .map(|s| truncate_chars(s, 28))
                .collect()
        })
        .unwrap_or_default();
    let explanation = res
        .get("explanation")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or("已为你解析筛选条件");

    Ok(Json(json!({
        "ok": true,
        "configured": true,
        "pending_connector": false,
        "space": space.as_str(),
        "adult_mode": space.adult_mode(),
        "query": query_text,
        "explanation": truncate_chars(explanation, 200),
        "tags": tags,
        "filters": filters,
        "model": provider.model,
        "provider_id": provider.provider_id,
        "vendor": provider.vendor,
    })))
}

async fn ai_viewing_insights(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<AiInsightsReq>,
) -> VlResult<Json<Value>> {
    let auth = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    // 红线 1 / C29：观影画像硬拦截 AV 域（403）
    let space = resolve_space_from_req(&headers, &body.adult_mode, false)?;
    enforce_space_access(&auth, space)?;
    let provider = match resolve_provider_or_not_ready(&st, body.provider_id.as_deref(), false, None).await {
        Ok(p) => p,
        Err(resp) => return Ok(resp),
    };

    let scoped = load_scoped_works(
        &st.pool,
        space,
        auth.user.is_kids.then_some(&auth.user.kids_policy),
    )
    .await?;
    let total_works = scoped.len() as i64;
    let owned_cnt = scoped.iter().filter(|w| w.asset_status == "owned").count() as i64;
    let played_works: Vec<&AiWorkRow> = scoped.iter().filter(|w| w.is_played).collect();
    let fav_cnt = scoped.iter().filter(|w| w.is_favorite).count() as i64;
    let rated_works: Vec<&AiWorkRow> = scoped
        .iter()
        .filter(|w| w.personal_rating.is_some())
        .collect();
    let rewatch_cnt = scoped.iter().filter(|w| w.rewatch_worthy).count() as i64;
    let movies_cnt = scoped.iter().filter(|w| w.media_type == "movie").count() as i64;
    let tv_cnt = scoped.iter().filter(|w| w.media_type == "tv").count() as i64;

    let basis_filtered: Vec<&AiWorkRow> = scoped
        .iter()
        .filter(|w| w.is_played || w.is_favorite || w.personal_rating.is_some())
        .collect();
    let (basis, basis_label): (Vec<&AiWorkRow>, &str) = if basis_filtered.len() >= 5 {
        (basis_filtered, "已看/收藏/评分记录")
    } else {
        (scoped.iter().collect(), "当前片库藏片结构")
    };

    let mut genre_counts: HashMap<String, i64> = HashMap::new();
    let mut country_counts: HashMap<String, i64> = HashMap::new();
    let mut decade_counts: HashMap<String, i64> = HashMap::new();
    let mut tag_counts: HashMap<String, i64> = HashMap::new();
    let mut rating_dist: HashMap<i32, i64> = HashMap::new();

    for w in basis {
        for g in json_str_list(&w.genres, 4) {
            *genre_counts.entry(g).or_insert(0) += 1;
        }
        for c in json_str_list(&w.origin_country, 2) {
            *country_counts.entry(c).or_insert(0) += 1;
        }
        if let Some(y) = w.year {
            let dec = format!("{}s", (y / 10) * 10);
            *decade_counts.entry(dec).or_insert(0) += 1;
        }
        for tg in json_str_list(&w.personal_tags, 8) {
            *tag_counts.entry(tg).or_insert(0) += 1;
        }
    }
    for w in &rated_works {
        if let Some(r) = w.personal_rating {
            *rating_dist.entry(r.round() as i32).or_insert(0) += 1;
        }
    }

    let top_n = |map: HashMap<String, i64>, n: usize| -> Vec<Value> {
        let mut items: Vec<(String, i64)> = map.into_iter().collect();
        items.sort_by(|a, b| b.1.cmp(&a.1));
        items
            .into_iter()
            .take(n)
            .map(|(k, v)| json!([k, v]))
            .collect()
    };

    let mut top_rated: Vec<&AiWorkRow> = rated_works
        .iter()
        .copied()
        .filter(|w| w.personal_rating.unwrap_or(0.0) >= 8.0)
        .collect();
    top_rated.sort_by(|a, b| {
        let ka = (a.personal_rating.unwrap_or(0.0), a.rewatch_worthy as u8);
        let kb = (b.personal_rating.unwrap_or(0.0), b.rewatch_worthy as u8);
        kb.partial_cmp(&ka).unwrap_or(std::cmp::Ordering::Equal)
    });

    let mut recent_played: Vec<&AiWorkRow> = played_works
        .iter()
        .copied()
        .filter(|w| w.last_played_at.is_some())
        .collect();
    recent_played.sort_by(|a, b| b.last_played_at.cmp(&a.last_played_at));

    let mut rating_entries: Vec<(i32, i64)> = rating_dist.into_iter().collect();
    rating_entries.sort_by(|a, b| b.0.cmp(&a.0));
    let rating_dist_map: serde_json::Map<String, Value> = rating_entries
        .into_iter()
        .map(|(k, v)| (k.to_string(), json!(v)))
        .collect();

    let counts = json!({
        "total_works": total_works,
        "owned": owned_cnt,
        "movies": movies_cnt,
        "series": tv_cnt,
        "played": played_works.len(),
        "favorites": fav_cnt,
        "rated": rated_works.len(),
        "rewatch_worthy": rewatch_cnt,
    });
    let stats_payload = json!({
        "space": space_label(space),
        "analysis_basis": basis_label,
        "counts": &counts,
        "top_genres": top_n(genre_counts, 10),
        "top_regions": top_n(country_counts, 8),
        "top_decades": top_n(decade_counts, 6),
        "top_personal_tags": top_n(tag_counts, 8),
        "personal_rating_distribution": Value::Object(rating_dist_map),
        "hall_of_fame_samples": top_rated.into_iter().take(15).map(|w| json!({
            "title": w.canonical_title,
            "year": w.year,
            "my_rating": w.personal_rating,
            "rewatch": w.rewatch_worthy,
            "review": truncate_chars(w.personal_note_text.trim(), 60),
        })).collect::<Vec<_>>(),
        "recent_watched": recent_played.into_iter().take(12).map(|w| json!({
            "title": w.canonical_title,
            "year": w.year,
            "category": w.primary_category,
        })).collect::<Vec<_>>(),
    });

    let sys_prompt = "你是 Virtual Library 的专业影迷数据分析师，请根据用户的个人观影账本数据，撰写一份生动、克制、有洞察力的中文「AI 观影画像报告」。\n\
        严格要求：\n\
        1. 一切结论必须基于提供的真实数据与片名，绝不编造用户没看过/没藏过的影片；\n\
        2. 如果已看/评分数据较少，请坦诚基于当前藏片结构分析并鼓励记录评分；\n\
        3. 严格输出 JSON：{\"persona_title\": \"4~12字专属称号\", \"summary\": \"80~160字整体口味画像\", \"taste_tags\": [\"4~6个关键词\"], \"highlights\": [{\"title\": \"标题\", \"detail\": \"洞察\"}], \"blind_spots\": [{\"direction\": \"方向\", \"reason\": \"理由\"}]}";

    let res = ai_providers::invoke_ai_json(
        &st.pool,
        &st.cfg,
        &provider,
        sys_prompt,
        &serde_json::to_string(&stats_payload).unwrap_or_default(),
        &[],
        2048,
        45,
    )
    .await?;

    let highlights: Vec<Value> = res
        .get("highlights")
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(|h| {
                    let title = h.get("title").and_then(Value::as_str).unwrap_or("").trim();
                    let detail = h.get("detail").and_then(Value::as_str).unwrap_or("").trim();
                    if title.is_empty() && detail.is_empty() {
                        return None;
                    }
                    Some(json!({
                        "title": truncate_chars(title, 32),
                        "detail": truncate_chars(detail, 180),
                    }))
                })
                .take(5)
                .collect()
        })
        .unwrap_or_default();
    let blind_spots: Vec<Value> = res
        .get("blind_spots")
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(|b| {
                    let dir = b.get("direction").and_then(Value::as_str).unwrap_or("").trim();
                    let reason = b.get("reason").and_then(Value::as_str).unwrap_or("").trim();
                    if dir.is_empty() && reason.is_empty() {
                        return None;
                    }
                    Some(json!({
                        "direction": truncate_chars(dir, 36),
                        "reason": truncate_chars(reason, 160),
                    }))
                })
                .take(4)
                .collect()
        })
        .unwrap_or_default();
    let taste_tags: Vec<String> = res
        .get("taste_tags")
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .take(8)
                .map(|s| truncate_chars(s, 16))
                .collect()
        })
        .unwrap_or_default();
    let persona_title = res
        .get("persona_title")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or("私藏影院策展人");
    let summary = res
        .get("summary")
        .and_then(Value::as_str)
        .map(str::trim)
        .unwrap_or("");

    Ok(Json(json!({
        "ok": true,
        "configured": true,
        "pending_connector": false,
        "space": space.as_str(),
        "adult_mode": space.adult_mode(),
        "total_works": total_works,
        "persona_title": truncate_chars(persona_title, 32),
        "summary": truncate_chars(summary, 400),
        "taste_tags": taste_tags,
        "highlights": highlights,
        "blind_spots": blind_spots,
        "basis_label": basis_label,
        "stats_snapshot": counts,
        "generated_at": Utc::now().to_rfc3339(),
        "model": provider.model,
        "provider_id": provider.provider_id,
        "vendor": provider.vendor,
    })))
}

fn resolve_picks_from_meta(res: &Value, idx_to_meta: &HashMap<usize, Value>, max_picks: usize) -> Vec<Value> {
    let mut picks = Vec::new();
    let mut seen_wids = std::collections::HashSet::new();
    if let Some(raw_picks) = res.get("picks").and_then(Value::as_array) {
        for p in raw_picks {
            let Some(idx) = p.get("idx").and_then(Value::as_u64).map(|v| v as usize) else {
                continue;
            };
            let Some(mut meta) = idx_to_meta.get(&idx).cloned() else {
                continue;
            };
            let wid_key = meta
                .get("work_id")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string();
            if wid_key.is_empty() || !seen_wids.insert(wid_key) {
                continue;
            }
            let tag = p.get("match_tag").and_then(Value::as_str).unwrap_or("").trim();
            let reason = p.get("reason").and_then(Value::as_str).unwrap_or("").trim();
            meta["match_tag"] = json!(truncate_chars(tag, 24));
            meta["reason"] = json!(truncate_chars(reason, 140));
            picks.push(meta);
            if picks.len() >= max_picks {
                break;
            }
        }
    }
    picks
}

fn extract_followups(res: &Value) -> Vec<String> {
    res.get("followups")
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .take(3)
                .map(|s| truncate_chars(s, 40))
                .collect()
        })
        .unwrap_or_default()
}

async fn ai_chat(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<AiChatReq>,
) -> VlResult<Response> {
    let auth = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let space = resolve_space_from_req(&headers, &body.adult_mode, true)?;
    enforce_space_access(&auth, space)?;

    let mut clean_msgs: Vec<(String, String)> = Vec::new();
    let start_idx = body.messages.len().saturating_sub(16);
    for m in &body.messages[start_idx..] {
        let role = if matches!(
            m.role.trim().to_ascii_lowercase().as_str(),
            "assistant" | "model"
        ) {
            "assistant"
        } else {
            "user"
        };
        let txt = truncate_chars(m.content.trim(), 1200);
        if !txt.is_empty() {
            clean_msgs.push((role.to_string(), txt));
        }
    }
    if clean_msgs.is_empty() || clean_msgs.last().map(|(r, _)| r.as_str()) != Some("user") {
        return Err(VlError::BadRequest("请输入想聊的内容（最后一条须为 user 消息）".into()));
    }

    let want_stream = body.stream
        || headers
            .get(axum::http::header::ACCEPT)
            .and_then(|v| v.to_str().ok())
            .map(|s| s.to_ascii_lowercase().contains("text/event-stream"))
            .unwrap_or(false);

    let provider = match resolve_provider_or_not_ready(
        &st,
        body.provider_id.as_deref(),
        false,
        Some(("picks", json!([]))),
    )
    .await
    {
        Ok(p) => p,
        Err(resp) => return Ok(resp.into_response()),
    };

    let is_av = matches!(space, SpaceScope::Av);
    let latest_user = clean_msgs.last().map(|(_, c)| c.clone()).unwrap_or_default();
    let prior_history: Vec<(String, String)> = clean_msgs[..clean_msgs.len() - 1].to_vec();
    let feedback_card = feedback::detect_feedback_intent(&latest_user, space);

    // 短事务拉取当前空间片库摘要与候选集
    let scoped = load_scoped_works(
        &st.pool,
        space,
        auth.user.is_kids.then_some(&auth.user.kids_policy),
    )
    .await?;
    let av_map = if is_av {
        let wids: Vec<Uuid> = scoped.iter().map(|w| w.work_id).collect();
        load_av_meta_map(&st.pool, &wids).await?
    } else {
        HashMap::new()
    };

    let mut loved: Vec<&AiWorkRow> = scoped
        .iter()
        .filter(|w| w.personal_rating.map(|r| r >= 8.0).unwrap_or(false) || w.rewatch_worthy || w.is_favorite)
        .collect();
    loved.sort_by(|a, b| {
        let ka = (
            a.personal_rating.unwrap_or(0.0),
            a.rewatch_worthy as u8,
            a.is_favorite as u8,
            a.rating.unwrap_or(0.0),
        );
        let kb = (
            b.personal_rating.unwrap_or(0.0),
            b.rewatch_worthy as u8,
            b.is_favorite as u8,
            b.rating.unwrap_or(0.0),
        );
        kb.partial_cmp(&ka).unwrap_or(std::cmp::Ordering::Equal)
    });

    let taste_summary: Vec<Value> = loved
        .into_iter()
        .take(18)
        .map(|w| {
            let am = av_map.get(&w.work_id);
            let mut item = json!({
                "title": w.canonical_title,
                "year": w.year,
                "category": if is_av {
                    am.filter(|m| !m.primary_av_category.is_empty())
                        .map(|m| m.primary_av_category.as_str())
                        .unwrap_or(&w.primary_category)
                } else {
                    &w.primary_category
                },
                "my_rating": w.personal_rating,
            });
            if let Some(m) = am {
                let code = display_av_code(Some(m));
                if !code.is_empty() {
                    item["code"] = json!(code);
                }
                let act = json_str_list(&m.actresses, 3);
                if !act.is_empty() {
                    item["actresses"] = json!(act);
                }
                let ser = if !m.series_name.trim().is_empty() {
                    m.series_name.trim()
                } else {
                    m.creator_group.trim()
                };
                if !ser.is_empty() {
                    item["series"] = json!(truncate_chars(ser, 40));
                }
            } else {
                item["genres"] = json!(json_str_list(&w.genres, 3));
            }
            item
        })
        .collect();

    let query_blob = clean_msgs
        .iter()
        .rev()
        .take(3)
        .map(|(_, c)| c.as_str())
        .collect::<Vec<_>>()
        .join(" ");
    let q_low = query_blob.to_lowercase();
    let tokens = extract_prompt_tokens(&query_blob);

    let mut pool: Vec<&AiWorkRow> = scoped.iter().collect();
    pool.sort_by(|a, b| {
        let sa = score_candidate(a, &q_low, &tokens, av_map.get(&a.work_id));
        let sb = score_candidate(b, &q_low, &tokens, av_map.get(&b.work_id));
        sb.partial_cmp(&sa).unwrap_or(std::cmp::Ordering::Equal)
    });

    let mut idx_to_meta = HashMap::new();
    let mut candidate_lines = Vec::new();
    for (i, w) in pool.into_iter().take(75).enumerate() {
        let idx = i + 1;
        let am = av_map.get(&w.work_id);
        candidate_lines.push(work_brief_line(idx, w, am, is_av));
        idx_to_meta.insert(idx, work_meta_card(space, w, am, is_av));
    }

    let owned_cnt = scoped
        .iter()
        .filter(|w| {
            if is_av {
                av_is_playable(w, av_map.get(&w.work_id))
            } else {
                w.asset_status == "owned"
            }
        })
        .count();
    let played_cnt = scoped.iter().filter(|w| w.is_played).count();

    let user_payload = serde_json::to_string(&json!({
        "user_message": latest_user,
        "space_stats": {
            "total": scoped.len(),
            "owned": owned_cnt,
            "played": played_cnt,
        },
        "user_taste_profile": taste_summary,
        "library_candidates": candidate_lines,
    }))
    .unwrap_or_default();

    // SSE 实时流式模式（对齐 Vela §2.2 & Web 打字机流式输出）
    if want_stream {
        let stream_sys_prompt = if is_av {
            "你是 Virtual Library 私人媒体资料库的 AV 独立空间智能对话与目录检索助手。\n\
             候选字段说明：code=番号，cat=分类，act=女优/主播，ser=系列/主播组，st=片商，tags=标签，zh=是否中文字幕，lib=是否可播，p=已看，f=收藏。\n\
             严格输出格式：\n\
             1. 先用简洁自然的简体中文直接输出正文回复（不要用 JSON 包裹正文，方便实时流式展示）；\n\
             2. 若用户要求新建片单、修改设置或反馈问题，简短说明已在下方生成可确认卡片；\n\
             3. 正文结束后另起一行输出分隔标记 <<<VL_META>>> ，紧跟一行合法 JSON：{\"picks\":[{\"idx\":1,\"match_tag\":\"亮点\",\"reason\":\"理由\"}],\"followups\":[\"追问1\",\"追问2\"],\"action\":null}。\n\
             4. picks 仅可引用 library_candidates 中存在的整数 idx（最多 6 部），闲聊可为空数组 []。若用户明确要求建片单或改设置，可填写 action：{\"target\":\"vl_server|vela_client\",\"op_type\":\"create_playlist|update_vl_setting|vela_client_settings\",\"title\":\"标题\",\"summary\":\"摘要\",\"payload\":{},\"client_ops\":[]}。".to_string()
        } else {
            format!(
                "你是 Virtual Library（个人虚拟影院）的私人影迷对话助手，当前服务于{}。\n\
                 严格输出格式：\n\
                 1. 先用自然有温度的简体中文直接输出正文回复（不要用 JSON 包裹正文，方便实时流式展示）；\n\
                 2. 若用户要求建片单/改设置或反馈 Bug/建议，简短告知已在下方生成可确认卡片；\n\
                 3. 正文结束后另起一行输出分隔标记 <<<VL_META>>> ，紧跟一行合法 JSON：{{\"picks\":[{{\"idx\":1,\"match_tag\":\"亮点\",\"reason\":\"理由\"}}],\"followups\":[\"追问1\",\"追问2\"],\"action\":null}}。\n\
                 4. picks 仅可引用 library_candidates 中存在的整数 idx（最多 6 部），纯聊影评可为空数组 []。若用户明确要求建片单或调整设置，可填写 action：{{\"target\":\"vl_server|vela_client\",\"op_type\":\"create_playlist|update_vl_setting|vela_client_settings\",\"title\":\"标题\",\"summary\":\"摘要\",\"payload\":{{\"name\":\"片单名\",\"pick_idxs\":[1,2]}},\"client_ops\":[]}}。",
                space_label(space)
            )
        };

        let (sse_tx, sse_rx) = mpsc::channel::<Event>(64);
        let pool_bg = st.pool.clone();
        let cfg_bg = st.cfg.clone();
        let provider_bg = provider.clone();
        let actor_bg = auth.user.username.clone();
        let latest_user_bg = latest_user.clone();
        let t0 = Instant::now();

        tokio::spawn(async move {
            const MARKER: &str = "<<<VL_META>>>";
            let (tok_tx, mut tok_rx) = mpsc::channel::<String>(64);
            let pool_u = pool_bg.clone();
            let cfg_u = cfg_bg.clone();
            let prov_u = provider_bg.clone();
            let sys_u = stream_sys_prompt.clone();
            let usr_u = user_payload.clone();
            let hist_u = prior_history.clone();

            let upstream_handle = tokio::spawn(async move {
                ai_providers::invoke_ai_stream_text(
                    &pool_u,
                    &cfg_u,
                    &prov_u,
                    &sys_u,
                    &usr_u,
                    &hist_u,
                    2048,
                    tok_tx,
                )
                .await
            });

            let mut pending = String::new();
            let mut in_meta = false;
            let mut meta_buf = String::new();

            while let Some(chunk) = tok_rx.recv().await {
                if in_meta {
                    meta_buf.push_str(&chunk);
                    continue;
                }
                pending.push_str(&chunk);
                if let Some(pos) = pending.find(MARKER) {
                    let before = pending[..pos].trim_end_matches('\n').to_string();
                    if !before.is_empty() {
                        let ev = Event::default()
                            .event("delta")
                            .data(json!({ "text": before }).to_string());
                        if sse_tx.send(ev).await.is_err() {
                            upstream_handle.abort();
                            return;
                        }
                    }
                    meta_buf.push_str(&pending[pos + MARKER.len()..]);
                    pending.clear();
                    in_meta = true;
                } else {
                    let keep = MARKER.len() - 1;
                    if pending.len() > keep {
                        let mut cut = pending.len() - keep;
                        while cut > 0 && !pending.is_char_boundary(cut) {
                            cut -= 1;
                        }
                        if cut > 0 {
                            let emit = pending[..cut].to_string();
                            pending.drain(..cut);
                            let ev = Event::default()
                                .event("delta")
                                .data(json!({ "text": emit }).to_string());
                            if sse_tx.send(ev).await.is_err() {
                                upstream_handle.abort();
                                return;
                            }
                        }
                    }
                }
            }

            if !in_meta && !pending.is_empty() {
                let ev = Event::default()
                    .event("delta")
                    .data(json!({ "text": pending }).to_string());
                let _ = sse_tx.send(ev).await;
            }

            match upstream_handle.await {
                Ok(Ok(_full)) => {
                    let meta_json = if !meta_buf.trim().is_empty() {
                        ai_providers::extract_json_object(&meta_buf).unwrap_or_else(|_| json!({}))
                    } else {
                        json!({})
                    };
                    let picks = resolve_picks_from_meta(&meta_json, &idx_to_meta, 6);
                    let followups = extract_followups(&meta_json);
                    if !picks.is_empty() {
                        let _ = sse_tx
                            .send(
                                Event::default()
                                    .event("picks")
                                    .data(json!({ "picks": picks }).to_string()),
                            )
                            .await;
                    }
                    let action_card = ai_actions::maybe_propose_chat_action(
                        &pool_bg,
                        &actor_bg,
                        space,
                        &latest_user_bg,
                        meta_json.get("action"),
                        &idx_to_meta,
                    )
                    .await;
                    if let Some(ref ac) = action_card {
                        let _ = sse_tx
                            .send(Event::default().event("action_card").data(ac.to_string()))
                            .await;
                    }
                    if let Some(ref fc) = feedback_card {
                        let _ = sse_tx
                            .send(Event::default().event("feedback_card").data(fc.to_string()))
                            .await;
                    }
                    let done_payload = json!({
                        "ok": true,
                        "provider_id": provider_bg.provider_id,
                        "vendor": provider_bg.vendor,
                        "model": provider_bg.model,
                        "space": space.as_str(),
                        "followups": followups,
                        "latency_ms": t0.elapsed().as_millis() as i64,
                    });
                    let _ = sse_tx
                        .send(Event::default().event("done").data(done_payload.to_string()))
                        .await;
                }
                Ok(Err(err)) => {
                    let _ = sse_tx
                        .send(
                            Event::default()
                                .event("error")
                                .data(json!({ "error": err.to_string(), "code": "upstream_error" }).to_string()),
                        )
                        .await;
                }
                Err(_) => {
                    let _ = sse_tx
                        .send(
                            Event::default()
                                .event("error")
                                .data(json!({ "error": "流式生成任务被中断", "code": "aborted" }).to_string()),
                        )
                        .await;
                }
            }
        });

        let event_stream = stream::unfold(sse_rx, |mut rx| async move {
            rx.recv().await.map(|ev| (Ok::<Event, Infallible>(ev), rx))
        });
        return Ok(Sse::new(event_stream)
            .keep_alive(KeepAlive::new().interval(Duration::from_secs(15)).text("ping"))
            .into_response());
    }

    // 经典非流式 JSON 模式（100% 向后兼容）
    let sys_prompt = if is_av {
        "你是 Virtual Library 私人媒体资料库的 AV 独立空间智能对话与目录检索助手。\n\
         候选字段说明：code=番号，cat=分类，act=女优/主播，ser=系列/主播组，st=片商，tags=标签，zh=是否中文字幕，lib=是否可播，p=已看，f=收藏。\n\
         严格要求：\n\
         1. 使用简洁自然的简体中文回答；\n\
         2. 推荐库内真实作品时从 library_candidates 引用整数 idx 放入 picks（最多 6 部），绝不编造；\n\
         3. 闲聊或库外话题 picks 可为空数组 []；\n\
         4. 给出 2~3 条简短追问建议 followups；\n\
         5. 严格输出 JSON：{\"reply\": \"中文回复\", \"picks\": [{\"idx\": 1, \"match_tag\": \"亮点\", \"reason\": \"理由\"}], \"followups\": [\"追问1\", \"追问2\"]}".to_string()
    } else {
        format!(
            "你是 Virtual Library（个人虚拟影院）的私人影迷对话助手，当前服务于{}。\n\
             严格要求：\n\
             1. 使用自然有温度的简体中文回答；\n\
             2. 推荐库内真实影片时从 library_candidates 引用整数 idx 放入 picks（最多 6 部），绝不编造；\n\
             3. 纯聊影评或库外电影 picks 可为空数组 []；\n\
             4. 给出 2~3 条简短追问建议 followups；\n\
             5. 严格输出 JSON：{{\"reply\": \"中文回复\", \"picks\": [{{\"idx\": 1, \"match_tag\": \"亮点\", \"reason\": \"理由\"}}], \"followups\": [\"追问1\", \"追问2\"]}}",
            space_label(space)
        )
    };

    let res = ai_providers::invoke_ai_json(
        &st.pool,
        &st.cfg,
        &provider,
        &sys_prompt,
        &user_payload,
        &prior_history,
        2048,
        45,
    )
    .await?;

    let picks = resolve_picks_from_meta(&res, &idx_to_meta, 6);
    let followups = extract_followups(&res);
    let action_card = ai_actions::maybe_propose_chat_action(
        &st.pool,
        &auth.user.username,
        space,
        &latest_user,
        res.get("action"),
        &idx_to_meta,
    )
    .await;

    let reply = res
        .get("reply")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or("我收到啦，可以再说说你更偏好的风格、分类或关键词吗？");

    Ok(Json(json!({
        "ok": true,
        "configured": true,
        "pending_connector": false,
        "space": space.as_str(),
        "adult_mode": space.adult_mode(),
        "reply": reply,
        "picks": picks,
        "followups": followups,
        "action_card": action_card,
        "feedback_card": feedback_card,
        "model": provider.model,
        "provider_id": provider.provider_id,
        "vendor": provider.vendor,
    }))
    .into_response())
}

/// P2A 批量字幕翻译接口（对齐 Vela §2.2：严格 1:1 保持 index 对齐，支持多 Provider 与自动分批）。
async fn ai_translate_subtitles(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<AiTranslateSubtitlesReq>,
) -> VlResult<Json<Value>> {
    let _auth = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    if body.items.is_empty() {
        return Err(VlError::BadRequest("字幕 items 不能为空".into()));
    }
    if body.items.len() > 400 {
        return Err(VlError::BadRequest("单次字幕翻译上限为 400 条，请分批请求".into()));
    }
    let provider = match resolve_provider_or_not_ready(
        &st,
        body.provider_id.as_deref(),
        true,
        Some(("items", json!([]))),
    )
    .await
    {
        Ok(p) => p,
        Err(resp) => return Ok(resp),
    };

    let target_lang = body.target_lang.trim();
    let target_lang = if target_lang.is_empty() { "zh-CN" } else { target_lang };
    let src_hint = body.source_lang.as_deref().unwrap_or("自动识别").trim();
    let ctx_title = body.context_title.as_deref().unwrap_or("").trim();

    let sys_prompt = format!(
        "你是专业的影视字幕翻译专家。请将输入字幕精准、自然、口语化地翻译为目标语言（{target_lang}），源语言参考：{src_hint}。\n\
         严格要求：\n\
         1. 必须严格保持每一条的整数 index 与原数组 1:1 一致，禁止合并、拆分或遗漏行；\n\
         2. 保留必要的换行与语气，不添加额外注释；\n\
         3. 严格输出 JSON：{{\"items\":[{{\"index\":1,\"text\":\"译文\"}}]}}"
    );

    let mut translated_map: HashMap<i64, String> = HashMap::with_capacity(body.items.len());
    for chunk in body.items.chunks(35) {
        let batch_items: Vec<Value> = chunk
            .iter()
            .map(|it| json!({ "index": it.index, "text": truncate_chars(&it.text, 500) }))
            .collect();
        let user_payload = serde_json::to_string(&json!({
            "context_title": truncate_chars(ctx_title, 80),
            "target_lang": target_lang,
            "items": batch_items,
        }))
        .unwrap_or_default();

        let res = ai_providers::invoke_ai_json(
            &st.pool,
            &st.cfg,
            &provider,
            &sys_prompt,
            &user_payload,
            &[],
            4096,
            60,
        )
        .await?;

        let arr_opt = res
            .get("items")
            .and_then(Value::as_array)
            .or_else(|| res.as_array());
        if let Some(arr) = arr_opt {
            for item in arr {
                if let (Some(idx), Some(txt)) = (
                    item.get("index").and_then(Value::as_i64),
                    item.get("text").and_then(Value::as_str),
                ) {
                    let clean = txt.trim();
                    if !clean.is_empty() {
                        translated_map.insert(idx, clean.to_string());
                    }
                }
            }
        }
    }

    let mut translated_count = 0usize;
    let out_items: Vec<Value> = body
        .items
        .iter()
        .map(|orig| {
            if let Some(t) = translated_map.get(&orig.index) {
                translated_count += 1;
                json!({ "index": orig.index, "text": t })
            } else {
                json!({ "index": orig.index, "text": orig.text })
            }
        })
        .collect();

    Ok(Json(json!({
        "ok": true,
        "provider_id": provider.provider_id,
        "vendor": provider.vendor,
        "model": provider.model,
        "target_lang": target_lang,
        "translated_count": translated_count,
        "total_count": out_items.len(),
        "items": out_items,
    })))
}

async fn ai_suggest_work_metadata(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(work_id): Path<String>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let wid = parse_uuid(&work_id, "work_id")?;

    let w_opt: Option<AiSuggestWorkRow> = sqlx::query_as(
        "SELECT work_id, COALESCE(media_type, 'movie') AS media_type, \
         COALESCE(canonical_title, '') AS canonical_title, \
         COALESCE(original_title, '') AS original_title, \
         year, COALESCE(overview, '') AS overview, \
         COALESCE(genres, '[]'::jsonb) AS genres, \
         COALESCE(origin_country, '[]'::jsonb) AS origin_country, \
         COALESCE(primary_category, '') AS primary_category, \
         COALESCE(classification_state, 'normal') AS classification_state, \
         COALESCE(review_status, 'confirmed') AS review_status, \
         COALESCE(tmdb_id, '') AS tmdb_id, \
         COALESCE(imdb_id, '') AS imdb_id, \
         COALESCE(meta_json, '{}'::jsonb) AS meta_json \
         FROM works WHERE work_id = $1 AND merged_into_work_id IS NULL",
    )
    .bind(wid)
    .fetch_optional(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询作品失败: {e}")))?;

    let Some(w) = w_opt else {
        return Err(VlError::NotFound("work not found".into()));
    };
    // 红线 1 / C29：硬拦截 AV 域作品（403）
    if w.classification_state.eq_ignore_ascii_case("av")
        || w.primary_category.eq_ignore_ascii_case("AV")
    {
        return Err(VlError::Forbidden(
            "元数据草稿建议仅限常规或午夜影视空间，禁止接入 AV 域".into(),
        ));
    }

    let provider = match resolve_provider_or_not_ready(
        &st,
        None,
        false,
        Some(("work_id", json!(wid.to_string()))),
    )
    .await
    {
        Ok(p) => p,
        Err(resp) => return Ok(resp),
    };

    let file_rows: Vec<(String,)> = sqlx::query_as(
        "SELECT COALESCE(file_name, '') FROM resource_versions WHERE work_id = $1 LIMIT 4",
    )
    .bind(wid)
    .fetch_all(&st.pool)
    .await
    .unwrap_or_default();

    let mut file_hints = Vec::new();
    for (p,) in file_rows {
        let base = p.replace('\\', "/");
        if let Some(bn) = base.rsplit('/').next().map(str::trim) {
            if !bn.is_empty() {
                let clipped = truncate_chars(bn, 120);
                if !file_hints.contains(&clipped) {
                    file_hints.push(clipped);
                }
            }
        }
    }

    let work_payload = json!({
        "media_type": w.media_type,
        "canonical_title": w.canonical_title,
        "original_title": w.original_title,
        "year": w.year,
        "primary_category": w.primary_category,
        "classification_state": w.classification_state,
        "review_status": w.review_status,
        "tmdb_id": w.tmdb_id,
        "imdb_id": w.imdb_id,
        "genres": json_str_list(&w.genres, 6),
        "origin_country": json_str_list(&w.origin_country, 5),
        "overview": truncate_chars(&w.overview, 240),
        "file_name_hints": file_hints,
        "runtime_ticks": w.meta_json.get("runtime_ticks").cloned().unwrap_or(Value::Null),
    });

    let sys_prompt = format!(
        "你是影视资料库元数据编目专家。请根据作品当前的混乱标题、原名、年份、文件名线索与已有简介，\
         推理并给出规范化编目建议，供管理员人工确认后再保存。\n\
         严格要求：\n\
         1. 不要编造 TMDB ID 数字，只需给出精准的 tmdb_search_query；\n\
         2. suggested_category 必须严格从以下列表中选择：{}；\n\
         3. suggested_space 只能是 'regular' 或 'midnight'；media_type 只能是 'movie' 或 'tv'；\n\
         4. 严格输出 JSON：{{\"media_type\": \"movie|tv\", \"canonical_title\": \"规范中文片名\", \"original_title\": \"原名\", \"year\": 2024, \"tmdb_search_query\": \"TMDB检索词\", \"suggested_category\": \"合法大类\", \"suggested_space\": \"regular|midnight\", \"overview\": \"80~160字简介\", \"confidence\": \"high|medium|low\", \"reasoning\": \"判断依据\"}}",
        VALID_FILM_CATEGORIES.join("、")
    );

    let res = ai_providers::invoke_ai_json(
        &st.pool,
        &st.cfg,
        &provider,
        &sys_prompt,
        &serde_json::to_string(&work_payload).unwrap_or_default(),
        &[],
        1024,
        35,
    )
    .await?;

    let mt_raw = res
        .get("media_type")
        .and_then(Value::as_str)
        .unwrap_or(&w.media_type)
        .trim()
        .to_ascii_lowercase();
    let mt = if matches!(mt_raw.as_str(), "movie" | "tv") {
        mt_raw
    } else if matches!(w.media_type.as_str(), "movie" | "tv") {
        w.media_type.clone()
    } else {
        "movie".to_string()
    };

    let cat_raw = res
        .get("suggested_category")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    let cat = if VALID_FILM_CATEGORIES.contains(&cat_raw) {
        cat_raw
    } else if VALID_FILM_CATEGORIES.contains(&w.primary_category.as_str()) {
        w.primary_category.as_str()
    } else {
        "其他电影"
    };

    let sp_raw = res
        .get("suggested_space")
        .and_then(Value::as_str)
        .unwrap_or("regular")
        .trim()
        .to_ascii_lowercase();
    let sp = if matches!(sp_raw.as_str(), "regular" | "midnight") {
        sp_raw
    } else if cat == "午夜剧场" {
        "midnight".to_string()
    } else {
        "regular".to_string()
    };

    let conf_raw = res
        .get("confidence")
        .and_then(Value::as_str)
        .unwrap_or("medium")
        .trim()
        .to_ascii_lowercase();
    let conf = if matches!(conf_raw.as_str(), "high" | "medium" | "low") {
        conf_raw
    } else {
        "medium".to_string()
    };

    let year_val = res
        .get("year")
        .and_then(Value::as_i64)
        .filter(|&y| (1895..=2100).contains(&y));

    let suggested_title = res
        .get("canonical_title")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or(&w.canonical_title);
    let orig_title = res
        .get("original_title")
        .and_then(Value::as_str)
        .map(str::trim)
        .unwrap_or(&w.original_title);
    let tmdb_q = res
        .get("tmdb_search_query")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or(suggested_title);

    Ok(Json(json!({
        "ok": true,
        "configured": true,
        "pending_connector": false,
        "work_id": w.work_id.to_string(),
        "title": w.canonical_title,
        "draft_only": true,
        "suggestion": {
            "media_type": mt,
            "canonical_title": truncate_chars(suggested_title, 120),
            "original_title": truncate_chars(orig_title, 120),
            "year": year_val,
            "tmdb_search_query": truncate_chars(tmdb_q, 100),
            "suggested_category": cat,
            "suggested_space": sp,
            "overview": truncate_chars(res.get("overview").and_then(Value::as_str).unwrap_or("").trim(), 400),
            "confidence": conf,
            "reasoning": truncate_chars(res.get("reasoning").and_then(Value::as_str).unwrap_or("").trim(), 220),
        },
        "model": provider.model,
        "provider_id": provider.provider_id,
        "vendor": provider.vendor,
    })))
}
