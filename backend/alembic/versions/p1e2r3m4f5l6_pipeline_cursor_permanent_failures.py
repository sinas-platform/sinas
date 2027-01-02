"""pipeline_cursors: count only auth/config failures toward perUser.disableAfterFailures

Transient failures (connection errors, timeouts, DNS, 429, 5xx) no longer
count toward the threshold; they back the user off instead. The threshold
counts `permanent_failures` (auth/config failures since the last success).
`failing_since` and `disabled_at` say since when a user has been failing or
has been stopped; `failure_source` what a config failure is put down to (a
schedule or database trigger whose input failed the inputSchema, or the
pipeline).

Failures counted before this revision were never classed, so existing rows
start over: their failure counts and state are cleared (the cursor is kept).
A user stopped under the old rule runs again on the next fire, and old
failures neither count toward the threshold nor lengthen the backoff of a
later transient failure.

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
    op.add_column("pipeline_cursors", sa.Column("failure_source", sa.String(80), nullable=True))
    op.execute(
        "UPDATE pipeline_cursors SET consecutive_failures = 0, last_error = NULL, "
        "failure_kind = NULL, retry_after = NULL WHERE consecutive_failures > 0"
    )


def downgrade() -> None:
    op.drop_column("pipeline_cursors", "failure_source")
    op.drop_column("pipeline_cursors", "disabled_at")
    op.drop_column("pipeline_cursors", "failing_since")
    op.drop_column("pipeline_cursors", "permanent_failures")
