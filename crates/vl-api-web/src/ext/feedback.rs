//! P2A 脱敏反馈工单（Postgres 热度归并 + 可选 Notion 开发者看板双写）与 F-50 共创公告闭环。
//!
//! 严格对齐 `vl-vela-interaction-v2.md` §4：
//! - 强脱敏网关（复用/对齐 Vela `F-42`）：强制剥离 Token/密码/Cookie、内外网 IP、NAS 路径与敏感空间片名；
//! - 同类建议/Bug 按语义指纹自动归并计数（`votes_count += 1`），方便开发者量化排期；
//! - `GET /api/v1/community/announcements` 1:1 匹配 Vela `F-50` 只读轻公告格式。

use std::collections::BTreeSet;
use std::net::SocketAddr;
use std::sync::LazyLock;
use std::time::Duration;

use axum::extract::{ConnectInfo, Extension, Path, Query, State};
use axum::http::HeaderMap;
use axum::routing::{get, patch, post};
use axum::{Json, Router};
use chrono::{DateTime, Utc};
use regex::Regex;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sqlx::{FromRow, PgPool};
use tracing::{info, warn};
use uuid::Uuid;
use vl_core::security::md5_hex;
use vl_core::vault::{decrypt_value, encrypt_value};
use vl_core::{SpaceScope, VlError, VlResult, VERSION};
use vl_db::repo::app_state::{get_state, set_state};

use crate::WebState;

use super::common::{require_admin, require_auth};

const NOTION_CFG_KEY: &str = "feedback_notion_config";
const ANNOUNCEMENTS_KEY: &str = "community_announcements";

static RE_SECRET_PREFIX: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)\b(?:sk-[a-z0-9_\-]{12,}|AIza[a-z0-9_\-]{16,}|ghp_[a-z0-9]{16,}|ntn_[a-z0-9]{16,}|secret_[a-z0-9]{16,}|gAAAAAB[a-z0-9_\-=]{20,}|vl_[a-z0-9_\-]{16,})\b").unwrap()
});
static RE_AUTH_HEADER: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)(bearer\s+[a-z0-9._\-+/=]{8,}|(?:api[_-]?key|token|password|passwd|cookie|x-emby-token)\s*[:=]\s*[^\s,;]+)").unwrap()
});
static RE_PRIVATE_IP: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"\b(?:192\.168\.\d{1,3}\.\d{1,3}|10\.\d{1,3}\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3})(?::\d{2,5})?\b").unwrap()
});
static RE_LOCAL_PATH: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?:/volume\d+/[^\s,，。；;]+|/Users/[^\s,，。；;]+|/data/[^\s,，。；;]+|[A-Za-z]:\\[^\s,，。；;]+)").unwrap()
});
static RE_URL_CREDS: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)https?://[^/\s:@]+:[^/\s@]+@[^\s]+").unwrap()
});
static RE_QUOTED_TITLE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"[《「【]([^》」】]{1,60})[》」】]").unwrap()
});

#[derive(Debug, Clone, FromRow, Serialize)]
pub struct FeedbackTicketRow {
    pub ticket_id: String,
    pub kind: String,
    pub title: String,
    pub description: String,
    pub client: String,
    pub app_version: String,
    pub space_hint: String,
    pub semantic_hash: String,
    pub votes_count: i32,
    pub status: String,
    pub dev_note: String,
    pub notion_page_id: String,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
}

pub fn router() -> Router<WebState> {
    Router::new()
        .route(
            "/api/v1/feedback/tickets",
            get(list_tickets).post(submit_ticket),
        )
        .route("/api/v1/feedback/preview", post(preview_sanitized_ticket))
        .route("/api/v1/feedback/tickets/:ticket_id", patch(update_ticket))
        .route(
            "/api/v1/feedback/notion-config",
            get(get_notion_config).post(save_notion_config),
        )
        .route(
            "/api/v1/community/announcements",
            get(get_announcements).put(save_announcements),
        )
}

