use axum::extract::{Path, State};
use axum::http::{HeaderMap, StatusCode, Uri};
use axum::body::Bytes;
use axum::{Extension, Json};
use chrono::{Duration, Utc};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use sqlx::FromRow;
use tracing::warn;
use uuid::Uuid;
use vl_core::playback_ticket::{verify_playback_ticket, PlaybackTicketClaims, TICKET_PREFIX};
use vl_core::security::{constant_time_eq, extract_emby_token};
use vl_core::{SpaceScope, VlError, VlResult};
use vl_db::models::AuthUser;
use vl_db::repo::auth::resolve_token;
use vl_db::repo::works::hash_token_sha256;

use crate::helpers::{load_server_id, user_dto, EMBY_USER_ID};
use crate::{EmbyState, RequestSpace};

#[allow(dead_code)]
#[derive(Debug, FromRow)]
struct DbUserRow {
    user_id: Uuid,
    username: String,
    display_name: String,
    password_hash: String,
    role: String,
    enabled: bool,
    permission_version: i32,
}

/// 从 `Cookie` 请求头提取 Web 管理台登录会话 `vl_session`（用于封面工坊等浏览器的 Emby 只读预览）。
fn extract_web_session_cookie(headers: &HeaderMap) -> Option<String> {
    for val in headers.get_all(axum::http::header::COOKIE) {
        let Ok(raw) = val.to_str() else { continue };
        for part in raw.split(';') {
            if let Some((k, v)) = part.trim().split_once('=') {
                if k.trim() == "vl_session" {
                    let tok = v.trim();
                    if !tok.is_empty() {
                        return Some(tok.to_string());
                    }
                }
            }
        }
    }
    None
}

/// 校验 Emby Token（支持 `vl_sessions` / `api_tokens` / `admin_tokens`，并兼容 `VL_API_TOKEN` 与 Web `vl_session` Cookie）。
/// 若请求携带空间上下文，严格验证 `user.can_access_space(space)`；严禁 `vlpt1.` 播放票据与匿名请求越权。
pub async fn require_emby_auth(
    st: &EmbyState,
    headers: &HeaderMap,
    query: Option<&str>,
    space: Option<SpaceScope>,
) -> VlResult<AuthUser> {
    let token = extract_emby_token(headers, query);
    if let Some(ref tok) = token {
        if tok.starts_with(TICKET_PREFIX) {
            // 受限播放票据严禁通过普通 require_emby_auth 越权访问列表/管理/写接口；
            // 播放端点请走 `require_playback_auth` 并强制绑定 `work_id + space`。
            if verify_playback_ticket(&st.cfg.api_token, tok).is_none() {
                return Err(VlError::Unauthorized("播放票据无效或已过期".into()));
            }
            return Err(VlError::Forbidden("受限播放票据仅可用于绑定的作品播放与流读取".into()));
        }
        if let Some(user) = resolve_token(&st.pool, tok).await? {
            if let Some(sc) = space {
                if !user.can_access_space(sc.as_str()) {
                    return Err(VlError::Forbidden("当前凭据无权访问该空间".into()));
                }
            }
            return Ok(user);
        }
        // 兼容环境变量全局 API Token（运维/MP 探测）
        if !st.cfg.api_token.is_empty() && constant_time_eq(tok, &st.cfg.api_token) {
            return Ok(AuthUser {
                user_id: Uuid::parse_str(EMBY_USER_ID).unwrap_or_else(|_| Uuid::nil()),
                username: st.cfg.emby_username.clone(),
                display_name: st.cfg.emby_username.clone(),
                role: "super_admin".into(),
                allowed_spaces: vec!["regular".into(), "midnight".into(), "av".into()],
                token_kind: "env_api_token".into(),
                mode_scope: space.map(|s| s.as_str().to_string()),
                is_kids: false,
                kids_policy: Value::Null,
                kids_mode_source: None,
                active_kids_profile_id: None,
                session_token_hash: None,
            });
        }
        // 显式携带了无效 Emby Token 时直接 401，绝不静默回退 Cookie
        return Err(VlError::Unauthorized("需要有效的 Emby AccessToken 或 api_key".into()));
    }

    // 兼容 Web 管理台浏览器请求携带的 `vl_session` Cookie（如封面工坊预览 `/regular/emby/Users/TheOne/Views`）。
    // 严格校验 `vl_sessions` 有效性（未撤销、未过期、permission_version 一致）与空间授权，绝不放宽匿名访问。
    if let Some(cookie_tok) = extract_web_session_cookie(headers) {
        if cookie_tok.starts_with(TICKET_PREFIX) {
            return Err(VlError::Forbidden("受限播放票据仅可用于绑定的作品播放与流读取".into()));
        }
        if let Some(user) = resolve_token(&st.pool, &cookie_tok).await? {
            if user.token_kind == "admin_token" {
                return Err(VlError::Forbidden("管理凭据禁止访问 Emby 媒体接口".into()));
            }
            if let Some(sc) = space {
                if !user.can_access_space(sc.as_str()) {
                    return Err(VlError::Forbidden("当前会话无权访问该空间".into()));
                }
            }
            return Ok(user);
        }
    }

    Err(VlError::Unauthorized("需要有效的 Emby AccessToken 或 api_key".into()))
}

