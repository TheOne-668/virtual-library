use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use sqlx::{FromRow, PgPool};
use uuid::Uuid;
use vl_core::{VlError, VlResult};

#[derive(Debug, Clone, Serialize, Deserialize, FromRow)]
pub struct CollectionRow {
    pub collection_id: Uuid,
    pub name: String,
    pub kind: String,
    pub description: String,
    pub meta_json: serde_json::Value,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
}

pub async fn list_collections(pool: &PgPool) -> VlResult<Vec<(CollectionRow, i64)>> {
    let cols: Vec<CollectionRow> = sqlx::query_as(
        "SELECT collection_id, name, kind, description, meta_json, created_at, updated_at \
         FROM collections ORDER BY updated_at DESC, name ASC",
    )
    .fetch_all(pool)
    .await
    .map_err(|e| VlError::Db(format!("查询 collections 失败: {e}")))?;

    let counts: Vec<(Uuid, i64)> = sqlx::query_as(
        "SELECT collection_id, count(*)::bigint FROM collection_items GROUP BY collection_id",
    )
    .fetch_all(pool)
    .await
    .unwrap_or_default();

    let cmap: std::collections::HashMap<Uuid, i64> = counts.into_iter().collect();
    Ok(cols
        .into_iter()
        .map(|c| {
            let n = cmap.get(&c.collection_id).copied().unwrap_or(0);
            (c, n)
        })
        .collect())
}

pub async fn list_collection_work_ids(pool: &PgPool, collection_id: Uuid) -> VlResult<Vec<Uuid>> {
    let rows: Vec<(Uuid,)> = sqlx::query_as(
        "SELECT work_id FROM collection_items WHERE collection_id = $1 ORDER BY sort_order ASC, created_at DESC",
    )
    .bind(collection_id)
    .fetch_all(pool)
    .await
    .map_err(|e| VlError::Db(format!("查询片单作品失败: {e}")))?;
    Ok(rows.into_iter().map(|(id,)| id).collect())
}

pub async fn create_collection(
    pool: &PgPool,
    name: &str,
    kind: &str,
    description: &str,
    meta_json: serde_json::Value,
) -> VlResult<CollectionRow> {
    let cid = Uuid::new_v4();
    sqlx::query_as(
        "INSERT INTO collections (collection_id, name, kind, description, meta_json, created_at, updated_at) \
         VALUES ($1, $2, $3, $4, $5, NOW(), NOW()) \
         RETURNING collection_id, name, kind, description, meta_json, created_at, updated_at",
    )
    .bind(cid)
    .bind(name)
    .bind(kind)
    .bind(description)
    .bind(meta_json)
    .fetch_one(pool)
    .await
    .map_err(|e| VlError::Db(format!("创建片单失败: {e}")))
}

pub async fn add_work_to_collection(pool: &PgPool, collection_id: Uuid, work_id: Uuid) -> VlResult<()> {
    sqlx::query(
        "INSERT INTO collection_items (id, collection_id, work_id, sort_order, note, created_at) \
         VALUES ($1, $2, $3, 0, '', NOW()) \
         ON CONFLICT (collection_id, work_id) DO NOTHING",
    )
    .bind(Uuid::new_v4())
    .bind(collection_id)
    .bind(work_id)
    .execute(pool)
    .await
    .map_err(|e| VlError::Db(format!("添加片单作品失败: {e}")))?;
    Ok(())
}

pub async fn remove_work_from_collection(pool: &PgPool, collection_id: Uuid, work_id: Uuid) -> VlResult<u64> {
    let res = sqlx::query("DELETE FROM collection_items WHERE collection_id = $1 AND work_id = $2")
        .bind(collection_id)
        .bind(work_id)
        .execute(pool)
        .await
        .map_err(|e| VlError::Db(format!("移除片单作品失败: {e}")))?;
    Ok(res.rows_affected())
}

pub async fn delete_collection(pool: &PgPool, collection_id: Uuid) -> VlResult<u64> {
    let _ = sqlx::query("DELETE FROM collection_items WHERE collection_id = $1")
        .bind(collection_id)
        .execute(pool)
        .await;
    let res = sqlx::query("DELETE FROM collections WHERE collection_id = $1")
        .bind(collection_id)
        .execute(pool)
        .await
        .map_err(|e| VlError::Db(format!("删除片单失败: {e}")))?;
    Ok(res.rows_affected())
}
