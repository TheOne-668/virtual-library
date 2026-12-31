use std::net::SocketAddr;

use axum::extract::{ConnectInfo, Extension, Path, Query, State};
use axum::http::HeaderMap;
use axum::routing::{get, post};
use axum::{Json, Router};
use chrono::{DateTime, Utc};
use serde::Deserialize;
use serde_json::{json, Value};
use uuid::Uuid;
use vl_core::{SpaceScope, VlError, VlResult};

use crate::WebState;

use super::common::{
    ensure_super_admin_row, extract_web_token, hash_password, parse_uuid, require_admin,
    require_super, valid_username,
};
use vl_db::repo::works::hash_token_sha256;

pub fn router() -> Router<WebState> {
    Router::new()
        .route("/api/v1/users", get(list_users).post(create_user))
        .route("/api/v1/users/:user_id/grants", post(update_user_space_grants))
        .route("/api/v1/users/:user_id/insights", get(user_insights))
        .route(
            "/api/v1/users/:user_id",
            axum::routing::patch(update_user).delete(delete_user),
        )
}

#[derive(Debug, Deserialize)]
pub struct UserCreateReq {
    pub username: String,
    #[serde(default)]
    pub display_name: String,
    #[serde(default)]
    pub password: String,
    #[serde(default = "default_user_role")]
    pub role: String,
    pub spaces: Option<Vec<String>>,
    #[serde(default)]
    pub is_kids: bool,
    #[serde(default)]
    pub kids_policy: Option<Value>,
}

fn default_user_role() -> String {
    "user".into()
}

#[derive(Debug, Deserialize, Default)]
pub struct UserSpaceGrantsIn {
    #[serde(default)]
    pub spaces: Vec<String>,
}

#[derive(Debug, Deserialize, Default)]
pub struct UserUpdateReq {
    pub username: Option<String>,
    pub display_name: Option<String>,
    pub password: Option<String>,
    pub enabled: Option<bool>,
    pub role: Option<String>,
    pub is_kids: Option<bool>,
    pub kids_policy: Option<Value>,
}

#[derive(Debug, Deserialize, Default)]
pub struct DeleteUserQuery {
    pub confirm: Option<String>,
}

async fn load_user_spaces(pool: &sqlx::PgPool, uid: Uuid, role: &str) -> VlResult<Vec<String>> {
    if role.eq_ignore_ascii_case("super_admin") {
        return Ok(vec!["regular".into(), "midnight".into(), "av".into()]);
    }
    let rows: Vec<(String,)> = sqlx::query_as(
        "SELECT mode FROM user_mode_grants \
         WHERE user_id = $1 AND revoked_at IS NULL AND can_read = TRUE ORDER BY mode ASC",
    )
    .bind(uid)
    .fetch_all(pool)
    .await
    .map_err(|e| VlError::Db(format!("查询用户空间授权失败: {e}")))?;
    Ok(rows.into_iter().map(|(m,)| m).collect())
}

async fn list_users(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
) -> VlResult<Json<Value>> {
    let conn_ref = conn.as_ref().map(|e| &e.0);
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn_ref).await?;
    let _ = ensure_super_admin_row(&st.pool, &st.cfg).await?;

    let rows: Vec<(Uuid, String, String, String, String, bool, bool, Value, Option<DateTime<Utc>>, Option<DateTime<Utc>>)> =
        sqlx::query_as(
            "SELECT user_id, username, display_name, password_hash, role, enabled, \
                    COALESCE(is_kids, FALSE), COALESCE(kids_policy, '{}'::jsonb), \
                    created_at, last_login_at \
             FROM vl_users ORDER BY created_at ASC",
        )
        .fetch_all(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("查询用户列表失败: {e}")))?;

    let mut out = Vec::with_capacity(rows.len());
    for (uid, username, display_name, pw_hash, role, enabled, is_kids, raw_kp, created_at, last_login_at) in rows {
        let allowed_spaces = if is_kids {
            vec!["regular".into()]
        } else {
            load_user_spaces(&st.pool, uid, &role).await?
        };
        let kp = if is_kids {
            if raw_kp.as_object().map(|o| !o.is_empty()).unwrap_or(false) {
                raw_kp
            } else {
                vl_db::models::default_kids_policy()
            }
        } else {
            Value::Null
        };
        out.push(json!({
            "user_id": uid.to_string(),
            "username": username,
            "display_name": if display_name.is_empty() { &username } else { &display_name },
            "role": role,
            "enabled": enabled,
            "has_password": !pw_hash.is_empty(),
            "is_kids": is_kids,
            "kids_policy": kp,
            "created_at": created_at.map(|d| d.to_rfc3339()),
            "last_login_at": last_login_at.map(|d| d.to_rfc3339()),
            "allowed_spaces": allowed_spaces,
        }));
    }

    Ok(Json(json!({ "ok": true, "users": out })))
}

