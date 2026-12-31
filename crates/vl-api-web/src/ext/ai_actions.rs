//! P2B AI 对话双域 `action_card` 操控、分级确认、后台进度任务与可逆回滚引擎。
//!
//! 严格对齐 `vl-vela-interaction-v2.md` §3 安全边界与红线：
//! - 分级：`L0` 只读直接回答；`L1` 常规写（改 VL 设置/片单/分类 或 Vela 本地非敏感设置）需 `action_card` 确认 + 可撤销；
//!   `L2` 高危写（NAS 媒体根路径内文件重命名/归集、批量墓碑隔离）强制 `is_admin=true` + Dry-run 完整路径 diff + 审计日志 + 可逆回滚；
//! - 绝对禁区（代码级硬编码）：
//!   1. 严禁物理 `rm` / 删除源文件（一切“删除”语义降级为可逆 VL 墓碑）；
//!   2. NAS 文件移动严格限定在管理员显式登记的媒体根路径内，拒绝 `..`、空字节与逃逸符号链接；
//!   3. `vela_client` 仅允许白名单内非敏感设置键，硬编码禁止密码/伪装码/解锁/清库/导出凭据；
//!   4. 三空间严格作用域：确认时校验空间一致，切换空间自动拒绝跨空间执行。

use std::collections::HashMap;
use std::net::SocketAddr;
use std::path::{Component, Path as StdPath, PathBuf};

use axum::extract::{ConnectInfo, Extension, Path, Query, State};
use axum::http::HeaderMap;
use axum::routing::{get, post};
use axum::{Json, Router};
use chrono::{DateTime, Duration, Utc};
use serde::Deserialize;
use serde_json::{json, Value};
use sqlx::{FromRow, PgPool};
use tracing::{info, warn};
use uuid::Uuid;
use vl_core::{SpaceScope, VlError, VlResult};
use vl_db::repo::app_state::{get_state, set_state};

use crate::WebState;

use super::common::{enforce_space_access, require_admin, require_auth};

const MEDIA_ROOTS_STATE_KEY: &str = "ai_media_roots";
const ACTION_TTL_MINUTES: i64 = 15;

/// Vela 客户端允许 AI 提议修改的白名单前缀（§3.2 非敏感设置）。
const ALLOWED_VELA_PREFIXES: &[&str] = &[
    "playback.",
    "subtitle.",
    "danmaku.",
    "hud.",
    "home.",
    "keepalive.",
    "cache.",
    "audio.",
    "display.",
    "kids.direct_to_library",
];

/// 硬编码禁区关键词（命中任意一项立即拦截，绝不下发或执行）。
const FORBIDDEN_VELA_KEYWORDS: &[&str] = &[
    "password",
    "passwd",
    "passcode",
    "pin",
    "disguise",
    "unlock",
    "privacy",
    "wipe",
    "reset_all",
    "clear_all",
    "delete_all",
    "export_secret",
    "token",
    "keychain",
    "vault",
    "secret",
    "credential",
    "private_key",
];

/// 允许 AI 通过 `update_vl_setting` 修改的 VL 常规配置键白名单。
const ALLOWED_VL_SETTING_KEYS: &[&str] = &[
    "av_display_settings",
    "cover_style_settings",
    "sync_policy_settings",
];

pub fn router() -> Router<WebState> {
    Router::new()
        .route("/api/v1/ai/actions", get(list_actions))
        .route("/api/v1/ai/actions/propose", post(propose_action_endpoint))
        .route("/api/v1/ai/actions/:action_id/confirm", post(confirm_action))
        .route("/api/v1/ai/actions/:action_id/rollback", post(rollback_action))
        .route("/api/v1/ai/jobs/:job_id", get(get_job_status))
        .route(
            "/api/v1/ai/media-roots",
            get(get_media_roots).post(save_media_roots),
        )
}

/// P2B 启动幂等建表：`ai_actions` + `ai_jobs`。
pub async fn run_p2b_ai_actions_migration(pool: &PgPool) {
    let ddl_actions = "CREATE TABLE IF NOT EXISTS ai_actions (
        action_id TEXT PRIMARY KEY,
        target TEXT NOT NULL DEFAULT 'vl_server',
        risk_level TEXT NOT NULL DEFAULT 'L1',
        space TEXT NOT NULL DEFAULT 'standard',
        title TEXT NOT NULL,
        summary TEXT NOT NULL DEFAULT '',
        requires_admin BOOLEAN NOT NULL DEFAULT FALSE,
        reversible BOOLEAN NOT NULL DEFAULT TRUE,
        status TEXT NOT NULL DEFAULT 'pending',
        op_type TEXT NOT NULL DEFAULT '',
        payload_json JSONB NOT NULL DEFAULT '{}'::jsonb,
        diff_items_json JSONB NOT NULL DEFAULT '[]'::jsonb,
        client_ops_json JSONB NOT NULL DEFAULT '[]'::jsonb,
        rollback_json JSONB NOT NULL DEFAULT '{}'::jsonb,
        created_by TEXT NOT NULL DEFAULT '',
        expires_at TIMESTAMPTZ NOT NULL,
        executed_at TIMESTAMPTZ,
        rolled_back_at TIMESTAMPTZ,
        audit_log JSONB NOT NULL DEFAULT '[]'::jsonb,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )";
    if let Err(e) = sqlx::query(ddl_actions).execute(pool).await {
        warn!("P2B 创建 ai_actions 表失败：{e}");
        return;
    }

    let ddl_jobs = "CREATE TABLE IF NOT EXISTS ai_jobs (
        job_id TEXT PRIMARY KEY,
        action_id TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'running',
        progress_pct INTEGER NOT NULL DEFAULT 0,
        processed INTEGER NOT NULL DEFAULT 0,
        total INTEGER NOT NULL DEFAULT 0,
        message TEXT NOT NULL DEFAULT '',
        result_json JSONB NOT NULL DEFAULT '{}'::jsonb,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )";
    if let Err(e) = sqlx::query(ddl_jobs).execute(pool).await {
        warn!("P2B 创建 ai_jobs 表失败：{e}");
    }
}

pub fn space_to_vela_wire(space: SpaceScope) -> &'static str {
    match space {
        SpaceScope::Regular => "standard",
        SpaceScope::Midnight => "extended",
        SpaceScope::Av => "private_vault",
    }
}

pub fn vela_wire_to_space(raw: &str) -> SpaceScope {
    match raw.trim().to_ascii_lowercase().as_str() {
        "private_vault" | "av" | "only" => SpaceScope::Av,
        "extended" | "midnight" | "include" => SpaceScope::Midnight,
        _ => SpaceScope::Regular,
    }
}

/// 校验 Vela 客户端设置键是否属于安全白名单（代码级硬编码禁区）。
pub fn is_allowed_vela_client_key(key: &str) -> bool {
    let k = key.trim().to_ascii_lowercase();
    if k.is_empty() || k.len() > 96 {
        return false;
    }
    if !k
        .chars()
        .all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-'))
    {
        return false;
    }
    for bad in FORBIDDEN_VELA_KEYWORDS {
        if k.contains(bad) {
            return false;
        }
    }
    ALLOWED_VELA_PREFIXES
        .iter()
        .any(|p| k == *p || k.starts_with(p))
}

