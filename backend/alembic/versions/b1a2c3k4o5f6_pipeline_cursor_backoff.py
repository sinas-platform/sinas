"""pipeline_cursors.failure_kind + retry_after: back off a perUser user, don't drop them

`perUser.disableAfterFailures` used to skip a user for good once they reached
N consecutive failures, until they re-credentialed. A network outage (a laptop
asleep, a dropped connection) then stopped polling permanently. Past the
threshold, a user now backs off (`retry_after`) unless the last failure was
their credential being rejected (`failure_kind = 'auth'`), which still waits
for a re-credential.

Existing rows get NULLs: a user who was skipped under the old rule is tried
again on the next fire.

Revision ID: b1a2c3k4o5f6
Revises: r9a0c1t2o3r4
Create Date: 2026-12-22
"""
import sqlalchemy as sa

from alembic import op

revision = "b1a2c3k4o5f6"
down_revision = "r9a0c1t2o3r4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("pipeline_cursors", sa.Column("failure_kind", sa.String(16), nullable=True))
    op.add_column(
        "pipeline_cursors", sa.Column("retry_after", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("pipeline_cursors", "retry_after")
    op.drop_column("pipeline_cursors", "failure_kind")
