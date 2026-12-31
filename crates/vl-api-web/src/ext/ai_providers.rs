//! P2A AI 2.0 多 Provider 管理网关、统一推理驱动与 ChatGPT 设备码 OAuth（Fernet 保险箱托管）。
//!
//! 对齐 `vl-vela-interaction-v2.md` §2（App Store 双轨合规）：
//! - 全部 API Key / OAuth Token 仅保存在 NAS Postgres（`vl-core::vault` Fernet 加密）；
//! - `GET /api/v1/ai/providers/public` 严格零密钥输出，供 Web 与 Vela 客户端动态拉取并一键切模型；
//! - 启动自动幂等建表并将存量 `app_state.gemini_settings` 映射为 `gemini-default`，100% 向下兼容。

use std::net::SocketAddr;
use std::sync::LazyLock;
use std::time::{Duration, Instant};

use axum::extract::{ConnectInfo, Extension, Path, State};
use axum::http::HeaderMap;
use axum::routing::{get, patch, post};
use axum::{Json, Router};
use chrono::{DateTime, Utc};
use dashmap::DashMap;
use futures_util::StreamExt;
use reqwest::redirect::Policy;
use reqwest::Client;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sqlx::{FromRow, PgPool};
use tokio::sync::mpsc;
use tracing::{info, warn};
use uuid::Uuid;
use vl_core::security::validate_upstream_url;
use vl_core::vault::{decrypt_value, encrypt_value};
use vl_core::{AppConfig, VlError, VlResult};
use vl_db::repo::app_state::get_state;

use crate::WebState;

use super::common::{require_admin, require_auth};

const DEFAULT_GEMINI_BASE: &str = "https://generativelanguage.googleapis.com";
const DEFAULT_GEMINI_MODEL: &str = "gemini-2.5-flash";
const DEFAULT_OPENAI_BASE: &str = "https://api.openai.com/v1";
const DEFAULT_OPENAI_MODEL: &str = "gpt-4o-mini";
const DEFAULT_DEEPSEEK_BASE: &str = "https://api.deepseek.com/v1";
const DEFAULT_DEEPSEEK_MODEL: &str = "deepseek-chat";
const DEFAULT_CLAUDE_BASE: &str = "https://api.anthropic.com";
const DEFAULT_CLAUDE_MODEL: &str = "claude-3-5-haiku-latest";
const DEFAULT_CHATGPT_OAUTH_BASE: &str = "https://chatgpt.com/backend-api/codex";
const DEFAULT_CHATGPT_OAUTH_MODEL: &str = "gpt-5.1-codex";
const DEFAULT_CHATGPT_CLIENT_ID: &str = "app_EMoamEEZ73f0CkXaXp7hrann";
const OPENAI_AUTH_BASE: &str = "https://auth.openai.com";
const CHATGPT_DEVICE_VERIFY_URL: &str = "https://auth.openai.com/codex/device";

const VALID_VENDORS: &[&str] = &[
    "gemini",
    "openai",
    "deepseek",
    "claude",
    "openai_compat",
    "chatgpt_oauth",
];

#[derive(Debug, Clone)]
struct ChatGptDeviceSession {
    device_auth_id: String,
    user_code: String,
    interval_secs: u64,
    label: String,
    model: String,
    created_at: Instant,
    expires_in: u64,
}

static CHATGPT_OAUTH_SESSIONS: LazyLock<DashMap<String, ChatGptDeviceSession>> =
    LazyLock::new(DashMap::new);

#[derive(Debug, Clone, FromRow)]
pub struct AiProviderRow {
    pub provider_id: String,
    pub vendor: String,
    pub label: String,
    pub base_url: String,
    pub model: String,
    pub secret_enc: String,
    pub extra_json: Value,
    pub is_default: bool,
    pub enabled: bool,
    pub supports_chat: bool,
    pub supports_translate: bool,
    pub status: String,
    pub last_tested_at: Option<DateTime<Utc>>,
    pub last_error: String,
    pub last_latency_ms: Option<i32>,
    pub updated_at: DateTime<Utc>,
}

#[derive(Debug, Clone)]
pub struct ResolvedAiProvider {
    pub provider_id: String,
    pub vendor: String,
    pub label: String,
    pub base_url: String,
    pub model: String,
    pub secret_plain: String,
    pub extra_json: Value,
    pub supports_chat: bool,
    pub supports_translate: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
struct ChatGptOAuthBundle {
    access_token: String,
    #[serde(default)]
    refresh_token: String,
    #[serde(default)]
    expires_at_ms: i64,
    #[serde(default)]
    account_id: String,
}

pub fn router() -> Router<WebState> {
    Router::new()
        .route("/api/v1/ai/providers/public", get(list_public_providers))
        .route(
            "/api/v1/ai/providers",
            get(list_admin_providers).post(create_provider),
        )
        .route(
            "/api/v1/ai/providers/:provider_id",
            patch(update_provider).delete(delete_provider),
        )
        .route("/api/v1/ai/providers/:provider_id/test", post(test_provider))
        .route(
            "/api/v1/ai/providers/:provider_id/default",
            post(set_default_provider),
        )
        .route("/api/v1/ai/oauth/chatgpt/start", post(chatgpt_oauth_start))
        .route("/api/v1/ai/oauth/chatgpt/poll", post(chatgpt_oauth_poll))
}

/// 启动幂等建表与存量 Gemini 配置平滑迁移（绝不删除旧 `app_state.gemini_settings`）。
pub async fn run_p2a_ai_providers_migration(pool: &PgPool, cfg: &AppConfig) {
    let ddl = "CREATE TABLE IF NOT EXISTS ai_providers (
        provider_id TEXT PRIMARY KEY,
        vendor TEXT NOT NULL,
        label TEXT NOT NULL,
        base_url TEXT NOT NULL DEFAULT '',
        model TEXT NOT NULL DEFAULT '',
        secret_enc TEXT NOT NULL DEFAULT '',
        extra_json JSONB NOT NULL DEFAULT '{}'::jsonb,
        is_default BOOLEAN NOT NULL DEFAULT FALSE,
        enabled BOOLEAN NOT NULL DEFAULT TRUE,
        supports_chat BOOLEAN NOT NULL DEFAULT TRUE,
        supports_translate BOOLEAN NOT NULL DEFAULT TRUE,
        status TEXT NOT NULL DEFAULT 'ready',
        last_tested_at TIMESTAMPTZ,
        last_error TEXT NOT NULL DEFAULT '',
        last_latency_ms INTEGER,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )";
    if let Err(e) = sqlx::query(ddl).execute(pool).await {
        warn!("P2A 创建 ai_providers 表失败：{e}");
        return;
    }

    // 同步存量 gemini_settings / VL_GEMINI_API_KEY 为 gemini-default（如尚未建立）
    let existing: Option<(String,)> =
        sqlx::query_as("SELECT provider_id FROM ai_providers WHERE provider_id = 'gemini-default'")
            .fetch_optional(pool)
            .await
            .unwrap_or(None);
    if existing.is_none() {
        let raw = get_state(pool, "gemini_settings")
            .await
            .ok()
            .flatten()
            .unwrap_or_else(|| json!({}));
        let stored_raw = raw
            .get("api_key")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        let stored_key = decrypt_value(Some(&cfg.secret_dir), stored_raw);
        let env_key = std::env::var("VL_GEMINI_API_KEY")
            .unwrap_or_default()
            .trim()
            .to_string();
        let eff_key = if !stored_key.is_empty() {
            stored_key
        } else {
            env_key
        };
        if !eff_key.is_empty() {
            let enc = encrypt_value(Some(&cfg.secret_dir), &eff_key)
                .unwrap_or_else(|_| stored_raw.to_string());
            let base_url = raw
                .get("base_url")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .unwrap_or(DEFAULT_GEMINI_BASE);
            let model = raw
                .get("model")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .unwrap_or(DEFAULT_GEMINI_MODEL);
            let enabled = raw.get("enabled").and_then(Value::as_bool).unwrap_or(true);
            let (any_default,): (i64,) =
                sqlx::query_as("SELECT count(*)::bigint FROM ai_providers WHERE is_default = TRUE")
                    .fetch_one(pool)
                    .await
                    .unwrap_or((0,));
            let res = sqlx::query(
                "INSERT INTO ai_providers \
                 (provider_id, vendor, label, base_url, model, secret_enc, is_default, enabled, status) \
                 VALUES ('gemini-default', 'gemini', 'Gemini（默认）', $1, $2, $3, $4, $5, 'ready') \
                 ON CONFLICT (provider_id) DO NOTHING",
            )
            .bind(base_url)
            .bind(model)
            .bind(enc)
            .bind(any_default == 0)
            .bind(enabled)
            .execute(pool)
            .await;
            if res.is_ok() {
                info!("P2A 已平滑同步存量 Gemini 配置为 ai_providers[gemini-default]");
            }
        }
    }
}