/// 校验待操作的 NAS 文件路径是否严格位于管理员登记的媒体根路径内（禁止 `..`、相对路径与符号链接逃逸）。
pub fn validate_media_root_path(allowed_roots: &[String], candidate: &str) -> Result<PathBuf, String> {
    if allowed_roots.is_empty() {
        return Err("尚未在设置中心登记任何允许 AI 整理的 NAS 媒体根路径（Fail-Closed 已拦截）".into());
    }
    let raw = candidate.trim();
    if raw.is_empty() || raw.contains('\0') {
        return Err("文件路径为空或包含非法空字节".into());
    }
    let p = StdPath::new(raw);
    if !p.is_absolute() {
        return Err("仅允许绝对路径".into());
    }
    for comp in p.components() {
        if matches!(comp, Component::ParentDir) {
            return Err("路径禁止包含目录穿越符 `..`".into());
        }
    }

    // 规范化比对（若目标文件尚未创建，则对其已存在的父目录做 canonicalize 防符号链接逃逸）
    let resolved_candidate = if p.exists() {
        std::fs::canonicalize(p).map_err(|e| format!("解析源路径失败: {e}"))?
    } else if let Some(parent) = p.parent() {
        if parent.exists() {
            let cp = std::fs::canonicalize(parent).map_err(|e| format!("解析父目录失败: {e}"))?;
            match p.file_name() {
                Some(name) => cp.join(name),
                None => return Err("目标路径缺少文件名".into()),
            }
        } else {
            p.to_path_buf()
        }
    } else {
        return Err("无效路径".into());
    };

    for root_raw in allowed_roots {
        let rt = root_raw.trim();
        if rt.is_empty() {
            continue;
        }
        let rp = StdPath::new(rt);
        if !rp.is_absolute() {
            continue;
        }
        let canon_root = std::fs::canonicalize(rp).unwrap_or_else(|_| rp.to_path_buf());
        if resolved_candidate.starts_with(&canon_root) && resolved_candidate != canon_root {
            return Ok(resolved_candidate);
        }
    }

    Err("目标路径不在管理员登记的合法媒体根路径内，已拒绝执行".into())
}

async fn load_media_roots(pool: &PgPool) -> Vec<String> {
    let mut roots: Vec<String> = get_state(pool, MEDIA_ROOTS_STATE_KEY)
        .await
        .ok()
        .flatten()
        .and_then(|v| v.get("roots").and_then(Value::as_array).cloned())
        .map(|arr| {
            arr.into_iter()
                .filter_map(|v| v.as_str().map(|s| s.trim().to_string()))
                .filter(|s| s.starts_with('/') && !s.contains(".."))
                .collect()
        })
        .unwrap_or_default();

    if let Ok(env_roots) = std::env::var("VL_MEDIA_ROOTS") {
        for part in env_roots.split(',') {
            let t = part.trim();
            if t.starts_with('/') && !t.contains("..") && !roots.iter().any(|r| r == t) {
                roots.push(t.to_string());
            }
        }
    }
    roots
}

#[derive(Debug, Clone, FromRow)]
struct AiActionRow {
    action_id: String,
    target: String,
    risk_level: String,
    space: String,
    title: String,
    summary: String,
    requires_admin: bool,
    reversible: bool,
    status: String,
    op_type: String,
    payload_json: Value,
    diff_items_json: Value,
    client_ops_json: Value,
    rollback_json: Value,
    created_by: String,
    expires_at: DateTime<Utc>,
    executed_at: Option<DateTime<Utc>>,
    rolled_back_at: Option<DateTime<Utc>>,
    audit_log: Value,
    created_at: DateTime<Utc>,
}

fn action_card_json(row: &AiActionRow) -> Value {
    json!({
        "action_id": row.action_id,
        "target": row.target,
        "risk_level": row.risk_level,
        "space": row.space,
        "title": row.title,
        "summary": row.summary,
        "requires_admin": row.requires_admin,
        "reversible": row.reversible,
        "status": row.status,
        "op_type": row.op_type,
        "expires_at": row.expires_at.to_rfc3339(),
        "executed_at": row.executed_at.map(|d| d.to_rfc3339()),
        "rolled_back_at": row.rolled_back_at.map(|d| d.to_rfc3339()),
        "diff_items": row.diff_items_json,
        "client_ops": row.client_ops_json,
        "created_at": row.created_at.to_rfc3339(),
    })
}

#[derive(Debug, Deserialize)]
pub struct ProposeActionReq {
    #[serde(default = "default_target")]
    pub target: String,
    #[serde(default)]
    pub op_type: String,
    #[serde(default)]
    pub title: String,
    #[serde(default)]
    pub summary: String,
    #[serde(default)]
    pub space: Option<String>,
    #[serde(default)]
    pub payload: Value,
    #[serde(default)]
    pub client_ops: Vec<Value>,
}

fn default_target() -> String {
    "vl_server".into()
}

