"""pipeline_cursors: count only auth/config failures toward perUser.disableAfterFailures

Transient failures (connection errors, timeouts, DNS, 429, 5xx) no longer
count toward the threshold; they back the user off instead. The threshold
counts `permanent_failures` (auth/config failures since the last success).
`failing_since` and `disabled_at` say since when a user has been failing or
has been stopped.

Existing rows start at 0 permanent failures: a user stopped under the old
rule runs again on the next fire.

Revision ID: p1e2r3m4f5l6
Revises: b1a2c3k4o5f6
Create Date: 2026-12-29
"""
import sqlalchemy as sa

from alembic import op

revision = "p1e2r3m4f5l6"
down_revision = "b1a2c3k4o5f6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "pipeline_cursors",
        sa.Column("permanent_failures", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "pipeline_cursors", sa.Column("failing_since", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "pipeline_cursors", sa.Column("disabled_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("pipeline_cursors", "disabled_at")
    op.drop_column("pipeline_cursors", "failing_since")
    op.drop_column("pipeline_cursors", "permanent_failures")