/// 供 `ai_save_config`（旧 Gemini 配置接口）双写同步到 `ai_providers[gemini-default]`。
pub async fn sync_legacy_gemini_to_provider(
    pool: &PgPool,
    cfg: &AppConfig,
    api_key_plain: &str,
    base_url: &str,
    model: &str,
    enabled: bool,
) {
    let eff_base = if base_url.trim().is_empty() {
        DEFAULT_GEMINI_BASE
    } else {
        base_url.trim()
    };
    let eff_model = if model.trim().is_empty() {
        DEFAULT_GEMINI_MODEL
    } else {
        model.trim()
    };
    if api_key_plain.trim().is_empty() {
        let _ = sqlx::query(
            "UPDATE ai_providers SET enabled = FALSE, status = 'disabled', updated_at = NOW() \
             WHERE provider_id = 'gemini-default'",
        )
        .execute(pool)
        .await;
        return;
    }
    let enc = encrypt_value(Some(&cfg.secret_dir), api_key_plain.trim()).unwrap_or_default();
    let (any_default,): (i64,) = sqlx::query_as(
        "SELECT count(*)::bigint FROM ai_providers WHERE is_default = TRUE AND provider_id <> 'gemini-default'",
    )
    .fetch_one(pool)
    .await
    .unwrap_or((0,));
    let _ = sqlx::query(
        "INSERT INTO ai_providers \
         (provider_id, vendor, label, base_url, model, secret_enc, is_default, enabled, status, updated_at) \
         VALUES ('gemini-default', 'gemini', 'Gemini（默认）', $1, $2, $3, $4, $5, 'ready', NOW()) \
         ON CONFLICT (provider_id) DO UPDATE SET \
           base_url = EXCLUDED.base_url, \
           model = EXCLUDED.model, \
           secret_enc = EXCLUDED.secret_enc, \
           enabled = EXCLUDED.enabled, \
           status = CASE WHEN EXCLUDED.enabled THEN 'ready' ELSE 'disabled' END, \
           updated_at = NOW()",
    )
    .bind(eff_base)
    .bind(eff_model)
    .bind(enc)
    .bind(any_default == 0)
    .bind(enabled)
    .execute(pool)
    .await;
}

/// 检查是否存在任意可用 AI Provider（供看板 `gemini.ready` 侧栏入口显示判断）。
pub async fn any_ai_provider_ready(pool: &PgPool) -> bool {
    let row: Result<(i64,), _> = sqlx::query_as(
        "SELECT count(*)::bigint FROM ai_providers \
         WHERE enabled = TRUE AND status IN ('ready', 'rate_limited') AND COALESCE(secret_enc, '') <> ''",
    )
    .fetch_one(pool)
    .await;
    matches!(row, Ok((n,)) if n > 0)
}

fn default_base_for_vendor(vendor: &str) -> &'static str {
    match vendor {
        "gemini" => DEFAULT_GEMINI_BASE,
        "openai" => DEFAULT_OPENAI_BASE,
        "deepseek" => DEFAULT_DEEPSEEK_BASE,
        "claude" => DEFAULT_CLAUDE_BASE,
        "chatgpt_oauth" => DEFAULT_CHATGPT_OAUTH_BASE,
        _ => "",
    }
}

fn default_model_for_vendor(vendor: &str) -> &'static str {
    match vendor {
        "gemini" => DEFAULT_GEMINI_MODEL,
        "openai" => DEFAULT_OPENAI_MODEL,
        "deepseek" => DEFAULT_DEEPSEEK_MODEL,
        "claude" => DEFAULT_CLAUDE_MODEL,
        "chatgpt_oauth" => DEFAULT_CHATGPT_OAUTH_MODEL,
        _ => "gpt-4o-mini",
    }
}

/// 公开视图序列化（严格零密钥、零内网 URL 泄露，1:1 对齐 Vela §2.2）。
pub fn provider_public_json(row: &AiProviderRow) -> Value {
    let eff_status = if !row.enabled {
        "disabled"
    } else if row.secret_enc.trim().is_empty() {
        "expired"
    } else if matches!(
        row.status.as_str(),
        "ready" | "expired" | "rate_limited" | "disabled"
    ) {
        row.status.as_str()
    } else {
        "ready"
    };
    json!({
        "id": row.provider_id,
        "label": row.label,
        "vendor": row.vendor,
        "model": row.model,
        "is_default": row.is_default,
        "supports_chat": row.supports_chat,
        "supports_translate": row.supports_translate,
        "status": eff_status,
    })
}

/// 管理员视图序列化（含脱敏状态与 base_url，依然绝不返回明文 secret）。
fn provider_admin_json(row: &AiProviderRow) -> Value {
    let mut v = provider_public_json(row);
    if let Some(obj) = v.as_object_mut() {
        obj.insert("base_url".into(), json!(row.base_url));
        obj.insert("enabled".into(), json!(row.enabled));
        obj.insert("has_secret".into(), json!(!row.secret_enc.trim().is_empty()));
        obj.insert(
            "last_tested_at".into(),
            json!(row.last_tested_at.map(|d| d.to_rfc3339()).unwrap_or_default()),
        );
        obj.insert("last_error".into(), json!(row.last_error));
        obj.insert("last_latency_ms".into(), json!(row.last_latency_ms));
        obj.insert("updated_at".into(), json!(row.updated_at.to_rfc3339()));
    }
    v
}

// =============================================================================
// HTTP 路由：公开清单 / Admin CRUD / 测试 / ChatGPT 设备码 OAuth
// =============================================================================

/// `GET /api/v1/ai/providers/public` — Vela & Web 共享只读模型清单（绝不返回任何密钥）。
async fn list_public_providers(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
) -> VlResult<Json<Value>> {
    let _auth = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let rows: Vec<AiProviderRow> = sqlx::query_as(
        "SELECT provider_id, vendor, label, base_url, model, secret_enc, extra_json, \
                is_default, enabled, supports_chat, supports_translate, status, \
                last_tested_at, last_error, last_latency_ms, updated_at \
         FROM ai_providers \
         WHERE enabled = TRUE AND COALESCE(secret_enc, '') <> '' \
         ORDER BY is_default DESC, created_at ASC",
    )
    .fetch_all(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("读取 AI 服务商清单失败: {e}")))?;

    let items: Vec<Value> = rows.iter().map(provider_public_json).collect();
    let default_id = rows
        .iter()
        .find(|r| r.is_default)
        .or_else(|| rows.first())
        .map(|r| r.provider_id.clone())
        .unwrap_or_default();

    Ok(Json(json!({
        "ok": true,
        "default_provider_id": default_id,
        "providers": items,
    })))
}

async fn list_admin_providers(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let rows: Vec<AiProviderRow> = sqlx::query_as(
        "SELECT provider_id, vendor, label, base_url, model, secret_enc, extra_json, \
                is_default, enabled, supports_chat, supports_translate, status, \
                last_tested_at, last_error, last_latency_ms, updated_at \
         FROM ai_providers \
         ORDER BY is_default DESC, created_at ASC",
    )
    .fetch_all(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("读取 AI 服务商管理列表失败: {e}")))?;
    let items: Vec<Value> = rows.iter().map(provider_admin_json).collect();
    Ok(Json(json!({
        "ok": true,
        "providers": items,
        "vendors": [
            { "id": "gemini", "label": "Google Gemini", "default_base_url": DEFAULT_GEMINI_BASE, "default_model": DEFAULT_GEMINI_MODEL },
            { "id": "openai", "label": "OpenAI 官方 API", "default_base_url": DEFAULT_OPENAI_BASE, "default_model": DEFAULT_OPENAI_MODEL },
            { "id": "deepseek", "label": "DeepSeek", "default_base_url": DEFAULT_DEEPSEEK_BASE, "default_model": DEFAULT_DEEPSEEK_MODEL },
            { "id": "claude", "label": "Anthropic Claude", "default_base_url": DEFAULT_CLAUDE_BASE, "default_model": DEFAULT_CLAUDE_MODEL },
            { "id": "openai_compat", "label": "OpenAI 兼容端点（OneAPI / Ollama / 中转）", "default_base_url": "", "default_model": "gpt-4o-mini" },
            { "id": "chatgpt_oauth", "label": "ChatGPT 设备码授权（实验项）", "default_base_url": DEFAULT_CHATGPT_OAUTH_BASE, "default_model": DEFAULT_CHATGPT_OAUTH_MODEL },
        ]
    })))
}