/// 播放链路鉴权：兼容常规 Emby Token 与 `vlpt1.` 受限播放票据。
/// 当命中 `vlpt1.` 票据时，返回只读受限身份与 `Some(claims)`，调用方必须再调用
/// `ensure_ticket_allows_work` 强制校验 `work_id + space` 绑定关系。
pub async fn require_playback_auth(
    st: &EmbyState,
    headers: &HeaderMap,
    query: Option<&str>,
    space: SpaceScope,
) -> VlResult<(AuthUser, Option<PlaybackTicketClaims>)> {
    if let Some(tok) = extract_emby_token(headers, query) {
        if tok.starts_with(TICKET_PREFIX) {
            let claims = verify_playback_ticket(&st.cfg.api_token, &tok)
                .ok_or_else(|| VlError::Unauthorized("播放票据无效或已过期".into()))?;
            if !claims.space.eq_ignore_ascii_case(space.as_str()) {
                return Err(VlError::Forbidden("播放票据无权跨空间访问".into()));
            }
            let ticket_user = AuthUser {
                user_id: claims.user_id.unwrap_or_else(Uuid::nil),
                username: "playback_ticket".into(),
                display_name: "受限播放票据".into(),
                role: "viewer".into(),
                allowed_spaces: vec![space.as_str().to_string()],
                token_kind: "playback_ticket".into(),
                mode_scope: Some(space.as_str().to_string()),
                is_kids: false,
                kids_policy: Value::Null,
                kids_mode_source: None,
                active_kids_profile_id: None,
                session_token_hash: None,
            };
            return Ok((ticket_user, Some(claims)));
        }
    }
    let user = require_emby_auth(st, headers, query, Some(space)).await?;
    Ok((user, None))
}

/// 校验受限播放票据是否绑定当前 `space + work_id`（非票据请求直接放行）。
pub fn ensure_ticket_allows_work(
    ticket: Option<&PlaybackTicketClaims>,
    space: SpaceScope,
    work_id: Uuid,
) -> VlResult<()> {
    if let Some(claims) = ticket {
        if !claims.matches_scope(space, work_id) {
            return Err(VlError::Forbidden("播放票据无权访问该作品或空间".into()));
        }
    }
    Ok(())
}

/// `GET /Users/Public` & `/emby/Users/Public`
/// 仅暴露超级管理员账户，不枚举全部用户（v2.5.12 审计口径）。
pub async fn users_public(State(st): State<EmbyState>) -> Json<Value> {
    let sid = load_server_id(&st.pool).await;
    let rows: Vec<DbUserRow> = sqlx::query_as(
        "SELECT user_id, username, COALESCE(display_name, username) AS display_name, \
                COALESCE(password_hash, '') AS password_hash, role, enabled, \
                COALESCE(permission_version, 1) AS permission_version \
         FROM vl_users WHERE enabled = TRUE AND role = 'super_admin' ORDER BY created_at ASC",
    )
    .fetch_all(&st.pool)
    .await
    .unwrap_or_default();

    if rows.is_empty() {
        let has_pw = !st.cfg.emby_password.is_empty();
        return Json(json!([user_dto(&sid, &st.cfg, None, has_pw)]));
    }

    let list: Vec<Value> = rows
        .into_iter()
        .map(|r| {
            let u = AuthUser {
                user_id: r.user_id,
                username: r.username,
                display_name: r.display_name,
                role: r.role,
                allowed_spaces: vec!["regular".into(), "midnight".into(), "av".into()],
                token_kind: "public".into(),
                mode_scope: None,
                is_kids: false,
                kids_policy: Value::Null,
                kids_mode_source: None,
                active_kids_profile_id: None,
                session_token_hash: None,
            };
            user_dto(&sid, &st.cfg, Some(&u), !r.password_hash.is_empty())
        })
        .collect();
    Json(Value::Array(list))
}