async fn update_user_space_grants(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(user_id): Path<String>,
    Json(body): Json<UserSpaceGrantsIn>,
) -> VlResult<Json<Value>> {
    let conn_ref = conn.as_ref().map(|e| &e.0);
    let _auth = require_admin(&st.pool, &st.cfg, &headers, conn_ref).await?;
    let uid = parse_uuid(&user_id, "user_id")?;

    let mut want: Vec<SpaceScope> = Vec::new();
    for raw in &body.spaces {
        let sp = match raw.trim().to_ascii_lowercase().as_str() {
            "regular" => SpaceScope::Regular,
            "midnight" => SpaceScope::Midnight,
            "av" => SpaceScope::Av,
            _ => return Err(VlError::BadRequest(format!("非法空间: {raw}"))),
        };
        if !want.contains(&sp) {
            want.push(sp);
        }
    }

    let mut tx = st
        .pool
        .begin()
        .await
        .map_err(|e| VlError::Db(format!("开启空间授权事务失败: {e}")))?;

    let role_opt: Option<(String,)> =
        sqlx::query_as("SELECT role FROM vl_users WHERE user_id = $1")
            .bind(uid)
            .fetch_optional(&mut *tx)
            .await
            .map_err(|e| VlError::Db(format!("查询用户失败: {e}")))?;
    let Some((role,)) = role_opt else {
        return Err(VlError::NotFound("user not found".into()));
    };

    if role.eq_ignore_ascii_case("super_admin") && !want.contains(&SpaceScope::Regular) {
        want.push(SpaceScope::Regular);
    }

    let mut revoked_any = false;
    for sp in SpaceScope::ALL {
        if want.contains(&sp) {
            sqlx::query(
                "INSERT INTO user_mode_grants (user_id, mode, can_read, can_write_state, can_play, can_export, space_permission_version, granted_by, granted_at, revoked_at) \
                 VALUES ($1, $2, TRUE, TRUE, TRUE, FALSE, 1, 'admin', NOW(), NULL) \
                 ON CONFLICT (user_id, mode) DO UPDATE SET can_read = TRUE, revoked_at = NULL",
            )
            .bind(uid)
            .bind(sp.as_str())
            .execute(&mut *tx)
            .await
            .map_err(|e| VlError::Db(format!("授予空间权限失败: {e}")))?;
        } else {
            revoked_any = true;
            sqlx::query(
                "UPDATE user_mode_grants SET revoked_at = NOW(), can_read = FALSE \
                 WHERE user_id = $1 AND mode = $2 AND revoked_at IS NULL",
            )
            .bind(uid)
            .bind(sp.as_str())
            .execute(&mut *tx)
            .await
            .map_err(|e| VlError::Db(format!("撤销空间权限失败: {e}")))?;
            sqlx::query(
                "UPDATE vl_sessions SET revoked_at = NOW() \
                 WHERE user_id = $1 AND mode_scope = $2 AND revoked_at IS NULL",
            )
            .bind(uid)
            .bind(sp.as_str())
            .execute(&mut *tx)
            .await
            .map_err(|e| VlError::Db(format!("吊销空间会话失败: {e}")))?;
        }
    }

    if revoked_any {
        sqlx::query("UPDATE vl_users SET permission_version = permission_version + 1, updated_at = NOW() WHERE user_id = $1")
            .bind(uid)
            .execute(&mut *tx)
            .await
            .map_err(|e| VlError::Db(format!("递增用户权限版本失败: {e}")))?;
    }

    tx.commit()
        .await
        .map_err(|e| VlError::Db(format!("提交空间授权事务失败: {e}")))?;

    let allowed: Vec<&'static str> = SpaceScope::ALL
        .iter()
        .filter(|sp| want.contains(sp))
        .map(|sp| sp.as_str())
        .collect();

    Ok(Json(json!({
        "ok": true,
        "user_id": uid.to_string(),
        "allowed_spaces": allowed,
    })))
}

