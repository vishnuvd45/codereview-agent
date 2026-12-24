"""People, their sessions and tokens, settings of the organisation, and encrypted keys.

Revision ID: 0006
"""
import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True), sa.Column("email", sa.String(254), nullable=False, unique=True), sa.Column("name", sa.String(120)),
        sa.Column("role", sa.String(12), nullable=False), sa.Column("password", sa.String(200)), sa.Column("provider", sa.String(12)), sa.Column("subject", sa.String(300)),
        sa.Column("active", sa.Boolean, nullable=False), sa.Column("created", sa.Float), sa.Column("last_login", sa.Float),
    )
    op.create_table(
        "sessions",
        sa.Column("hash", sa.String(64), primary_key=True), sa.Column("user_id", sa.Integer, sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("created", sa.Float), sa.Column("expires", sa.Float, index=True),
    )
    op.create_table(
        "api_tokens",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True), sa.Column("hash", sa.String(64), nullable=False, unique=True),
        sa.Column("user_id", sa.Integer, sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True), sa.Column("name", sa.String(80)),
        sa.Column("created", sa.Float), sa.Column("last_used", sa.Float),
    )
    op.create_table(
        "org_settings",
        sa.Column("key", sa.String(60), primary_key=True), sa.Column("value", sa.Text), sa.Column("updated", sa.Float), sa.Column("updated_by", sa.String(254)),
    )
    op.create_table(
        "stored_keys",
        sa.Column("name", sa.String(60), primary_key=True), sa.Column("locked", sa.Text, nullable=False), sa.Column("hint", sa.String(8)), sa.Column("updated", sa.Float), sa.Column("updated_by", sa.String(254)),
    )


def downgrade() -> None:
    for name in ("stored_keys", "org_settings", "api_tokens", "sessions", "users"):
        op.drop_table(name)