#[derive(Debug, Deserialize)]
struct CreateProviderReq {
    vendor: String,
    label: String,
    base_url: Option<String>,
    model: Option<String>,
    api_key: Option<String>,
    #[serde(default)]
    is_default: bool,
    #[serde(default = "default_true")]
    enabled: bool,
    #[serde(default = "default_true")]
    supports_chat: bool,
    #[serde(default = "default_true")]
    supports_translate: bool,
}

fn default_true() -> bool {
    true
}

async fn create_provider(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<CreateProviderReq>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;

    let vendor = body.vendor.trim().to_ascii_lowercase();
    if !VALID_VENDORS.contains(&vendor.as_str()) {
        return Err(VlError::BadRequest(format!("不支持的 AI 服务商类型: {vendor}")));
    }
    let label = body.label.trim();
    if label.is_empty() || label.chars().count() > 64 {
        return Err(VlError::BadRequest("显示名称长度须在 1~64 字符之间".into()));
    }
    let base_url = body
        .base_url
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| default_base_for_vendor(&vendor))
        .trim_end_matches('/')
        .to_string();
    if !base_url.is_empty() {
        validate_upstream_url(&base_url).map_err(VlError::BadRequest)?;
    } else if vendor == "openai_compat" {
        return Err(VlError::BadRequest("OpenAI 兼容端点必须填写 Base URL".into()));
    }
    let model = body
        .model
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| default_model_for_vendor(&vendor))
        .to_string();
    let raw_key = body.api_key.as_deref().unwrap_or("").trim();
    if raw_key.is_empty() && vendor != "chatgpt_oauth" {
        return Err(VlError::BadRequest("请填写 API Key".into()));
    }
    let secret_enc = if raw_key.is_empty() {
        String::new()
    } else {
        encrypt_value(Some(&st.cfg.secret_dir), raw_key)
            .map_err(|e| VlError::Internal(format!("加密 API Key 失败: {e}")))?
    };

    let pid = format!("ai_{}", &Uuid::new_v4().simple().to_string()[..10]);
    let (existing_cnt,): (i64,) = sqlx::query_as("SELECT count(*)::bigint FROM ai_providers")
        .fetch_one(&st.pool)
        .await
        .unwrap_or((0,));
    let eff_default = body.is_default || existing_cnt == 0;
    if eff_default {
        let _ = sqlx::query("UPDATE ai_providers SET is_default = FALSE")
            .execute(&st.pool)
            .await;
    }

    let status = if !body.enabled {
        "disabled"
    } else if secret_enc.is_empty() {
        "expired"
    } else {
        "ready"
    };
    let row: AiProviderRow = sqlx::query_as(
        "INSERT INTO ai_providers \
         (provider_id, vendor, label, base_url, model, secret_enc, is_default, enabled, \
          supports_chat, supports_translate, status) \
         VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11) \
         RETURNING provider_id, vendor, label, base_url, model, secret_enc, extra_json, \
                   is_default, enabled, supports_chat, supports_translate, status, \
                   last_tested_at, last_error, last_latency_ms, updated_at",
    )
    .bind(&pid)
    .bind(&vendor)
    .bind(label)
    .bind(&base_url)
    .bind(&model)
    .bind(&secret_enc)
    .bind(eff_default)
    .bind(body.enabled)
    .bind(body.supports_chat)
    .bind(body.supports_translate)
    .bind(status)
    .fetch_one(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("新增 AI 服务商失败: {e}")))?;

    st.cache.invalidate_all();
    Ok(Json(json!({ "ok": true, "provider": provider_admin_json(&row) })))
}

#[derive(Debug, Deserialize, Default)]
struct UpdateProviderReq {
    label: Option<String>,
    base_url: Option<String>,
    model: Option<String>,
    api_key: Option<String>,
    enabled: Option<bool>,
    is_default: Option<bool>,
    supports_chat: Option<bool>,
    supports_translate: Option<bool>,
}

async fn update_provider(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(provider_id): Path<String>,
    Json(body): Json<UpdateProviderReq>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;

    let cur: AiProviderRow = sqlx::query_as(
        "SELECT provider_id, vendor, label, base_url, model, secret_enc, extra_json, \
                is_default, enabled, supports_chat, supports_translate, status, \
                last_tested_at, last_error, last_latency_ms, updated_at \
         FROM ai_providers WHERE provider_id = $1",
    )
    .bind(provider_id.trim())
    .fetch_optional(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询 AI 服务商失败: {e}")))?
    .ok_or_else(|| VlError::NotFound("AI 服务商不存在".into()))?;

    let label = body
        .label
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or(&cur.label)
        .to_string();
    let base_url = match body.base_url.as_deref() {
        Some(b) => {
            let trimmed = b.trim().trim_end_matches('/');
            if !trimmed.is_empty() {
                validate_upstream_url(trimmed).map_err(VlError::BadRequest)?;
            }
            trimmed.to_string()
        }
        None => cur.base_url.clone(),
    };
    let model = body
        .model
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or(&cur.model)
        .to_string();
    let secret_enc = match body.api_key.as_deref().map(str::trim) {
        Some(k) if !k.is_empty() => encrypt_value(Some(&st.cfg.secret_dir), k)
            .map_err(|e| VlError::Internal(format!("加密 API Key 失败: {e}")))?,
        _ => cur.secret_enc.clone(),
    };
    let enabled = body.enabled.unwrap_or(cur.enabled);
    let is_default = body.is_default.unwrap_or(cur.is_default);
    let supports_chat = body.supports_chat.unwrap_or(cur.supports_chat);
    let supports_translate = body.supports_translate.unwrap_or(cur.supports_translate);
    if is_default {
        let _ = sqlx::query("UPDATE ai_providers SET is_default = FALSE WHERE provider_id <> $1")
            .bind(&cur.provider_id)
            .execute(&st.pool)
            .await;
    }
    let next_status = if !enabled {
        "disabled"
    } else if secret_enc.is_empty() {
        "expired"
    } else {
        "ready"
    };

    let updated: AiProviderRow = sqlx::query_as(
        "UPDATE ai_providers SET \
           label = $2, base_url = $3, model = $4, secret_enc = $5, \
           enabled = $6, is_default = $7, supports_chat = $8, supports_translate = $9, \
           status = $10, updated_at = NOW() \
         WHERE provider_id = $1 \
         RETURNING provider_id, vendor, label, base_url, model, secret_enc, extra_json, \
                   is_default, enabled, supports_chat, supports_translate, status, \
                   last_tested_at, last_error, last_latency_ms, updated_at",
    )
    .bind(&cur.provider_id)
    .bind(&label)
    .bind(&base_url)
    .bind(&model)
    .bind(&secret_enc)
    .bind(enabled)
    .bind(is_default)
    .bind(supports_chat)
    .bind(supports_translate)
    .bind(next_status)
    .fetch_one(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("更新 AI 服务商失败: {e}")))?;

    st.cache.invalidate_all();
    Ok(Json(json!({ "ok": true, "provider": provider_admin_json(&updated) })))
}

async fn delete_provider(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(provider_id): Path<String>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let pid = provider_id.trim();
    sqlx::query("DELETE FROM ai_providers WHERE provider_id = $1")
        .bind(pid)
        .execute(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("删除 AI 服务商失败: {e}")))?;
    // 确保仍有默认项
    let (def_cnt,): (i64,) =
        sqlx::query_as("SELECT count(*)::bigint FROM ai_providers WHERE is_default = TRUE")
            .fetch_one(&st.pool)
            .await
            .unwrap_or((0,));
    if def_cnt == 0 {
        let _ = sqlx::query(
            "UPDATE ai_providers SET is_default = TRUE \
             WHERE provider_id = (SELECT provider_id FROM ai_providers WHERE enabled = TRUE ORDER BY created_at ASC LIMIT 1)",
        )
        .execute(&st.pool)
        .await;
    }
    st.cache.invalidate_all();
    Ok(Json(json!({ "ok": true, "deleted": pid })))
}

async fn set_default_provider(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(provider_id): Path<String>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let pid = provider_id.trim();
    let exists: Option<(String,)> =
        sqlx::query_as("SELECT provider_id FROM ai_providers WHERE provider_id = $1")
            .bind(pid)
            .fetch_optional(&st.pool)
            .await
            .map_err(|e| VlError::Db(format!("查询 AI 服务商失败: {e}")))?;
    if exists.is_none() {
        return Err(VlError::NotFound("AI 服务商不存在".into()));
    }
    let _ = sqlx::query("UPDATE ai_providers SET is_default = FALSE")
        .execute(&st.pool)
        .await;
    let _ = sqlx::query(
        "UPDATE ai_providers SET is_default = TRUE, enabled = TRUE, updated_at = NOW() WHERE provider_id = $1",
    )
    .bind(pid)
    .execute(&st.pool)
    .await;
    st.cache.invalidate_all();
    Ok(Json(json!({ "ok": true, "default_provider_id": pid })))
}

