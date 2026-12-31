use std::net::SocketAddr;

use axum::extract::{ConnectInfo, Extension, Path, State};
use axum::http::{header, HeaderMap, HeaderValue, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post, put};
use axum::{Json, Router};
use chrono::{DateTime, Duration, Utc};
use serde::Deserialize;
use serde_json::{json, Value};
use uuid::Uuid;
use vl_core::{SpaceScope, VlError, VlResult, VERSION};
use vl_db::repo::works::hash_token_sha256;

use crate::WebState;

use super::common::{
    clear_login_failures, client_ip_with_cfg, ensure_super_admin_row, extract_cookie, hash_password,
    json_error, login_rate_limited, note_login_failure, random_token_hex, require_admin,
    resolve_request_auth, verify_password, SESSION_COOKIE, SESSION_DAYS,
};

pub fn router() -> Router<WebState> {
    Router::new()
        .route("/api/v1/auth/me", get(auth_me))
        .route("/api/v1/auth/login", post(auth_login))
        .route("/api/v1/auth/logout", post(auth_logout))
        .route("/api/v1/auth/kids-mode/enter", post(kids_mode_enter))
        .route("/api/v1/auth/kids-mode/tier", put(kids_mode_update_tier))
        .route("/api/v1/auth/kids-mode/exit", post(kids_mode_exit))
        .route("/api/v1/auth/parent-pin", put(update_parent_pin))
        .route("/api/v1/space-locks", get(get_space_locks))
        .route("/api/v1/space-locks/:space", post(update_space_lock))
}

#[derive(Debug, Deserialize, Default)]
pub struct KidsModeEnterReq {
    pub target_kids_user_id: Option<String>,
    pub age_tier: Option<String>,
    pub policy_override: Option<Value>,
    #[serde(default)]
    pub pin: String,
    #[serde(default)]
    pub password: String,
    #[serde(default)]
    pub confirm: bool,
}

#[derive(Debug, Deserialize, Default)]
pub struct KidsModeTierReq {
    pub age_tier: String,
    #[serde(default)]
    pub pin: String,
    #[serde(default)]
    pub password: String,
    #[serde(default)]
    pub confirm: bool,
}

#[derive(Debug, Deserialize, Default)]
pub struct KidsModeExitReq {
    #[serde(default)]
    pub pin: String,
    #[serde(default)]
    pub password: String,
    #[serde(default)]
    pub confirm: bool,
}

#[derive(Debug, Deserialize, Default)]
pub struct ParentPinReq {
    #[serde(default)]
    pub pin: String,
    #[serde(default)]
    pub current_password: String,
    #[serde(default)]
    pub clear: bool,
}

fn validate_parent_pin_format(pin: &str) -> Result<String, VlError> {
    let trimmed = pin.trim();
    if trimmed.len() < 4 || trimmed.len() > 6 || !trimmed.bytes().all(|b| b.is_ascii_digit()) {
        return Err(VlError::BadRequest("家长儿童锁 PIN 须为 4~6 位纯数字".into()));
    }
    Ok(trimmed.to_string())
}

#[derive(Debug, Deserialize)]
pub struct LoginReq {
    pub username: String,
    #[serde(default)]
    pub password: String,
}

#[derive(Debug, Deserialize, Default)]
pub struct SpaceLockIn {
    pub password: Option<String>,
    pub login_alias: Option<String>,
    #[serde(default)]
    pub clear_password: bool,
    #[serde(default)]
    pub clear_alias: bool,
}

