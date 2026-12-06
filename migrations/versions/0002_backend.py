"""Phase 6 backend: review job columns, findings, agent executions, tests, patches, approvals, feedback,
audit log and handled webhook deliveries.

Revision ID: 0002
"""
import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

NEW_REVIEW_COLUMNS = [
    ("updated", sa.Float), ("language", sa.String(40)), ("mode", sa.String(16)), ("verified", sa.Integer),
    ("queue_seconds", sa.Float), ("tokens", sa.Integer), ("fallbacks", sa.Integer), ("cached", sa.Boolean),
    ("repo_path", sa.Text), ("error", sa.Text),
]


def _fk():
    return sa.ForeignKey("reviews.id", ondelete="CASCADE")


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    have = {c["name"] for c in insp.get_columns("reviews")}
    with op.batch_alter_table("reviews") as b:
        for name, typ in NEW_REVIEW_COLUMNS:
            if name not in have:
                b.add_column(sa.Column(name, typ))
    idx = {i["name"] for i in insp.get_indexes("reviews")}
    if "ix_reviews_created" not in idx:
        op.create_index("ix_reviews_created", "reviews", ["created"])
    if "ix_reviews_status" not in idx:
        op.create_index("ix_reviews_status", "reviews", ["status"])

    op.create_table(
        "findings",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("review_id", sa.String(40), _fk(), nullable=False, index=True),
        sa.Column("finding_id", sa.String(40)), sa.Column("file", sa.String(300)),
        sa.Column("line", sa.Integer), sa.Column("end_line", sa.Integer), sa.Column("title", sa.Text),
        sa.Column("category", sa.String(40)), sa.Column("severity", sa.String(16)),
        sa.Column("confidence", sa.String(16)), sa.Column("status", sa.String(16), index=True),
        sa.Column("agent", sa.String(60)), sa.Column("rule_id", sa.String(120)), sa.Column("cwe", sa.String(40)),
        sa.Column("owasp", sa.String(80)), sa.Column("message", sa.Text), sa.Column("evidence", sa.Text),
        sa.Column("fix", sa.Text), sa.Column("reason", sa.Text),
    )
    op.create_table(
        "agent_executions",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("review_id", sa.String(40), _fk(), nullable=False, index=True),
        sa.Column("node", sa.String(60)), sa.Column("status", sa.String(16)), sa.Column("ms", sa.Integer),
        sa.Column("model", sa.String(120)), sa.Column("calls", sa.Integer), sa.Column("prompt_tokens", sa.Integer),
        sa.Column("output_tokens", sa.Integer), sa.Column("queued_s", sa.Float), sa.Column("retries", sa.Integer),
        sa.Column("fallbacks", sa.Text), sa.Column("error", sa.Text),
    )
    op.create_table(
        "test_results",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("review_id", sa.String(40), _fk(), nullable=False, index=True),
        sa.Column("name", sa.String(300)), sa.Column("ok", sa.Boolean), sa.Column("outcome", sa.String(30)),
        sa.Column("reason", sa.Text), sa.Column("error", sa.Text),
    )
    op.create_table(
        "patches",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("review_id", sa.String(40), _fk(), nullable=False, index=True),
        sa.Column("fix_id", sa.String(40)), sa.Column("finding_id", sa.String(40)), sa.Column("status", sa.String(16)),
        sa.Column("approval", sa.String(16)), sa.Column("regression_risk", sa.String(16)),
        sa.Column("iterations", sa.Integer), sa.Column("model", sa.String(120)), sa.Column("diff", sa.Text),
    )
    op.create_table(
        "approvals",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("review_id", sa.String(40), _fk(), nullable=False, index=True),
        sa.Column("fix_id", sa.String(40)), sa.Column("decision", sa.String(16)), sa.Column("note", sa.Text),
        sa.Column("actor", sa.String(80)), sa.Column("created", sa.Float),
    )
    op.create_table(
        "feedback",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("review_id", sa.String(40), _fk(), nullable=False, index=True),
        sa.Column("finding_id", sa.String(40)), sa.Column("verdict", sa.String(20)), sa.Column("severity", sa.String(16)),
        sa.Column("note", sa.Text), sa.Column("actor", sa.String(80)), sa.Column("created", sa.Float),
    )
    op.create_table(
        "audit_log",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("created", sa.Float, index=True), sa.Column("actor", sa.String(80)),
        sa.Column("action", sa.String(60)), sa.Column("target", sa.String(120)), sa.Column("detail", sa.Text),
    )
    op.create_table(
        "webhook_deliveries",
        sa.Column("delivery_id", sa.String(80), primary_key=True),
        sa.Column("event", sa.String(40)), sa.Column("created", sa.Float),
    )


def downgrade() -> None:
    for t in ("webhook_deliveries", "audit_log", "feedback", "approvals", "patches", "test_results",
              "agent_executions", "findings"):
        op.drop_table(t)
    op.drop_index("ix_reviews_status", "reviews")
    op.drop_index("ix_reviews_created", "reviews")
    with op.batch_alter_table("reviews") as b:
        for name, _ in reversed(NEW_REVIEW_COLUMNS):
            b.drop_column(name)
