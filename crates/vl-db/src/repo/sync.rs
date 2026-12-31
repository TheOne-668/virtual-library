use chrono::Utc;
use sqlx::PgPool;
use vl_core::{VlError, VlResult};

pub const ADVISORY_LOCK_SYNC: i64 = 880_971;

/// 启动回收僵尸 `running` 的 `sync_runs`（跨重启遗留），统一终止状态为 `aborted`。
pub async fn reap_stale_sync_runs(pool: &PgPool) -> VlResult<u64> {
    let res = sqlx::query(
        "UPDATE sync_runs \
         SET status = 'aborted', \
             finished_at = NOW(), \
             error = CASE WHEN error = '' THEN '进程重启回收僵尸 running 记录' ELSE error END \
         WHERE status = 'running' AND finished_at IS NULL",
    )
    .execute(pool)
    .await
    .map_err(|e| VlError::Db(format!("回收僵尸 sync_runs 失败: {e}")))?;
    Ok(res.rows_affected())
}

/// 更新 `app_state.worker_heartbeat`（短事务立即提交）。
pub async fn upsert_worker_heartbeat(pool: &PgPool, version: &str) -> VlResult<()> {
    let payload = serde_json::json!({
        "at": Utc::now().to_rfc3339(),
        "version": version,
        "runtime": "rust-unified",
    });
    sqlx::query(
        "INSERT INTO app_state (key, value, updated_at) \
         VALUES ('worker_heartbeat', $1, NOW()) \
         ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()",
    )
    .bind(payload)
    .execute(pool)
    .await
    .map_err(|e| VlError::Db(format!("写入 worker_heartbeat 失败: {e}")))?;
    Ok(())
}

/// 读取 `app_state` 指定 key（只读）。
pub async fn read_app_state(pool: &PgPool, key: &str) -> VlResult<Option<serde_json::Value>> {
    let row: Option<(serde_json::Value,)> =
        sqlx::query_as("SELECT value FROM app_state WHERE key = $1")
            .bind(key)
            .fetch_optional(pool)
            .await
            .map_err(|e| VlError::Db(format!("读取 app_state[{key}] 失败: {e}")))?;
    Ok(row.map(|(v,)| v))
}

/// 尝试获取跨进程 PG advisory lock（注意：返回独立连接句柄，不挂 idle-in-transaction）。
pub async fn try_acquire_advisory_lock(pool: &PgPool, key: i64) -> VlResult<Option<sqlx::pool::PoolConnection<sqlx::Postgres>>> {
    let mut conn = pool
        .acquire()
        .await
        .map_err(|e| VlError::Db(format!("获取锁连接失败: {e}")))?;
    let (got,): (bool,) = sqlx::query_as("SELECT pg_try_advisory_lock($1)")
        .bind(key)
        .fetch_one(&mut *conn)
        .await
        .map_err(|e| VlError::Db(format!("获取 advisory lock 失败: {e}")))?;
    if got {
        Ok(Some(conn))
    } else {
        Ok(None)
    }
}

pub async fn release_advisory_lock(mut conn: sqlx::pool::PoolConnection<sqlx::Postgres>, key: i64) {
    let _ = sqlx::query("SELECT pg_advisory_unlock($1)")
        .bind(key)
        .execute(&mut *conn)
        .await;
}