/// 1:1 对齐 Python v3.5.90 `/api/v1/auth/me` 字段契约。
async fn auth_me(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
) -> VlResult<Json<Value>> {
    let conn_ref = conn.as_ref().map(|e| &e.0);
    let (auth, trusted_network, trusted_super_available, super_meta) =
        resolve_request_auth(&st.pool, &st.cfg, &headers, conn_ref).await?;

    let (
        source,
        explicit_session,
        is_admin,
        allowed_spaces,
        user_val,
        kids_mode_source,
        active_kids_profile_id,
        has_parent_pin,
    ) = match auth {
        Some(a) => {
            let spaces = a.user.allowed_spaces.clone();
            let adm = a.is_admin();
            let src = a.source;
            let exp = a.explicit_session;
            let row_meta: Option<(bool, String, String, Option<DateTime<Utc>>, Option<DateTime<Utc>>)> =
                sqlx::query_as(
                    "SELECT enabled, password_hash, COALESCE(parent_pin_hash, ''), created_at, last_login_at \
                     FROM vl_users WHERE user_id = $1",
                )
                .bind(a.user.user_id)
                .fetch_optional(&st.pool)
                .await
                .map_err(|e| VlError::Db(format!("读取用户资料失败: {e}")))?;
            let (enabled, pw_hash, pin_hash, created_at, last_login_at) = row_meta
                .unwrap_or((true, String::new(), String::new(), None, None));
            let user_json = json!({
                "user_id": a.user.user_id.to_string(),
                "username": a.user.username,
                "display_name": if a.user.display_name.is_empty() { &a.user.username } else { &a.user.display_name },
                "role": a.user.role,
                "enabled": enabled,
                "has_password": !pw_hash.is_empty(),
                "has_parent_pin": !pin_hash.is_empty(),
                "is_kids": a.user.is_kids,
                "kids_policy": if a.user.is_kids { a.user.kids_policy.clone() } else { Value::Null },
                "created_at": created_at.map(|d| d.to_rfc3339()),
                "last_login_at": last_login_at.map(|d| d.to_rfc3339()),
            });
            (
                Value::String(src.to_string()),
                exp,
                adm,
                spaces,
                user_json,
                a.user.kids_mode_source.clone(),
                a.user.active_kids_profile_id.map(|u| u.to_string()),
                !pin_hash.is_empty(),
            )
        }
        None => (Value::Null, false, false, Vec::new(), Value::Null, None, None, false),
    };

    let super_has_password = if trusted_network {
        Value::Bool(super_meta.as_ref().map(|m| m.has_password).unwrap_or(!st.cfg.emby_password.is_empty()))
    } else {
        Value::Null
    };
    let super_username = if trusted_network {
        super_meta
            .as_ref()
            .map(|m| Value::String(m.username.clone()))
            .unwrap_or_else(|| Value::String(st.cfg.emby_username.clone()))
    } else {
        Value::Null
    };

    let is_kids_top = user_val
        .get("is_kids")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let kids_policy_top = user_val
        .get("kids_policy")
        .cloned()
        .unwrap_or(Value::Null);

    // 成人已登录态下返回可用儿童子档案清单（供一键切换儿童模式选择，不暴露任何隐私凭据）
    let kids_profiles: Vec<Value> = if !user_val.is_null() && !is_kids_top {
        let rows: Vec<(Uuid, String, String, Value)> = sqlx::query_as(
            "SELECT user_id, username, display_name, COALESCE(kids_policy, '{}'::jsonb) \
             FROM vl_users \
             WHERE enabled = TRUE AND COALESCE(is_kids, FALSE) = TRUE \
             ORDER BY created_at ASC",
        )
        .fetch_all(&st.pool)
        .await
        .unwrap_or_default();
        rows.into_iter()
            .map(|(uid, uname, dname, kp)| {
                json!({
                    "user_id": uid.to_string(),
                    "username": uname,
                    "display_name": if dname.is_empty() { uname } else { dname },
                    "kids_policy": if kp.as_object().map(|o| !o.is_empty()).unwrap_or(false) {
                        kp
                    } else {
                        vl_db::models::default_kids_policy()
                    },
                })
            })
            .collect()
    } else {
        Vec::new()
    };

    Ok(Json(json!({
        "ok": !user_val.is_null(),
        "version": VERSION,
        "user": user_val,
        "auth_source": source,
        "allowed_spaces": allowed_spaces,
        "is_admin": is_admin,
        "is_kids": is_kids_top,
        "kids_policy": kids_policy_top,
        "kids_mode_active": is_kids_top,
        "kids_mode_source": kids_mode_source,
        "active_kids_profile_id": active_kids_profile_id,
        "has_parent_pin": has_parent_pin,
        "effective_kids_policy": kids_policy_top,
        "kids_profiles": kids_profiles,
        "explicit_session": explicit_session,
        "trusted_network": trusted_network,
        "trusted_super_available": trusted_super_available,
        "super_has_password": super_has_password,
        "super_username": super_username,
        "login_required": !explicit_session && !trusted_super_available,
    })))
}