/// 启动幂等建表与 F-50 默认公告初始化。
pub async fn run_p2a_feedback_migration(pool: &PgPool) {
    let ddl = "CREATE TABLE IF NOT EXISTS feedback_tickets (
        ticket_id TEXT PRIMARY KEY,
        kind TEXT NOT NULL DEFAULT 'feature',
        title TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        client TEXT NOT NULL DEFAULT 'vl_web',
        app_version TEXT NOT NULL DEFAULT '',
        space_hint TEXT NOT NULL DEFAULT 'standard',
        semantic_hash TEXT NOT NULL DEFAULT '',
        votes_count INTEGER NOT NULL DEFAULT 1,
        status TEXT NOT NULL DEFAULT 'new',
        dev_note TEXT NOT NULL DEFAULT '',
        notion_page_id TEXT NOT NULL DEFAULT '',
        created_by TEXT NOT NULL DEFAULT '',
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )";
    if let Err(e) = sqlx::query(ddl).execute(pool).await {
        warn!("P2A 创建 feedback_tickets 表失败：{e}");
        return;
    }
    let _ = sqlx::query(
        "CREATE INDEX IF NOT EXISTS idx_feedback_semantic_hash ON feedback_tickets (semantic_hash)",
    )
    .execute(pool)
    .await;

    if get_state(pool, ANNOUNCEMENTS_KEY).await.ok().flatten().is_none() {
        let default_ann = json!({
            "version": format!("{VERSION}-p2a"),
            "title": "VL × Vela 共创通道已开启",
            "summary": "可在 AI 助手对话中直接提优化建议或报 Bug，提交前全程本地脱敏预览并自动归并统计。",
            "vote_url": "",
            "proposals": [
                { "id": "P-01", "title": "多 AI Provider 与 ChatGPT 设备码托管", "votes": 1, "status": "已上线" },
                { "id": "P-02", "title": "AI 对话操控 VL 设置与片单整理（P2B）", "votes": 1, "status": "规划中" },
                { "id": "P-03", "title": "VL ↔ Vela ↔ iCloud 增量同步与出门漫游（P3）", "votes": 1, "status": "规划中" }
            ]
        });
        let _ = set_state(pool, ANNOUNCEMENTS_KEY, &default_ann).await;
    }
}

/// 强脱敏网关（对齐 Vela `F-42`）：剥离密钥、口令、内网/Tailscale IP、NAS 路径及受保护空间片名。
pub fn sanitize_feedback_text(raw: &str, sensitive_space: bool) -> (String, Vec<String>) {
    let mut text = raw.trim().to_string();
    let mut redacted_kinds = BTreeSet::new();

    if RE_URL_CREDS.is_match(&text) {
        text = RE_URL_CREDS.replace_all(&text, "[REDACTED_URL]").into_owned();
        redacted_kinds.insert("带凭据URL".to_string());
    }
    if RE_SECRET_PREFIX.is_match(&text) {
        text = RE_SECRET_PREFIX.replace_all(&text, "[REDACTED_KEY]").into_owned();
        redacted_kinds.insert("密钥/Token".to_string());
    }
    if RE_AUTH_HEADER.is_match(&text) {
        text = RE_AUTH_HEADER.replace_all(&text, "[REDACTED_AUTH]").into_owned();
        redacted_kinds.insert("认证凭据".to_string());
    }
    if RE_PRIVATE_IP.is_match(&text) {
        text = RE_PRIVATE_IP.replace_all(&text, "[REDACTED_IP]").into_owned();
        redacted_kinds.insert("内网/组网IP".to_string());
    }
    if RE_LOCAL_PATH.is_match(&text) {
        text = RE_LOCAL_PATH.replace_all(&text, "[REDACTED_PATH]").into_owned();
        redacted_kinds.insert("本机/NAS路径".to_string());
    }
    if sensitive_space && RE_QUOTED_TITLE.is_match(&text) {
        text = RE_QUOTED_TITLE.replace_all(&text, "《[隐私片名已隐藏]》").into_owned();
        redacted_kinds.insert("受保护空间片名".to_string());
    }

    (text, redacted_kinds.into_iter().collect())
}