async fn create_user(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Json(body): Json<UserCreateReq>,
) -> VlResult<Json<Value>> {
    let conn_ref = conn.as_ref().map(|e| &e.0);
    let auth = require_admin(&st.pool, &st.cfg, &headers, conn_ref).await?;
    let name = body.username.trim();
    if !valid_username(name) {
        return Err(VlError::BadRequest("用户名只能用字母数字中文._-，最长 64".into()));
    }
    if !matches!(body.role.as_str(), "admin" | "user") {
        return Err(VlError::BadRequest(
            "只能新建管理员 / 普通用户，超级管理员唯一不可新建".into(),
        ));
    }
    if body.role == "admin" && !auth.is_super() {
        return Err(VlError::Forbidden("只有超级管理员能新建管理员".into()));
    }
    if body.password.len() < 4 {
        return Err(VlError::BadRequest("密码至少 4 位".into()));
    }

    let mut init_spaces: Vec<SpaceScope> = Vec::new();
    for raw_sp in body.spaces.as_deref().unwrap_or(&["regular".to_string()]) {
        let sp = match raw_sp.trim().to_ascii_lowercase().as_str() {
            "regular" => SpaceScope::Regular,
            "midnight" => SpaceScope::Midnight,
            "av" => SpaceScope::Av,
            _ => continue,
        };
        if !init_spaces.contains(&sp) {
            init_spaces.push(sp);
        }
    }
    if init_spaces.is_empty() {
        init_spaces.push(SpaceScope::Regular);
    }

    let display = {
        let d = body.display_name.trim();
        let src = if d.is_empty() { name } else { d };
        src.chars().take(128).collect::<String>()
    };
    let pw_hash = hash_password(&body.password);
    let uid = Uuid::new_v4();

    let mut tx = st
        .pool
        .begin()
        .await
        .map_err(|e| VlError::Db(format!("开启建户事务失败: {e}")))?;

    let exists: Option<(Uuid,)> =
        sqlx::query_as("SELECT user_id FROM vl_users WHERE lower(username) = lower($1) LIMIT 1")
            .bind(name)
            .fetch_optional(&mut *tx)
            .await
            .map_err(|e| VlError::Db(format!("检查用户名失败: {e}")))?;
    if exists.is_some() {
        return Err(VlError::BadRequest("用户名已存在".into()));
    }

    let eff_is_kids = body.is_kids && body.role == "user";
    let eff_kids_policy = if eff_is_kids {
        body.kids_policy
            .clone()
            .filter(|v| v.is_object() && !v.as_object().unwrap().is_empty())
            .unwrap_or_else(vl_db::models::default_kids_policy)
    } else {
        json!({})
    };
    if eff_is_kids {
        init_spaces.clear();
        init_spaces.push(SpaceScope::Regular);
    }

    let created: (DateTime<Utc>,) = sqlx::query_as(
        "INSERT INTO vl_users (user_id, username, display_name, password_hash, role, enabled, is_kids, kids_policy, permission_version, created_at, updated_at) \
         VALUES ($1, $2, $3, $4, $5, TRUE, $6, $7, 1, NOW(), NOW()) \
         RETURNING created_at",
    )
    .bind(uid)
    .bind(name)
    .bind(&display)
    .bind(&pw_hash)
    .bind(&body.role)
    .bind(eff_is_kids)
    .bind(&eff_kids_policy)
    .fetch_one(&mut *tx)
    .await
    .map_err(|e| VlError::Db(format!("创建用户失败: {e}")))?;

    for sp in &init_spaces {
        sqlx::query(
            "INSERT INTO user_mode_grants (user_id, mode, can_read, can_write_state, can_play, can_export, space_permission_version, granted_by, granted_at) \
             VALUES ($1, $2, TRUE, TRUE, TRUE, FALSE, 1, 'admin', NOW()) \
             ON CONFLICT (user_id, mode) DO UPDATE SET can_read = TRUE, revoked_at = NULL",
        )
        .bind(uid)
        .bind(sp.as_str())
        .execute(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("授予初始空间失败: {e}")))?;
    }

    tx.commit()
        .await
        .map_err(|e| VlError::Db(format!("提交建户事务失败: {e}")))?;

    Ok(Json(json!({
        "ok": true,
        "user": {
            "user_id": uid.to_string(),
            "username": name,
            "display_name": display,
            "role": body.role,
            "enabled": true,
            "has_password": true,
            "is_kids": eff_is_kids,
            "kids_policy": if eff_is_kids { eff_kids_policy } else { Value::Null },
            "created_at": created.0.to_rfc3339(),
            "last_login_at": Value::Null,
            "allowed_spaces": init_spaces.iter().map(|s| s.as_str()).collect::<Vec<_>>(),
        }
    })))
}

