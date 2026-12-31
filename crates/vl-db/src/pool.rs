use std::time::Duration;

use sqlx::postgres::{PgConnectOptions, PgPoolOptions};
use sqlx::PgPool;
use vl_core::{VlError, VlResult};

/// 创建 PostgreSQL 连接池：短获取超时 + 空闲回收，配合仓储层短事务杜绝 idle-in-transaction。
pub async fn create_pool(database_url: &str, max_connections: u32) -> VlResult<PgPool> {
    let opts: PgConnectOptions = database_url
        .parse()
        .map_err(|e| VlError::Db(format!("DATABASE_URL 解析失败: {e}")))?;
    let pool = PgPoolOptions::new()
        .max_connections(max_connections.max(2))
        .min_connections(1)
        .acquire_timeout(Duration::from_secs(10))
        .idle_timeout(Duration::from_secs(300))
        .max_lifetime(Duration::from_secs(1800))
        .connect_with(opts)
        .await
        .map_err(|e| VlError::Db(format!("数据库连接失败: {e}")))?;
    Ok(pool)
}

/// 短超时数据库探活。
pub async fn ping(pool: &PgPool) -> bool {
    sqlx::query("SELECT 1").execute(pool).await.is_ok()
}

/// 启动只读核验 alembic_version 与 schema_version，不擅自修改现有线上 DDL。
pub async fn check_schema_version(pool: &PgPool) -> VlResult<(Option<String>, Option<i32>)> {
    let alembic: Option<(String,)> =
        sqlx::query_as("SELECT version_num FROM alembic_version LIMIT 1")
            .fetch_optional(pool)
            .await
            .map_err(|e| VlError::Db(format!("查询 alembic_version 失败: {e}")))?;

    let state: Option<(serde_json::Value,)> =
        sqlx::query_as("SELECT value FROM app_state WHERE key = 'schema_version'")
            .fetch_optional(pool)
            .await
            .map_err(|e| VlError::Db(format!("查询 schema_version 失败: {e}")))?;

    let schema_ver = state
        .and_then(|(v,)| v.get("version").and_then(|n| n.as_i64()))
        .map(|n| n as i32);

    Ok((alembic.map(|(v,)| v), schema_ver))
}
