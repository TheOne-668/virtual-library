"""baseline：现有全部表（ARCH-03/REL-11，v2.5.22 建立迁移体系）。

存量库接入：alembic stamp 0001（不重建表）；新库：alembic upgrade head。
运行时 init_db 的 create_all/_ensure_columns 保留作幂等兜底，与迁移同口径。
"""
from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    from app.models.schema import Base

    Base.metadata.create_all(op.get_bind())


def downgrade() -> None:
    from app.models.schema import Base

    Base.metadata.drop_all(op.get_bind())