async fn update_user(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(user_id): Path<String>,
    Json(body): Json<UserUpdateReq>,
) -> VlResult<Json<Value>> {
    let conn_ref = conn.as_ref().map(|e| &e.0);
    let auth = require_admin(&st.pool, &st.cfg, &headers, conn_ref).await?;
    let uid = parse_uuid(&user_id, "user_id")?;
    let is_self = auth.user.user_id == uid;

    let mut tx = st
        .pool
        .begin()
        .await
        .map_err(|e| VlError::Db(format!("开启更新用户事务失败: {e}")))?;

    let row_opt: Option<(String, String, String, String, bool, bool, Value, Option<DateTime<Utc>>, Option<DateTime<Utc>>)> =
        sqlx::query_as(
            "SELECT username, display_name, password_hash, role, enabled, \
                    COALESCE(is_kids, FALSE), COALESCE(kids_policy, '{}'::jsonb), \
                    created_at, last_login_at \
             FROM vl_users WHERE user_id = $1 FOR UPDATE",
        )
        .bind(uid)
        .fetch_optional(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("查询用户失败: {e}")))?;
    let Some((mut username, mut display_name, mut pw_hash, mut role, mut enabled, mut is_kids, mut kids_policy, created_at, last_login_at)) = row_opt else {
        return Err(VlError::NotFound("user not found".into()));
    };

    if role == "super_admin" && !auth.is_super() {
        return Err(VlError::Forbidden("不能操作超级管理员".into()));
    }
    if role == "admin" && !auth.is_super() && !is_self {
        return Err(VlError::Forbidden("管理员不能操作其他管理员".into()));
    }
    if let Some(ref nr) = body.role {
        if nr != &role && !auth.is_super() {
            return Err(VlError::Forbidden("只有超级管理员能调整角色".into()));
        }
    }
    if role == "super_admin"
        && (body.enabled == Some(false)
            || body.role.as_deref().map(|r| r != "super_admin").unwrap_or(false))
    {
        return Err(VlError::BadRequest("超级管理员唯一，不能停用或降级".into()));
    }

    if let Some(ref new_un) = body.username {
        if role != "super_admin" || !auth.is_super() {
            return Err(VlError::Forbidden("只有超级管理员能改自己的用户名".into()));
        }
        let nu = new_un.trim();
        if !valid_username(nu) {
            return Err(VlError::BadRequest("用户名只能用字母数字中文._-，最长 64".into()));
        }
        let dup: Option<(Uuid,)> = sqlx::query_as(
            "SELECT user_id FROM vl_users WHERE lower(username) = lower($1) AND user_id <> $2 LIMIT 1",
        )
        .bind(nu)
        .bind(uid)
        .fetch_optional(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("检查用户名冲突失败: {e}")))?;
        if dup.is_some() {
            return Err(VlError::BadRequest("用户名已存在".into()));
        }
        username = nu.to_string();
    }

    if let Some(ref dn) = body.display_name {
        let d = dn.trim();
        display_name = if d.is_empty() {
            username.clone()
        } else {
            d.chars().take(128).collect()
        };
    }

    let mut revoke_sessions = false;
    let mut keep_hash: Option<String> = None;
    if let Some(ref pw) = body.password {
        if !pw.is_empty() || role == "super_admin" {
            if !pw.is_empty() && pw.len() < 4 {
                return Err(VlError::BadRequest("密码至少 4 位".into()));
            }
            pw_hash = if pw.is_empty() {
                String::new()
            } else {
                hash_password(pw)
            };
            revoke_sessions = true;
            if is_self {
                if let Some((tok, _)) = extract_web_token(&headers) {
                    keep_hash = Some(hash_token_sha256(&tok));
                }
            }
        }
    }

    if let Some(en) = body.enabled {
        enabled = en;
        if !enabled {
            revoke_sessions = true;
            keep_hash = None;
        }
    }

    if let Some(ref nr) = body.role {
        if nr != &role {
            if !matches!(nr.as_str(), "admin" | "user") {
                return Err(VlError::BadRequest(
                    "角色只能调整为管理员 / 普通用户，超级管理员唯一".into(),
                ));
            }
            role = nr.clone();
        }
    }

    if let Some(ik) = body.is_kids {
        if ik && role != "user" {
            return Err(VlError::BadRequest("管理员账号不可设为儿童模式".into()));
        }
        is_kids = ik;
    }
    if let Some(ref kp) = body.kids_policy {
        if kp.is_object() {
            kids_policy = kp.clone();
        }
    }
    if is_kids && !kids_policy.as_object().map(|o| !o.is_empty()).unwrap_or(false) {
        kids_policy = vl_db::models::default_kids_policy();
    }

    sqlx::query(
        "UPDATE vl_users \
         SET username = $2, display_name = $3, password_hash = $4, role = $5, enabled = $6, \
             is_kids = $7, kids_policy = $8, updated_at = NOW() \
         WHERE user_id = $1",
    )
    .bind(uid)
    .bind(&username)
    .bind(&display_name)
    .bind(&pw_hash)
    .bind(&role)
    .bind(enabled)
    .bind(is_kids)
    .bind(&kids_policy)
    .execute(&mut *tx)
    .await
    .map_err(|e| VlError::Db(format!("更新用户失败: {e}")))?;

    if is_kids {
        // 儿童模式强制吊销 midnight / av 空间授权
        let _ = sqlx::query(
            "UPDATE user_mode_grants SET revoked_at = NOW(), can_read = FALSE \
             WHERE user_id = $1 AND mode IN ('midnight', 'av') AND revoked_at IS NULL",
        )
        .bind(uid)
        .execute(&mut *tx)
        .await;
    }

    if revoke_sessions {
        if let Some(ref kh) = keep_hash {
            sqlx::query(
                "UPDATE vl_sessions SET revoked_at = NOW() \
                 WHERE user_id = $1 AND revoked_at IS NULL AND token_hash <> $2",
            )
            .bind(uid)
            .bind(kh)
            .execute(&mut *tx)
            .await
            .map_err(|e| VlError::Db(format!("吊销旧会话失败: {e}")))?;
        } else {
            sqlx::query(
                "UPDATE vl_sessions SET revoked_at = NOW() \
                 WHERE user_id = $1 AND revoked_at IS NULL",
            )
            .bind(uid)
            .execute(&mut *tx)
            .await
            .map_err(|e| VlError::Db(format!("吊销用户会话失败: {e}")))?;
        }
    }

    tx.commit()
        .await
        .map_err(|e| VlError::Db(format!("提交更新用户事务失败: {e}")))?;

    Ok(Json(json!({
        "ok": true,
        "user": {
            "user_id": uid.to_string(),
            "username": username,
            "display_name": display_name,
            "role": role,
            "enabled": enabled,
            "has_password": !pw_hash.is_empty(),
            "is_kids": is_kids,
            "kids_policy": if is_kids { kids_policy } else { Value::Null },
            "created_at": created_at.map(|d| d.to_rfc3339()),
            "last_login_at": last_login_at.map(|d| d.to_rfc3339()),
        }
    })))
}