/// 统一校验并落盘一条待确认的 `action_card`（供 `/propose` 接口与 AI 聊片自动提议复用）。
pub async fn create_validated_action(
    pool: &PgPool,
    created_by: &str,
    space: SpaceScope,
    req: &ProposeActionReq,
) -> VlResult<Value> {
    let target = match req.target.trim().to_ascii_lowercase().as_str() {
        "vela_client" => "vela_client",
        _ => "vl_server",
    };
    let op_type = req.op_type.trim().to_ascii_lowercase();
    let space_wire = space_to_vela_wire(space);

    let mut risk_level = "L1";
    let mut requires_admin = false;
    let mut reversible = true;
    let mut diff_items: Vec<Value> = Vec::new();
    let mut clean_client_ops: Vec<Value> = Vec::new();
    let mut clean_payload = req.payload.clone();
    let mut title = req.title.trim().to_string();
    let mut summary = req.summary.trim().to_string();

    if target == "vela_client" || op_type == "vela_client_settings" {
        if req.client_ops.is_empty() {
            return Err(VlError::BadRequest("vela_client 操作必须包含至少一条 client_ops".into()));
        }
        for op in &req.client_ops {
            let key = op
                .get("setting_key")
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim();
            if !is_allowed_vela_client_key(key) {
                return Err(VlError::Forbidden(format!(
                    "安全红线拦截：禁止 AI 修改敏感或未授权客户端设置键 `{key}`"
                )));
            }
            let val = op.get("value").cloned().unwrap_or(Value::Null);
            let label = op
                .get("label")
                .and_then(Value::as_str)
                .unwrap_or(key)
                .to_string();
            let before = op
                .get("before")
                .and_then(Value::as_str)
                .unwrap_or("当前设置")
                .to_string();
            clean_client_ops.push(json!({
                "setting_key": key,
                "value": val,
                "label": label,
            }));
            diff_items.push(json!({
                "label": label,
                "before": before,
                "after": format!("{val}"),
            }));
        }
        if title.is_empty() {
            title = "调整 Vela 播放器本地设置".into();
        }
        if summary.is_empty() {
            summary = format!("将调整 {} 项 Vela 非敏感播放/显示设置（可随时撤销）", clean_client_ops.len());
        }
    } else {
        match op_type.as_str() {
            "create_playlist" => {
                let name = clean_payload
                    .get("name")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .trim()
                    .to_string();
                if name.is_empty() || name.chars().count() > 64 {
                    return Err(VlError::BadRequest("片单名称须为 1~64 字符".into()));
                }
                let wids: Vec<String> = clean_payload
                    .get("work_ids")
                    .and_then(Value::as_array)
                    .map(|arr| {
                        arr.iter()
                            .filter_map(Value::as_str)
                            .filter(|s| Uuid::parse_str(s.trim()).is_ok())
                            .map(|s| s.trim().to_string())
                            .take(80)
                            .collect()
                    })
                    .unwrap_or_default();
                clean_payload = json!({
                    "name": name,
                    "description": clean_payload.get("description").and_then(Value::as_str).unwrap_or("").trim(),
                    "work_ids": wids,
                });
                diff_items.push(json!({
                    "label": "新建片单",
                    "before": "无",
                    "after": format!("《{}》（{} 部作品）", name, wids.len()),
                }));
                if title.is_empty() {
                    title = format!("新建片单「{name}」");
                }
                if summary.is_empty() {
                    summary = format!("创建自定义片单「{name}」并加入 {} 部当前空间作品", wids.len());
                }
            }
            "rename_playlist" => {
                let cid_raw = clean_payload
                    .get("collection_id")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .trim();
                let cid = Uuid::parse_str(cid_raw)
                    .map_err(|_| VlError::BadRequest("collection_id 无效".into()))?;
                let new_name = clean_payload
                    .get("name")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .trim();
                if new_name.is_empty() || new_name.chars().count() > 64 {
                    return Err(VlError::BadRequest("新片单名称须为 1~64 字符".into()));
                }
                let old_name: Option<(String,)> =
                    sqlx::query_as("SELECT name FROM collections WHERE collection_id = $1")
                        .bind(cid)
                        .fetch_optional(pool)
                        .await
                        .map_err(|e| VlError::Db(format!("查询片单失败: {e}")))?;
                let Some((before_name,)) = old_name else {
                    return Err(VlError::NotFound("目标片单不存在".into()));
                };
                diff_items.push(json!({
                    "label": "片单改名",
                    "before": before_name,
                    "after": new_name,
                }));
                if title.is_empty() {
                    title = format!("重命名片单为「{new_name}」");
                }
            }
            "update_work_category" => {
                let wid_raw = clean_payload
                    .get("work_id")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .trim();
                let wid = Uuid::parse_str(wid_raw)
                    .map_err(|_| VlError::BadRequest("work_id 无效".into()))?;
                let new_cat = clean_payload
                    .get("primary_category")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .trim();
                if new_cat.is_empty() {
                    return Err(VlError::BadRequest("primary_category 不能为空".into()));
                }
                let row_opt: Option<(String, String)> = sqlx::query_as(
                    "SELECT canonical_title, COALESCE(primary_category, '') FROM works WHERE work_id = $1",
                )
                .bind(wid)
                .fetch_optional(pool)
                .await
                .map_err(|e| VlError::Db(format!("查询作品失败: {e}")))?;
                let Some((wtitle, old_cat)) = row_opt else {
                    return Err(VlError::NotFound("作品不存在".into()));
                };
                diff_items.push(json!({
                    "label": format!("作品分类《{}》", wtitle),
                    "before": if old_cat.is_empty() { "未分类" } else { &old_cat },
                    "after": new_cat,
                }));
                if title.is_empty() {
                    title = format!("调整《{wtitle}》分类为「{new_cat}」");
                }
            }
            "update_vl_setting" => {
                requires_admin = true;
                let key = clean_payload
                    .get("state_key")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .trim();
                if !ALLOWED_VL_SETTING_KEYS.contains(&key) {
                    return Err(VlError::Forbidden(format!(
                        "安全白名单拦截：不允许 AI 修改 VL 核心配置键 `{key}`"
                    )));
                }
                let patch_val = clean_payload.get("patch").cloned().unwrap_or_else(|| json!({}));
                if !patch_val.is_object() {
                    return Err(VlError::BadRequest("patch 必须为 JSON 对象".into()));
                }
                let before_val = get_state(pool, key).await?.unwrap_or_else(|| json!({}));
                if let Some(obj) = patch_val.as_object() {
                    for (k, v) in obj {
                        let b = before_val.get(k).cloned().unwrap_or(Value::Null);
                        diff_items.push(json!({
                            "label": format!("{key}.{k}"),
                            "before": format!("{b}"),
                            "after": format!("{v}"),
                        }));
                    }
                }
                if title.is_empty() {
                    title = format!("修改 VL 配置（{key}）");
                }
            }
            "tombstone_works" => {
                risk_level = "L2";
                requires_admin = true;
                let wids: Vec<String> = clean_payload
                    .get("work_ids")
                    .and_then(Value::as_array)
                    .map(|arr| {
                        arr.iter()
                            .filter_map(Value::as_str)
                            .filter(|s| Uuid::parse_str(s.trim()).is_ok())
                            .map(|s| s.trim().to_string())
                            .take(100)
                            .collect()
                    })
                    .unwrap_or_default();
                if wids.is_empty() {
                    return Err(VlError::BadRequest("work_ids 不能为空".into()));
                }
                diff_items.push(json!({
                    "label": "移入 VL 墓碑回收区（不删除物理文件）",
                    "before": format!("{} 部在库作品", wids.len()),
                    "after": "软隔离至回收站（可一键撤销恢复）",
                }));
                if title.is_empty() {
                    title = format!("批量隔离 {} 部作品至回收站（不删源文件）", wids.len());
                }
            }
            "nas_file_organize" => {
                risk_level = "L2";
                requires_admin = true;
                let roots = load_media_roots(pool).await;
                let moves = clean_payload
                    .get("moves")
                    .and_then(Value::as_array)
                    .cloned()
                    .unwrap_or_default();
                if moves.is_empty() || moves.len() > 200 {
                    return Err(VlError::BadRequest("moves 须包含 1~200 条文件移动项".into()));
                }
                let mut validated_moves = Vec::with_capacity(moves.len());
                for m in &moves {
                    let src = m.get("src").and_then(Value::as_str).unwrap_or("").trim();
                    let dst = m.get("dst").and_then(Value::as_str).unwrap_or("").trim();
                    let op_name = m.get("op").and_then(Value::as_str).unwrap_or("move").trim();
                    if op_name.eq_ignore_ascii_case("delete") || op_name.eq_ignore_ascii_case("rm") {
                        return Err(VlError::Forbidden(
                            "安全红线拦截：严禁物理删除 NAS 源文件！请改用 VL 墓碑隔离".into(),
                        ));
                    }
                    let v_src = validate_media_root_path(&roots, src).map_err(VlError::Forbidden)?;
                    let v_dst = validate_media_root_path(&roots, dst).map_err(VlError::Forbidden)?;
                    validated_moves.push(json!({
                        "src": v_src.to_string_lossy(),
                        "dst": v_dst.to_string_lossy(),
                    }));
                    diff_items.push(json!({
                        "label": "移动/归集文件",
                        "before": v_src.to_string_lossy(),
                        "after": v_dst.to_string_lossy(),
                    }));
                }
                clean_payload = json!({ "moves": validated_moves });
                if title.is_empty() {
                    title = format!("NAS 目录归集整理（{} 个文件）", validated_moves.len());
                }
                if summary.is_empty() {
                    summary = "仅在管理员登记的合法媒体根路径内移动/重命名，零删除且支持完整一键回滚".into();
                }
            }
            "delete_files" | "rm" | "remove" => {
                return Err(VlError::Forbidden(
                    "安全红线拦截：绝对禁止 AI 物理删除 NAS 文件，请改用可逆墓碑隔离（tombstone_works）".into(),
                ));
            }
            _ => {
                reversible = true;
                return Err(VlError::BadRequest(format!("不支持的操作类型：{op_type}")));
            }
        }
    }

    let action_id = format!("act_{}", &Uuid::new_v4().simple().to_string()[..12]);
    let expires_at = Utc::now() + Duration::minutes(ACTION_TTL_MINUTES);
    let init_audit = json!([{
        "at": Utc::now().to_rfc3339(),
        "event": "proposed",
        "by": created_by,
        "space": space_wire,
        "risk_level": risk_level,
    }]);

    sqlx::query(
        "INSERT INTO ai_actions \
         (action_id, target, risk_level, space, title, summary, requires_admin, reversible, status, \
          op_type, payload_json, diff_items_json, client_ops_json, rollback_json, created_by, expires_at, audit_log) \
         VALUES ($1,$2,$3,$4,$5,$6,$7,$8,'pending',$9,$10,$11,$12,'{}'::jsonb,$13,$14,$15)",
    )
    .bind(&action_id)
    .bind(target)
    .bind(risk_level)
    .bind(space_wire)
    .bind(&title)
    .bind(&summary)
    .bind(requires_admin)
    .bind(reversible)
    .bind(if target == "vela_client" { "vela_client_settings" } else { &op_type })
    .bind(&clean_payload)
    .bind(Value::Array(diff_items.clone()))
    .bind(Value::Array(clean_client_ops.clone()))
    .bind(created_by)
    .bind(expires_at)
    .bind(&init_audit)
    .execute(pool)
    .await
    .map_err(|e| VlError::Db(format!("保存 AI 动作提案失败: {e}")))?;

    Ok(json!({
        "action_id": action_id,
        "target": target,
        "risk_level": risk_level,
        "space": space_wire,
        "title": title,
        "summary": summary,
        "requires_admin": requires_admin,
        "reversible": reversible,
        "status": "pending",
        "op_type": if target == "vela_client" { "vela_client_settings" } else { &op_type },
        "expires_at": expires_at.to_rfc3339(),
        "diff_items": diff_items,
        "client_ops": clean_client_ops,
    }))
}