async fn auth_login(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<LoginReq>,
) -> Response {
    let conn_ref = conn.as_ref().map(|e| &e.0);
    let ip_str = client_ip_with_cfg(&st.cfg, &headers, conn_ref.map(|c| c.0))
        .map(|i| i.to_string())
        .unwrap_or_default();
    let uname_trim = body.username.trim();
    let key = format!("{ip_str}:{}", uname_trim.to_ascii_lowercase());
    let ip_key = format!("ip:{ip_str}");

    if login_rate_limited(&key) || login_rate_limited(&ip_key) {
        return json_error(StatusCode::TOO_MANY_REQUESTS, "登录失败次数过多，请 10 分钟后再试");
    }

    let trusted = super::common::is_trusted_request(&st.cfg, &headers, conn_ref);
    let row: Result<Option<(Uuid, String, String, String, String, bool, i32, Option<DateTime<Utc>>, Option<DateTime<Utc>>)>, _> =
        sqlx::query_as(
            "SELECT user_id, username, display_name, password_hash, role, enabled, permission_version, created_at, last_login_at \
             FROM vl_users WHERE lower(username) = lower($1) LIMIT 1",
        )
        .bind(uname_trim)
        .fetch_optional(&st.pool)
        .await;

    let user_opt = match row {
        Ok(u) => u,
        Err(e) => return VlError::Db(format!("查询用户失败: {e}")).into_response(),
    };

    let Some((uid, username, display_name, pw_hash, role, enabled, perm_ver, created_at, _)) = user_opt else {
        note_login_failure(&key);
        note_login_failure(&ip_key);
        return json_error(StatusCode::UNAUTHORIZED, "用户名或密码不对");
    };

    if !enabled {
        note_login_failure(&key);
        note_login_failure(&ip_key);
        return json_error(StatusCode::UNAUTHORIZED, "用户名或密码不对");
    }

    let pw_ok = if pw_hash.is_empty() {
        trusted && body.password.is_empty()
    } else {
        verify_password(&body.password, &pw_hash)
    };
    if !pw_ok {
        note_login_failure(&key);
        note_login_failure(&ip_key);
        return json_error(StatusCode::UNAUTHORIZED, "用户名或密码不对");
    }

    clear_login_failures(&key);
    let raw_token = random_token_hex(true);
    let token_hash = hash_token_sha256(&raw_token);
    let device = headers
        .get(header::USER_AGENT)
        .and_then(|v| v.to_str().ok())
        .unwrap_or("")
        .chars()
        .take(256)
        .collect::<String>();
    let expires_at = Utc::now() + Duration::days(SESSION_DAYS);

    let tx_res: VlResult<()> = async {
        let mut tx = st
            .pool
            .begin()
            .await
            .map_err(|e| VlError::Db(format!("开启登录事务失败: {e}")))?;
        sqlx::query(
            "INSERT INTO vl_sessions (token_hash, user_id, kind, mode_scope, permission_version, device, created_at, expires_at) \
             VALUES ($1, $2, 'web', NULL, $3, $4, NOW(), $5)",
        )
        .bind(&token_hash)
        .bind(uid)
        .bind(perm_ver)
        .bind(&device)
        .bind(expires_at)
        .execute(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("创建会话失败: {e}")))?;
        sqlx::query("UPDATE vl_users SET last_login_at = NOW(), updated_at = NOW() WHERE user_id = $1")
            .bind(uid)
            .execute(&mut *tx)
            .await
            .map_err(|e| VlError::Db(format!("更新登录时间失败: {e}")))?;
        tx.commit()
            .await
            .map_err(|e| VlError::Db(format!("提交登录事务失败: {e}")))?;
        Ok(())
    }
    .await;

    if let Err(err) = tx_res {
        return err.into_response();
    }

    let pub_user = json!({
        "user_id": uid.to_string(),
        "username": username,
        "display_name": if display_name.is_empty() { &username } else { &display_name },
        "role": role,
        "enabled": enabled,
        "has_password": !pw_hash.is_empty(),
        "created_at": created_at.map(|d| d.to_rfc3339()),
        "last_login_at": Utc::now().to_rfc3339(),
    });

    let mut resp = Json(json!({ "ok": true, "user": pub_user })).into_response();
    let cookie_val = format!(
        "{SESSION_COOKIE}={raw_token}; Max-Age={}; Path=/; HttpOnly; SameSite=Lax",
        SESSION_DAYS * 86400
    );
    if let Ok(hv) = HeaderValue::from_str(&cookie_val) {
        resp.headers_mut().append(header::SET_COOKIE, hv);
    }
    resp
}

async fn auth_logout(State(st): State<WebState>, headers: HeaderMap) -> Response {
    if let Some(tok) = extract_cookie(&headers, SESSION_COOKIE) {
        let th = hash_token_sha256(&tok);
        if let Err(e) = sqlx::query(
            "UPDATE vl_sessions SET revoked_at = NOW() WHERE token_hash = $1 AND revoked_at IS NULL",
        )
        .bind(&th)
        .execute(&st.pool)
        .await
        {
            tracing::warn!(error = %e, "登出吊销会话失败");
            return VlError::Db(format!("吊销会话失败: {e}")).into_response();
        }
    }
    let mut resp = Json(json!({ "ok": true })).into_response();
    let cookie_val = format!("{SESSION_COOKIE}=; Max-Age=0; Path=/; HttpOnly; SameSite=Lax");
    if let Ok(hv) = HeaderValue::from_str(&cookie_val) {
        resp.headers_mut().append(header::SET_COOKIE, hv);
    }
    resp
}

async fn get_space_locks(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
) -> VlResult<Json<Value>> {
    let conn_ref = conn.as_ref().map(|e| &e.0);
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn_ref).await?;
    let admin = ensure_super_admin_row(&st.pool, &st.cfg).await?;

    let mut items = Vec::with_capacity(3);
    for sp in SpaceScope::ALL {
        let g: Option<(Option<String>, Option<String>, i32, Option<DateTime<Utc>>)> = sqlx::query_as(
            "SELECT space_password_hash, login_alias, space_permission_version, revoked_at \
             FROM user_mode_grants WHERE user_id = $1 AND mode = $2",
        )
        .bind(admin.user_id)
        .bind(sp.as_str())
        .fetch_optional(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("查询空间锁失败: {e}")))?;

        let (has_grant, has_pw, alias, sp_ver) = match g {
            Some((pw, al, ver, rev)) => (
                rev.is_none(),
                pw.as_deref().map(|s| !s.is_empty()).unwrap_or(false),
                al,
                ver.max(1),
            ),
            None => (false, false, None, 1),
        };
        items.push(json!({
            "space": sp.as_str(),
            "has_grant": has_grant,
            "has_space_password": has_pw,
            "login_alias": alias,
            "custom_path_slug": Value::Null,
            "hide_default_slug": false,
            "space_permission_version": sp_ver,
        }));
    }

    Ok(Json(json!({
        "username": admin.username,
        "spaces": items,
    })))
}

