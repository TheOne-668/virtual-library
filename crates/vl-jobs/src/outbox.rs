use serde_json::{json, Value};
use tracing::{debug, info, warn};
use uuid::Uuid;
use vl_core::{VlError, VlResult};
use vl_db::sqlx::{self, FromRow};
use vl_db::PgPool;

use crate::emby_sync::sanitize_error;

const BATCH_LIMIT: i64 = 20;
const MAX_RETRIES: i32 = 5;

/// `sync_outbox` 单条待处理任务（已释放 DB 行锁后在无连接状态下分派）。
#[derive(Debug, Clone, FromRow)]
pub struct OutboxItem {
    pub outbox_id: Uuid,
    pub target_source_id: Uuid,
    pub source_kind: String,
    pub source_name: String,
    pub user_id: Uuid,
    pub work_id: Uuid,
    pub episode_id: Option<Uuid>,
    pub action_type: String,
    pub payload_json: Value,
    pub origin_event_id: String,
    pub retry_count: i32,
}

/// Outbox 批消费统计。
#[derive(Debug, Clone, Default)]
pub struct OutboxDrainStats {
    pub claimed: usize,
    pub sent: usize,
    pub read_only: usize,
    pub deferred: usize,
    pub dead_letter: usize,
}

/// 启动时回收因进程崩溃滞留超过 10 分钟的 `processing` 状态记录，恢复为 `pending`。
pub async fn reap_stale_processing_outbox(pool: &PgPool) -> VlResult<u64> {
    let res = sqlx::query(
        "UPDATE sync_outbox \
         SET status = 'pending', updated_at = NOW() \
         WHERE status = 'processing' \
           AND updated_at < NOW() - INTERVAL '10 minutes'",
    )
    .execute(pool)
    .await
    .map_err(|e| VlError::Db(format!("回收滞留 sync_outbox 失败: {e}")))?;
    Ok(res.rows_affected())
}

/// 短事务抢占最多 20 条 `pending` outbox 记录（`FOR UPDATE SKIP LOCKED`），
/// 标记为 `processing` 并立即提交释放行锁后再进行外呼分派。
pub async fn drain_sync_outbox(pool: &PgPool) -> VlResult<OutboxDrainStats> {
    // 1. 短事务抢占并标记 processing，立刻释放连接与锁
    let items = claim_pending_batch(pool, BATCH_LIMIT).await?;
    if items.is_empty() {
        return Ok(OutboxDrainStats::default());
    }

    let mut stats = OutboxDrainStats {
        claimed: items.len(),
        ..Default::default()
    };

    // 2. 无 DB 事务锁持有状态下逐条分派外推（预留 Trakt / Emby 回写适配器）
    for item in items {
        match dispatch_outbox_item(&item).await {
            DispatchResult::ReadOnly { reason } => {
                mark_outbox_terminal(pool, item.outbox_id, "read_only_source", &reason, &json!({})).await;
                stats.read_only += 1;
            }
            DispatchResult::Deferred { reason } => {
                // 未接入外部回写器时标记待退避重试或保持只读保护，避免无限空转
                mark_outbox_retry(pool, item.outbox_id, item.retry_count, &reason).await;
                if item.retry_count + 1 >= MAX_RETRIES {
                    stats.dead_letter += 1;
                } else {
                    stats.deferred += 1;
                }
            }
            DispatchResult::Sent { readback } => {
                mark_outbox_terminal(pool, item.outbox_id, "sent", "", &readback).await;
                stats.sent += 1;
            }
        }
    }

    if stats.claimed > 0 {
        info!(
            claimed = stats.claimed,
            sent = stats.sent,
            read_only = stats.read_only,
            deferred = stats.deferred,
            dead_letter = stats.dead_letter,
            "sync_outbox 批消费完成"
        );
    }

    Ok(stats)
}