async fn test_provider(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(provider_id): Path<String>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let resolved = resolve_provider(&st.pool, &st.cfg, Some(provider_id.trim()), false).await?;
    let started = Instant::now();
    let res = invoke_ai_text(
        &st.pool,
        &st.cfg,
        &resolved,
        "你是连通性测试助手。",
        "请只回复：OK",
        &[],
        32,
        false,
        20,
    )
    .await;
    let latency_ms = started.elapsed().as_millis() as i32;
    match res {
        Ok(reply) => {
            let _ = sqlx::query(
                "UPDATE ai_providers SET status = 'ready', last_tested_at = NOW(), \
                 last_error = '', last_latency_ms = $2, updated_at = NOW() WHERE provider_id = $1",
            )
            .bind(&resolved.provider_id)
            .bind(latency_ms)
            .execute(&st.pool)
            .await;
            Ok(Json(json!({
                "ok": true,
                "provider_id": resolved.provider_id,
                "model": resolved.model,
                "latency_ms": latency_ms,
                "reply": reply.chars().take(80).collect::<String>(),
            })))
        }
        Err(e) => {
            let msg = e.to_string();
            let status = if msg.contains("429") || msg.contains("限流") {
                "rate_limited"
            } else if msg.contains("401") || msg.contains("过期") || msg.contains("无效") {
                "expired"
            } else {
                "ready"
            };
            let _ = sqlx::query(
                "UPDATE ai_providers SET status = $2, last_tested_at = NOW(), \
                 last_error = $3, last_latency_ms = $4, updated_at = NOW() WHERE provider_id = $1",
            )
            .bind(&resolved.provider_id)
            .bind(status)
            .bind(msg.chars().take(300).collect::<String>())
            .bind(latency_ms)
            .execute(&st.pool)
            .await;
            Ok(Json(json!({
                "ok": false,
                "provider_id": resolved.provider_id,
                "latency_ms": latency_ms,
                "error": msg,
            })))
        }
    }
}

// =============================================================================
// ChatGPT 设备码 OAuth（借鉴 MoviePilot / OpenAI Codex CLI 流程）
// =============================================================================

#[derive(Debug, Deserialize, Default)]
struct ChatGptOAuthStartReq {
    label: Option<String>,
    model: Option<String>,
}

fn chatgpt_client_id() -> String {
    std::env::var("VL_CHATGPT_OAUTH_CLIENT_ID")
        .ok()
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| DEFAULT_CHATGPT_CLIENT_ID.to_string())
}

fn build_ai_http_client(timeout_secs: u64) -> VlResult<Client> {
    Client::builder()
        .timeout(Duration::from_secs(timeout_secs))
        .connect_timeout(Duration::from_secs(10))
        .redirect(Policy::limited(4))
        .build()
        .map_err(|e| VlError::Internal(format!("初始化 AI HTTP 客户端失败: {e}")))
}

async fn chatgpt_oauth_start(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    body_opt: Option<Json<ChatGptOAuthStartReq>>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let req = body_opt.map(|j| j.0).unwrap_or_default();
    let label = req
        .label
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or("ChatGPT（设备码）")
        .to_string();
    let model = req
        .model
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or(DEFAULT_CHATGPT_OAUTH_MODEL)
        .to_string();

    // 清理超时旧会话
    CHATGPT_OAUTH_SESSIONS.retain(|_, s| s.created_at.elapsed().as_secs() < s.expires_in + 60);

    let client = build_ai_http_client(20)?;
    let resp = client
        .post(format!("{OPENAI_AUTH_BASE}/api/accounts/deviceauth/usercode"))
        .header("Accept", "application/json")
        .json(&json!({ "client_id": chatgpt_client_id() }))
        .send()
        .await
        .map_err(|e| {
            VlError::BadRequest(format!(
                "无法连接 OpenAI 设备码服务（请检查 NAS 代理网络或改用官方 API Key）: {e}"
            ))
        })?;

    let status = resp.status();
    let data: Value = resp.json().await.unwrap_or_else(|_| json!({}));
    if !status.is_success() {
        let err_hint = data
            .get("error")
            .and_then(|e| e.get("message").or(Some(e)))
            .and_then(Value::as_str)
            .unwrap_or("OpenAI 拒绝发放设备码，请确认网络或改用官方 API Key");
        return Err(VlError::BadRequest(format!(
            "ChatGPT 设备码申请失败（HTTP {}）：{}",
            status.as_u16(),
            err_hint
        )));
    }

    let device_auth_id = data
        .get("device_auth_id")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();
    let user_code = data
        .get("user_code")
        .or_else(|| data.get("usercode"))
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();
    if device_auth_id.is_empty() || user_code.is_empty() {
        return Err(VlError::BadRequest(
            "OpenAI 返回的设备码字段不完整，建议改用 OpenAI 官方 API Key".into(),
        ));
    }
    let interval_secs = data
        .get("interval")
        .and_then(|v| v.as_u64().or_else(|| v.as_str().and_then(|s| s.parse().ok())))
        .unwrap_or(5)
        .clamp(3, 15);
    let expires_in = data
        .get("expires_in")
        .and_then(Value::as_u64)
        .unwrap_or(900)
        .clamp(120, 1800);

    let session_id = format!("cgdev_{}", &Uuid::new_v4().simple().to_string()[..12]);
    CHATGPT_OAUTH_SESSIONS.insert(
        session_id.clone(),
        ChatGptDeviceSession {
            device_auth_id,
            user_code: user_code.clone(),
            interval_secs,
            label,
            model,
            created_at: Instant::now(),
            expires_in,
        },
    );

    Ok(Json(json!({
        "ok": true,
        "session_id": session_id,
        "user_code": user_code,
        "verification_url": CHATGPT_DEVICE_VERIFY_URL,
        "interval_secs": interval_secs,
        "expires_in": expires_in,
        "notice": "实验项：仅保存在本机 NAS Fernet 保险箱；若账号所属 Workspace 未启用设备码，可随时改填官方 OpenAI API Key。",
    })))
}

#[derive(Debug, Deserialize)]
struct ChatGptOAuthPollReq {
    session_id: String,
}