async fn update_space_lock(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(space_raw): Path<String>,
    Json(body): Json<SpaceLockIn>,
) -> VlResult<Json<Value>> {
    let conn_ref = conn.as_ref().map(|e| &e.0);
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn_ref).await?;
    let sp = match space_raw.trim().to_ascii_lowercase().as_str() {
        "regular" => SpaceScope::Regular,
        "midnight" => SpaceScope::Midnight,
        "av" => SpaceScope::Av,
        _ => return Err(VlError::BadRequest("非法空间，仅支持 regular / midnight / av".into())),
    };
    let admin = ensure_super_admin_row(&st.pool, &st.cfg).await?;

    let mut tx = st
        .pool
        .begin()
        .await
        .map_err(|e| VlError::Db(format!("开启空间锁事务失败: {e}")))?;

    // 确保 grant 行存在
    sqlx::query(
        "INSERT INTO user_mode_grants (user_id, mode, can_read, can_write_state, can_play, can_export, space_permission_version, granted_by, granted_at) \
         VALUES ($1, $2, TRUE, TRUE, TRUE, TRUE, 1, 'owner', NOW()) \
         ON CONFLICT (user_id, mode) DO UPDATE SET revoked_at = NULL, can_read = TRUE",
    )
    .bind(admin.user_id)
    .bind(sp.as_str())
    .execute(&mut *tx)
    .await
    .map_err(|e| VlError::Db(format!("初始化空间授权失败: {e}")))?;

    let (mut pw_hash, mut login_alias, mut sp_ver): (Option<String>, Option<String>, i32) =
        sqlx::query_as(
            "SELECT space_password_hash, login_alias, space_permission_version \
             FROM user_mode_grants WHERE user_id = $1 AND mode = $2 FOR UPDATE",
        )
        .bind(admin.user_id)
        .bind(sp.as_str())
        .fetch_one(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("锁定空间授权记录失败: {e}")))?;

    let mut changed = false;
    if body.clear_password {
        pw_hash = None;
        changed = true;
    } else if let Some(ref pw) = body.password {
        let p = pw.trim();
        if !p.is_empty() {
            if p.len() < 4 {
                return Err(VlError::BadRequest("空间密码至少 4 位".into()));
            }
            pw_hash = Some(hash_password(p));
            changed = true;
        }
    }

    if body.clear_alias {
        login_alias = None;
        changed = true;
    } else if let Some(ref al) = body.login_alias {
        let a = al.trim();
        if a.is_empty() {
            login_alias = None;
        } else if a.chars().count() > 64 {
            return Err(VlError::BadRequest("登录别名最长 64 字符".into()));
        } else {
            login_alias = Some(a.to_string());
        }
        changed = true;
    }

    if changed {
        sp_ver += 1;
        sqlx::query(
            "UPDATE user_mode_grants \
             SET space_password_hash = $3, login_alias = $4, space_permission_version = $5 \
             WHERE user_id = $1 AND mode = $2",
        )
        .bind(admin.user_id)
        .bind(sp.as_str())
        .bind(&pw_hash)
        .bind(&login_alias)
        .bind(sp_ver)
        .execute(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("更新空间锁失败: {e}")))?;

        // 改锁仅吊销本空间旧会话，不踢客厅常规服
        sqlx::query(
            "UPDATE vl_sessions SET revoked_at = NOW() \
             WHERE user_id = $1 AND mode_scope = $2 AND revoked_at IS NULL",
        )
        .bind(admin.user_id)
        .bind(sp.as_str())
        .execute(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("吊销本空间旧会话失败: {e}")))?;
    }

    tx.commit()
        .await
        .map_err(|e| VlError::Db(format!("提交空间锁事务失败: {e}")))?;

    Ok(Json(json!({
        "ok": true,
        "space": sp.as_str(),
        "has_space_password": pw_hash.as_deref().map(|s| !s.is_empty()).unwrap_or(false),
        "login_alias": login_alias,
        "space_permission_version": sp_ver,
    })))
}

