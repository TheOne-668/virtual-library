use sqlx::PgPool;
use vl_core::{VlError, VlResult};

/// 读取 `app_state` 键值（短查询）。
pub async fn get_state(pool: &PgPool, key: &str) -> VlResult<Option<serde_json::Value>> {
    let row: Option<(serde_json::Value,)> =
        sqlx::query_as("SELECT value FROM app_state WHERE key = $1")
            .bind(key)
            .fetch_optional(pool)
            .await
            .map_err(|e| VlError::Db(format!("读取 app_state[{key}] 失败: {e}")))?;
    Ok(row.map(|(v,)| v))
}

/// 写入 `app_state` 键值（短事务 upsert）。
pub async fn set_state(pool: &PgPool, key: &str, value: &serde_json::Value) -> VlResult<()> {
    sqlx::query(
        "INSERT INTO app_state (key, value, updated_at) \
         VALUES ($1, $2, NOW()) \
         ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()",
    )
    .bind(key)
    .bind(value)
    .execute(pool)
    .await
    .map_err(|e| VlError::Db(format!("写入 app_state[{key}] 失败: {e}")))?;
    Ok(())
}

/// 批量读取所有 `app_state`（用于诊断/配置面板）。
pub async fn list_state_keys(pool: &PgPool) -> VlResult<Vec<String>> {
    let rows: Vec<(String,)> = sqlx::query_as("SELECT key FROM app_state ORDER BY key")
        .fetch_all(pool)
        .await
        .map_err(|e| VlError::Db(format!("列出 app_state keys 失败: {e}")))?;
    Ok(rows.into_iter().map(|(k,)| k).collect())
}
