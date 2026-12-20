"""P1 v2.5.22：墓碑快照字段 + works TMDB 部分唯一索引（无重复才建）。"""
import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    cols = {c["name"] for c in insp.get_columns("tombstones")}
    if "media_type" not in cols:
        op.add_column("tombstones", sa.Column("media_type", sa.String(16), server_default=""))
    if "title_snapshot" not in cols:
        op.add_column("tombstones", sa.Column("title_snapshot", sa.String(512), server_default=""))
    if "year_snapshot" not in cols:
        op.add_column("tombstones", sa.Column("year_snapshot", sa.Integer(), nullable=True))
    if bind.dialect.name == "postgresql":
        dup = bind.execute(sa.text(
            "SELECT count(*) FROM (SELECT 1 FROM works WHERE tmdb_id <> '' "
            "AND merged_into_work_id IS NULL GROUP BY tmdb_id, media_type "
            "HAVING count(*) > 1) t")).scalar()
        if not dup:
            op.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_works_tmdb_type "
                "ON works (tmdb_id, media_type) "
                "WHERE tmdb_id <> '' AND merged_into_work_id IS NULL")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS uq_works_tmdb_type")
    op.drop_column("tombstones", "year_snapshot")
    op.drop_column("tombstones", "title_snapshot")
    op.drop_column("tombstones", "media_type")