/// `POST /api/v1/auth/kids-mode/enter` — 成人主账号一键切入儿童模式（无需密码；内网免密自动签发防逃逸会话）。
async fn kids_mode_enter(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    body: Option<Json<KidsModeEnterReq>>,
) -> Response {
    let req = body.map(|b| b.0).unwrap_or_default();
    let conn_ref = conn.as_ref().map(|e| &e.0);
    let (auth_opt, _, _, _) = match resolve_request_auth(&st.pool, &st.cfg, &headers, conn_ref).await {
        Ok(r) => r,
        Err(e) => return e.into_response(),
    };
    let Some(auth) = auth_opt else {
        return json_error(StatusCode::UNAUTHORIZED, "未登录或会话已失效");
    };

    // 已是独立儿童账号时幂等返回
    if auth.user.kids_mode_source.as_deref() == Some("account") {
        return Json(json!({
            "ok": true,
            "kids_mode_active": true,
            "kids_mode_source": "account",
            "active_kids_profile_id": Value::Null,
            "effective_kids_policy": auth.user.kids_policy,
            "has_parent_pin": false,
        }))
        .into_response();
    }

    // 校验可选目标儿童子档案
    let mut target_profile_id: Option<Uuid> = None;
    let mut profile_policy: Option<Value> = None;
    if let Some(raw_pid) = req
        .target_kids_user_id
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        let Ok(pid) = Uuid::parse_str(raw_pid) else {
            return json_error(StatusCode::BAD_REQUEST, "无效的儿童档案 ID");
        };
        let row: Result<Option<(Value,)>, _> = sqlx::query_as(
            "SELECT COALESCE(kids_policy, '{}'::jsonb) FROM vl_users \
             WHERE user_id = $1 AND enabled = TRUE AND COALESCE(is_kids, FALSE) = TRUE",
        )
        .bind(pid)
        .fetch_optional(&st.pool)
        .await;
        match row {
            Ok(Some((kp,))) => {
                target_profile_id = Some(pid);
                profile_policy = Some(kp);
            }
            Ok(None) => return json_error(StatusCode::NOT_FOUND, "指定的儿童档案不存在或未启用"),
            Err(e) => return VlError::Db(format!("查询儿童档案失败: {e}")).into_response(),
        }
    }

    let raw_override = match req.policy_override {
        Some(v) if v.is_object() => v,
        _ => json!({}),
    };
    if let Some(ref raw_tier) = req.age_tier {
        if !raw_tier.trim().is_empty() && vl_db::models::normalize_kids_age_tier(raw_tier).is_none() {
            return json_error(StatusCode::BAD_REQUEST, "age_tier 仅支持 0-6 / 7-12 / 13+");
        }
    }
    let default_kp = vl_db::repo::auth::load_default_kids_policy(&st.pool).await;
    let base_policy = match profile_policy
        .filter(|v| v.as_object().map(|o| !o.is_empty()).unwrap_or(false))
    {
        Some(pp) => vl_db::models::merge_kids_policy(&default_kp, &pp, None),
        None => default_kp.clone(),
    };
    let effective_policy =
        vl_db::models::merge_kids_policy(&base_policy, &raw_override, req.age_tier.as_deref());

    // 读取当前用户（或超管）权限版本、密码与家长 PIN 状态
    let user_row: Option<(i32, String, String)> = sqlx::query_as(
        "SELECT permission_version, COALESCE(password_hash, ''), COALESCE(parent_pin_hash, '') \
         FROM vl_users WHERE user_id = $1",
    )
    .bind(auth.user.user_id)
    .fetch_optional(&st.pool)
    .await
    .unwrap_or(None);
    let (perm_ver, pw_hash, pin_hash) = user_row.unwrap_or((1, String::new(), String::new()));
    let has_parent_pin = !pin_hash.is_empty();

    // 若当前会话已处于儿童模式且目标年龄档高于当前档，强制校验家长 PIN / 主密码防儿童越权放宽分级
    if auth.user.is_kids {
        let cur_tier = auth
            .user
            .kids_policy
            .get("age_tier")
            .and_then(Value::as_str)
            .unwrap_or("7-12");
        let new_tier = effective_policy
            .get("age_tier")
            .and_then(Value::as_str)
            .unwrap_or("7-12");
        if vl_db::models::kids_age_tier_rank(new_tier) > vl_db::models::kids_age_tier_rank(cur_tier) {
            let ip_str = client_ip_with_cfg(&st.cfg, &headers, conn_ref.map(|c| c.0))
                .map(|i| i.to_string())
                .unwrap_or_default();
            let rate_key = format!("kids_tier:{ip_str}");
            if login_rate_limited(&rate_key) {
                return json_error(StatusCode::TOO_MANY_REQUESTS, "验证失败次数过多，请 10 分钟后再试");
            }
            let (_, trusted, _, _) = match resolve_request_auth(&st.pool, &st.cfg, &headers, conn_ref).await {
                Ok(r) => r,
                Err(e) => return e.into_response(),
            };
            let verified = verify_parent_secret(
                &pw_hash,
                &pin_hash,
                &req.pin,
                &req.password,
                trusted,
                req.confirm,
            );
            if !verified {
                note_login_failure(&rate_key);
                let msg = if !pin_hash.is_empty() {
                    "提高儿童年龄档需验证家长 PIN"
                } else if !pw_hash.is_empty() {
                    "提高儿童年龄档需验证主账号密码"
                } else {
                    "提高儿童年龄档需家长确认"
                };
                return json_error(StatusCode::UNAUTHORIZED, msg);
            }
            clear_login_failures(&rate_key);
        }
    }

    // 写入会话覆盖策略（存储合并后的完整策略，确保不丢失 allowed_collection_ids 等白名单）
    let stored_override = effective_policy.clone();

    let mut newly_minted_token: Option<String> = None;
    if let Some(ref th) = auth.user.session_token_hash {
        if let Err(e) = sqlx::query(
            "UPDATE vl_sessions \
             SET kids_mode_active = TRUE, kids_profile_id = $2, kids_policy_override = $3 \
             WHERE token_hash = $1 AND revoked_at IS NULL",
        )
        .bind(th)
        .bind(target_profile_id)
        .bind(&stored_override)
        .execute(&st.pool)
        .await
        {
            return VlError::Db(format!("切换儿童模式会话失败: {e}")).into_response();
        }
    } else {
        // 内网免密（trusted_super）或 API Token：自动签发带 kids_mode_active=true 的 vl_session，防止刷新逃逸
        let raw_token = random_token_hex(true);
        let token_hash = hash_token_sha256(&raw_token);
        let device = headers
            .get(header::USER_AGENT)
            .and_then(|v| v.to_str().ok())
            .unwrap_or("vl-kids-switch")
            .chars()
            .take(256)
            .collect::<String>();
        let expires_at = Utc::now() + Duration::days(SESSION_DAYS);
        if let Err(e) = sqlx::query(
            "INSERT INTO vl_sessions \
             (token_hash, user_id, kind, mode_scope, permission_version, device, created_at, expires_at, \
              kids_mode_active, kids_profile_id, kids_policy_override) \
             VALUES ($1, $2, 'web', NULL, $3, $4, NOW(), $5, TRUE, $6, $7)",
        )
        .bind(&token_hash)
        .bind(auth.user.user_id)
        .bind(perm_ver)
        .bind(&device)
        .bind(expires_at)
        .bind(target_profile_id)
        .bind(&stored_override)
        .execute(&st.pool)
        .await
        {
            return VlError::Db(format!("签发儿童模式会话失败: {e}")).into_response();
        }
        newly_minted_token = Some(raw_token);
    }

    st.cache.invalidate_all();

    let mut payload = json!({
        "ok": true,
        "kids_mode_active": true,
        "kids_mode_source": "session_switch",
        "active_kids_profile_id": target_profile_id.map(|u| u.to_string()),
        "effective_kids_policy": effective_policy,
        "has_parent_pin": has_parent_pin,
    });
    if let Some(ref raw_tok) = newly_minted_token {
        if let Some(obj) = payload.as_object_mut() {
            obj.insert("session_token".into(), Value::String(raw_tok.clone()));
        }
    }
    let mut resp = Json(payload).into_response();
    if let Some(raw_tok) = newly_minted_token {
        let cookie_val = format!(
            "{SESSION_COOKIE}={raw_tok}; Max-Age={}; Path=/; HttpOnly; SameSite=Lax",
            SESSION_DAYS * 86400
        );
        if let Ok(hv) = HeaderValue::from_str(&cookie_val) {
            resp.headers_mut().insert(header::SET_COOKIE, hv);
        }
    }
    resp
}