/// 计算语义去重指纹（同类别 + 核心词归一化集合哈希），用于重复反馈自动归并计数 `+1`。
pub fn compute_semantic_hash(kind: &str, title: &str) -> String {
    let mut tokens: BTreeSet<String> = BTreeSet::new();
    let low = title.to_ascii_lowercase();
    let mut ascii_buf = String::new();
    for ch in low.chars() {
        if ch.is_ascii_alphanumeric() {
            ascii_buf.push(ch);
        } else {
            if ascii_buf.len() >= 2 {
                tokens.insert(std::mem::take(&mut ascii_buf));
            } else {
                ascii_buf.clear();
            }
            if ('\u{4e00}'..='\u{9fff}').contains(&ch) {
                tokens.insert(ch.to_string());
            }
        }
    }
    if ascii_buf.len() >= 2 {
        tokens.insert(ascii_buf);
    }
    let norm = format!(
        "{}|{}",
        kind.trim().to_ascii_lowercase(),
        tokens.into_iter().collect::<Vec<_>>().join("")
    );
    md5_hex(norm.as_bytes())[..16].to_string()
}

/// 在 AI 聊片中检测用户是否在提功能优化建议 / 报 Bug / 反馈体验，命中则返回可编辑脱敏 `feedback_card`。
pub fn detect_feedback_intent(user_msg: &str, space: SpaceScope) -> Option<Value> {
    let trimmed = user_msg.trim();
    if trimmed.chars().count() < 4 {
        return None;
    }
    let low = trimmed.to_ascii_lowercase();
    let is_bug = ["bug", "报错", "崩溃", "闪退", "失败", "打不开", "加载不出", "异常", "错乱", "卡死", "不对"]
        .iter()
        .any(|k| low.contains(k));
    let is_feature = [
        "提建议", "建议", "优化", "希望增加", "能不能加", "能不能支持", "想要一个", "反馈给开发者",
        "功能优化", "提个需求", "改进", "体验不好", "太慢了", "反馈",
    ]
    .iter()
    .any(|k| low.contains(k));

    if !is_bug && !is_feature {
        return None;
    }
    let kind = if is_bug { "bug" } else { "feature" };
    let sensitive = !matches!(space, SpaceScope::Regular);
    let (sanitized, redacted) = sanitize_feedback_text(trimmed, sensitive);
    let title: String = sanitized.chars().take(48).collect();

    Some(json!({
        "kind": kind,
        "title": title,
        "description": sanitized,
        "space_hint": match space {
            SpaceScope::Regular => "standard",
            SpaceScope::Midnight => "extended",
            SpaceScope::Av => "private_vault",
        },
        "redacted_fields": redacted,
        "can_submit": true,
    }))
}

#[derive(Debug, Deserialize)]
struct SubmitTicketReq {
    #[serde(default = "default_kind")]
    kind: String,
    title: String,
    #[serde(default)]
    description: String,
    #[serde(default = "default_client")]
    client: String,
    #[serde(default)]
    app_version: String,
    #[serde(default)]
    space: Option<String>,
    #[serde(default)]
    adult_mode: Option<String>,
}

fn default_kind() -> String {
    "feature".into()
}
fn default_client() -> String {
    "vl_web".into()
}

fn normalize_kind(raw: &str) -> &'static str {
    match raw.trim().to_ascii_lowercase().as_str() {
        "bug" | "error" | "defect" => "bug",
        "ux" | "ui" | "design" => "ux",
        "other" => "other",
        _ => "feature",
    }
}

fn normalize_space_hint(space: Option<&str>, adult_mode: Option<&str>) -> (&'static str, bool) {
    let raw = space.or(adult_mode).unwrap_or("").trim().to_ascii_lowercase();
    match raw.as_str() {
        "av" | "private_vault" => ("private_vault", true),
        "midnight" | "only" | "extended" => ("extended", true),
        _ => ("standard", false),
    }
}

/// `POST /api/v1/feedback/preview` — 提交前明文展示脱敏结果。
async fn preview_sanitized_ticket(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<SubmitTicketReq>,
) -> VlResult<Json<Value>> {
    let _auth = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let kind = normalize_kind(&body.kind);
    let (space_hint, sensitive) = normalize_space_hint(
        body.space.as_deref(),
        body.adult_mode.as_deref(),
    );
    let (clean_title, mut r1) = sanitize_feedback_text(&body.title, sensitive);
    let (clean_desc, r2) = sanitize_feedback_text(&body.description, sensitive);
    for x in r2 {
        if !r1.contains(&x) {
            r1.push(x);
        }
    }
    Ok(Json(json!({
        "ok": true,
        "sanitized": {
            "kind": kind,
            "title": clean_title.chars().take(120).collect::<String>(),
            "description": clean_desc.chars().take(2000).collect::<String>(),
            "client": body.client.trim(),
            "app_version": if body.app_version.trim().is_empty() { VERSION } else { body.app_version.trim() },
            "space_hint": space_hint,
        },
        "redacted_fields": r1,
    })))
}