async fn chatgpt_oauth_poll(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<ChatGptOAuthPollReq>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;

    let sid = body.session_id.trim();
    let sess = CHATGPT_OAUTH_SESSIONS
        .get(sid)
        .map(|r| r.clone())
        .ok_or_else(|| VlError::BadRequest("授权会话不存在或已过期，请重新获取设备码".into()))?;
    if sess.created_at.elapsed().as_secs() >= sess.expires_in {
        CHATGPT_OAUTH_SESSIONS.remove(sid);
        return Ok(Json(json!({
            "ok": false,
            "status": "expired",
            "message": "设备码已过期，请重新点击「获取设备码」",
        })));
    }

    let client = build_ai_http_client(20)?;
    let poll_resp = client
        .post(format!("{OPENAI_AUTH_BASE}/api/accounts/deviceauth/token"))
        .header("Accept", "application/json")
        .json(&json!({
            "device_auth_id": sess.device_auth_id,
            "user_code": sess.user_code,
        }))
        .send()
        .await
        .map_err(|e| VlError::BadRequest(format!("轮询 OpenAI 授权状态失败: {e}")))?;

    let pstatus = poll_resp.status();
    if pstatus.as_u16() == 403 || pstatus.as_u16() == 404 {
        return Ok(Json(json!({
            "ok": true,
            "status": "pending",
            "interval_secs": sess.interval_secs,
            "message": "等待浏览器完成 ChatGPT 授权确认…",
        })));
    }
    let pdata: Value = poll_resp.json().await.unwrap_or_else(|_| json!({}));
    if !pstatus.is_success() {
        let err_code = pdata
            .get("error")
            .and_then(|v| v.as_str().or_else(|| v.get("code").and_then(Value::as_str)))
            .unwrap_or("");
        if matches!(err_code, "authorization_pending" | "slow_down") {
            return Ok(Json(json!({
                "ok": true,
                "status": "pending",
                "interval_secs": sess.interval_secs,
                "message": "等待浏览器完成 ChatGPT 授权确认…",
            })));
        }
        return Ok(Json(json!({
            "ok": false,
            "status": "failed",
            "message": format!("授权未通过（HTTP {}），请确认账号已启用设备码登录或改用 API Key", pstatus.as_u16()),
        })));
    }

    // 拿到 authorization_code + code_verifier 后向 /oauth/token 换取 access_token / refresh_token
    let mut access_token = pdata
        .get("access_token")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();
    let mut refresh_token = pdata
        .get("refresh_token")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();
    let mut expires_in_secs: i64 = pdata
        .get("expires_in")
        .and_then(Value::as_i64)
        .unwrap_or(3600);

    if access_token.is_empty() {
        let auth_code = pdata
            .get("authorization_code")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        let code_verifier = pdata
            .get("code_verifier")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        if auth_code.is_empty() {
            return Ok(Json(json!({
                "ok": true,
                "status": "pending",
                "interval_secs": sess.interval_secs,
                "message": "等待授权完成…",
            })));
        }
        let ex_resp = client
            .post(format!("{OPENAI_AUTH_BASE}/oauth/token"))
            .form(&[
                ("grant_type", "authorization_code"),
                ("code", auth_code),
                ("redirect_uri", "https://auth.openai.com/deviceauth/callback"),
                ("client_id", &chatgpt_client_id()),
                ("code_verifier", code_verifier),
            ])
            .send()
            .await
            .map_err(|e| VlError::BadRequest(format!("换取 ChatGPT OAuth 令牌失败: {e}")))?;
        if !ex_resp.status().is_success() {
            return Ok(Json(json!({
                "ok": false,
                "status": "failed",
                "message": format!("换取令牌失败（HTTP {}），请重试或改用官方 API Key", ex_resp.status().as_u16()),
            })));
        }
        let ex_data: Value = ex_resp.json().await.unwrap_or_else(|_| json!({}));
        access_token = ex_data
            .get("access_token")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .to_string();
        refresh_token = ex_data
            .get("refresh_token")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .to_string();
        expires_in_secs = ex_data
            .get("expires_in")
            .and_then(Value::as_i64)
            .unwrap_or(3600);
    }

    if access_token.is_empty() {
        return Ok(Json(json!({
            "ok": false,
            "status": "failed",
            "message": "未收到有效 access_token，请重试或改用官方 OpenAI API Key",
        })));
    }

    let bundle = ChatGptOAuthBundle {
        access_token,
        refresh_token,
        expires_at_ms: Utc::now().timestamp_millis() + expires_in_secs.max(300) * 1000,
        account_id: pdata
            .get("account_id")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string(),
    };
    let bundle_str = serde_json::to_string(&bundle).unwrap_or_default();
    let secret_enc = encrypt_value(Some(&st.cfg.secret_dir), &bundle_str)
        .map_err(|e| VlError::Internal(format!("加密 OAuth 令牌失败: {e}")))?;

    let (any_default,): (i64,) =
        sqlx::query_as("SELECT count(*)::bigint FROM ai_providers WHERE is_default = TRUE")
            .fetch_one(&st.pool)
            .await
            .unwrap_or((0,));

    let row: AiProviderRow = sqlx::query_as(
        "INSERT INTO ai_providers \
         (provider_id, vendor, label, base_url, model, secret_enc, is_default, enabled, status, updated_at) \
         VALUES ('chatgpt-oauth', 'chatgpt_oauth', $1, $2, $3, $4, $5, TRUE, 'ready', NOW()) \
         ON CONFLICT (provider_id) DO UPDATE SET \
           label = EXCLUDED.label, \
           model = EXCLUDED.model, \
           secret_enc = EXCLUDED.secret_enc, \
           enabled = TRUE, \
           status = 'ready', \
           last_error = '', \
           updated_at = NOW() \
         RETURNING provider_id, vendor, label, base_url, model, secret_enc, extra_json, \
                   is_default, enabled, supports_chat, supports_translate, status, \
                   last_tested_at, last_error, last_latency_ms, updated_at",
    )
    .bind(&sess.label)
    .bind(DEFAULT_CHATGPT_OAUTH_BASE)
    .bind(&sess.model)
    .bind(&secret_enc)
    .bind(any_default == 0)
    .fetch_one(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("保存 ChatGPT 设备码凭据失败: {e}")))?;

    CHATGPT_OAUTH_SESSIONS.remove(sid);
    st.cache.invalidate_all();

    Ok(Json(json!({
        "ok": true,
        "status": "authorized",
        "message": "ChatGPT 设备码授权成功，令牌已存入本机 Fernet 保险箱",
        "provider": provider_admin_json(&row),
    })))
}

async fn ensure_chatgpt_access_token(
    pool: &PgPool,
    cfg: &AppConfig,
    provider: &ResolvedAiProvider,
) -> VlResult<String> {
    let mut bundle: ChatGptOAuthBundle = serde_json::from_str(&provider.secret_plain)
        .map_err(|_| VlError::BadRequest("ChatGPT OAuth 令牌格式损坏，请重新扫码授权".into()))?;
    let now_ms = Utc::now().timestamp_millis();
    if bundle.expires_at_ms == 0 || now_ms + 300_000 < bundle.expires_at_ms {
        return Ok(bundle.access_token);
    }
    if bundle.refresh_token.trim().is_empty() {
        return Ok(bundle.access_token);
    }
    let client = build_ai_http_client(15)?;
    let resp = client
        .post(format!("{OPENAI_AUTH_BASE}/oauth/token"))
        .form(&[
            ("grant_type", "refresh_token"),
            ("refresh_token", bundle.refresh_token.as_str()),
            ("client_id", &chatgpt_client_id()),
        ])
        .send()
        .await;
    if let Ok(r) = resp {
        if r.status().is_success() {
            if let Ok(v) = r.json::<Value>().await {
                if let Some(at) = v.get("access_token").and_then(Value::as_str).filter(|s| !s.is_empty()) {
                    bundle.access_token = at.to_string();
                    if let Some(rt) = v.get("refresh_token").and_then(Value::as_str).filter(|s| !s.is_empty()) {
                        bundle.refresh_token = rt.to_string();
                    }
                    let exp = v.get("expires_in").and_then(Value::as_i64).unwrap_or(3600);
                    bundle.expires_at_ms = Utc::now().timestamp_millis() + exp.max(300) * 1000;
                    if let Ok(s) = serde_json::to_string(&bundle) {
                        if let Ok(enc) = encrypt_value(Some(&cfg.secret_dir), &s) {
                            let _ = sqlx::query(
                                "UPDATE ai_providers SET secret_enc = $2, status = 'ready', updated_at = NOW() WHERE provider_id = $1",
                            )
                            .bind(&provider.provider_id)
                            .bind(enc)
                            .execute(pool)
                            .await;
                        }
                    }
                    return Ok(bundle.access_token);
                }
            }
        } else if r.status().as_u16() == 400 || r.status().as_u16() == 401 {
            let _ = sqlx::query(
                "UPDATE ai_providers SET status = 'expired', last_error = 'OAuth 令牌已失效，请重新设备码授权', updated_at = NOW() WHERE provider_id = $1",
            )
            .bind(&provider.provider_id)
            .execute(pool)
            .await;
            return Err(VlError::BadRequest(
                "ChatGPT 设备码授权已过期，请在设置页重新获取设备码授权".into(),
            ));
        }
    }
    Ok(bundle.access_token)
}

// =============================================================================
// Provider 解析与统一多厂商推理层（JSON / 纯文本 / SSE 流式）
// =============================================================================