async fn delete_user(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(user_id): Path<String>,
    Query(q): Query<DeleteUserQuery>,
) -> VlResult<Json<Value>> {
    let conn_ref = conn.as_ref().map(|e| &e.0);
    let auth = require_admin(&st.pool, &st.cfg, &headers, conn_ref).await?;
    let uid = parse_uuid(&user_id, "user_id")?;

    let mut tx = st
        .pool
        .begin()
        .await
        .map_err(|e| VlError::Db(format!("开启删户事务失败: {e}")))?;

    let row_opt: Option<(String, String)> =
        sqlx::query_as("SELECT username, role FROM vl_users WHERE user_id = $1 FOR UPDATE")
            .bind(uid)
            .fetch_optional(&mut *tx)
            .await
            .map_err(|e| VlError::Db(format!("查询用户失败: {e}")))?;
    let Some((username, role)) = row_opt else {
        return Err(VlError::NotFound("user not found".into()));
    };

    if q.confirm.as_deref().unwrap_or("").trim() != username {
        return Err(VlError::BadRequest("二次确认不匹配，未删除".into()));
    }
    if auth.user.user_id == uid {
        return Err(VlError::BadRequest("不能删除自己".into()));
    }
    if role == "super_admin" {
        return Err(VlError::BadRequest("超级管理员唯一，不能删除".into()));
    }
    if role == "admin" && !auth.is_super() {
        return Err(VlError::Forbidden("只有超级管理员能删除管理员".into()));
    }

    for stmt in [
        "DELETE FROM vl_sessions WHERE user_id = $1",
        "DELETE FROM api_tokens WHERE user_id = $1",
        "DELETE FROM admin_tokens WHERE user_id = $1",
        "DELETE FROM user_mode_grants WHERE user_id = $1",
        "DELETE FROM user_work_state WHERE user_id = $1",
        "DELETE FROM user_episode_state WHERE user_id = $1",
        "DELETE FROM collection_items WHERE collection_id IN (SELECT collection_id FROM collections WHERE owner_user_id = $1)",
        "DELETE FROM collections WHERE owner_user_id = $1",
        "DELETE FROM watch_events WHERE user_id = $1",
    ] {
        sqlx::query(stmt)
            .bind(uid)
            .execute(&mut *tx)
            .await
            .map_err(|e| VlError::Db(format!("级联清理用户数据失败: {e}")))?;
    }

    let suffix = format!("%:{uid}");
    sqlx::query("DELETE FROM app_state WHERE key LIKE $1")
        .bind(&suffix)
        .execute(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("清理用户状态失败: {e}")))?;

    sqlx::query("DELETE FROM vl_users WHERE user_id = $1")
        .bind(uid)
        .execute(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("删除用户失败: {e}")))?;

    tx.commit()
        .await
        .map_err(|e| VlError::Db(format!("提交删户事务失败: {e}")))?;

    st.cache.invalidate_all();
    Ok(Json(json!({ "ok": true, "deleted": user_id })))
}