/// 在 AI 聊片中检测或解析 LLM 返回的结构化动作提案，经全部安全白名单检验后落盘返回 `action_card`。
pub async fn maybe_propose_chat_action(
    pool: &PgPool,
    created_by: &str,
    space: SpaceScope,
    user_msg: &str,
    llm_action: Option<&Value>,
    idx_to_meta: &HashMap<usize, Value>,
) -> Option<Value> {
    // 1. 优先尝试解析模型显式提议的 action
    if let Some(act) = llm_action.filter(|v| v.is_object()) {
        let target = act
            .get("target")
            .and_then(Value::as_str)
            .unwrap_or("vl_server")
            .to_string();
        let op_type = act
            .get("op_type")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        let mut payload = act.get("payload").cloned().unwrap_or_else(|| json!({}));
        // 若模型在 create_playlist 里给的是 picks_idx 列表，自动映射为真实 work_ids
        if op_type == "create_playlist" {
            if let Some(idxs) = payload.get("pick_idxs").and_then(Value::as_array) {
                let wids: Vec<Value> = idxs
                    .iter()
                    .filter_map(Value::as_u64)
                    .filter_map(|i| idx_to_meta.get(&(i as usize)))
                    .filter_map(|m| m.get("work_id").cloned())
                    .collect();
                if let Some(obj) = payload.as_object_mut() {
                    obj.insert("work_ids".into(), Value::Array(wids));
                }
            }
        }
        let client_ops = act
            .get("client_ops")
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default();
        let req = ProposeActionReq {
            target,
            op_type,
            title: act.get("title").and_then(Value::as_str).unwrap_or("").to_string(),
            summary: act.get("summary").and_then(Value::as_str).unwrap_or("").to_string(),
            space: Some(space_to_vela_wire(space).to_string()),
            payload,
            client_ops,
        };
        if let Ok(card) = create_validated_action(pool, created_by, space, &req).await {
            return Some(card);
        }
    }

    // 2. 确定性快速意图识别（高频安全设置调整，确保零幻觉 100% 命中白名单）
    if let Some(req) = detect_deterministic_action(user_msg) {
        if let Ok(card) = create_validated_action(pool, created_by, space, &req).await {
            return Some(card);
        }
    }
    None
}

fn detect_deterministic_action(user_msg: &str) -> Option<ProposeActionReq> {
    let low = user_msg.to_ascii_lowercase();
    // 蜂窝网络限流画质设置
    if (low.contains("5g") || low.contains("蜂窝") || low.contains("流量"))
        && (low.contains("1080") || low.contains("720") || low.contains("4k") || low.contains("画质"))
    {
        let res_val = if low.contains("720") {
            "720p"
        } else if low.contains("4k") {
            "2160p"
        } else {
            "1080p"
        };
        return Some(ProposeActionReq {
            target: "vela_client".into(),
            op_type: "vela_client_settings".into(),
            title: format!("将蜂窝网络最高播放画质设为 {res_val}"),
            summary: "仅修改 Vela 本地播放限流策略，随时可撤销".into(),
            space: None,
            payload: json!({}),
            client_ops: vec![json!({
                "setting_key": "playback.cellular_max_resolution",
                "value": res_val,
                "label": "蜂窝网络最高画质",
                "before": "默认设置",
            })],
        });
    }
    // 封面工坊风格切换（VL 服务端 L1 设置）
    if (low.contains("封面风格") || low.contains("媒体库封面")) && (low.contains("月洞") || low.contains("叠影")) {
        let style = if low.contains("叠影") { "stack" } else { "arch" };
        let label = if style == "stack" { "叠影风 (stack)" } else { "月洞风 (arch)" };
        return Some(ProposeActionReq {
            target: "vl_server".into(),
            op_type: "update_vl_setting".into(),
            title: format!("切换媒体库封面风格为「{label}」"),
            summary: "更新 VL 封面工坊一级样式设置（支持一键回滚）".into(),
            space: None,
            payload: json!({
                "state_key": "cover_style_settings",
                "patch": { "primary": style },
            }),
            client_ops: vec![],
        });
    }
    None
}

// =============================================================================
// HTTP 处理器：列表 / 提议 / 确认执行 / 一键回滚 / 进度查询 / 媒体根路径管理
// =============================================================================

#[derive(Debug, Deserialize, Default)]
struct ListActionsQuery {
    limit: Option<i64>,
}

