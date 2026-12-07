"""Phase 12 feedback: missed-vulnerability reports need a location and a title; every feedback row keeps a
snapshot of the finding it was about (so an export still works after the review is re-run or edited).

Revision ID: 0003
"""
import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

COLUMNS = [
    ("line", sa.Integer), ("end_line", sa.Integer), ("title", sa.String(200)), ("category", sa.String(40)),
    ("finding", sa.Text),   # JSON snapshot of the finding (line, severity, title, message, agent, rule)
]


def upgrade() -> None:
    have = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("feedback")}
    with op.batch_alter_table("feedback") as b:
        for name, typ in COLUMNS:
            if name not in have:
                b.add_column(sa.Column(name, typ, nullable=True))
        b.alter_column("verdict", type_=sa.String(32), existing_type=sa.String(20))


def downgrade() -> None:
    with op.batch_alter_table("feedback") as b:
        for name, _ in reversed(COLUMNS):
            b.drop_column(name)
        b.alter_column("verdict", type_=sa.String(20), existing_type=sa.String(32))
