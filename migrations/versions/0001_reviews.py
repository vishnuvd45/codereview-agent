"""Review history table (the schema app/store.py created before Phase 6).

Existing databases already have this table; it is left untouched.

Revision ID: 0001
"""
import sqlalchemy as sa
from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    if sa.inspect(op.get_bind()).has_table("reviews"):
        return
    op.create_table(
        "reviews",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("created", sa.Float),
        sa.Column("source", sa.String(200)),
        sa.Column("filename", sa.String(300)),
        sa.Column("risk", sa.String(16)),
        sa.Column("comments", sa.Integer),
        sa.Column("seconds", sa.Float),
        sa.Column("status", sa.String(16)),
        sa.Column("code", sa.Text),
        sa.Column("review", sa.Text),
    )


def downgrade() -> None:
    op.drop_table("reviews")