/// `POST /api/v1/feedback/tickets` — 二次脱敏 → 语义去重归并计数 → 落 Postgres → 异步双写可选 Notion 看板。
async fn submit_ticket(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<SubmitTicketReq>,
) -> VlResult<Json<Value>> {
    let auth = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let kind = normalize_kind(&body.kind);
    let header_space = headers.get("x-vela-space").and_then(|v| v.to_str().ok());
    let (space_hint, sensitive) = normalize_space_hint(
        header_space.or(body.space.as_deref()),
        body.adult_mode.as_deref(),
    );

    let (clean_title_full, mut redacted) = sanitize_feedback_text(&body.title, sensitive);
    let (clean_desc_full, r2) = sanitize_feedback_text(&body.description, sensitive);
    for x in r2 {
        if !redacted.contains(&x) {
            redacted.push(x);
        }
    }
    let clean_title: String = clean_title_full.chars().take(120).collect();
    let clean_desc: String = clean_desc_full.chars().take(2000).collect();
    if clean_title.trim().is_empty() {
        return Err(VlError::BadRequest("反馈标题不能为空".into()));
    }
    let client = if body.client.trim().is_empty() {
        "vl_web".to_string()
    } else {
        body.client.trim().chars().take(32).collect()
    };
    let app_ver = if body.app_version.trim().is_empty() {
        VERSION.to_string()
    } else {
        body.app_version.trim().chars().take(32).collect()
    };
    let shash = compute_semantic_hash(kind, &clean_title);

    // 查是否存在同类未完结工单 -> 自动归并热度 +1
    let existing: Option<FeedbackTicketRow> = sqlx::query_as(
        "SELECT ticket_id, kind, title, description, client, app_version, space_hint, \
                semantic_hash, votes_count, status, dev_note, notion_page_id, created_at, updated_at \
         FROM feedback_tickets \
         WHERE semantic_hash = $1 AND status NOT IN ('done', 'wontfix') \
         ORDER BY updated_at DESC LIMIT 1",
    )
    .bind(&shash)
    .fetch_optional(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查重反馈工单失败: {e}")))?;

    let (row, merged) = if let Some(cur) = existing {
        let next_desc = if !clean_desc.is_empty() && !cur.description.contains(&clean_desc) {
            format!("{}\n\n[追加反馈] {}", cur.description, clean_desc)
                .chars()
                .take(4000)
                .collect::<String>()
        } else {
            cur.description.clone()
        };
        let upd: FeedbackTicketRow = sqlx::query_as(
            "UPDATE feedback_tickets SET \
               votes_count = votes_count + 1, description = $2, updated_at = NOW() \
             WHERE ticket_id = $1 \
             RETURNING ticket_id, kind, title, description, client, app_version, space_hint, \
                       semantic_hash, votes_count, status, dev_note, notion_page_id, created_at, updated_at",
        )
        .bind(&cur.ticket_id)
        .bind(&next_desc)
        .fetch_one(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("归并反馈工单失败: {e}")))?;
        (upd, true)
    } else {
        let tid = format!("fb_{}", &Uuid::new_v4().simple().to_string()[..10]);
        let ins: FeedbackTicketRow = sqlx::query_as(
            "INSERT INTO feedback_tickets \
             (ticket_id, kind, title, description, client, app_version, space_hint, semantic_hash, created_by) \
             VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9) \
             RETURNING ticket_id, kind, title, description, client, app_version, space_hint, \
                       semantic_hash, votes_count, status, dev_note, notion_page_id, created_at, updated_at",
        )
        .bind(&tid)
        .bind(kind)
        .bind(&clean_title)
        .bind(&clean_desc)
        .bind(&client)
        .bind(&app_ver)
        .bind(space_hint)
        .bind(&shash)
        .bind(&auth.user.username)
        .fetch_one(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("保存反馈工单失败: {e}")))?;
        (ins, false)
    };

    // 异步双写可选 Notion 开发者看板（绝不阻塞或影响主工单落库）
    let pool_bg = st.pool.clone();
    let cfg_bg = st.cfg.clone();
    let row_bg = row.clone();
    tokio::spawn(async move {
        sync_ticket_to_notion_async(&pool_bg, &cfg_bg, &row_bg).await;
    });

    Ok(Json(json!({
        "ok": true,
        "merged": merged,
        "ticket": row,
        "redacted_fields": redacted,
        "message": if merged {
            format!("已归并到同类反馈（当前热度 {} 票），将同步统计给开发者", row.votes_count)
        } else {
            "脱敏反馈已提交并纳入开发者统计看板，感谢共创！".to_string()
        }
    })))
}