fn verify_parent_secret(
    pw_hash: &str,
    pin_hash: &str,
    pin_raw: &str,
    pw_raw: &str,
    trusted: bool,
    confirm: bool,
) -> bool {
    let pin_in = pin_raw.trim();
    let pw_in = pw_raw.trim();
    if !pin_hash.is_empty() {
        let ok_pin = (!pin_in.is_empty() && verify_password(pin_in, pin_hash))
            || (!pw_in.is_empty() && verify_password(pw_in, pin_hash));
        let ok_pw_fallback = !pw_hash.is_empty() && !pw_in.is_empty() && verify_password(pw_in, pw_hash);
        ok_pin || ok_pw_fallback
    } else if !pw_hash.is_empty() {
        let candidate = if !pw_in.is_empty() { pw_in } else { pin_in };
        !candidate.is_empty() && verify_password(candidate, pw_hash)
    } else {
        // 既未设家长 PIN 又未设账号密码时，已认证会话传 confirm=true 直接放行（兼容 Docker NAT 网关地址）
        let _ = trusted;
        confirm
    }
}

/// `PUT /api/v1/auth/kids-mode/tier` — 会话级儿童模式切换年龄档（`0-6` / `7-12` / `13+`）。
/// 降龄免密直切；升龄强制校验家长 PIN / 主账号密码，防止儿童自行放开分级上限。
async fn kids_mode_update_tier(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<KidsModeTierReq>,
) -> Response {
    let Some(norm_tier) = vl_db::models::normalize_kids_age_tier(&body.age_tier) else {
        return json_error(StatusCode::BAD_REQUEST, "age_tier 仅支持 0-6 / 7-12 / 13+");
    };

    let conn_ref = conn.as_ref().map(|e| &e.0);
    let ip_str = client_ip_with_cfg(&st.cfg, &headers, conn_ref.map(|c| c.0))
        .map(|i| i.to_string())
        .unwrap_or_default();
    let rate_key = format!("kids_tier:{ip_str}");
    if login_rate_limited(&rate_key) {
        return json_error(StatusCode::TOO_MANY_REQUESTS, "验证失败次数过多，请 10 分钟后再试");
    }

    let (auth_opt, trusted, _, _) = match resolve_request_auth(&st.pool, &st.cfg, &headers, conn_ref).await {
        Ok(r) => r,
        Err(e) => return e.into_response(),
    };
    let Some(auth) = auth_opt else {
        return json_error(StatusCode::UNAUTHORIZED, "未登录或会话已失效");
    };
    if !auth.user.is_kids {
        return json_error(StatusCode::BAD_REQUEST, "当前未处于儿童模式");
    }
    if auth.user.kids_mode_source.as_deref() == Some("account") {
        return json_error(
            StatusCode::FORBIDDEN,
            "独立儿童账号的年龄档请由管理员在「多用户与权限」中调整",
        );
    }
    let Some(ref th) = auth.user.session_token_hash else {
        return json_error(StatusCode::BAD_REQUEST, "当前会话不支持动态切档");
    };

    let cur_tier = auth
        .user
        .kids_policy
        .get("age_tier")
        .and_then(Value::as_str)
        .unwrap_or("7-12");
    let is_upgrade =
        vl_db::models::kids_age_tier_rank(norm_tier) > vl_db::models::kids_age_tier_rank(cur_tier);

    if is_upgrade {
        let row: Option<(String, String)> = sqlx::query_as(
            "SELECT COALESCE(password_hash, ''), COALESCE(parent_pin_hash, '') \
             FROM vl_users WHERE user_id = $1",
        )
        .bind(auth.user.user_id)
        .fetch_optional(&st.pool)
        .await
        .unwrap_or(None);
        let (pw_hash, pin_hash) = row.unwrap_or_default();
        // 仅当管理员显式设置了家长儿童锁 PIN 时，提高年龄档才强制校验（未设 PIN 时点击即直接切换）
        if !pin_hash.is_empty() {
            if !verify_parent_secret(
                &pw_hash,
                &pin_hash,
                &body.pin,
                &body.password,
                trusted,
                body.confirm,
            ) {
                note_login_failure(&rate_key);
                return json_error(StatusCode::UNAUTHORIZED, "提高年龄档需要验证家长儿童锁 PIN");
            }
            clear_login_failures(&rate_key);
        }
    }

    let next_policy = vl_db::models::merge_kids_policy(
        &auth.user.kids_policy,
        &json!({}),
        Some(norm_tier),
    );
    if let Err(e) = sqlx::query(
        "UPDATE vl_sessions SET kids_policy_override = $2 \
         WHERE token_hash = $1 AND revoked_at IS NULL",
    )
    .bind(th)
    .bind(&next_policy)
    .execute(&st.pool)
    .await
    {
        return VlError::Db(format!("更新儿童模式年龄档失败: {e}")).into_response();
    }

    st.cache.invalidate_all();
    Json(json!({
        "ok": true,
        "kids_mode_active": true,
        "age_tier": norm_tier,
        "max_certification": next_policy.get("max_certification").cloned().unwrap_or_else(|| json!("PG")),
        "effective_kids_policy": next_policy,
    }))
    .into_response()
}