async fn list_actions(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Query(q): Query<ListActionsQuery>,
) -> VlResult<Json<Value>> {
    let auth = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let limit = q.limit.unwrap_or(30).clamp(1, 100);
    let rows: Vec<AiActionRow> = if auth.is_admin() {
        sqlx::query_as(
            "SELECT action_id, target, risk_level, space, title, summary, requires_admin, reversible, \
                    status, op_type, payload_json, diff_items_json, client_ops_json, rollback_json, \
                    created_by, expires_at, executed_at, rolled_back_at, audit_log, created_at \
             FROM ai_actions ORDER BY created_at DESC LIMIT $1",
        )
        .bind(limit)
        .fetch_all(&st.pool)
        .await
    } else {
        sqlx::query_as(
            "SELECT action_id, target, risk_level, space, title, summary, requires_admin, reversible, \
                    status, op_type, payload_json, diff_items_json, client_ops_json, rollback_json, \
                    created_by, expires_at, executed_at, rolled_back_at, audit_log, created_at \
             FROM ai_actions WHERE created_by = $1 ORDER BY created_at DESC LIMIT $2",
        )
        .bind(&auth.user.username)
        .bind(limit)
        .fetch_all(&st.pool)
        .await
    }
    .map_err(|e| VlError::Db(format!("查询 AI 动作审计日志失败: {e}")))?;

    let items: Vec<Value> = rows.iter().map(action_card_json).collect();
    Ok(Json(json!({ "ok": true, "total": items.len(), "items": items })))
}

async fn propose_action_endpoint(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<ProposeActionReq>,
) -> VlResult<Json<Value>> {
    let auth = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let hdr_space = headers
        .get("x-vela-space")
        .and_then(|v| v.to_str().ok())
        .map(str::trim)
        .filter(|s| !s.is_empty());
    let space = vela_wire_to_space(body.space.as_deref().or(hdr_space).unwrap_or("standard"));
    enforce_space_access(&auth, space)?;

    let card = create_validated_action(&st.pool, &auth.user.username, space, &body).await?;
    Ok(Json(json!({ "ok": true, "action_card": card })))
}

