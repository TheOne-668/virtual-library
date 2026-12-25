"""0006 M3：AV 独立域扩展表、无番号三层指纹表、版本层属性与多源分类决策表。

幂等兼容全新库与存量库（衔接 0005）：
1. resource_versions 新增 censor_edition / zh_sub_type；
2. 新建 av_work_meta / file_fingerprints / classification_decisions。
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0006"
down_revision = "0005"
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

    # 1. resource_versions: censor_edition & zh_sub_type
    if "resource_versions" in tables:
        rv_cols = _cols(insp, "resource_versions")
        if "censor_edition" not in rv_cols:
            op.add_column("resource_versions", sa.Column("censor_edition", sa.String(32), server_default="unknown", nullable=False))
        if "zh_sub_type" not in rv_cols:
            op.add_column("resource_versions", sa.Column("zh_sub_type", sa.String(32), server_default="unknown", nullable=False))

    # 2. av_work_meta
    if "av_work_meta" not in tables:
        op.create_table(
            "av_work_meta",
            sa.Column("work_id", uuid_type, sa.ForeignKey("works.work_id"), primary_key=True),
            sa.Column("identity_track", sa.String(32), server_default="strict_code", nullable=False),
            sa.Column("canonical_code", sa.String(128), server_default="", nullable=False),
            sa.Column("actresses", json_type, nullable=False),
            sa.Column("studio", sa.String(128), server_default="", nullable=False),
            sa.Column("series_name", sa.String(256), server_default="", nullable=False),
            sa.Column("release_date", sa.String(32), server_default="", nullable=False),
            sa.Column("is_episodic", sa.Boolean(), server_default=sa.false(), nullable=False),
            sa.Column("creator_group", sa.String(128), server_default="", nullable=False),
            sa.Column("duration_seconds", sa.Integer(), server_default="0", nullable=False),
            sa.Column("primary_av_category", sa.String(64), server_default="有码", nullable=False),
            sa.Column("version_categories", json_type, nullable=False),
            sa.Column("has_zh_sub", sa.Boolean(), server_default=sa.false(), nullable=False),
            sa.Column("is_playable", sa.Boolean(), server_default=sa.false(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_avm_canonical_code", "av_work_meta", ["canonical_code"])
        op.create_index("ix_avm_creator_group", "av_work_meta", ["creator_group"])

    # 3. file_fingerprints
    if "file_fingerprints" not in tables:
        op.create_table(
            "file_fingerprints",
            sa.Column("fingerprint_id", uuid_type, primary_key=True),
            sa.Column("work_id", uuid_type, sa.ForeignKey("works.work_id"), nullable=False),
            sa.Column("resource_id", uuid_type, sa.ForeignKey("resource_versions.resource_id"), nullable=True),
            sa.Column("gcid", sa.String(64), server_default="", nullable=False),
            sa.Column("size_bytes", sa.BigInteger(), server_default="0", nullable=False),
            sa.Column("duration_seconds", sa.Integer(), server_default="0", nullable=False),
            sa.Column("norm_title_hash", sa.String(64), server_default="", nullable=False),
            sa.Column("source_item_key", sa.String(256), server_default="", nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_ff_gcid", "file_fingerprints", ["gcid"])
        op.create_index("ix_ff_norm_hash", "file_fingerprints", ["norm_title_hash"])
        op.create_index("ix_ff_source_item", "file_fingerprints", ["source_item_key"])

    # 4. classification_decisions
    if "classification_decisions" not in tables:
        op.create_table(
            "classification_decisions",
            sa.Column("decision_id", uuid_type, primary_key=True),
            sa.Column("work_id", uuid_type, sa.ForeignKey("works.work_id"), nullable=False),
            sa.Column("space", sa.String(16), server_default="regular", nullable=False),
            sa.Column("source_kind", sa.String(32), server_default="auto_rule", nullable=False),
            sa.Column("category", sa.String(64), server_default="", nullable=False),
            sa.Column("confidence", sa.Float(), server_default="0.8", nullable=False),
            sa.Column("evidence_json", json_type, nullable=False),
            sa.Column("locked", sa.Boolean(), server_default=sa.false(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_cd_work_space", "classification_decisions", ["work_id", "space"])


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())
    if "classification_decisions" in tables:
        op.drop_index("ix_cd_work_space", table_name="classification_decisions")
        op.drop_table("classification_decisions")
    if "file_fingerprints" in tables:
        op.drop_index("ix_ff_source_item", table_name="file_fingerprints")
        op.drop_index("ix_ff_norm_hash", table_name="file_fingerprints")
        op.drop_index("ix_ff_gcid", table_name="file_fingerprints")
        op.drop_table("file_fingerprints")
    if "av_work_meta" in tables:
        op.drop_index("ix_avm_creator_group", table_name="av_work_meta")
        op.drop_index("ix_avm_canonical_code", table_name="av_work_meta")
        op.drop_table("av_work_meta")
    if bind.dialect.name == "postgresql" and "resource_versions" in tables:
        rv_cols = _cols(insp, "resource_versions")
        for col in ("zh_sub_type", "censor_edition"):
            if col in rv_cols:
                op.drop_column("resource_versions", col)
