"""0003 M0：收口 v2.5.77–v2.6.7 增量列并修复 3 处 ORM/实库漂移（幂等可重入）。

覆盖：
1. works.classification_state / review_status / classification_evidence / last_played_source / personal_review
2. episodes.last_played_source
3. tombstones.tmdb_snapshot / imdb_snapshot / identity_fingerprint
4. collections.kind / rule_json
5. PG 侧确保 works.personal_rating 为 DOUBLE PRECISION（与 ORM Float 一致）
"""
import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def _col_names(insp, table: str) -> set[str]:
    return {c["name"] for c in insp.get_columns(table)}


def _idx_names(insp, table: str) -> set[str]:
    return {i["name"] for i in insp.get_indexes(table)}


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    is_pg = bind.dialect.name == "postgresql"
    json_type = sa.dialects.postgresql.JSONB() if is_pg else sa.JSON()

    w_cols = _col_names(insp, "works")
    if "classification_state" not in w_cols:
        op.add_column("works", sa.Column("classification_state", sa.String(16), server_default="normal"))
    if "review_status" not in w_cols:
        op.add_column("works", sa.Column("review_status", sa.String(16), server_default="confirmed"))
    if "classification_evidence" not in w_cols:
        op.add_column("works", sa.Column("classification_evidence", json_type, nullable=True))
    if "last_played_source" not in w_cols:
        op.add_column("works", sa.Column("last_played_source", sa.String(32), server_default=""))
    if "personal_review" not in w_cols:
        op.add_column("works", sa.Column("personal_review", sa.Text(), server_default=""))

    ep_cols = _col_names(insp, "episodes")
    if "last_played_source" not in ep_cols:
        op.add_column("episodes", sa.Column("last_played_source", sa.String(32), server_default=""))

    t_cols = _col_names(insp, "tombstones")
    if "tmdb_snapshot" not in t_cols:
        op.add_column("tombstones", sa.Column("tmdb_snapshot", sa.String(64), server_default=""))
    if "imdb_snapshot" not in t_cols:
        op.add_column("tombstones", sa.Column("imdb_snapshot", sa.String(64), server_default=""))
    if "identity_fingerprint" not in t_cols:
        op.add_column("tombstones", sa.Column("identity_fingerprint", sa.String(256), server_default=""))

    c_cols = _col_names(insp, "collections")
    if "kind" not in c_cols:
        op.add_column("collections", sa.Column("kind", sa.String(32), server_default="manual"))
    if "rule_json" not in c_cols:
        op.add_column("collections", sa.Column("rule_json", json_type, nullable=True))

    # 幂等索引
    w_idx = _idx_names(insp, "works")
    if "ix_works_classification_state" not in w_idx:
        op.create_index("ix_works_classification_state", "works", ["classification_state"])
    if "ix_works_review_status" not in w_idx:
        op.create_index("ix_works_review_status", "works", ["review_status"])

    t_idx = _idx_names(insp, "tombstones")
    if "ix_tombstones_fingerprint" not in t_idx:
        op.create_index("ix_tombstones_fingerprint", "tombstones", ["identity_fingerprint"])

    if is_pg:
        # 若老库 personal_rating 为 integer，平滑升为 double precision，与现行实库及 ORM Float 统一
        op.execute(
            "ALTER TABLE works ALTER COLUMN personal_rating TYPE DOUBLE PRECISION "
            "USING personal_rating::double precision"
        )


def downgrade() -> None:
    # 0003 为收口历史漂移迁移，downgrade 仅回退新增索引，不破坏存量用户数据列
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "ix_tombstones_fingerprint" in _idx_names(insp, "tombstones"):
        op.drop_index("ix_tombstones_fingerprint", table_name="tombstones")
    if "ix_works_review_status" in _idx_names(insp, "works"):
        op.drop_index("ix_works_review_status", table_name="works")
    if "ix_works_classification_state" in _idx_names(insp, "works"):
        op.drop_index("ix_works_classification_state", table_name="works")