async fn confirm_action(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(action_id): Path<String>,
) -> VlResult<Json<Value>> {
    let auth = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let row: AiActionRow = sqlx::query_as(
        "SELECT action_id, target, risk_level, space, title, summary, requires_admin, reversible, \
                status, op_type, payload_json, diff_items_json, client_ops_json, rollback_json, \
                created_by, expires_at, executed_at, rolled_back_at, audit_log, created_at \
         FROM ai_actions WHERE action_id = $1",
    )
    .bind(action_id.trim())
    .fetch_optional(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询动作失败: {e}")))?
    .ok_or_else(|| VlError::NotFound("该 AI 动作卡不存在".into()))?;

    let action_space = vela_wire_to_space(&row.space);
    enforce_space_access(&auth, action_space)?;

    // 三空间严格作用域：若请求头携带 X-Vela-Space 且与动作空间不符，拒绝执行
    if let Some(hdr) = headers
        .get("x-vela-space")
        .and_then(|v| v.to_str().ok())
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        if vela_wire_to_space(hdr) != action_space {
            return Err(VlError::Forbidden(
                "当前所处空间与动作卡作用域不一致，动作卡已作废以防跨空间误操作".into(),
            ));
        }
    }

    if (row.requires_admin || row.risk_level == "L2") && !auth.is_admin() {
        return Err(VlError::Forbidden("L2 高危或管理员动作仅限管理员确认执行".into()));
    }
    if row.status != "pending" {
        return Err(VlError::BadRequest(format!("该动作当前状态为 {}，不可重复确认", row.status)));
    }
    if row.expires_at < Utc::now() {
        let _ = sqlx::query("UPDATE ai_actions SET status = 'expired' WHERE action_id = $1")
            .bind(&row.action_id)
            .execute(&st.pool)
            .await;
        return Err(VlError::BadRequest("该 AI 动作卡已超时失效，请重新发起".into()));
    }

    let mut audit = row.audit_log.as_array().cloned().unwrap_or_default();

    // 1. Vela 客户端动作：返回经服务端白名单签发的 client_ops 供端上执行
    if row.target == "vela_client" {
        audit.push(json!({
            "at": Utc::now().to_rfc3339(),
            "event": "confirmed_client",
            "by": auth.user.username,
        }));
        sqlx::query(
            "UPDATE ai_actions SET status = 'applied', executed_at = NOW(), audit_log = $2 WHERE action_id = $1",
        )
        .bind(&row.action_id)
        .bind(Value::Array(audit))
        .execute(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("更新动作状态失败: {e}")))?;

        return Ok(Json(json!({
            "ok": true,
            "action_id": row.action_id,
            "target": "vela_client",
            "status": "applied",
            "reversible": true,
            "client_ops": row.client_ops_json,
            "message": "已批准 Vela 客户端执行白名单设置变更",
        })));
    }

    // 2. VL 服务端动作执行 + 精确保存 rollback_json 快照
    match row.op_type.as_str() {
        "create_playlist" => {
            let name = row.payload_json.get("name").and_then(Value::as_str).unwrap_or("AI 片单").trim();
            let desc = row.payload_json.get("description").and_then(Value::as_str).unwrap_or("").trim();
            let wids: Vec<Uuid> = row
                .payload_json
                .get("work_ids")
                .and_then(Value::as_array)
                .map(|arr| {
                    arr.iter()
                        .filter_map(Value::as_str)
                        .filter_map(|s| Uuid::parse_str(s).ok())
                        .collect()
                })
                .unwrap_or_default();

            let owner_uid = if auth.is_super() { None } else { Some(auth.user.user_id) };
            let cid = Uuid::new_v4();
            let mut tx = st.pool.begin().await.map_err(|e| VlError::Db(format!("开启事务失败: {e}")))?;
            sqlx::query(
                "INSERT INTO collections (collection_id, owner_user_id, name, description, kind, rule_json, created_at, updated_at) \
                 VALUES ($1,$2,$3,$4,'manual','{}'::jsonb,NOW(),NOW())",
            )
            .bind(cid)
            .bind(owner_uid)
            .bind(name)
            .bind(desc)
            .execute(&mut *tx)
            .await
            .map_err(|e| VlError::Db(format!("创建片单失败: {e}")))?;

            let mut added = 0usize;
            for (idx, wid) in wids.iter().enumerate() {
                let r = sqlx::query(
                    "INSERT INTO collection_items (id, collection_id, work_id, sort_order, note, created_at) \
                     VALUES ($1,$2,$3,$4,'',NOW()) ON CONFLICT (collection_id, work_id) DO NOTHING",
                )
                .bind(Uuid::new_v4())
                .bind(cid)
                .bind(*wid)
                .bind(idx as i32)
                .execute(&mut *tx)
                .await;
                if r.is_ok() {
                    added += 1;
                }
            }
            tx.commit().await.map_err(|e| VlError::Db(format!("提交事务失败: {e}")))?;

            let rb = json!({ "op": "delete_collection", "collection_id": cid.to_string() });
            audit.push(json!({ "at": Utc::now().to_rfc3339(), "event": "applied", "by": auth.user.username, "collection_id": cid.to_string(), "added": added }));
            sqlx::query(
                "UPDATE ai_actions SET status = 'applied', executed_at = NOW(), rollback_json = $2, audit_log = $3 WHERE action_id = $1",
            )
            .bind(&row.action_id)
            .bind(&rb)
            .bind(Value::Array(audit))
            .execute(&st.pool)
            .await
            .map_err(|e| VlError::Db(format!("记录回滚快照失败: {e}")))?;
            st.cache.invalidate_all();

            Ok(Json(json!({
                "ok": true,
                "action_id": row.action_id,
                "status": "applied",
                "reversible": true,
                "result": { "collection_id": cid.to_string(), "name": name, "added_count": added },
            })))
        }
        "rename_playlist" => {
            let cid = Uuid::parse_str(row.payload_json.get("collection_id").and_then(Value::as_str).unwrap_or(""))
                .map_err(|_| VlError::BadRequest("collection_id 无效".into()))?;
            let new_name = row.payload_json.get("name").and_then(Value::as_str).unwrap_or("").trim();
            let old: (String, String) = sqlx::query_as(
                "SELECT name, COALESCE(description, '') FROM collections WHERE collection_id = $1",
            )
            .bind(cid)
            .fetch_one(&st.pool)
            .await
            .map_err(|_| VlError::NotFound("片单不存在".into()))?;

            sqlx::query("UPDATE collections SET name = $2, updated_at = NOW() WHERE collection_id = $1")
                .bind(cid)
                .bind(new_name)
                .execute(&st.pool)
                .await
                .map_err(|e| VlError::Db(format!("重命名片单失败: {e}")))?;

            let rb = json!({ "op": "restore_playlist_name", "collection_id": cid.to_string(), "name": old.0, "description": old.1 });
            audit.push(json!({ "at": Utc::now().to_rfc3339(), "event": "applied", "by": auth.user.username }));
            sqlx::query(
                "UPDATE ai_actions SET status = 'applied', executed_at = NOW(), rollback_json = $2, audit_log = $3 WHERE action_id = $1",
            )
            .bind(&row.action_id)
            .bind(&rb)
            .bind(Value::Array(audit))
            .execute(&st.pool)
            .await
            .map_err(|e| VlError::Db(format!("更新动作失败: {e}")))?;
            st.cache.invalidate_all();

            Ok(Json(json!({ "ok": true, "action_id": row.action_id, "status": "applied", "reversible": true })))
        }
        "update_work_category" => {
            let wid = Uuid::parse_str(row.payload_json.get("work_id").and_then(Value::as_str).unwrap_or(""))
                .map_err(|_| VlError::BadRequest("work_id 无效".into()))?;
            let new_cat = row.payload_json.get("primary_category").and_then(Value::as_str).unwrap_or("").trim();
            let old: (String, bool) = sqlx::query_as(
                "SELECT COALESCE(primary_category, ''), COALESCE(category_locked, FALSE) FROM works WHERE work_id = $1",
            )
            .bind(wid)
            .fetch_one(&st.pool)
            .await
            .map_err(|_| VlError::NotFound("作品不存在".into()))?;

            sqlx::query(
                "UPDATE works SET primary_category = $2, category_locked = TRUE, updated_at = NOW() WHERE work_id = $1",
            )
            .bind(wid)
            .bind(new_cat)
            .execute(&st.pool)
            .await
            .map_err(|e| VlError::Db(format!("修改分类失败: {e}")))?;

            let rb = json!({ "op": "restore_work_category", "work_id": wid.to_string(), "primary_category": old.0, "category_locked": old.1 });
            audit.push(json!({ "at": Utc::now().to_rfc3339(), "event": "applied", "by": auth.user.username }));
            sqlx::query(
                "UPDATE ai_actions SET status = 'applied', executed_at = NOW(), rollback_json = $2, audit_log = $3 WHERE action_id = $1",
            )
            .bind(&row.action_id)
            .bind(&rb)
            .bind(Value::Array(audit))
            .execute(&st.pool)
            .await
            .map_err(|e| VlError::Db(format!("更新动作失败: {e}")))?;
            st.cache.invalidate_all();

            Ok(Json(json!({ "ok": true, "action_id": row.action_id, "status": "applied", "reversible": true })))
        }
        "update_vl_setting" => {
            let state_key = row.payload_json.get("state_key").and_then(Value::as_str).unwrap_or("").trim();
            if !ALLOWED_VL_SETTING_KEYS.contains(&state_key) {
                return Err(VlError::Forbidden("非法的 VL 设置键".into()));
            }
            let prev = get_state(&st.pool, state_key).await?.unwrap_or_else(|| json!({}));
            let mut next = prev.clone();
            if let (Some(dst), Some(patch)) = (next.as_object_mut(), row.payload_json.get("patch").and_then(Value::as_object)) {
                for (k, v) in patch {
                    dst.insert(k.clone(), v.clone());
                }
            }
            set_state(&st.pool, state_key, &next).await?;
            let rb = json!({ "op": "restore_app_state", "state_key": state_key, "prev": prev });
            audit.push(json!({ "at": Utc::now().to_rfc3339(), "event": "applied", "by": auth.user.username }));
            sqlx::query(
                "UPDATE ai_actions SET status = 'applied', executed_at = NOW(), rollback_json = $2, audit_log = $3 WHERE action_id = $1",
            )
            .bind(&row.action_id)
            .bind(&rb)
            .bind(Value::Array(audit))
            .execute(&st.pool)
            .await
            .map_err(|e| VlError::Db(format!("更新动作失败: {e}")))?;
            st.cache.invalidate_all();

            Ok(Json(json!({
                "ok": true,
                "action_id": row.action_id,
                "status": "applied",
                "reversible": true,
                "result": { "state_key": state_key, "value": next },
            })))
        }
        "tombstone_works" => {
            let wids: Vec<Uuid> = row
                .payload_json
                .get("work_ids")
                .and_then(Value::as_array)
                .map(|arr| arr.iter().filter_map(Value::as_str).filter_map(|s| Uuid::parse_str(s).ok()).collect())
                .unwrap_or_default();
            let mut created_tids = Vec::new();
            for wid in &wids {
                let tid = Uuid::new_v4();
                let r = sqlx::query(
                    "INSERT INTO tombstones (tombstone_id, scope, work_id, reason, active, created_at) \
                     VALUES ($1, 'work', $2, 'AI 动作卡软隔离（未删物理文件）', TRUE, NOW())",
                )
                .bind(tid)
                .bind(*wid)
                .execute(&st.pool)
                .await;
                if r.is_ok() {
                    created_tids.push(tid.to_string());
                }
            }
            let rb = json!({ "op": "deactivate_tombstones", "tombstone_ids": created_tids });
            audit.push(json!({ "at": Utc::now().to_rfc3339(), "event": "applied", "by": auth.user.username, "count": created_tids.len() }));
            sqlx::query(
                "UPDATE ai_actions SET status = 'applied', executed_at = NOW(), rollback_json = $2, audit_log = $3 WHERE action_id = $1",
            )
            .bind(&row.action_id)
            .bind(&rb)
            .bind(Value::Array(audit))
            .execute(&st.pool)
            .await
            .map_err(|e| VlError::Db(format!("更新动作失败: {e}")))?;
            st.cache.invalidate_all();

            Ok(Json(json!({
                "ok": true,
                "action_id": row.action_id,
                "status": "applied",
                "reversible": true,
                "result": { "tombstoned_count": created_tids.len() },
            })))
        }
        "nas_file_organize" => {
            let roots = load_media_roots(&st.pool).await;
            let moves = row
                .payload_json
                .get("moves")
                .and_then(Value::as_array)
                .cloned()
                .unwrap_or_default();
            let job_id = format!("job_{}", &Uuid::new_v4().simple().to_string()[..12]);
            let total = moves.len() as i32;

            sqlx::query(
                "INSERT INTO ai_jobs (job_id, action_id, status, progress_pct, processed, total, message) \
                 VALUES ($1,$2,'running',0,0,$3,'开始在受控媒体根路径内归集整理文件…')",
            )
            .bind(&job_id)
            .bind(&row.action_id)
            .bind(total)
            .execute(&st.pool)
            .await
            .map_err(|e| VlError::Db(format!("创建后台任务失败: {e}")))?;

            sqlx::query("UPDATE ai_actions SET status = 'running' WHERE action_id = $1")
                .bind(&row.action_id)
                .execute(&st.pool)
                .await
                .ok();

            let pool_bg = st.pool.clone();
            let aid_bg = row.action_id.clone();
            let jid_bg = job_id.clone();
            let by_bg = auth.user.username.clone();
            tokio::spawn(async move {
                let mut completed_moves: Vec<Value> = Vec::new();
                let mut errors: Vec<String> = Vec::new();
                for (i, m) in moves.iter().enumerate() {
                    let src_s = m.get("src").and_then(Value::as_str).unwrap_or("");
                    let dst_s = m.get("dst").and_then(Value::as_str).unwrap_or("");
                    let step_res: Result<(), String> = async {
                        let v_src = validate_media_root_path(&roots, src_s)?;
                        let v_dst = validate_media_root_path(&roots, dst_s)?;
                        if !v_src.exists() {
                            return Err(format!("源文件不存在: {}", v_src.display()));
                        }
                        if v_dst.exists() {
                            return Err(format!("目标已存在，拒绝覆盖: {}", v_dst.display()));
                        }
                        if let Some(parent) = v_dst.parent() {
                            tokio::fs::create_dir_all(parent)
                                .await
                                .map_err(|e| format!("创建目标目录失败: {e}"))?;
                        }
                        tokio::fs::rename(&v_src, &v_dst)
                            .await
                            .map_err(|e| format!("移动失败: {e}"))?;
                        Ok(())
                    }
                    .await;
                    match step_res {
                        Ok(()) => completed_moves.push(json!({ "src": src_s, "dst": dst_s })),
                        Err(e) => errors.push(e),
                    }
                    let done = (i + 1) as i32;
                    let pct = if total > 0 { (done * 100) / total } else { 100 };
                    let _ = sqlx::query(
                        "UPDATE ai_jobs SET processed = $2, progress_pct = $3, updated_at = NOW() WHERE job_id = $1",
                    )
                    .bind(&jid_bg)
                    .bind(done)
                    .bind(pct)
                    .execute(&pool_bg)
                    .await;
                }
                let final_status = if errors.is_empty() { "completed" } else { "failed" };
                let action_status = if completed_moves.is_empty() && !errors.is_empty() {
                    "failed"
                } else {
                    "applied"
                };
                let msg = format!("已归集 {}/{} 个文件，异常 {} 项", completed_moves.len(), total, errors.len());
                let res_json = json!({ "moved": completed_moves.len(), "errors": errors });
                let _ = sqlx::query(
                    "UPDATE ai_jobs SET status = $2, progress_pct = 100, message = $3, result_json = $4, updated_at = NOW() WHERE job_id = $1",
                )
                .bind(&jid_bg)
                .bind(final_status)
                .bind(&msg)
                .bind(&res_json)
                .execute(&pool_bg)
                .await;

                let rb = json!({ "op": "reverse_nas_moves", "moves": completed_moves });
                audit.push(json!({ "at": Utc::now().to_rfc3339(), "event": action_status, "by": by_bg, "job_id": jid_bg, "moved": completed_moves.len() }));
                let _ = sqlx::query(
                    "UPDATE ai_actions SET status = $2, executed_at = NOW(), rollback_json = $3, audit_log = $4 WHERE action_id = $1",
                )
                .bind(&aid_bg)
                .bind(action_status)
                .bind(&rb)
                .bind(Value::Array(audit))
                .execute(&pool_bg)
                .await;
                info!(action_id = %aid_bg, job_id = %jid_bg, "P2B NAS 归集整理任务完成");
            });

            Ok(Json(json!({
                "ok": true,
                "action_id": row.action_id,
                "job_id": job_id,
                "status": "running",
                "reversible": true,
                "message": "已启动后台归集整理任务，可轮询 job_id 进度",
            })))
        }
        other => Err(VlError::BadRequest(format!("未知动作类型：{other}"))),
    }
}