async fn user_insights(
    State(st): State<WebState>,
    headers: HeaderMap,
    conn: Option<Extension<ConnectInfo<SocketAddr>>>,
    Path(user_id): Path<String>,
) -> VlResult<Json<Value>> {
    let conn_ref = conn.as_ref().map(|e| &e.0);
    let _auth = require_super(&st.pool, &st.cfg, &headers, conn_ref).await?;
    let uid = parse_uuid(&user_id, "user_id")?;

    let row_opt: Option<(String, String)> =
        sqlx::query_as("SELECT username, role FROM vl_users WHERE user_id = $1")
            .bind(uid)
            .fetch_optional(&st.pool)
            .await
            .map_err(|e| VlError::Db(format!("查询用户失败: {e}")))?;
    let Some((username, role)) = row_opt else {
        return Err(VlError::NotFound("user not found".into()));
    };

    let (favs, rated, watchlist): (Vec<Value>, Vec<Value>, Vec<Value>) = if role == "super_admin" {
        let frows: Vec<(Uuid, String, Option<i32>, String, String)> = sqlx::query_as(
            "SELECT work_id, canonical_title, year, media_type, primary_category \
             FROM works WHERE is_favorite = TRUE AND merged_into_work_id IS NULL \
             ORDER BY last_seen_at DESC LIMIT 50",
        )
        .fetch_all(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("查询超管收藏失败: {e}")))?;
        let rrows: Vec<(Uuid, String, Option<i32>, String, String, Option<f64>)> = sqlx::query_as(
            "SELECT work_id, canonical_title, year, media_type, primary_category, personal_rating \
             FROM works WHERE personal_rating IS NOT NULL AND merged_into_work_id IS NULL \
             ORDER BY personal_rating DESC, last_seen_at DESC LIMIT 50",
        )
        .fetch_all(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("查询超管评分失败: {e}")))?;
        let wrows: Vec<(Uuid, String, Option<i32>, String, String)> = sqlx::query_as(
            "SELECT work_id, canonical_title, year, media_type, primary_category \
             FROM works WHERE is_favorite = TRUE AND is_played = FALSE AND merged_into_work_id IS NULL \
             ORDER BY last_seen_at DESC LIMIT 50",
        )
        .fetch_all(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("查询超管待观看失败: {e}")))?;
        (
            frows
                .into_iter()
                .map(|(id, t, y, m, c)| json!({ "work_id": id, "title": t, "year": y, "media_type": m, "category": c }))
                .collect(),
            rrows
                .into_iter()
                .map(|(id, t, y, m, c, pr)| json!({ "work_id": id, "title": t, "year": y, "media_type": m, "category": c, "personal_rating": pr }))
                .collect(),
            wrows
                .into_iter()
                .map(|(id, t, y, m, c)| json!({ "work_id": id, "title": t, "year": y, "media_type": m, "category": c }))
                .collect(),
        )
    } else {
        let frows: Vec<(Uuid, String, Option<i32>, String, String)> = sqlx::query_as(
            "SELECT w.work_id, w.canonical_title, w.year, w.media_type, w.primary_category \
             FROM user_work_state uws JOIN works w ON w.work_id = uws.work_id \
             WHERE uws.user_id = $1 AND uws.is_favorite = TRUE \
             ORDER BY uws.updated_at DESC LIMIT 50",
        )
        .bind(uid)
        .fetch_all(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("查询用户收藏失败: {e}")))?;
        let rrows: Vec<(Uuid, String, Option<i32>, String, String, Option<i32>)> = sqlx::query_as(
            "SELECT w.work_id, w.canonical_title, w.year, w.media_type, w.primary_category, uws.personal_rating \
             FROM user_work_state uws JOIN works w ON w.work_id = uws.work_id \
             WHERE uws.user_id = $1 AND uws.personal_rating IS NOT NULL \
             ORDER BY uws.personal_rating DESC, uws.updated_at DESC LIMIT 50",
        )
        .bind(uid)
        .fetch_all(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("查询用户评分失败: {e}")))?;
        let wrows: Vec<(Uuid, String, Option<i32>, String, String)> = sqlx::query_as(
            "SELECT w.work_id, w.canonical_title, w.year, w.media_type, w.primary_category \
             FROM user_work_state uws JOIN works w ON w.work_id = uws.work_id \
             WHERE uws.user_id = $1 AND uws.is_favorite = TRUE AND uws.is_played = FALSE \
             ORDER BY uws.updated_at DESC LIMIT 50",
        )
        .bind(uid)
        .fetch_all(&st.pool)
        .await
        .map_err(|e| VlError::Db(format!("查询用户待观看失败: {e}")))?;
        (
            frows
                .into_iter()
                .map(|(id, t, y, m, c)| json!({ "work_id": id, "title": t, "year": y, "media_type": m, "category": c }))
                .collect(),
            rrows
                .into_iter()
                .map(|(id, t, y, m, c, pr)| json!({ "work_id": id, "title": t, "year": y, "media_type": m, "category": c, "personal_rating": pr }))
                .collect(),
            wrows
                .into_iter()
                .map(|(id, t, y, m, c)| json!({ "work_id": id, "title": t, "year": y, "media_type": m, "category": c }))
                .collect(),
        )
    };

    let col_rows: Vec<(Uuid, String, i64)> = if role == "super_admin" {
        sqlx::query_as(
            "SELECT c.collection_id, c.name, count(ci.id)::bigint \
             FROM collections c LEFT JOIN collection_items ci ON ci.collection_id = c.collection_id \
             WHERE c.owner_user_id IS NULL GROUP BY c.collection_id ORDER BY c.updated_at DESC LIMIT 50",
        )
        .fetch_all(&st.pool)
        .await
    } else {
        sqlx::query_as(
            "SELECT c.collection_id, c.name, count(ci.id)::bigint \
             FROM collections c LEFT JOIN collection_items ci ON ci.collection_id = c.collection_id \
             WHERE c.owner_user_id = $1 GROUP BY c.collection_id ORDER BY c.updated_at DESC LIMIT 50",
        )
        .bind(uid)
        .fetch_all(&st.pool)
        .await
    }
    .map_err(|e| VlError::Db(format!("查询用户片单失败: {e}")))?;

    let collections: Vec<Value> = col_rows
        .into_iter()
        .map(|(cid, name, cnt)| json!({ "collection_id": cid.to_string(), "name": name, "count": cnt }))
        .collect();

    Ok(Json(json!({
        "ok": true,
        "user": { "user_id": uid.to_string(), "username": username, "role": role },
        "favorites": favs,
        "rated": rated,
        "watchlist": watchlist,
        "collections": collections,
    })))
}
