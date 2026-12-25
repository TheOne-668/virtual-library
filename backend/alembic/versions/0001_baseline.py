"""0001 baseline：兼容存量库（PG alembic_version=0002 无需重跑）与全新库。"""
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
