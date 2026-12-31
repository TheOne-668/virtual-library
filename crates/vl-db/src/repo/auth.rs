use serde_json::Value;
use sqlx::PgPool;
use tracing::warn;
use uuid::Uuid;
use vl_core::{VlError, VlResult};

use crate::models::{default_kids_policy, AuthUser, SourceRow};
use crate::repo::works::hash_token_sha256;

/// P3 幂等启动迁移：为 `vl_users` 扩展 `is_kids`/`kids_policy`/`parent_pin_hash`，
/// 为 `vl_sessions` 扩展会话级一键儿童模式字段（默认非儿童，100% 向后兼容）。
pub async fn run_p3_kids_mode_migration(pool: &PgPool) {
    for stmt in [
        "ALTER TABLE vl_users ADD COLUMN IF NOT EXISTS is_kids BOOLEAN NOT NULL DEFAULT FALSE",
        "ALTER TABLE vl_users ADD COLUMN IF NOT EXISTS kids_policy JSONB NOT NULL DEFAULT '{}'::jsonb",
        "ALTER TABLE vl_users ADD COLUMN IF NOT EXISTS parent_pin_hash TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE vl_sessions ADD COLUMN IF NOT EXISTS kids_mode_active BOOLEAN NOT NULL DEFAULT FALSE",
        "ALTER TABLE vl_sessions ADD COLUMN IF NOT EXISTS kids_profile_id UUID NULL",
        "ALTER TABLE vl_sessions ADD COLUMN IF NOT EXISTS kids_policy_override JSONB NOT NULL DEFAULT '{}'::jsonb",
    ] {
        if let Err(e) = sqlx::query(stmt).execute(pool).await {
            warn!("P3 儿童模式迁移语句失败 ({stmt}): {e}");
        }
    }
}

/// 从 `app_state['kids_default_policy']` 加载全局默认儿童策略（缺失时回退 `default_kids_policy()`）。
/// 家长精选片单 `allowed_collection_ids` 等全局配置通过该键生效，避免硬编码。
pub async fn load_default_kids_policy(pool: &PgPool) -> Value {
    let mut base = default_kids_policy();
    if let Ok(Some(stored)) = crate::repo::app_state::get_state(pool, "kids_default_policy").await {
        if let (Some(base_obj), Some(st_obj)) = (base.as_object_mut(), stored.as_object()) {
            for (k, v) in st_obj {
                base_obj.insert(k.clone(), v.clone());
            }
        }
    }
    base
}

fn normalize_kids_policy_with_default(is_kids: bool, raw: Value, fallback: Value) -> Value {
    if !is_kids {
        return Value::Null;
    }
    if raw.as_object().map(|o| !o.is_empty()).unwrap_or(false) {
        crate::models::merge_kids_policy(&fallback, &raw, None)
    } else {
        crate::models::merge_kids_policy(&fallback, &serde_json::json!({}), None)
    }
}