/// `GET /Users` & `/emby/Users`
pub async fn users_list(
    State(st): State<EmbyState>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<Json<Value>> {
    let user = require_emby_auth(&st, &headers, uri.query(), space.as_ref().map(|e| e.0 .0)).await?;
    let sid = load_server_id(&st.pool).await;
    Ok(Json(json!([user_dto(
        &sid,
        &st.cfg,
        Some(&user),
        !st.cfg.emby_password.is_empty()
    )])))
}

/// `GET /Users/Query` & `/emby/Users/Query`
pub async fn users_query(
    State(st): State<EmbyState>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<Json<Value>> {
    let user = require_emby_auth(&st, &headers, uri.query(), space.as_ref().map(|e| e.0 .0)).await?;
    let sid = load_server_id(&st.pool).await;
    Ok(Json(json!({
        "Items": [user_dto(&sid, &st.cfg, Some(&user), !st.cfg.emby_password.is_empty())],
        "TotalRecordCount": 1,
        "StartIndex": 0,
    })))
}

/// `POST /Users/AuthenticateByName` & `/emby/Users/AuthenticateByName`
pub async fn authenticate_by_name(
    State(st): State<EmbyState>,
    headers: HeaderMap,
    space: Option<Extension<RequestSpace>>,
    body_bytes: Bytes,
) -> VlResult<(StatusCode, Json<Value>)> {
    let body: Value = serde_json::from_slice(&body_bytes).unwrap_or_else(|_| json!({}));
    let username = body
        .get("Username")
        .or_else(|| body.get("username"))
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim()
        .to_string();
    let pw = body
        .get("Pw")
        .or_else(|| body.get("Password"))
        .or_else(|| body.get("pw"))
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string();

    if username.is_empty() {
        return Err(VlError::Unauthorized("Invalid username or password".into()));
    }

    let req_space = space.map(|Extension(s)| s.0);
    let sid = load_server_id(&st.pool).await;
    let user_row: Option<DbUserRow> = sqlx::query_as(
        "SELECT user_id, username, COALESCE(display_name, username) AS display_name, \
                COALESCE(password_hash, '') AS password_hash, role, enabled, \
                COALESCE(permission_version, 1) AS permission_version \
         FROM vl_users WHERE lower(username) = lower($1) AND enabled = TRUE LIMIT 1",
    )
    .bind(&username)
    .fetch_optional(&st.pool)
    .await
    .map_err(|e| VlError::Db(format!("查询用户失败: {e}")))?;

    let mut matched: Option<(DbUserRow, bool)> = None;
    if let Some(u) = user_row {
        let mut pw_ok = verify_pbkdf2_sha256(&pw, &u.password_hash);
        if let Some(sc) = req_space {
            // 若该空间有独立锁密码哈希，优先校验空间密码
            let grant: Option<(Option<String>, bool)> = sqlx::query_as(
                "SELECT space_password_hash, can_read FROM user_mode_grants \
                 WHERE user_id = $1 AND mode = $2 AND revoked_at IS NULL",
            )
            .bind(u.user_id)
            .bind(sc.as_str())
            .fetch_optional(&st.pool)
            .await
            .unwrap_or(None);

            let is_super = u.role.eq_ignore_ascii_case("super_admin")
                || u.role.eq_ignore_ascii_case("admin");
            if let Some((sp_hash, can_read)) = grant {
                if !can_read && !is_super {
                    return Err(VlError::Unauthorized("Invalid username or password".into()));
                }
                if let Some(ref sh) = sp_hash {
                    if !sh.is_empty() {
                        pw_ok = verify_pbkdf2_sha256(&pw, sh);
                    }
                }
            } else if !is_super {
                return Err(VlError::Unauthorized("Invalid username or password".into()));
            }
        }
        // 配置空密时允许无密码登录（需依赖上游内网可信判定；此处与 Python 保持一致）
        if !pw_ok && u.password_hash.is_empty() && pw.is_empty() {
            pw_ok = true;
        }
        if pw_ok {
            let has_pw = !u.password_hash.is_empty();
            matched = Some((u, has_pw));
        }
    } else if username.eq_ignore_ascii_case(&st.cfg.emby_username) {
        // 兜底：若 vl_users 尚未种子化，校验环境变量 VL_EMBY_PASSWORD
        let env_pw_ok = if st.cfg.emby_password.is_empty() {
            pw.is_empty()
        } else {
            constant_time_eq(&pw, &st.cfg.emby_password)
        };
        if env_pw_ok {
            warn!("vl_users 未命中，使用环境变量 VL_EMBY_USERNAME/VL_EMBY_PASSWORD 兜底认证");
            let uid = Uuid::parse_str(EMBY_USER_ID).unwrap_or_else(|_| Uuid::new_v4());
            let synthetic = DbUserRow {
                user_id: uid,
                username: st.cfg.emby_username.clone(),
                display_name: st.cfg.emby_username.clone(),
                password_hash: String::new(),
                role: "super_admin".into(),
                enabled: true,
                permission_version: 1,
            };
            matched = Some((synthetic, !st.cfg.emby_password.is_empty()));
        }
    }

    let Some((u, has_pw)) = matched else {
        return Err(VlError::Unauthorized("Invalid username or password".into()));
    };

    let raw_token = format!("vl_{}{}", Uuid::new_v4().simple(), Uuid::new_v4().simple());
    let token_hash = hash_token_sha256(&raw_token);
    let device = headers
        .get("user-agent")
        .and_then(|v| v.to_str().ok())
        .unwrap_or("")
        .chars()
        .take(250)
        .collect::<String>();
    let mode_scope = req_space.map(|s| s.as_str().to_string());
    let expires_at = Utc::now() + Duration::days(30);

    let insert_res = sqlx::query(
        "INSERT INTO vl_sessions (token_hash, user_id, kind, mode_scope, permission_version, device, created_at, expires_at) \
         VALUES ($1, $2, 'emby', $3, $4, $5, NOW(), $6)",
    )
    .bind(&token_hash)
    .bind(u.user_id)
    .bind(&mode_scope)
    .bind(u.permission_version)
    .bind(&device)
    .bind(expires_at)
    .execute(&st.pool)
    .await;

    if let Err(e) = insert_res {
        warn!("写入 vl_sessions 失败（可能用户为环境变量兜底账户）: {e}");
    } else {
        let _ = sqlx::query("UPDATE vl_users SET last_login_at = NOW() WHERE user_id = $1")
            .bind(u.user_id)
            .execute(&st.pool)
            .await;
    }

    let auth_user = AuthUser {
        user_id: u.user_id,
        username: u.username.clone(),
        display_name: u.display_name,
        role: u.role,
        allowed_spaces: vec!["regular".into(), "midnight".into(), "av".into()],
        token_kind: "emby".into(),
        mode_scope,
        is_kids: false,
        kids_policy: Value::Null,
        kids_mode_source: None,
        active_kids_profile_id: None,
        session_token_hash: None,
    };
    let udto = user_dto(&sid, &st.cfg, Some(&auth_user), has_pw);
    let client_name = extract_client_name(&headers);

    Ok((
        StatusCode::OK,
        Json(json!({
            "User": udto,
            "SessionInfo": {
                "PlayState": { "CanSeek": false, "IsPaused": false, "IsMuted": false },
                "Id": Uuid::new_v4().simple().to_string(),
                "UserId": udto["Id"],
                "UserName": udto["Name"],
                "Client": client_name,
                "ServerId": sid,
            },
            "AccessToken": raw_token,
            "ServerId": sid,
        })),
    ))
}

/// `GET /Users/Me` & `/emby/Users/Me`
pub async fn get_user_me(
    State(st): State<EmbyState>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<Json<Value>> {
    let user = require_emby_auth(&st, &headers, uri.query(), space.as_ref().map(|e| e.0 .0)).await?;
    let sid = load_server_id(&st.pool).await;
    Ok(Json(user_dto(
        &sid,
        &st.cfg,
        Some(&user),
        !st.cfg.emby_password.is_empty(),
    )))
}

/// `GET /Users/{user_id}` & `/emby/Users/{user_id}`
pub async fn get_user_by_id(
    State(st): State<EmbyState>,
    Path(_user_id): Path<String>,
    headers: HeaderMap,
    uri: Uri,
    space: Option<Extension<RequestSpace>>,
) -> VlResult<Json<Value>> {
    get_user_me(State(st), headers, uri, space).await
}

fn extract_client_name(headers: &HeaderMap) -> String {
    for h in ["x-emby-authorization", "authorization"] {
        if let Some(val) = headers.get(h).and_then(|v| v.to_str().ok()) {
            if let Some(idx) = val.find("Client=\"") {
                let rest = &val[idx + 8..];
                if let Some(end) = rest.find('"') {
                    return rest[..end].to_string();
                }
            }
        }
    }
    "Vidora".into()
}

/// 纯 Rust PBKDF2-HMAC-SHA256 校验（对齐 Python `pbkdf2$<rounds>$<salt_hex>$<dk_hex>` 格式）。
fn verify_pbkdf2_sha256(password: &str, stored: &str) -> bool {
    if stored.is_empty() {
        return password.is_empty();
    }
    let mut parts = stored.splitn(4, '$');
    let Some(_algo) = parts.next() else { return false };
    let Some(rounds_s) = parts.next() else { return false };
    let Some(salt_hex) = parts.next() else { return false };
    let Some(dk_hex) = parts.next() else { return false };

    let Ok(rounds) = rounds_s.parse::<u32>() else { return false };
    if rounds == 0 || rounds > 2_000_000 {
        return false;
    }
    let Ok(salt) = hex::decode(salt_hex) else { return false };
    let Ok(expected) = hex::decode(dk_hex) else { return false };
    if expected.is_empty() {
        return false;
    }

    let derived = pbkdf2_hmac_sha256(password.as_bytes(), &salt, rounds, expected.len());
    constant_time_eq(&hex::encode(derived), &hex::encode(expected))
}

fn hmac_sha256(key: &[u8], msg: &[u8]) -> [u8; 32] {
    let mut k_block = [0u8; 64];
    if key.len() > 64 {
        let mut h = Sha256::new();
        h.update(key);
        k_block[..32].copy_from_slice(&h.finalize());
    } else {
        k_block[..key.len()].copy_from_slice(key);
    }
    let mut ipad = [0x36u8; 64];
    let mut opad = [0x5cu8; 64];
    for i in 0..64 {
        ipad[i] ^= k_block[i];
        opad[i] ^= k_block[i];
    }
    let mut inner = Sha256::new();
    inner.update(ipad);
    inner.update(msg);
    let inner_digest = inner.finalize();

    let mut outer = Sha256::new();
    outer.update(opad);
    outer.update(inner_digest);
    let out = outer.finalize();
    let mut arr = [0u8; 32];
    arr.copy_from_slice(&out);
    arr
}

fn pbkdf2_hmac_sha256(password: &[u8], salt: &[u8], rounds: u32, dk_len: usize) -> Vec<u8> {
    let mut dk = Vec::with_capacity(dk_len);
    let mut block_idx: u32 = 1;
    while dk.len() < dk_len {
        let mut s_plus_i = Vec::with_capacity(salt.len() + 4);
        s_plus_i.extend_from_slice(salt);
        s_plus_i.extend_from_slice(&block_idx.to_be_bytes());
        let mut u = hmac_sha256(password, &s_plus_i);
        let mut t = u;
        for _ in 1..rounds {
            u = hmac_sha256(password, &u);
            for j in 0..32 {
                t[j] ^= u[j];
            }
        }
        dk.extend_from_slice(&t);
        block_idx += 1;
    }
    dk.truncate(dk_len);
    dk
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn extracts_vl_session_from_cookie_header() {
        let mut h = HeaderMap::new();
        assert_eq!(extract_web_session_cookie(&h), None);

        h.insert(
            axum::http::header::COOKIE,
            "theme=dark; vl_session=sess_abc123; lang=zh".parse().unwrap(),
        );
        assert_eq!(
            extract_web_session_cookie(&h).as_deref(),
            Some("sess_abc123")
        );

        let mut h2 = HeaderMap::new();
        h2.append(axum::http::header::COOKIE, "foo=bar".parse().unwrap());
        h2.append(
            axum::http::header::COOKIE,
            "vl_session=sess_multi".parse().unwrap(),
        );
        assert_eq!(
            extract_web_session_cookie(&h2).as_deref(),
            Some("sess_multi")
        );
    }
}