pub async fn resolve_provider(
    pool: &PgPool,
    cfg: &AppConfig,
    requested_id: Option<&str>,
    prefer_translate: bool,
) -> VlResult<ResolvedAiProvider> {
    let row_opt: Option<AiProviderRow> = if let Some(pid) = requested_id.map(str::trim).filter(|s| !s.is_empty()) {
        sqlx::query_as(
            "SELECT provider_id, vendor, label, base_url, model, secret_enc, extra_json, \
                    is_default, enabled, supports_chat, supports_translate, status, \
                    last_tested_at, last_error, last_latency_ms, updated_at \
             FROM ai_providers WHERE provider_id = $1 AND enabled = TRUE",
        )
        .bind(pid)
        .fetch_optional(pool)
        .await
        .map_err(|e| VlError::Db(format!("查询指定 AI 服务商失败: {e}")))?
    } else if prefer_translate {
        sqlx::query_as(
            "SELECT provider_id, vendor, label, base_url, model, secret_enc, extra_json, \
                    is_default, enabled, supports_chat, supports_translate, status, \
                    last_tested_at, last_error, last_latency_ms, updated_at \
             FROM ai_providers \
             WHERE enabled = TRUE AND COALESCE(secret_enc, '') <> '' AND status <> 'disabled' \
             ORDER BY supports_translate DESC, is_default DESC, created_at ASC LIMIT 1",
        )
        .fetch_optional(pool)
        .await
        .unwrap_or(None)
    } else {
        sqlx::query_as(
            "SELECT provider_id, vendor, label, base_url, model, secret_enc, extra_json, \
                    is_default, enabled, supports_chat, supports_translate, status, \
                    last_tested_at, last_error, last_latency_ms, updated_at \
             FROM ai_providers \
             WHERE enabled = TRUE AND COALESCE(secret_enc, '') <> '' AND status <> 'disabled' \
             ORDER BY is_default DESC, created_at ASC LIMIT 1",
        )
        .fetch_optional(pool)
        .await
        .unwrap_or(None)
    };

    if let Some(row) = row_opt {
        let plain = decrypt_value(Some(&cfg.secret_dir), &row.secret_enc);
        if plain.trim().is_empty() {
            return Err(VlError::BadRequest(format!(
                "AI 服务商「{}」尚未配置有效密钥或令牌",
                row.label
            )));
        }
        let base_url = if row.base_url.trim().is_empty() {
            default_base_for_vendor(&row.vendor).to_string()
        } else {
            row.base_url.trim().trim_end_matches('/').to_string()
        };
        let model = if row.model.trim().is_empty() {
            default_model_for_vendor(&row.vendor).to_string()
        } else {
            row.model.trim().to_string()
        };
        return Ok(ResolvedAiProvider {
            provider_id: row.provider_id,
            vendor: row.vendor,
            label: row.label,
            base_url,
            model,
            secret_plain: plain,
            extra_json: row.extra_json,
            supports_chat: row.supports_chat,
            supports_translate: row.supports_translate,
        });
    }

    // 兜底兼容：回退老版 gemini_settings / 环境变量
    if requested_id.map(str::trim).filter(|s| !s.is_empty()).is_some() {
        return Err(VlError::BadRequest("指定的 AI 服务商不存在或未启用".into()));
    }
    let raw = get_state(pool, "gemini_settings")
        .await
        .ok()
        .flatten()
        .unwrap_or_else(|| json!({}));
    let stored_raw = raw.get("api_key").and_then(Value::as_str).unwrap_or("").trim();
    let stored_key = decrypt_value(Some(&cfg.secret_dir), stored_raw);
    let env_key = std::env::var("VL_GEMINI_API_KEY")
        .unwrap_or_default()
        .trim()
        .to_string();
    let eff_key = if !stored_key.is_empty() { stored_key } else { env_key };
    if eff_key.is_empty() {
        return Err(VlError::BadRequest(
            "尚未配置任何 AI 服务商，请前往「设置中心 → AI 服务商」添加 Gemini / OpenAI / DeepSeek 或 ChatGPT 设备码".into(),
        ));
    }
    let base_url = raw
        .get("base_url")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or(DEFAULT_GEMINI_BASE)
        .trim_end_matches('/')
        .to_string();
    let model = raw
        .get("model")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or(DEFAULT_GEMINI_MODEL)
        .to_string();
    Ok(ResolvedAiProvider {
        provider_id: "gemini-default".into(),
        vendor: "gemini".into(),
        label: "Gemini（默认）".into(),
        base_url,
        model,
        secret_plain: eff_key,
        extra_json: json!({}),
        supports_chat: true,
        supports_translate: true,
    })
}

fn sanitize_upstream_error(status: u16, body: &str, secret: &str) -> String {
    let mut cleaned = body.chars().take(260).collect::<String>();
    if !secret.is_empty() {
        cleaned = cleaned.replace(secret, "***");
    }
    match status {
        401 | 403 => "AI 凭据无效或已过期，请检查 API Key 或重新设备码授权".into(),
        429 => "AI 服务商触发限流或配额不足，请稍后重试或切换其他已配置的模型".into(),
        404 => "AI 模型名称或接口路径不存在，请检查模型配置".into(),
        500..=599 => format!("AI 上游服务临时异常（HTTP {status}），请稍后重试"),
        _ => format!("AI 请求失败（HTTP {status}）：{cleaned}"),
    }
}

pub fn extract_json_object(raw: &str) -> VlResult<Value> {
    let trimmed = raw.trim();
    if let Ok(v) = serde_json::from_str::<Value>(trimmed) {
        if v.is_object() || v.is_array() {
            return Ok(v);
        }
    }
    // 剥离 ```json ... ``` 围栏
    let stripped = trimmed
        .trim_start_matches("```json")
        .trim_start_matches("```JSON")
        .trim_start_matches("```")
        .trim_end_matches("```")
        .trim();
    if let Ok(v) = serde_json::from_str::<Value>(stripped) {
        if v.is_object() || v.is_array() {
            return Ok(v);
        }
    }
    // 兜底查找最外层 { ... } 或 [ ... ]
    if let (Some(s), Some(e)) = (stripped.find('{'), stripped.rfind('}')) {
        if e > s {
            if let Ok(v) = serde_json::from_str::<Value>(&stripped[s..=e]) {
                return Ok(v);
            }
        }
    }
    if let (Some(s), Some(e)) = (stripped.find('['), stripped.rfind(']')) {
        if e > s {
            if let Ok(v) = serde_json::from_str::<Value>(&stripped[s..=e]) {
                return Ok(v);
            }
        }
    }
    Err(VlError::BadRequest(
        "AI 返回结果未能解析为结构化 JSON，请重试或切换模型".into(),
    ))
}

