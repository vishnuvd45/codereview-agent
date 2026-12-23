"""Decisions a team makes in pull request comments (ignored findings and rules, project rules), and paused pull requests.

Revision ID: 0004
"""
import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "team_memory",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("repo", sa.String(200), nullable=False, index=True),
        sa.Column("kind", sa.String(20), nullable=False), sa.Column("key", sa.String(200), nullable=False),
        sa.Column("title", sa.Text), sa.Column("note", sa.Text), sa.Column("actor", sa.String(80)),
        sa.Column("source", sa.String(300)), sa.Column("created", sa.Float),
    )
    op.create_table(
        "pull_state",
        sa.Column("key", sa.String(220), primary_key=True), sa.Column("paused", sa.Boolean), sa.Column("actor", sa.String(80)),
        sa.Column("updated", sa.Float),
    )


def downgrade() -> None:
    op.drop_table("pull_state")
    op.drop_table("team_memory")