async fn rollback_action(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(action_id): Path<String>,
) -> VlResult<Json<Value>> {
    let auth = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let row: AiActionRow = sqlx::query_as(
        "SELECT action_id, target, risk_level, space, title, summary, requires_admin, reversible, \
                status, op_type, payload_json, diff_items_json, client_ops_json, rollback_json, \
                created_by, expires_at, executed_at, rolled_back_at, audit_log, created_at \
         FROM ai_actions WHERE action_id = $1",
    )
    .bind(action_id.trim())
    .fetch_optional(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询动作失败: {e}")))?
    .ok_or_else(|| VlError::NotFound("该 AI 动作卡不存在".into()))?;

    enforce_space_access(&auth, vela_wire_to_space(&row.space))?;
    if (row.requires_admin || row.risk_level == "L2") && !auth.is_admin() {
        return Err(VlError::Forbidden("仅限管理员回滚该动作".into()));
    }
    if row.status != "applied" {
        return Err(VlError::BadRequest(format!("当前状态为 {}，无法回滚", row.status)));
    }

    let mut audit = row.audit_log.as_array().cloned().unwrap_or_default();
    let rb = &row.rollback_json;
    let rb_op = rb.get("op").and_then(Value::as_str).unwrap_or("");

    match rb_op {
        "delete_collection" => {
            if let Some(cid) = rb.get("collection_id").and_then(Value::as_str).and_then(|s| Uuid::parse_str(s).ok()) {
                let _ = sqlx::query("DELETE FROM collection_items WHERE collection_id = $1").bind(cid).execute(&st.pool).await;
                let _ = sqlx::query("DELETE FROM collections WHERE collection_id = $1").bind(cid).execute(&st.pool).await;
            }
        }
        "restore_playlist_name" => {
            if let Some(cid) = rb.get("collection_id").and_then(Value::as_str).and_then(|s| Uuid::parse_str(s).ok()) {
                let old_name = rb.get("name").and_then(Value::as_str).unwrap_or("");
                let old_desc = rb.get("description").and_then(Value::as_str).unwrap_or("");
                let _ = sqlx::query("UPDATE collections SET name = $2, description = $3, updated_at = NOW() WHERE collection_id = $1")
                    .bind(cid)
                    .bind(old_name)
                    .bind(old_desc)
                    .execute(&st.pool)
                    .await;
            }
        }
        "restore_work_category" => {
            if let Some(wid) = rb.get("work_id").and_then(Value::as_str).and_then(|s| Uuid::parse_str(s).ok()) {
                let old_cat = rb.get("primary_category").and_then(Value::as_str).unwrap_or("");
                let old_locked = rb.get("category_locked").and_then(Value::as_bool).unwrap_or(false);
                let _ = sqlx::query("UPDATE works SET primary_category = $2, category_locked = $3, updated_at = NOW() WHERE work_id = $1")
                    .bind(wid)
                    .bind(old_cat)
                    .bind(old_locked)
                    .execute(&st.pool)
                    .await;
            }
        }
        "restore_app_state" => {
            if let Some(key) = rb.get("state_key").and_then(Value::as_str) {
                if let Some(prev) = rb.get("prev") {
                    let _ = set_state(&st.pool, key, prev).await;
                }
            }
        }
        "deactivate_tombstones" => {
            if let Some(arr) = rb.get("tombstone_ids").and_then(Value::as_array) {
                for v in arr {
                    if let Some(tid) = v.as_str().and_then(|s| Uuid::parse_str(s).ok()) {
                        let _ = sqlx::query("UPDATE tombstones SET active = FALSE WHERE tombstone_id = $1")
                            .bind(tid)
                            .execute(&st.pool)
                            .await;
                    }
                }
            }
        }
        "reverse_nas_moves" => {
            let roots = load_media_roots(&st.pool).await;
            if let Some(arr) = rb.get("moves").and_then(Value::as_array) {
                for m in arr.iter().rev() {
                    let orig_src = m.get("src").and_then(Value::as_str).unwrap_or("");
                    let cur_dst = m.get("dst").and_then(Value::as_str).unwrap_or("");
                    if let (Ok(v_cur), Ok(v_orig)) = (
                        validate_media_root_path(&roots, cur_dst),
                        validate_media_root_path(&roots, orig_src),
                    ) {
                        if v_cur.exists() && !v_orig.exists() {
                            let _ = tokio::fs::rename(&v_cur, &v_orig).await;
                        }
                    }
                }
            }
        }
        _ => {}
    }

    audit.push(json!({
        "at": Utc::now().to_rfc3339(),
        "event": "rolled_back",
        "by": auth.user.username,
    }));
    sqlx::query(
        "UPDATE ai_actions SET status = 'rolled_back', rolled_back_at = NOW(), audit_log = $2 WHERE action_id = $1",
    )
    .bind(&row.action_id)
    .bind(Value::Array(audit))
    .execute(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("记录回滚状态失败: {e}")))?;
    st.cache.invalidate_all();

    Ok(Json(json!({
        "ok": true,
        "action_id": row.action_id,
        "status": "rolled_back",
        "message": "已完整撤销该 AI 操作",
    })))
}