/// `POST /api/v1/auth/kids-mode/exit` — 退出会话级儿童模式（必须校验家长 PIN 或主账号登录密码）。
async fn kids_mode_exit(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<KidsModeExitReq>,
) -> Response {
    let conn_ref = conn.as_ref().map(|e| &e.0);
    let ip_str = client_ip_with_cfg(&st.cfg, &headers, conn_ref.map(|c| c.0))
        .map(|i| i.to_string())
        .unwrap_or_default();
    let rate_key = format!("kids_exit:{ip_str}");
    if login_rate_limited(&rate_key) {
        return json_error(StatusCode::TOO_MANY_REQUESTS, "验证失败次数过多，请 10 分钟后再试");
    }

    let (auth_opt, trusted, _, _) = match resolve_request_auth(&st.pool, &st.cfg, &headers, conn_ref).await {
        Ok(r) => r,
        Err(e) => return e.into_response(),
    };
    let Some(auth) = auth_opt else {
        return json_error(StatusCode::UNAUTHORIZED, "未登录或会话已失效");
    };

    if auth.user.kids_mode_source.as_deref() == Some("account") {
        return json_error(
            StatusCode::FORBIDDEN,
            "独立儿童账号无法切换为成人模式，请退出登录并切换成人账号",
        );
    }

    let Some(ref th) = auth.user.session_token_hash else {
        return Json(json!({ "ok": true, "kids_mode_active": false })).into_response();
    };

    let row: Option<(String, String)> = sqlx::query_as(
        "SELECT COALESCE(password_hash, ''), COALESCE(parent_pin_hash, '') \
         FROM vl_users WHERE user_id = $1",
    )
    .bind(auth.user.user_id)
    .fetch_optional(&st.pool)
    .await
    .unwrap_or(None);
    let (pw_hash, pin_hash) = row.unwrap_or_default();

    let pin_in = body.pin.trim();
    let pw_in = body.password.trim();
    let verified = if !pin_hash.is_empty() {
        let ok_pin = (!pin_in.is_empty() && verify_password(pin_in, &pin_hash))
            || (!pw_in.is_empty() && verify_password(pw_in, &pin_hash));
        let ok_pw_fallback = !pw_hash.is_empty() && !pw_in.is_empty() && verify_password(pw_in, &pw_hash);
        ok_pin || ok_pw_fallback
    } else if !pw_hash.is_empty() {
        let candidate = if !pw_in.is_empty() { pw_in } else { pin_in };
        !candidate.is_empty() && verify_password(candidate, &pw_hash)
    } else {
        // 既未设家长 PIN 又未设账号密码（仅限内网可信环境且显式 confirm=true）
        trusted && body.confirm
    };

    if !verified {
        note_login_failure(&rate_key);
        let msg = if !pin_hash.is_empty() {
            "家长儿童锁 PIN 不正确"
        } else if !pw_hash.is_empty() {
            "主账号密码不正确"
        } else {
            "请确认退出儿童模式（建议先在安全设置中配置家长 PIN）"
        };
        return json_error(StatusCode::UNAUTHORIZED, msg);
    }

    clear_login_failures(&rate_key);
    if let Err(e) = sqlx::query(
        "UPDATE vl_sessions \
         SET kids_mode_active = FALSE, kids_profile_id = NULL, kids_policy_override = '{}'::jsonb \
         WHERE token_hash = $1 AND revoked_at IS NULL",
    )
    .bind(th)
    .execute(&st.pool)
    .await
    {
        return VlError::Db(format!("退出儿童模式失败: {e}")).into_response();
    }

    st.cache.invalidate_all();
    Json(json!({
        "ok": true,
        "kids_mode_active": false,
        "kids_mode_source": Value::Null,
    }))
    .into_response()
}

