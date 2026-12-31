use sha2::{Digest, Sha256};
use sqlx::{PgPool, QueryBuilder};
use uuid::Uuid;
use vl_core::{SpaceScope, VlError, VlResult};

use crate::models::WorkRow;

/// 构造三空间 SQL 隔离过滤片段（红线 1 & C1/C14/C16）。
/// - `regular`: 非午夜、非 AV、非待审（`pending`），且排除未合并死记录与活跃墓碑；
/// - `midnight`: 午夜空间（`classification_state = 'midnight'`），排除 AV 与 `pending`；
/// - `av`: 仅 AV 空间（`classification_state = 'av'`），排除影视与 `pending`。
fn push_space_filter<'a>(qb: &mut QueryBuilder<'a, sqlx::Postgres>, space: SpaceScope) {
    qb.push(" AND w.merged_into_work_id IS NULL");
    qb.push(" AND COALESCE(w.review_status, 'confirmed') <> 'pending'");
    qb.push(" AND NOT EXISTS (SELECT 1 FROM tombstones t WHERE t.work_id = w.work_id AND t.active = TRUE AND t.scope = 'work')");
    match space {
        SpaceScope::Regular => {
            qb.push(" AND COALESCE(w.classification_state, 'normal') NOT IN ('midnight', 'av')");
        }
        SpaceScope::Midnight => {
            qb.push(" AND w.classification_state = 'midnight'");
        }
        SpaceScope::Av => {
            qb.push(" AND w.classification_state = 'av'");
        }
    }
}

/// 按空间统计有效作品数（编译期强制传 `SpaceScope`）。
pub async fn count_works_in_space(pool: &PgPool, space: SpaceScope) -> VlResult<i64> {
    let mut qb = QueryBuilder::new("SELECT count(*)::bigint FROM works w WHERE 1=1");
    push_space_filter(&mut qb, space);
    let (cnt,): (i64,) = qb
        .build_query_as()
        .fetch_one(pool)
        .await
        .map_err(|e| VlError::Db(format!("统计作品数失败: {e}")))?;
    Ok(cnt)
}

/// 统计全库有效作品总数（供 `/api/v1/health` 诊断字段使用）。
pub async fn count_all_active_works(pool: &PgPool) -> VlResult<i64> {
    let (cnt,): (i64,) = sqlx::query_as(
        "SELECT count(*)::bigint FROM works WHERE merged_into_work_id IS NULL",
    )
    .fetch_one(pool)
    .await
    .map_err(|e| VlError::Db(format!("统计全库作品失败: {e}")))?;
    Ok(cnt)
}

/// 按空间分页查询作品列表（编译期强制 `SpaceScope`，杜绝跨空间泄漏）。
pub async fn list_works_in_space(
    pool: &PgPool,
    space: SpaceScope,
    keyword: Option<&str>,
    media_type: Option<&str>,
    limit: i64,
    offset: i64,
) -> VlResult<(Vec<WorkRow>, i64)> {
    let safe_limit = limit.clamp(1, 200);
    let safe_offset = offset.max(0);

    let mut count_qb = QueryBuilder::new("SELECT count(*)::bigint FROM works w WHERE 1=1");
    push_space_filter(&mut count_qb, space);
    let mut data_qb = QueryBuilder::new(
        "SELECT w.work_id, w.media_type, w.canonical_title, w.original_title, w.sort_title, \
         w.year, w.overview, w.poster_path, w.backdrop_path, w.rating, w.genres, w.origin_country, \
         w.meta_json, w.tmdb_id, w.imdb_id, w.douban_id, w.identity_status, w.primary_category, \
         w.sub_category, w.category_source, w.category_locked, w.asset_status, w.best_quality, \
         w.season_count, w.episode_count, w.emby_primary_item_id, w.is_favorite, w.is_played, \
         w.playback_position_ticks, w.last_played_at, w.last_played_source, w.personal_rating, \
         w.personal_review, w.personal_tags, w.rewatch_worthy, w.rewatch_count, w.is_pinned, \
         w.classification_state, w.review_status, w.first_seen_at, w.last_seen_at, w.updated_at \
         FROM works w WHERE 1=1",
    );
    push_space_filter(&mut data_qb, space);

    if let Some(mt) = media_type.map(str::trim).filter(|s| !s.is_empty()) {
        count_qb.push(" AND lower(w.media_type) = lower(").push_bind(mt).push(")");
        data_qb.push(" AND lower(w.media_type) = lower(").push_bind(mt).push(")");
    }
    if let Some(kw) = keyword.map(str::trim).filter(|s| !s.is_empty()) {
        let pat = format!("%{kw}%");
        count_qb
            .push(" AND (w.canonical_title ILIKE ")
            .push_bind(pat.clone())
            .push(" OR w.original_title ILIKE ")
            .push_bind(pat.clone())
            .push(")");
        data_qb
            .push(" AND (w.canonical_title ILIKE ")
            .push_bind(pat.clone())
            .push(" OR w.original_title ILIKE ")
            .push_bind(pat)
            .push(")");
    }

    let (total,): (i64,) = count_qb
        .build_query_as()
        .fetch_one(pool)
        .await
        .map_err(|e| VlError::Db(format!("统计作品分页总数失败: {e}")))?;

    data_qb
        .push(" ORDER BY COALESCE(w.is_pinned, FALSE) DESC, w.last_seen_at DESC LIMIT ")
        .push_bind(safe_limit)
        .push(" OFFSET ")
        .push_bind(safe_offset);

    let rows: Vec<WorkRow> = data_qb
        .build_query_as()
        .fetch_all(pool)
        .await
        .map_err(|e| VlError::Db(format!("查询作品分页列表失败: {e}")))?;

    Ok((rows, total))
}

/// 按空间读取单部作品（若属于其他空间，直接返回 `NotFound`，防探测存在性）。
pub async fn get_work_in_space(pool: &PgPool, space: SpaceScope, work_id: Uuid) -> VlResult<Option<WorkRow>> {
    let mut qb = QueryBuilder::new(
        "SELECT w.work_id, w.media_type, w.canonical_title, w.original_title, w.sort_title, \
         w.year, w.overview, w.poster_path, w.backdrop_path, w.rating, w.genres, w.origin_country, \
         w.meta_json, w.tmdb_id, w.imdb_id, w.douban_id, w.identity_status, w.primary_category, \
         w.sub_category, w.category_source, w.category_locked, w.asset_status, w.best_quality, \
         w.season_count, w.episode_count, w.emby_primary_item_id, w.is_favorite, w.is_played, \
         w.playback_position_ticks, w.last_played_at, w.last_played_source, w.personal_rating, \
         w.personal_review, w.personal_tags, w.rewatch_worthy, w.rewatch_count, w.is_pinned, \
         w.classification_state, w.review_status, w.first_seen_at, w.last_seen_at, w.updated_at \
         FROM works w WHERE w.work_id = ",
    );
    qb.push_bind(work_id);
    push_space_filter(&mut qb, space);

    qb.build_query_as()
        .fetch_optional(pool)
        .await
        .map_err(|e| VlError::Db(format!("查询作品详情失败: {e}")))
}

/// 辅助函数：把原始 token 做 SHA-256 hex，对齐 Python `vl_sessions`/`api_tokens` 存储口径。
pub fn hash_token_sha256(token: &str) -> String {
    let mut hasher = Sha256::new();
    hasher.update(token.as_bytes());
    hex::encode(hasher.finalize())
}
