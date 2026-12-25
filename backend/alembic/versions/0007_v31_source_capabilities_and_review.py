"""0007 V3.1：来源能力分离（含 MP 集成源/Porn 禁用）、AV 标签与可撤销复核审计。

幂等兼容全新库与存量库（衔接 0006）：
1. sources 新增 scan_enabled / playback_enabled / is_default_base；
2. playback_events 新增 client_kind（解耦客户端类型与核心权限）；
3. classification_decisions 新增 decision_status / previous_space / previous_category / reviewed_by；
4. av_work_meta 新增 av_tags（VR/FC2/中字等多标签存储）。
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def _cols(insp, table: str) -> set[str]:
    return {c["name"] for c in insp.get_columns(table)}


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())
    is_pg = bind.dialect.name == "postgresql"
    json_type = JSONB if is_pg else sa.JSON

    if "sources" in tables:
        cols = _cols(insp, "sources")
        if "scan_enabled" not in cols:
            op.add_column("sources", sa.Column("scan_enabled", sa.Boolean(), server_default=sa.true(), nullable=False))
        if "playback_enabled" not in cols:
            op.add_column("sources", sa.Column("playback_enabled", sa.Boolean(), server_default=sa.true(), nullable=False))
        if "is_default_base" not in cols:
            op.add_column("sources", sa.Column("is_default_base", sa.Boolean(), server_default=sa.false(), nullable=False))

    if "playback_events" in tables:
        cols = _cols(insp, "playback_events")
        if "client_kind" not in cols:
            op.add_column("playback_events", sa.Column("client_kind", sa.String(32), server_default="emby_gateway", nullable=False))

    if "classification_decisions" in tables:
        cols = _cols(insp, "classification_decisions")
        if "decision_status" not in cols:
            op.add_column("classification_decisions", sa.Column("decision_status", sa.String(32), server_default="confirmed", nullable=False))
        if "previous_space" not in cols:
            op.add_column("classification_decisions", sa.Column("previous_space", sa.String(16), server_default="", nullable=False))
        if "previous_category" not in cols:
            op.add_column("classification_decisions", sa.Column("previous_category", sa.String(64), server_default="", nullable=False))
        if "reviewed_by" not in cols:
            op.add_column("classification_decisions", sa.Column("reviewed_by", sa.String(64), server_default="", nullable=False))

    if "av_work_meta" in tables:
        cols = _cols(insp, "av_work_meta")
        if "av_tags" not in cols:
            op.add_column("av_work_meta", sa.Column("av_tags", json_type, server_default=sa.text("'[]'"), nullable=False))


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        # SQLite 测试库无需 drop_column（向下兼容）
        return
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())
    if "av_work_meta" in tables and "av_tags" in _cols(insp, "av_work_meta"):
        op.drop_column("av_work_meta", "av_tags")
    if "classification_decisions" in tables:
        cols = _cols(insp, "classification_decisions")
        for c in ("reviewed_by", "previous_category", "previous_space", "decision_status"):
            if c in cols:
                op.drop_column("classification_decisions", c)
    if "playback_events" in tables and "client_kind" in _cols(insp, "playback_events"):
        op.drop_column("playback_events", "client_kind")
    if "sources" in tables:
        cols = _cols(insp, "sources")
        for c in ("is_default_base", "playback_enabled", "scan_enabled"):
            if c in cols:
                op.drop_column("sources", c)