/// `PUT /api/v1/auth/parent-pin` — 设置 / 修改 / 清除当前成人账号的 4~6 位家长儿童锁 PIN。
async fn update_parent_pin(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<ParentPinReq>,
) -> VlResult<Json<Value>> {
    let conn_ref = conn.as_ref().map(|e| &e.0);
    let (auth_opt, _, _, _) = resolve_request_auth(&st.pool, &st.cfg, &headers, conn_ref).await?;
    let auth = auth_opt.ok_or_else(|| VlError::Unauthorized("未登录或会话已失效".into()))?;
    if auth.user.is_kids {
        return Err(VlError::Forbidden("儿童模式下禁止修改家长 PIN".into()));
    }

    let row: Option<(String,)> = sqlx::query_as(
        "SELECT COALESCE(password_hash, '') FROM vl_users WHERE user_id = $1",
    )
    .bind(auth.user.user_id)
    .fetch_optional(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询用户密码失败: {e}")))?;
    let pw_hash = row.map(|(h,)| h).unwrap_or_default();

    // 若账号已设置登录密码，清除 PIN 时需校验当前密码防止未授权清除
    if body.clear && !pw_hash.is_empty() {
        if body.current_password.is_empty() || !verify_password(&body.current_password, &pw_hash) {
            return Err(VlError::Unauthorized("清除家长 PIN 需验证当前账号登录密码".into()));
        }
    }

    let next_hash = if body.clear {
        String::new()
    } else {
        let valid_pin = validate_parent_pin_format(&body.pin)?;
        hash_password(&valid_pin)
    };

    sqlx::query("UPDATE vl_users SET parent_pin_hash = $2, updated_at = NOW() WHERE user_id = $1")
        .bind(auth.user.user_id)
        .bind(&next_hash)
        .execute(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("保存家长 PIN 失败: {e}")))?;

    Ok(Json(json!({
        "ok": true,
        "has_parent_pin": !next_hash.is_empty(),
    })))
}

#[cfg(test)]
mod kids_pin_tests {
    use super::*;

    #[test]
    fn validates_4_to_6_digit_parent_pin() {
        assert_eq!(validate_parent_pin_format("1234").unwrap(), "1234");
        assert_eq!(validate_parent_pin_format(" 202688 ").unwrap(), "202688");
        assert!(validate_parent_pin_format("123").is_err());
        assert!(validate_parent_pin_format("1234567").is_err());
        assert!(validate_parent_pin_format("12ab").is_err());
        assert!(validate_parent_pin_format("").is_err());
    }
}
