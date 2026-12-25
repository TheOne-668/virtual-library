"""0005 M2：全员单轨个人状态增强、收藏持续抑制、写时投影、PG Outbox 与播放切线审计。

幂等兼容全新库与存量库（衔接 0004）：
1. user_work_state / user_episode_state 增加 manual_locked、manual_locked_at、
   last_played_source、watched_at、observed_at、synced_at；
2. 新建 favorite_suppressions / playback_events / user_work_projection /
   sync_outbox / playback_routing_logs。
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def _cols(insp, table: str) -> set[str]:
    return {c["name"] for c in insp.get_columns(table)}


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())
    is_pg = bind.dialect.name == "postgresql"
    uuid_type = UUID(as_uuid=True) if is_pg else sa.String(36)
    json_type = JSONB if is_pg else sa.JSON

    # 1. user_work_state & user_episode_state 新增手动锁与诚实三时间列
    for tbl in ("user_work_state", "user_episode_state"):
        if tbl not in tables:
            continue
        cols = _cols(insp, tbl)
        if "manual_locked" not in cols:
            op.add_column(tbl, sa.Column("manual_locked", sa.Boolean(), server_default=sa.false(), nullable=False))
        if "manual_locked_at" not in cols:
            op.add_column(tbl, sa.Column("manual_locked_at", sa.DateTime(timezone=True), nullable=True))
        if "last_played_source" not in cols:
            op.add_column(tbl, sa.Column("last_played_source", sa.String(32), server_default="", nullable=False))
        if "watched_at" not in cols:
            op.add_column(tbl, sa.Column("watched_at", sa.DateTime(timezone=True), nullable=True))
        if "observed_at" not in cols:
            op.add_column(tbl, sa.Column("observed_at", sa.DateTime(timezone=True), nullable=True))
        if "synced_at" not in cols:
            op.add_column(tbl, sa.Column("synced_at", sa.DateTime(timezone=True), nullable=True))

    # 2. favorite_suppressions
    if "favorite_suppressions" not in tables:
        op.create_table(
            "favorite_suppressions",
            sa.Column("user_id", uuid_type, sa.ForeignKey("vl_users.user_id"), primary_key=True),
            sa.Column("work_id", uuid_type, sa.ForeignKey("works.work_id"), primary_key=True),
            sa.Column("reason", sa.String(64), server_default="manual_unfavorite", nullable=False),
            sa.Column("suppressed_at", sa.DateTime(timezone=True), nullable=False),
        )

    # 3. playback_events
    if "playback_events" not in tables:
        op.create_table(
            "playback_events",
            sa.Column("event_id", uuid_type, primary_key=True),
            sa.Column("idempotency_key", sa.String(128), unique=True, nullable=False),
            sa.Column("user_id", uuid_type, sa.ForeignKey("vl_users.user_id"), nullable=False),
            sa.Column("work_id", uuid_type, sa.ForeignKey("works.work_id"), nullable=False),
            sa.Column("episode_id", uuid_type, sa.ForeignKey("episodes.episode_id"), nullable=True),
            sa.Column("source_kind", sa.String(32), server_default="emby", nullable=False),
            sa.Column("action", sa.String(32), server_default="progress", nullable=False),
            sa.Column("ticks", sa.BigInteger(), server_default="0", nullable=False),
            sa.Column("is_played", sa.Boolean(), nullable=True),
            sa.Column("event_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("origin_event_id", sa.String(128), server_default="", nullable=False),
            sa.Column("outcome", sa.String(32), server_default="applied", nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_pe_user_work_created", "playback_events", ["user_id", "work_id", "created_at"])

    # 4. user_work_projection
    if "user_work_projection" not in tables:
        op.create_table(
            "user_work_projection",
            sa.Column("user_id", uuid_type, sa.ForeignKey("vl_users.user_id"), primary_key=True),
            sa.Column("work_id", uuid_type, sa.ForeignKey("works.work_id"), primary_key=True),
            sa.Column("space", sa.String(16), server_default="regular", nullable=False),
            sa.Column("in_resume", sa.Boolean(), server_default=sa.false(), nullable=False),
            sa.Column("resume_episode_id", uuid_type, sa.ForeignKey("episodes.episode_id"), nullable=True),
            sa.Column("resume_ticks", sa.BigInteger(), server_default="0", nullable=False),
            sa.Column("resume_sort_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("watch_state", sa.String(16), server_default="unwatched", nullable=False),
            sa.Column("favorite_state", sa.String(16), server_default="none", nullable=False),
            sa.Column("watched_episode_count", sa.Integer(), server_default="0", nullable=False),
            sa.Column("total_episode_count", sa.Integer(), server_default="0", nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index(
            "ix_uwp_user_space_resume",
            "user_work_projection",
            ["user_id", "space", "in_resume", "resume_sort_at"],
        )

    # 5. sync_outbox
    if "sync_outbox" not in tables:
        op.create_table(
            "sync_outbox",
            sa.Column("outbox_id", uuid_type, primary_key=True),
            sa.Column("target_source_id", uuid_type, sa.ForeignKey("sources.source_id"), nullable=False),
            sa.Column("user_id", uuid_type, sa.ForeignKey("vl_users.user_id"), nullable=False),
            sa.Column("work_id", uuid_type, sa.ForeignKey("works.work_id"), nullable=False),
            sa.Column("episode_id", uuid_type, sa.ForeignKey("episodes.episode_id"), nullable=True),
            sa.Column("action_type", sa.String(32), server_default="push_progress", nullable=False),
            sa.Column("payload_json", json_type, nullable=False),
            sa.Column("origin_event_id", sa.String(128), server_default="", nullable=False),
            sa.Column("status", sa.String(32), server_default="pending", nullable=False),
            sa.Column("retry_count", sa.Integer(), server_default="0", nullable=False),
            sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_readback_json", json_type, nullable=False),
            sa.Column("last_error", sa.Text(), server_default="", nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_outbox_status_next", "sync_outbox", ["status", "next_retry_at"])

    # 6. playback_routing_logs
    if "playback_routing_logs" not in tables:
        op.create_table(
            "playback_routing_logs",
            sa.Column("log_id", uuid_type, primary_key=True),
            sa.Column("user_id", uuid_type, sa.ForeignKey("vl_users.user_id"), nullable=False),
            sa.Column("space", sa.String(16), server_default="regular", nullable=False),
            sa.Column("work_id", uuid_type, sa.ForeignKey("works.work_id"), nullable=False),
            sa.Column("episode_id", uuid_type, sa.ForeignKey("episodes.episode_id"), nullable=True),
            sa.Column("requested_line", sa.String(256), server_default="", nullable=False),
            sa.Column("actual_line", sa.String(256), server_default="", nullable=False),
            sa.Column("is_fallback", sa.Boolean(), server_default=sa.false(), nullable=False),
            sa.Column("fallback_reason", sa.String(256), server_default="", nullable=False),
            sa.Column("result", sa.String(32), server_default="ok", nullable=False),
            sa.Column("played_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_prl_user_work_played", "playback_routing_logs", ["user_id", "work_id", "played_at"])


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())
    for tbl, idx in (
        ("playback_routing_logs", "ix_prl_user_work_played"),
        ("sync_outbox", "ix_outbox_status_next"),
        ("user_work_projection", "ix_uwp_user_space_resume"),
        ("playback_events", "ix_pe_user_work_created"),
    ):
        if tbl in tables:
            op.drop_index(idx, table_name=tbl)
            op.drop_table(tbl)
    if "favorite_suppressions" in tables:
        op.drop_table("favorite_suppressions")
    if bind.dialect.name == "postgresql":
        for tbl in ("user_work_state", "user_episode_state"):
            if tbl not in tables:
                continue
            cols = _cols(insp, tbl)
            for col in ("synced_at", "observed_at", "watched_at", "last_played_source", "manual_locked_at", "manual_locked"):
                if col in cols:
                    op.drop_column(tbl, col)
