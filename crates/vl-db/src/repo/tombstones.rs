use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use sqlx::{FromRow, PgPool};
use uuid::Uuid;
use vl_core::{VlError, VlResult};

#[derive(Debug, Clone, Serialize, Deserialize, FromRow)]
pub struct TombstoneRow {
    pub tombstone_id: Uuid,
    pub scope: String,
    pub work_id: Option<Uuid>,
    pub episode_id: Option<Uuid>,
    pub resource_id: Option<Uuid>,
    pub reason: String,
    pub actor: String,
    pub active: bool,
    pub created_at: DateTime<Utc>,
    pub restored_at: Option<DateTime<Utc>>,
    pub restored_by: String,
    pub media_type: Option<String>,
    pub title_snapshot: Option<String>,
    pub year_snapshot: Option<i32>,
    pub tmdb_snapshot: Option<String>,
    pub imdb_snapshot: Option<String>,
    pub identity_fingerprint: Option<String>,
}

pub async fn list_tombstones(pool: &PgPool, include_inactive: bool, limit: i64) -> VlResult<Vec<TombstoneRow>> {
    let lim = limit.clamp(1, 500);
    if include_inactive {
        sqlx::query_as(
            "SELECT tombstone_id, scope, work_id, episode_id, resource_id, reason, actor, active, \
                    created_at, restored_at, restored_by, media_type, title_snapshot, year_snapshot, \
                    tmdb_snapshot, imdb_snapshot, identity_fingerprint \
             FROM tombstones WHERE scope <> 'fingerprint' \
             ORDER BY created_at DESC LIMIT $1",
        )
        .bind(lim)
        .fetch_all(pool)
        .await
    } else {
        sqlx::query_as(
            "SELECT tombstone_id, scope, work_id, episode_id, resource_id, reason, actor, active, \
                    created_at, restored_at, restored_by, media_type, title_snapshot, year_snapshot, \
                    tmdb_snapshot, imdb_snapshot, identity_fingerprint \
             FROM tombstones WHERE active = TRUE AND scope <> 'fingerprint' \
             ORDER BY created_at DESC LIMIT $1",
        )
        .bind(lim)
        .fetch_all(pool)
        .await
    }
    .map_err(|e| VlError::Db(format!("查询墓碑失败: {e}")))
}

pub async fn restore_tombstone(pool: &PgPool, tombstone_id: Uuid, actor: &str) -> VlResult<u64> {
    let res = sqlx::query(
        "UPDATE tombstones SET active = FALSE, restored_at = NOW(), restored_by = $2 \
         WHERE tombstone_id = $1 AND active = TRUE",
    )
    .bind(tombstone_id)
    .bind(actor)
    .execute(pool)
    .await
    .map_err(|e| VlError::Db(format!("恢复墓碑失败: {e}")))?;
    Ok(res.rows_affected())
}
