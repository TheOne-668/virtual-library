"""0004 M1：三空间显式授权、单 scope 凭据物理分表、撤权水位与库级大域分流。

幂等兼容全新库与存量库（衔接 0003）：
1. sources 增加 role / default_sync_domain
2. source_libraries 增加 sync_domain（NULL = 继承所属 Source.default_sync_domain）
3. vl_users 增加 permission_version
4. vl_sessions 增加 mode_scope / permission_version / revoked_at
5. 新建 user_mode_grants / api_tokens / admin_tokens（强 CHECK 约束仅允许 regular/midnight/av）
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def _cols(insp, table: str) -> set[str]:
    return {c["name"] for c in insp.get_columns(table)}


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())
    uuid_type = UUID(as_uuid=True) if bind.dialect.name == "postgresql" else sa.String(36)

    # 1. sources: role & default_sync_domain
    src_cols = _cols(insp, "sources")
    if "role" not in src_cols:
        op.add_column("sources", sa.Column("role", sa.String(32), server_default="owned_media", nullable=False))
    if "default_sync_domain" not in src_cols:
        op.add_column("sources", sa.Column("default_sync_domain", sa.String(16), server_default="film", nullable=False))

    # 2. source_libraries: sync_domain (nullable override)
    lib_cols = _cols(insp, "source_libraries")
    if "sync_domain" not in lib_cols:
        op.add_column("source_libraries", sa.Column("sync_domain", sa.String(16), nullable=True))

    # 3. vl_users: permission_version
    u_cols = _cols(insp, "vl_users")
    if "permission_version" not in u_cols:
        op.add_column("vl_users", sa.Column("permission_version", sa.Integer(), server_default="1", nullable=False))

    # 4. vl_sessions: mode_scope / permission_version / revoked_at
    s_cols = _cols(insp, "vl_sessions")
    if "mode_scope" not in s_cols:
        op.add_column("vl_sessions", sa.Column("mode_scope", sa.String(16), nullable=True))
    if "permission_version" not in s_cols:
        op.add_column("vl_sessions", sa.Column("permission_version", sa.Integer(), server_default="1", nullable=False))
    if "revoked_at" not in s_cols:
        op.add_column("vl_sessions", sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True))

    # 5. user_mode_grants（含分空间独立登录别名、独立锁密码哈希与分空间撤权水位）
    if "user_mode_grants" not in tables:
        op.create_table(
            "user_mode_grants",
            sa.Column("user_id", uuid_type, sa.ForeignKey("vl_users.user_id"), primary_key=True),
            sa.Column("mode", sa.String(16), primary_key=True),
            sa.Column("can_read", sa.Boolean(), server_default=sa.true(), nullable=False),
            sa.Column("can_write_state", sa.Boolean(), server_default=sa.true(), nullable=False),
            sa.Column("can_play", sa.Boolean(), server_default=sa.true(), nullable=False),
            sa.Column("can_export", sa.Boolean(), server_default=sa.false(), nullable=False),
            sa.Column("login_alias", sa.String(64), nullable=True),
            sa.Column("space_password_hash", sa.String(256), nullable=True),
            sa.Column("space_permission_version", sa.Integer(), server_default="1", nullable=False),
            sa.Column("granted_by", sa.String(64), server_default="system", nullable=False),
            sa.Column("granted_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
            sa.CheckConstraint("mode IN ('regular', 'midnight', 'av')", name="ck_user_mode_grants_mode"),
        )
    else:
        g_cols = _cols(insp, "user_mode_grants")
        if "login_alias" not in g_cols:
            op.add_column("user_mode_grants", sa.Column("login_alias", sa.String(64), nullable=True))
        if "space_password_hash" not in g_cols:
            op.add_column("user_mode_grants", sa.Column("space_password_hash", sa.String(256), nullable=True))
        if "space_permission_version" not in g_cols:
            op.add_column("user_mode_grants", sa.Column("space_permission_version", sa.Integer(), server_default="1", nullable=False))

    # 6. api_tokens
    if "api_tokens" not in tables:
        op.create_table(
            "api_tokens",
            sa.Column("token_id", uuid_type, primary_key=True),
            sa.Column("user_id", uuid_type, sa.ForeignKey("vl_users.user_id"), nullable=False),
            sa.Column("mode_scope", sa.String(16), nullable=False),
            sa.Column("purpose", sa.String(128), server_default="client", nullable=False),
            sa.Column("token_hash", sa.String(64), unique=True, nullable=False),
            sa.Column("permission_version", sa.Integer(), server_default="1", nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
            sa.CheckConstraint("mode_scope IN ('regular', 'midnight', 'av')", name="ck_api_tokens_mode_scope"),
        )
        op.create_index("ix_api_tokens_user_mode", "api_tokens", ["user_id", "mode_scope"])

    # 7. admin_tokens
    if "admin_tokens" not in tables:
        op.create_table(
            "admin_tokens",
            sa.Column("token_id", uuid_type, primary_key=True),
            sa.Column("user_id", uuid_type, sa.ForeignKey("vl_users.user_id"), nullable=False),
            sa.Column("purpose", sa.String(128), server_default="admin", nullable=False),
            sa.Column("token_hash", sa.String(64), unique=True, nullable=False),
            sa.Column("permission_version", sa.Integer(), server_default="1", nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        )


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())
    if "admin_tokens" in tables:
        op.drop_table("admin_tokens")
    if "api_tokens" in tables:
        op.drop_index("ix_api_tokens_user_mode", table_name="api_tokens")
        op.drop_table("api_tokens")
    if "user_mode_grants" in tables:
        op.drop_table("user_mode_grants")
    if bind.dialect.name == "postgresql":
        for tbl, col in (
            ("vl_sessions", "revoked_at"),
            ("vl_sessions", "permission_version"),
            ("vl_sessions", "mode_scope"),
            ("vl_users", "permission_version"),
            ("source_libraries", "sync_domain"),
            ("sources", "default_sync_domain"),
            ("sources", "role"),
        ):
            if col in _cols(insp, tbl):
                op.drop_column(tbl, col)