async fn get_job_status(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(job_id): Path<String>,
) -> VlResult<Json<Value>> {
    let _auth = require_auth(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let row: Option<(String, String, String, i32, i32, i32, String, Value, DateTime<Utc>)> =
        sqlx::query_as(
            "SELECT job_id, action_id, status, progress_pct, processed, total, message, result_json, updated_at \
             FROM ai_jobs WHERE job_id = $1",
        )
        .bind(job_id.trim())
        .fetch_optional(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("查询任务进度失败: {e}")))?;

    let Some((jid, aid, status, pct, proc_n, tot, msg, res, upd)) = row else {
        return Err(VlError::NotFound("任务不存在".into()));
    };
    Ok(Json(json!({
        "ok": true,
        "job_id": jid,
        "action_id": aid,
        "status": status,
        "progress_pct": pct,
        "processed": proc_n,
        "total": tot,
        "message": msg,
        "result": res,
        "updated_at": upd.to_rfc3339(),
    })))
}

#[derive(Debug, Deserialize)]
struct SaveMediaRootsReq {
    roots: Vec<String>,
}

async fn get_media_roots(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let roots = load_media_roots(&st.pool).await;
    Ok(Json(json!({ "ok": true, "roots": roots })))
}

async fn save_media_roots(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<SaveMediaRootsReq>,
) -> VlResult<Json<Value>> {
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn.as_ref().map(|e| &e.0)).await?;
    let mut clean = Vec::new();
    for r in body.roots {
        let t = r.trim().trim_end_matches('/');
        if t.is_empty() {
            continue;
        }
        if !t.starts_with('/') || t == "/" || t.contains("..") || t.contains('\0') {
            return Err(VlError::BadRequest(format!("非法媒体根路径（禁止根目录或目录穿越）：{t}")));
        }
        if !clean.iter().any(|x: &String| x == t) {
            clean.push(t.to_string());
        }
    }
    set_state(&st.pool, MEDIA_ROOTS_STATE_KEY, &json!({ "roots": clean })).await?;
    Ok(Json(json!({ "ok": true, "roots": clean })))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn vela_client_whitelist_allows_safe_keys_and_blocks_sensitive_keys() {
        assert!(is_allowed_vela_client_key("playback.cellular_max_resolution"));
        assert!(is_allowed_vela_client_key("subtitle.font_size"));
        assert!(is_allowed_vela_client_key("danmaku.opacity"));
        assert!(is_allowed_vela_client_key("kids.direct_to_library"));

        assert!(!is_allowed_vela_client_key("privacy.passcode"));
        assert!(!is_allowed_vela_client_key("privacy.disguise_code"));
        assert!(!is_allowed_vela_client_key("playback.unlock_vault"));
        assert!(!is_allowed_vela_client_key("vault.wipe_all"));
        assert!(!is_allowed_vela_client_key("auth.export_secret"));
        assert!(!is_allowed_vela_client_key("icloud.keychain_token"));
        assert!(!is_allowed_vela_client_key("unknown.random_key"));
    }

    #[test]
    fn media_root_validator_blocks_traversal_and_outside_paths() {
        let roots = vec!["/tmp".to_string()];
        assert!(validate_media_root_path(&[], "/tmp/movie.mkv").is_err());
        assert!(validate_media_root_path(&roots, "/tmp/../etc/passwd").is_err());
        assert!(validate_media_root_path(&roots, "relative/movie.mkv").is_err());
        assert!(validate_media_root_path(&roots, "/etc/passwd").is_err());
        assert!(validate_media_root_path(&roots, "/tmp").is_err());
        assert!(validate_media_root_path(&roots, "/tmp/vl-p2b-test-file.mkv").is_ok());
    }

    #[test]
    fn deterministic_action_detects_safe_client_and_server_requests() {
        let a1 = detect_deterministic_action("帮我把 5G 蜂窝网络最高画质设为 1080p")
            .expect("should detect cellular resolution");
        assert_eq!(a1.target, "vela_client");
        assert_eq!(a1.client_ops[0]["setting_key"], "playback.cellular_max_resolution");
        assert_eq!(a1.client_ops[0]["value"], "1080p");

        let a2 = detect_deterministic_action("把媒体库封面风格改成叠影风")
            .expect("should detect cover style");
        assert_eq!(a2.target, "vl_server");
        assert_eq!(a2.payload["patch"]["primary"], "stack");
    }
}