/// 统一非流式文本调用（支持 Gemini / OpenAI / DeepSeek / Claude / OpenAI 兼容 / ChatGPT OAuth）。
#[allow(clippy::too_many_arguments)]
pub async fn invoke_ai_text(
    pool: &PgPool,
    cfg: &AppConfig,
    provider: &ResolvedAiProvider,
    system_prompt: &str,
    user_prompt: &str,
    history: &[(String, String)],
    max_tokens: u32,
    json_mode: bool,
    timeout_secs: u64,
) -> VlResult<String> {
    let client = build_ai_http_client(timeout_secs)?;
    match provider.vendor.as_str() {
        "gemini" => {
            let base = provider.base_url.trim_end_matches('/');
            let m = provider.model.trim().trim_start_matches("models/");
            let url = if base.ends_with("/v1beta") || base.ends_with("/v1") {
                format!("{base}/models/{m}:generateContent")
            } else {
                format!("{base}/v1beta/models/{m}:generateContent")
            };
            let mut contents = Vec::new();
            for (role, text) in history {
                let g_role = if role == "assistant" || role == "model" {
                    "model"
                } else {
                    "user"
                };
                contents.push(json!({ "role": g_role, "parts": [{ "text": text }] }));
            }
            contents.push(json!({ "role": "user", "parts": [{ "text": user_prompt }] }));
            let mut gen_cfg = json!({
                "maxOutputTokens": max_tokens,
                "temperature": if json_mode { 0.35 } else { 0.7 },
            });
            if json_mode {
                gen_cfg["responseMimeType"] = json!("application/json");
            }
            let payload = json!({
                "systemInstruction": { "parts": [{ "text": system_prompt }] },
                "contents": contents,
                "generationConfig": gen_cfg,
                "safetySettings": [
                    { "category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": "BLOCK_NONE" },
                    { "category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_NONE" },
                    { "category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "BLOCK_NONE" },
                    { "category": "HARM_CATEGORY_DANGEROUS_CONTENT", "threshold": "BLOCK_NONE" },
                ],
            });
            let resp = client
                .post(&url)
                .header("x-goog-api-key", provider.secret_plain.trim())
                .json(&payload)
                .send()
                .await
                .map_err(|e| VlError::BadRequest(format!("连接 Gemini 失败: {e}")))?;
            let st = resp.status();
            let text = resp.text().await.unwrap_or_default();
            if !st.is_success() {
                return Err(VlError::BadRequest(sanitize_upstream_error(
                    st.as_u16(),
                    &text,
                    &provider.secret_plain,
                )));
            }
            let v: Value = serde_json::from_str(&text)
                .map_err(|_| VlError::BadRequest("Gemini 响应解析失败".into()))?;
            let out = v
                .get("candidates")
                .and_then(Value::as_array)
                .and_then(|a| a.first())
                .and_then(|c| c.get("content"))
                .and_then(|c| c.get("parts"))
                .and_then(Value::as_array)
                .map(|parts| {
                    parts
                        .iter()
                        .filter_map(|p| p.get("text").and_then(Value::as_str))
                        .collect::<Vec<_>>()
                        .join("")
                })
                .unwrap_or_default();
            Ok(out)
        }
        "claude" => {
            let base = provider.base_url.trim_end_matches('/');
            let url = if base.ends_with("/v1") {
                format!("{base}/messages")
            } else {
                format!("{base}/v1/messages")
            };
            let mut msgs = Vec::new();
            for (role, text) in history {
                let c_role = if role == "assistant" || role == "model" {
                    "assistant"
                } else {
                    "user"
                };
                msgs.push(json!({ "role": c_role, "content": text }));
            }
            msgs.push(json!({ "role": "user", "content": user_prompt }));
            let payload = json!({
                "model": provider.model,
                "max_tokens": max_tokens,
                "system": system_prompt,
                "messages": msgs,
            });
            let resp = client
                .post(&url)
                .header("x-api-key", provider.secret_plain.trim())
                .header("anthropic-version", "2023-06-01")
                .json(&payload)
                .send()
                .await
                .map_err(|e| VlError::BadRequest(format!("连接 Claude 失败: {e}")))?;
            let st = resp.status();
            let text = resp.text().await.unwrap_or_default();
            if !st.is_success() {
                return Err(VlError::BadRequest(sanitize_upstream_error(
                    st.as_u16(),
                    &text,
                    &provider.secret_plain,
                )));
            }
            let v: Value = serde_json::from_str(&text)
                .map_err(|_| VlError::BadRequest("Claude 响应解析失败".into()))?;
            let out = v
                .get("content")
                .and_then(Value::as_array)
                .map(|arr| {
                    arr.iter()
                        .filter_map(|b| b.get("text").and_then(Value::as_str))
                        .collect::<Vec<_>>()
                        .join("")
                })
                .unwrap_or_default();
            Ok(out)
        }
        "chatgpt_oauth" => {
            let token = ensure_chatgpt_access_token(pool, cfg, provider).await?;
            let mut input_items = Vec::new();
            for (role, text) in history {
                let r = if role == "assistant" || role == "model" {
                    "assistant"
                } else {
                    "user"
                };
                input_items.push(json!({ "role": r, "content": text }));
            }
            input_items.push(json!({ "role": "user", "content": user_prompt }));
            let url = format!("{}/responses", provider.base_url.trim_end_matches('/'));
            let payload = json!({
                "model": provider.model,
                "instructions": system_prompt,
                "input": input_items,
                "store": false,
                "stream": false,
            });
            let resp = client
                .post(&url)
                .bearer_auth(&token)
                .json(&payload)
                .send()
                .await
                .map_err(|e| VlError::BadRequest(format!("连接 ChatGPT 设备码后端失败: {e}")))?;
            let st = resp.status();
            let text = resp.text().await.unwrap_or_default();
            if !st.is_success() {
                return Err(VlError::BadRequest(sanitize_upstream_error(
                    st.as_u16(),
                    &text,
                    &token,
                )));
            }
            let v: Value = serde_json::from_str(&text)
                .map_err(|_| VlError::BadRequest("ChatGPT 响应解析失败".into()))?;
            if let Some(ot) = v.get("output_text").and_then(Value::as_str) {
                return Ok(ot.to_string());
            }
            let out = v
                .get("output")
                .and_then(Value::as_array)
                .map(|arr| {
                    arr.iter()
                        .filter_map(|item| item.get("content").and_then(Value::as_array))
                        .flatten()
                        .filter_map(|c| c.get("text").and_then(Value::as_str))
                        .collect::<Vec<_>>()
                        .join("")
                })
                .unwrap_or_default();
            Ok(out)
        }
        _ => {
            // OpenAI / DeepSeek / OpenAI 兼容端点
            let base = provider.base_url.trim_end_matches('/');
            let url = if base.ends_with("/chat/completions") {
                base.to_string()
            } else if base.ends_with("/v1") {
                format!("{base}/chat/completions")
            } else {
                format!("{base}/v1/chat/completions")
            };
            let mut msgs = vec![json!({ "role": "system", "content": system_prompt })];
            for (role, text) in history {
                let r = if role == "assistant" || role == "model" {
                    "assistant"
                } else {
                    "user"
                };
                msgs.push(json!({ "role": r, "content": text }));
            }
            msgs.push(json!({ "role": "user", "content": user_prompt }));
            let mut payload = json!({
                "model": provider.model,
                "messages": msgs,
                "max_tokens": max_tokens,
                "temperature": if json_mode { 0.35 } else { 0.7 },
            });
            if json_mode && matches!(provider.vendor.as_str(), "openai" | "deepseek") {
                payload["response_format"] = json!({ "type": "json_object" });
            }
            let resp = client
                .post(&url)
                .bearer_auth(provider.secret_plain.trim())
                .json(&payload)
                .send()
                .await
                .map_err(|e| VlError::BadRequest(format!("连接 AI 接口失败: {e}")))?;
            let st = resp.status();
            let text = resp.text().await.unwrap_or_default();
            if !st.is_success() {
                return Err(VlError::BadRequest(sanitize_upstream_error(
                    st.as_u16(),
                    &text,
                    &provider.secret_plain,
                )));
            }
            let v: Value = serde_json::from_str(&text)
                .map_err(|_| VlError::BadRequest("AI 响应解析失败".into()))?;
            let out = v
                .get("choices")
                .and_then(Value::as_array)
                .and_then(|a| a.first())
                .and_then(|c| c.get("message"))
                .and_then(|m| m.get("content"))
                .and_then(Value::as_str)
                .unwrap_or_default()
                .to_string();
            Ok(out)
        }
    }
}

/// 统一结构化 JSON 调用。
#[allow(clippy::too_many_arguments)]
pub async fn invoke_ai_json(
    pool: &PgPool,
    cfg: &AppConfig,
    provider: &ResolvedAiProvider,
    system_prompt: &str,
    user_prompt: &str,
    history: &[(String, String)],
    max_tokens: u32,
    timeout_secs: u64,
) -> VlResult<Value> {
    let raw = invoke_ai_text(
        pool,
        cfg,
        provider,
        system_prompt,
        user_prompt,
        history,
        max_tokens,
        true,
        timeout_secs,
    )
    .await?;
    extract_json_object(&raw)
}

/// 统一真实 SSE 流式文本调用（逐 token 通过 `tx` 推给前端，支持随时断开 Abort）。
#[allow(clippy::too_many_arguments)]
pub async fn invoke_ai_stream_text(
    pool: &PgPool,
    cfg: &AppConfig,
    provider: &ResolvedAiProvider,
    system_prompt: &str,
    user_prompt: &str,
    history: &[(String, String)],
    max_tokens: u32,
    tx: mpsc::Sender<String>,
) -> VlResult<String> {
    let client = build_ai_http_client(90)?;
    let mut full = String::new();

    match provider.vendor.as_str() {
        "gemini" => {
            let base = provider.base_url.trim_end_matches('/');
            let m = provider.model.trim().trim_start_matches("models/");
            let url = if base.ends_with("/v1beta") || base.ends_with("/v1") {
                format!("{base}/models/{m}:streamGenerateContent?alt=sse")
            } else {
                format!("{base}/v1beta/models/{m}:streamGenerateContent?alt=sse")
            };
            let mut contents = Vec::new();
            for (role, text) in history {
                let g_role = if role == "assistant" || role == "model" {
                    "model"
                } else {
                    "user"
                };
                contents.push(json!({ "role": g_role, "parts": [{ "text": text }] }));
            }
            contents.push(json!({ "role": "user", "parts": [{ "text": user_prompt }] }));
            let payload = json!({
                "systemInstruction": { "parts": [{ "text": system_prompt }] },
                "contents": contents,
                "generationConfig": { "maxOutputTokens": max_tokens, "temperature": 0.7 },
                "safetySettings": [
                    { "category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": "BLOCK_NONE" },
                    { "category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_NONE" },
                    { "category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "BLOCK_NONE" },
                    { "category": "HARM_CATEGORY_DANGEROUS_CONTENT", "threshold": "BLOCK_NONE" },
                ],
            });
            let resp = client
                .post(&url)
                .header("x-goog-api-key", provider.secret_plain.trim())
                .json(&payload)
                .send()
                .await
                .map_err(|e| VlError::BadRequest(format!("连接 Gemini 流式接口失败: {e}")))?;
            if !resp.status().is_success() {
                let st = resp.status().as_u16();
                let t = resp.text().await.unwrap_or_default();
                return Err(VlError::BadRequest(sanitize_upstream_error(
                    st,
                    &t,
                    &provider.secret_plain,
                )));
            }
            let mut stream = resp.bytes_stream();
            let mut buf = String::new();
            while let Some(item) = stream.next().await {
                let chunk = item.map_err(|e| VlError::BadRequest(format!("读取流失败: {e}")))?;
                buf.push_str(&String::from_utf8_lossy(&chunk));
                while let Some(nl) = buf.find('\n') {
                    let line = buf[..nl].trim().to_string();
                    buf.drain(..=nl);
                    if let Some(data_s) = line.strip_prefix("data:").map(str::trim) {
                        if let Ok(v) = serde_json::from_str::<Value>(data_s) {
                            if let Some(parts) = v
                                .get("candidates")
                                .and_then(Value::as_array)
                                .and_then(|a| a.first())
                                .and_then(|c| c.get("content"))
                                .and_then(|c| c.get("parts"))
                                .and_then(Value::as_array)
                            {
                                for p in parts {
                                    if let Some(t) = p.get("text").and_then(Value::as_str) {
                                        if !t.is_empty() {
                                            full.push_str(t);
                                            if tx.send(t.to_string()).await.is_err() {
                                                return Ok(full);
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            }
            Ok(full)
        }
        "claude" => {
            let base = provider.base_url.trim_end_matches('/');
            let url = if base.ends_with("/v1") {
                format!("{base}/messages")
            } else {
                format!("{base}/v1/messages")
            };
            let mut msgs = Vec::new();
            for (role, text) in history {
                let c_role = if role == "assistant" || role == "model" {
                    "assistant"
                } else {
                    "user"
                };
                msgs.push(json!({ "role": c_role, "content": text }));
            }
            msgs.push(json!({ "role": "user", "content": user_prompt }));
            let payload = json!({
                "model": provider.model,
                "max_tokens": max_tokens,
                "system": system_prompt,
                "messages": msgs,
                "stream": true,
            });
            let resp = client
                .post(&url)
                .header("x-api-key", provider.secret_plain.trim())
                .header("anthropic-version", "2023-06-01")
                .json(&payload)
                .send()
                .await
                .map_err(|e| VlError::BadRequest(format!("连接 Claude 流式接口失败: {e}")))?;
            if !resp.status().is_success() {
                let st = resp.status().as_u16();
                let t = resp.text().await.unwrap_or_default();
                return Err(VlError::BadRequest(sanitize_upstream_error(
                    st,
                    &t,
                    &provider.secret_plain,
                )));
            }
            let mut stream = resp.bytes_stream();
            let mut buf = String::new();
            while let Some(item) = stream.next().await {
                let chunk = item.map_err(|e| VlError::BadRequest(format!("读取流失败: {e}")))?;
                buf.push_str(&String::from_utf8_lossy(&chunk));
                while let Some(nl) = buf.find('\n') {
                    let line = buf[..nl].trim().to_string();
                    buf.drain(..=nl);
                    if let Some(data_s) = line.strip_prefix("data:").map(str::trim) {
                        if let Ok(v) = serde_json::from_str::<Value>(data_s) {
                            if let Some(t) = v
                                .get("delta")
                                .and_then(|d| d.get("text"))
                                .and_then(Value::as_str)
                            {
                                if !t.is_empty() {
                                    full.push_str(t);
                                    if tx.send(t.to_string()).await.is_err() {
                                        return Ok(full);
                                    }
                                }
                            }
                        }
                    }
                }
            }
            Ok(full)
        }
        "chatgpt_oauth" => {
            let token = ensure_chatgpt_access_token(pool, cfg, provider).await?;
            let mut input_items = Vec::new();
            for (role, text) in history {
                let r = if role == "assistant" || role == "model" {
                    "assistant"
                } else {
                    "user"
                };
                input_items.push(json!({ "role": r, "content": text }));
            }
            input_items.push(json!({ "role": "user", "content": user_prompt }));
            let url = format!("{}/responses", provider.base_url.trim_end_matches('/'));
            let payload = json!({
                "model": provider.model,
                "instructions": system_prompt,
                "input": input_items,
                "store": false,
                "stream": true,
            });
            let resp = client
                .post(&url)
                .bearer_auth(&token)
                .json(&payload)
                .send()
                .await
                .map_err(|e| VlError::BadRequest(format!("连接 ChatGPT 流式接口失败: {e}")))?;
            if !resp.status().is_success() {
                let st = resp.status().as_u16();
                let t = resp.text().await.unwrap_or_default();
                return Err(VlError::BadRequest(sanitize_upstream_error(st, &t, &token)));
            }
            let mut stream = resp.bytes_stream();
            let mut buf = String::new();
            while let Some(item) = stream.next().await {
                let chunk = item.map_err(|e| VlError::BadRequest(format!("读取流失败: {e}")))?;
                buf.push_str(&String::from_utf8_lossy(&chunk));
                while let Some(nl) = buf.find('\n') {
                    let line = buf[..nl].trim().to_string();
                    buf.drain(..=nl);
                    if let Some(data_s) = line.strip_prefix("data:").map(str::trim) {
                        if data_s == "[DONE]" {
                            return Ok(full);
                        }
                        if let Ok(v) = serde_json::from_str::<Value>(data_s) {
                            if let Some(t) = v.get("delta").and_then(Value::as_str) {
                                if !t.is_empty() {
                                    full.push_str(t);
                                    if tx.send(t.to_string()).await.is_err() {
                                        return Ok(full);
                                    }
                                }
                            }
                        }
                    }
                }
            }
            Ok(full)
        }
        _ => {
            // OpenAI / DeepSeek / OpenAI 兼容流式
            let base = provider.base_url.trim_end_matches('/');
            let url = if base.ends_with("/chat/completions") {
                base.to_string()
            } else if base.ends_with("/v1") {
                format!("{base}/chat/completions")
            } else {
                format!("{base}/v1/chat/completions")
            };
            let mut msgs = vec![json!({ "role": "system", "content": system_prompt })];
            for (role, text) in history {
                let r = if role == "assistant" || role == "model" {
                    "assistant"
                } else {
                    "user"
                };
                msgs.push(json!({ "role": r, "content": text }));
            }
            msgs.push(json!({ "role": "user", "content": user_prompt }));
            let payload = json!({
                "model": provider.model,
                "messages": msgs,
                "max_tokens": max_tokens,
                "temperature": 0.7,
                "stream": true,
            });
            let resp = client
                .post(&url)
                .bearer_auth(provider.secret_plain.trim())
                .json(&payload)
                .send()
                .await
                .map_err(|e| VlError::BadRequest(format!("连接 AI 流式接口失败: {e}")))?;
            if !resp.status().is_success() {
                let st = resp.status().as_u16();
                let t = resp.text().await.unwrap_or_default();
                return Err(VlError::BadRequest(sanitize_upstream_error(
                    st,
                    &t,
                    &provider.secret_plain,
                )));
            }
            let mut stream = resp.bytes_stream();
            let mut buf = String::new();
            while let Some(item) = stream.next().await {
                let chunk = item.map_err(|e| VlError::BadRequest(format!("读取流失败: {e}")))?;
                buf.push_str(&String::from_utf8_lossy(&chunk));
                while let Some(nl) = buf.find('\n') {
                    let line = buf[..nl].trim().to_string();
                    buf.drain(..=nl);
                    if let Some(data_s) = line.strip_prefix("data:").map(str::trim) {
                        if data_s == "[DONE]" {
                            return Ok(full);
                        }
                        if let Ok(v) = serde_json::from_str::<Value>(data_s) {
                            if let Some(t) = v
                                .get("choices")
                                .and_then(Value::as_array)
                                .and_then(|a| a.first())
                                .and_then(|c| c.get("delta"))
                                .and_then(|d| d.get("content"))
                                .and_then(Value::as_str)
                            {
                                if !t.is_empty() {
                                    full.push_str(t);
                                    if tx.send(t.to_string()).await.is_err() {
                                        return Ok(full);
                                    }
                                }
                            }
                        }
                    }
                }
            }
            Ok(full)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn public_provider_json_never_exposes_secrets_or_base_url() {
        let row = AiProviderRow {
            provider_id: "ai_test1".into(),
            vendor: "openai".into(),
            label: "OpenAI 主力".into(),
            base_url: "https://internal.proxy.local/v1".into(),
            model: "gpt-4o-mini".into(),
            secret_enc: "fernet:v1:supersecret".into(),
            extra_json: json!({}),
            is_default: true,
            enabled: true,
            supports_chat: true,
            supports_translate: true,
            status: "ready".into(),
            last_tested_at: None,
            last_error: "".into(),
            last_latency_ms: None,
            updated_at: Utc::now(),
        };
        let pub_v = provider_public_json(&row);
        let s = pub_v.to_string();
        assert!(!s.contains("supersecret"));
        assert!(!s.contains("secret_enc"));
        assert!(!s.contains("internal.proxy.local"));
        assert_eq!(pub_v["id"], "ai_test1");
        assert_eq!(pub_v["status"], "ready");
    }

    #[test]
    fn extract_json_object_handles_fenced_and_prose_wrapped_payloads() {
        let fenced = "```json\n{\"reply\":\"你好\",\"picks\":[]}\n```";
        let v = extract_json_object(fenced).expect("parse fenced");
        assert_eq!(v["reply"], "你好");

        let wrapped = "以下是结果：\n{\"items\":[{\"index\":1,\"text\":\"你好\"}]}\n完成。";
        let v2 = extract_json_object(wrapped).expect("parse wrapped");
        assert_eq!(v2["items"][0]["index"], 1);
    }
}