#[derive(Debug, Deserialize, Default)]
struct ListTicketsQuery {
    kind: Option<String>,
    status: Option<String>,
}

async fn list_tickets(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Query(q): Query<ListTicketsQuery>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;

    let mut rows: Vec<FeedbackTicketRow> = sqlx::query_as(
        "SELECT ticket_id, kind, title, description, client, app_version, space_hint, \
                semantic_hash, votes_count, status, dev_note, notion_page_id, created_at, updated_at \
         FROM feedback_tickets \
         ORDER BY votes_count DESC, updated_at DESC LIMIT 200",
    )
    .fetch_all(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询反馈工单失败: {e}")))?;

    let mut by_kind = serde_json::Map::new();
    let mut by_status = serde_json::Map::new();
    let mut total_votes: i64 = 0;
    for r in &rows {
        total_votes += r.votes_count as i64;
        let kc = by_kind.get(&r.kind).and_then(Value::as_i64).unwrap_or(0) + 1;
        by_kind.insert(r.kind.clone(), json!(kc));
        let sc = by_status.get(&r.status).and_then(Value::as_i64).unwrap_or(0) + 1;
        by_status.insert(r.status.clone(), json!(sc));
    }

    if let Some(k) = q.kind.as_deref().map(str::trim).filter(|s| !s.is_empty() && *s != "all") {
        rows.retain(|r| r.kind == k);
    }
    if let Some(s) = q.status.as_deref().map(str::trim).filter(|s| !s.is_empty() && *s != "all") {
        rows.retain(|r| r.status == s);
    }

    Ok(Json(json!({
        "ok": true,
        "total": rows.len(),
        "stats": {
            "total_tickets": rows.len(),
            "total_votes": total_votes,
            "by_kind": Value::Object(by_kind),
            "by_status": Value::Object(by_status),
        },
        "items": rows,
    })))
}

#[derive(Debug, Deserialize, Default)]
struct UpdateTicketReq {
    status: Option<String>,
    dev_note: Option<String>,
}

async fn update_ticket(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(ticket_id): Path<String>,
    Json(body): Json<UpdateTicketReq>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let tid = ticket_id.trim();
    let cur: FeedbackTicketRow = sqlx::query_as(
        "SELECT ticket_id, kind, title, description, client, app_version, space_hint, \
                semantic_hash, votes_count, status, dev_note, notion_page_id, created_at, updated_at \
         FROM feedback_tickets WHERE ticket_id = $1",
    )
    .bind(tid)
    .fetch_optional(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询反馈工单失败: {e}")))?
    .ok_or_else(|| VlError::NotFound("工单不存在".into()))?;

    let status = match body.status.as_deref().map(str::trim) {
        Some(s) if matches!(s, "new" | "triaged" | "planned" | "done" | "wontfix") => s.to_string(),
        Some(other) => return Err(VlError::BadRequest(format!("非法工单状态: {other}"))),
        None => cur.status.clone(),
    };
    let dev_note = body
        .dev_note
        .as_deref()
        .map(|s| s.trim().chars().take(1000).collect::<String>())
        .unwrap_or(cur.dev_note);

    let upd: FeedbackTicketRow = sqlx::query_as(
        "UPDATE feedback_tickets SET status = $2, dev_note = $3, updated_at = NOW() \
         WHERE ticket_id = $1 \
         RETURNING ticket_id, kind, title, description, client, app_version, space_hint, \
                   semantic_hash, votes_count, status, dev_note, notion_page_id, created_at, updated_at",
    )
    .bind(tid)
    .bind(&status)
    .bind(&dev_note)
    .fetch_one(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("更新反馈工单失败: {e}")))?;

    Ok(Json(json!({ "ok": true, "ticket": upd })))
}

// =============================================================================
// 可选 Notion 开发者统计看板配置 & 异步同步
// =============================================================================

async fn get_notion_config(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let raw = get_state(&st.pool, NOTION_CFG_KEY)
        .await?
        .unwrap_or_else(|| json!({}));
    let has_token = raw
        .get("token_enc")
        .and_then(Value::as_str)
        .map(|s| !s.trim().is_empty())
        .unwrap_or(false);
    Ok(Json(json!({
        "ok": true,
        "enabled": raw.get("enabled").and_then(Value::as_bool).unwrap_or(false),
        "has_token": has_token,
        "database_id": raw.get("database_id").and_then(Value::as_str).unwrap_or(""),
    })))
}

#[derive(Debug, Deserialize, Default)]
struct SaveNotionConfigReq {
    enabled: Option<bool>,
    token: Option<String>,
    database_id: Option<String>,
}

async fn save_notion_config(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<SaveNotionConfigReq>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let cur = get_state(&st.pool, NOTION_CFG_KEY)
        .await?
        .unwrap_or_else(|| json!({}));
    let token_enc = match body.token.as_deref().map(str::trim) {
        Some(t) if !t.is_empty() => encrypt_value(Some(&st.cfg.secret_dir), t)
            .map_err(|e| VlError::Internal(format!("加密 Notion Token 失败: {e}")))?,
        _ => cur
            .get("token_enc")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string(),
    };
    let database_id = body
        .database_id
        .as_deref()
        .map(str::trim)
        .unwrap_or_else(|| cur.get("database_id").and_then(Value::as_str).unwrap_or(""))
        .to_string();
    let enabled = body
        .enabled
        .unwrap_or_else(|| cur.get("enabled").and_then(Value::as_bool).unwrap_or(false));
    set_state(
        &st.pool,
        NOTION_CFG_KEY,
        &json!({
            "enabled": enabled,
            "token_enc": token_enc,
            "database_id": database_id,
        }),
    )
    .await?;
    Ok(Json(json!({
        "ok": true,
        "enabled": enabled,
        "has_token": !token_enc.is_empty(),
        "database_id": database_id,
    })))
}

async fn sync_ticket_to_notion_async(
    pool: &PgPool,
    cfg: &vl_core::AppConfig,
    row: &FeedbackTicketRow,
) {
    let raw = match get_state(pool, NOTION_CFG_KEY).await {
        Ok(Some(v)) => v,
        _ => return,
    };
    if !raw.get("enabled").and_then(Value::as_bool).unwrap_or(false) {
        return;
    }
    let db_id = raw
        .get("database_id")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    let tok_enc = raw
        .get("token_enc")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    if db_id.is_empty() || tok_enc.is_empty() {
        return;
    }
    let token = decrypt_value(Some(&cfg.secret_dir), tok_enc);
    if token.trim().is_empty() {
        return;
    }
    let Ok(client) = reqwest::Client::builder()
        .timeout(Duration::from_secs(15))
        .build()
    else {
        return;
    };

    if !row.notion_page_id.trim().is_empty() {
        let url = format!("https://api.notion.com/v1/pages/{}", row.notion_page_id.trim());
        let _ = client
            .patch(&url)
            .bearer_auth(token.trim())
            .header("Notion-Version", "2022-06-28")
            .json(&json!({
                "properties": {
                    "Votes": { "number": row.votes_count }
                }
            }))
            .send()
            .await;
        return;
    }

    let payload = json!({
        "parent": { "database_id": db_id },
        "properties": {
            "Title": { "title": [{ "text": { "content": row.title } }] },
            "Kind": { "select": { "name": row.kind } },
            "Status": { "select": { "name": row.status } },
            "Votes": { "number": row.votes_count },
            "Client": { "rich_text": [{ "text": { "content": format!("{} {}", row.client, row.app_version) } }] },
            "TicketID": { "rich_text": [{ "text": { "content": row.ticket_id } }] }
        },
        "children": [
            {
                "object": "block",
                "type": "paragraph",
                "paragraph": {
                    "rich_text": [{ "type": "text", "text": { "content": row.description.chars().take(1800).collect::<String>() } }]
                }
            }
        ]
    });
    match client
        .post("https://api.notion.com/v1/pages")
        .bearer_auth(token.trim())
        .header("Notion-Version", "2022-06-28")
        .json(&payload)
        .send()
        .await
    {
        Ok(resp) if resp.status().is_success() => {
            if let Ok(v) = resp.json::<Value>().await {
                if let Some(pid) = v.get("id").and_then(Value::as_str) {
                    let _ = sqlx::query(
                        "UPDATE feedback_tickets SET notion_page_id = $2 WHERE ticket_id = $1",
                    )
                    .bind(&row.ticket_id)
                    .bind(pid)
                    .execute(pool)
                    .await;
                    info!(ticket_id = %row.ticket_id, "脱敏反馈已同步至 Notion 开发者看板");
                }
            }
        }
        Ok(resp) => {
            warn!(status = resp.status().as_u16(), "同步反馈至 Notion 返回非 2xx（已保留本地 Postgres 工单）");
        }
        Err(e) => {
            warn!("同步反馈至 Notion 网络失败（已保留本地 Postgres 工单）：{e}");
        }
    }
}

// =============================================================================
// F-50 共创轻公告（GET 只读 + Admin PUT）
// =============================================================================

async fn get_announcements(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
) -> VlResult<Json<Value>> {
    let _auth = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let val = get_state(&st.pool, ANNOUNCEMENTS_KEY)
        .await?
        .unwrap_or_else(|| {
            json!({
                "version": format!("{VERSION}-p2a"),
                "title": "VL × Vela 共创通道",
                "summary": "欢迎通过 AI 助手或反馈入口提出建议与 Bug",
                "vote_url": "",
                "proposals": [],
            })
        });
    Ok(Json(val))
}

#[derive(Debug, Deserialize)]
struct SaveAnnouncementsReq {
    version: String,
    title: String,
    #[serde(default)]
    summary: String,
    #[serde(default)]
    vote_url: String,
    #[serde(default)]
    proposals: Vec<Value>,
}

async fn save_announcements(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<SaveAnnouncementsReq>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let next = json!({
        "version": body.version.trim(),
        "title": body.title.trim(),
        "summary": body.summary.trim(),
        "vote_url": body.vote_url.trim(),
        "proposals": body.proposals,
    });
    set_state(&st.pool, ANNOUNCEMENTS_KEY, &next).await?;
    Ok(Json(json!({ "ok": true, "announcements": next })))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sanitizer_strips_secrets_ips_paths_and_private_titles() {
        let raw = "访问 http://admin:pass123@192.168.31.107:18097 报错，\
                   path=/volume2/docker/secret/a.mkv key=sk-abcdefghijkl123456 \
                   片名《私密测试电影》在 100.81.109.17:18097 打不开";
        let (clean, redacted) = sanitize_feedback_text(raw, true);
        assert!(!clean.contains("pass123"));
        assert!(!clean.contains("192.168.31.107"));
        assert!(!clean.contains("100.81.109.17"));
        assert!(!clean.contains("/volume2/"));
        assert!(!clean.contains("sk-abcdefghijkl123456"));
        assert!(!clean.contains("私密测试电影"));
        assert!(redacted.len() >= 4);
    }

    #[test]
    fn semantic_hash_deduplicates_similar_feedback_titles() {
        let h1 = compute_semantic_hash("feature", "希望支持 123 云盘挂载！");
        let h2 = compute_semantic_hash("feature", "希望支持123云盘挂载");
        let h3 = compute_semantic_hash("bug", "希望支持 123 云盘挂载");
        assert_eq!(h1, h2);
        assert_ne!(h1, h3);
    }

    #[test]
    fn detects_bug_and_feature_intent_in_chat() {
        let bug = detect_feedback_intent("播放界面点击收藏后报错了，反馈给开发者", SpaceScope::Regular)
            .expect("should detect bug");
        assert_eq!(bug["kind"], "bug");
        assert!(detect_feedback_intent("今晚推荐一部科幻片", SpaceScope::Regular).is_none());
    }
}