/// 解析会话/API Token/Admin Token，严格校验 revoked_at / expires_at / permission_version 与儿童模式隔离。
pub async fn resolve_token(pool: &PgPool, raw_token: &str) -> VlResult<Option<AuthUser>> {
    if raw_token.trim().is_empty() {
        return Ok(None);
    }
    let th = hash_token_sha256(raw_token.trim());

    // 1. vl_sessions（兼容账号级 is_kids 与会话级一键切换 kids_mode_active）
    let sess: Option<(
        Uuid,
        String,
        String,
        String,
        String,
        Option<String>,
        i32,
        i32,
        bool,
        Value,
        bool,
        Option<Uuid>,
        Value,
    )> = sqlx::query_as(
        "SELECT u.user_id, u.username, u.display_name, u.role, s.kind, s.mode_scope, \
                s.permission_version, u.permission_version, \
                COALESCE(u.is_kids, FALSE), COALESCE(u.kids_policy, '{}'::jsonb), \
                COALESCE(s.kids_mode_active, FALSE), s.kids_profile_id, \
                COALESCE(s.kids_policy_override, '{}'::jsonb) \
         FROM vl_sessions s \
         JOIN vl_users u ON u.user_id = s.user_id \
         WHERE s.token_hash = $1 \
           AND s.revoked_at IS NULL \
           AND s.expires_at > NOW() \
           AND u.enabled = TRUE",
    )
    .bind(&th)
    .fetch_optional(pool)
    .await
    .map_err(|e| VlError::Db(format!("校验会话失败: {e}")))?;

    if let Some((
        uid,
        username,
        display_name,
        role,
        kind,
        mode_scope,
        s_ver,
        u_ver,
        acct_is_kids,
        acct_kp,
        sess_kids_active,
        sess_kids_profile_id,
        sess_kp_override,
    )) = sess
    {
        if s_ver == u_ver {
            let eff_is_kids = acct_is_kids || sess_kids_active;
            let default_kp = if eff_is_kids {
                load_default_kids_policy(pool).await
            } else {
                Value::Null
            };
            let (kids_mode_source, active_kids_profile_id, eff_policy) = if acct_is_kids {
                (
                    Some("account".to_string()),
                    None,
                    normalize_kids_policy_with_default(true, acct_kp, default_kp),
                )
            } else if sess_kids_active {
                let profile_policy = if let Some(kpid) = sess_kids_profile_id {
                    sqlx::query_scalar::<_, Value>(
                        "SELECT COALESCE(kids_policy, '{}'::jsonb) FROM vl_users \
                         WHERE user_id = $1 AND enabled = TRUE AND COALESCE(is_kids, FALSE) = TRUE",
                    )
                    .bind(kpid)
                    .fetch_optional(pool)
                    .await
                    .ok()
                    .flatten()
                } else {
                    None
                };
                let picked = if sess_kp_override
                    .as_object()
                    .map(|o| !o.is_empty())
                    .unwrap_or(false)
                {
                    sess_kp_override
                } else if let Some(pp) = profile_policy {
                    pp
                } else {
                    default_kp.clone()
                };
                (
                    Some("session_switch".to_string()),
                    sess_kids_profile_id,
                    normalize_kids_policy_with_default(true, picked, default_kp),
                )
            } else {
                (None, None, Value::Null)
            };

            let allowed_spaces = if eff_is_kids {
                vec!["regular".into()]
            } else {
                load_allowed_spaces(pool, uid, &role).await?
            };
            return Ok(Some(AuthUser {
                user_id: uid,
                username,
                display_name,
                role,
                allowed_spaces,
                token_kind: kind,
                mode_scope,
                is_kids: eff_is_kids,
                kids_policy: eff_policy,
                kids_mode_source,
                active_kids_profile_id,
                session_token_hash: Some(th),
            }));
        }
    }

    // 2. api_tokens（强制 mode_scope）
    let api_tok: Option<(Uuid, String, String, String, String, i32, i32, bool, Value)> = sqlx::query_as(
        "SELECT u.user_id, u.username, u.display_name, u.role, t.mode_scope, \
                t.permission_version, u.permission_version, \
                COALESCE(u.is_kids, FALSE), COALESCE(u.kids_policy, '{}'::jsonb) \
         FROM api_tokens t \
         JOIN vl_users u ON u.user_id = t.user_id \
         WHERE t.token_hash = $1 \
           AND t.revoked_at IS NULL \
           AND (t.expires_at IS NULL OR t.expires_at > NOW()) \
           AND u.enabled = TRUE",
    )
    .bind(&th)
    .fetch_optional(pool)
    .await
    .map_err(|e| VlError::Db(format!("校验 api_token 失败: {e}")))?;

    if let Some((uid, username, display_name, role, mode_scope, t_ver, u_ver, is_kids, raw_kp)) = api_tok {
        if t_ver == u_ver {
            let default_kp = if is_kids {
                load_default_kids_policy(pool).await
            } else {
                Value::Null
            };
            let allowed_spaces = if is_kids {
                vec!["regular".into()]
            } else {
                load_allowed_spaces(pool, uid, &role).await?
            };
            return Ok(Some(AuthUser {
                user_id: uid,
                username,
                display_name,
                role,
                allowed_spaces,
                token_kind: "api_token".into(),
                mode_scope: Some(mode_scope),
                is_kids,
                kids_policy: normalize_kids_policy_with_default(is_kids, raw_kp, default_kp),
                kids_mode_source: if is_kids { Some("account".into()) } else { None },
                active_kids_profile_id: None,
                session_token_hash: None,
            }));
        }
    }

    // 3. admin_tokens
    let adm_tok: Option<(Uuid, String, String, String, i32, i32, bool, Value)> = sqlx::query_as(
        "SELECT u.user_id, u.username, u.display_name, u.role, \
                t.permission_version, u.permission_version, \
                COALESCE(u.is_kids, FALSE), COALESCE(u.kids_policy, '{}'::jsonb) \
         FROM admin_tokens t \
         JOIN vl_users u ON u.user_id = t.user_id \
         WHERE t.token_hash = $1 \
           AND t.revoked_at IS NULL \
           AND (t.expires_at IS NULL OR t.expires_at > NOW()) \
           AND u.enabled = TRUE",
    )
    .bind(&th)
    .fetch_optional(pool)
    .await
    .map_err(|e| VlError::Db(format!("校验 admin_token 失败: {e}")))?;

    if let Some((uid, username, display_name, role, t_ver, u_ver, is_kids, raw_kp)) = adm_tok {
        if t_ver == u_ver {
            let default_kp = if is_kids {
                load_default_kids_policy(pool).await
            } else {
                Value::Null
            };
            let allowed_spaces = if is_kids {
                vec!["regular".into()]
            } else {
                load_allowed_spaces(pool, uid, &role).await?
            };
            return Ok(Some(AuthUser {
                user_id: uid,
                username,
                display_name,
                role,
                allowed_spaces,
                token_kind: "admin_token".into(),
                mode_scope: None,
                is_kids,
                kids_policy: normalize_kids_policy_with_default(is_kids, raw_kp, default_kp),
                kids_mode_source: if is_kids { Some("account".into()) } else { None },
                active_kids_profile_id: None,
                session_token_hash: None,
            }));
        }
    }

    Ok(None)
}

async fn load_allowed_spaces(pool: &PgPool, user_id: Uuid, role: &str) -> VlResult<Vec<String>> {
    if role.eq_ignore_ascii_case("super_admin") || role.eq_ignore_ascii_case("admin") {
        return Ok(vec!["regular".into(), "midnight".into(), "av".into()]);
    }
    let rows: Vec<(String,)> = sqlx::query_as(
        "SELECT mode FROM user_mode_grants \
         WHERE user_id = $1 AND revoked_at IS NULL AND can_read = TRUE",
    )
    .bind(user_id)
    .fetch_all(pool)
    .await
    .map_err(|e| VlError::Db(format!("查询用户空间授权失败: {e}")))?;
    Ok(rows.into_iter().map(|(m,)| m).collect())
}

/// 列出全部媒体源（脱敏：不查询/不透出 secret_ref）。
pub async fn list_sources(pool: &PgPool) -> VlResult<Vec<SourceRow>> {
    sqlx::query_as(
        "SELECT source_id, kind, name, base_url, enabled, config_json, \
                health_status, last_success_at, last_error, updated_at \
         FROM sources ORDER BY name ASC",
    )
    .fetch_all(pool)
    .await
    .map_err(|e| VlError::Db(format!("查询 sources 失败: {e}")))
}