async fn claim_pending_batch(pool: &PgPool, limit: i64) -> VlResult<Vec<OutboxItem>> {
    let mut tx = pool
        .begin()
        .await
        .map_err(|e| VlError::Db(format!("开启 sync_outbox 抢占事务失败: {e}")))?;

    // 注意：FOR UPDATE OF o SKIP LOCKED 仅锁定 sync_outbox 行，JOIN sources 读取源类型
    let items: Vec<OutboxItem> = sqlx::query_as(
        "SELECT o.outbox_id, o.target_source_id, s.kind AS source_kind, s.name AS source_name, \
                o.user_id, o.work_id, o.episode_id, o.action_type, o.payload_json, \
                o.origin_event_id, o.retry_count \
         FROM sync_outbox o \
         JOIN sources s ON s.source_id = o.target_source_id \
         WHERE o.status IN ('pending', 'verify_failed') \
           AND (o.next_retry_at IS NULL OR o.next_retry_at <= NOW()) \
         ORDER BY o.created_at ASC \
         LIMIT $1 \
         FOR UPDATE OF o SKIP LOCKED",
    )
    .bind(limit.clamp(1, 100))
    .fetch_all(&mut *tx)
    .await
    .map_err(|e| VlError::Db(format!("抢占 sync_outbox 失败: {e}")))?;

    if !items.is_empty() {
        let ids: Vec<Uuid> = items.iter().map(|i| i.outbox_id).collect();
        sqlx::query(
            "UPDATE sync_outbox \
             SET status = 'processing', updated_at = NOW() \
             WHERE outbox_id = ANY($1)",
        )
        .bind(&ids)
        .execute(&mut *tx)
        .await
        .map_err(|e| VlError::Db(format!("标记 sync_outbox processing 失败: {e}")))?;
    }

    tx.commit()
        .await
        .map_err(|e| VlError::Db(format!("提交 sync_outbox 抢占事务失败: {e}")))?;

    Ok(items)
}

enum DispatchResult {
    ReadOnly { reason: String },
    Deferred { reason: String },
    #[allow(dead_code)]
    Sent { readback: Value },
}

/// 可扩展回写分派器：后续在此无缝接入 Trakt / Emby 播放进度与已看回写（附 GET 回读验真）。
async fn dispatch_outbox_item(item: &OutboxItem) -> DispatchResult {
    let kind = item.source_kind.trim().to_ascii_lowercase();
    match kind.as_str() {
        "emby" | "trakt" => {
            debug!(
                outbox_id = %item.outbox_id,
                source = %item.source_name,
                kind = %kind,
                action = %item.action_type,
                "outbox 回写适配器预留，当前以只读安全模式跳过外推"
            );
            DispatchResult::ReadOnly {
                reason: format!("Rust 调度器暂未启用 {kind} 自动回写（只读保护）"),
            }
        }
        "mp" | "emby_provider" | "emby_favorites" | "douban" | "imdb" => {
            DispatchResult::ReadOnly {
                reason: format!("目标源类型 {kind} 为只读来源，禁止外推"),
            }
        }
        other => DispatchResult::Deferred {
            reason: format!("未知目标源类型 {other}，等待后续适配器处理"),
        },
    }
}

async fn mark_outbox_terminal(
    pool: &PgPool,
    outbox_id: Uuid,
    status: &str,
    last_error: &str,
    readback: &Value,
) {
    let safe_err = sanitize_error(last_error);
    if let Err(e) = sqlx::query(
        "UPDATE sync_outbox SET \
            status = $2, \
            last_error = $3, \
            last_readback_json = $4, \
            updated_at = NOW() \
         WHERE outbox_id = $1",
    )
    .bind(outbox_id)
    .bind(status)
    .bind(&safe_err)
    .bind(readback)
    .execute(pool)
    .await
    {
        warn!(%outbox_id, status, error = %e, "回写 sync_outbox 终态失败");
    }
}

async fn mark_outbox_retry(
    pool: &PgPool,
    outbox_id: Uuid,
    prev_retry_count: i32,
    reason: &str,
) {
    let next_count = prev_retry_count + 1;
    let safe_err = sanitize_error(reason);
    if next_count >= MAX_RETRIES {
        warn!(%outbox_id, retry_count = next_count, error = %safe_err, "sync_outbox 达重试上限，转 dead_letter");
        if let Err(e) = sqlx::query(
            "UPDATE sync_outbox SET \
                status = 'dead_letter', \
                retry_count = $2, \
                last_error = $3, \
                updated_at = NOW() \
             WHERE outbox_id = $1",
        )
        .bind(outbox_id)
        .bind(next_count)
        .bind(&safe_err)
        .execute(pool)
        .await
        {
            warn!(%outbox_id, error = %e, "标记 sync_outbox dead_letter 失败");
        }
        return;
    }

    // 指数退避：2^n 分钟（封顶 60 分钟）
    let backoff_secs = (60_i64 << next_count.clamp(1, 6)).min(3600);
    if let Err(e) = sqlx::query(
        "UPDATE sync_outbox SET \
            status = 'pending', \
            retry_count = $2, \
            next_retry_at = NOW() + make_interval(secs => $3::double precision), \
            last_error = $4, \
            updated_at = NOW() \
         WHERE outbox_id = $1",
    )
    .bind(outbox_id)
    .bind(next_count)
    .bind(backoff_secs as f64)
    .bind(&safe_err)
    .execute(pool)
    .await
    {
        warn!(%outbox_id, error = %e, "更新 sync_outbox 退避重试失败");
    }
}
