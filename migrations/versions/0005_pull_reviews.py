"""The last review of a pull request, what became of its findings, and ratings of findings.

Revision ID: 0005
"""
import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "pull_reviews",
        sa.Column("key", sa.String(220), primary_key=True), sa.Column("repo", sa.String(200), nullable=False, index=True),
        sa.Column("number", sa.Integer, nullable=False), sa.Column("sha", sa.String(64)), sa.Column("author", sa.String(80)),
        sa.Column("title", sa.Text), sa.Column("url", sa.String(300)), sa.Column("check_kind", sa.String(10)), sa.Column("check_id", sa.BigInteger),
        sa.Column("blocked", sa.Boolean), sa.Column("risk_score", sa.Integer), sa.Column("state", sa.String(20)), sa.Column("policy", sa.Text), sa.Column("record", sa.Text),
        sa.Column("created", sa.Float), sa.Column("updated", sa.Float, index=True),
    )
    op.create_table(
        "finding_history",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("repo", sa.String(200), nullable=False, index=True), sa.Column("number", sa.Integer, nullable=False),
        sa.Column("fingerprint", sa.String(16), nullable=False), sa.Column("finding_id", sa.String(16)), sa.Column("path", sa.String(500)), sa.Column("line", sa.Integer),
        sa.Column("severity", sa.String(12)), sa.Column("category", sa.String(40)), sa.Column("rule", sa.String(120)), sa.Column("title", sa.Text),
        sa.Column("message", sa.Text), sa.Column("code", sa.Text), sa.Column("around", sa.String(64)), sa.Column("verified", sa.Boolean), sa.Column("author", sa.String(80)),
        sa.Column("sha", sa.String(64)), sa.Column("outcome", sa.String(12)), sa.Column("decided_by", sa.String(80)), sa.Column("first_seen", sa.Float, index=True),
        sa.Column("last_seen", sa.Float), sa.Column("merged", sa.Float, index=True), sa.Column("ticket", sa.String(300)),
        sa.UniqueConstraint("repo", "number", "fingerprint", name="uq_finding_history"),
    )
    op.create_table(
        "ratings",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("repo", sa.String(200), nullable=False, index=True), sa.Column("fingerprint", sa.String(16), nullable=False),
        sa.Column("pattern", sa.String(200)), sa.Column("category", sa.String(40)), sa.Column("severity", sa.String(12)), sa.Column("title", sa.Text),
        sa.Column("path", sa.String(500)), sa.Column("good", sa.Boolean), sa.Column("actor", sa.String(80)), sa.Column("created", sa.Float),
        sa.UniqueConstraint("repo", "fingerprint", "actor", name="uq_rating"),
    )


def downgrade() -> None:
    op.drop_table("ratings")
    op.drop_table("finding_history")
    op.drop_table("pull_reviews")
