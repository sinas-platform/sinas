"""Package-owned rows are read-only: detached_from + config_revisions.cause

A direct write to a row a package owns is refused now (operator state
aside); detaching it from the package is an explicit action. Each kind a
package can own gets `detached_from` (from which install, when, by whom),
and change history gets `cause` ("detach", "package:<install>@<version>").

Rows detached silently before this (a manual edit of a package row used to
detach it) are backfilled on a best-effort basis from change history: a row
with managed_by NULL whose last revision written under a manager was a
package's (and not its delete) was detached from that package by the first
revision after it.

Revision ID: d1e2t3a4c5h6
Revises: r1e2t3r4y5f6
Create Date: 2026-12-21
"""
import sqlalchemy as sa

from alembic import op

revision = "d1e2t3a4c5h6"
down_revision = "r1e2t3r4y5f6"
branch_labels = None
depends_on = None

# Every kind a package can own: (table, ConfigRevision.resource_kind).
TABLES = (
    ("roles", "roles"),
    ("secrets", "secrets"),
    ("dependencies", "dependencies"),
    ("connectors", "connectors"),
    ("mcp_servers", "mcp_servers"),
    ("functions", "functions"),
    ("skills", "skills"),
    ("queries", "queries"),
    ("templates", "templates"),
    ("collections", "collections"),
    ("stores", "stores"),
    ("manifests", "manifests"),
    ("pipelines", "pipelines"),
    ("components", "components"),
    ("agents", "agents"),
    ("webhooks", "webhooks"),
    ("scheduled_jobs", "schedules"),
    ("database_triggers", "databaseTriggers"),
)

BACKFILL = """
WITH last_managed AS (
    SELECT DISTINCT ON (resource_id) resource_id, id, managed_by, action
    FROM config_revisions
    WHERE resource_kind = :kind AND resource_id IS NOT NULL AND managed_by IS NOT NULL
    ORDER BY resource_id, id DESC
),
first_after AS (
    SELECT DISTINCT ON (r.resource_id) r.resource_id, r.created_at, r.actor_user_id, r.actor_email
    FROM config_revisions r
    JOIN last_managed lm ON lm.resource_id = r.resource_id AND r.id > lm.id
    WHERE r.resource_kind = :kind
    ORDER BY r.resource_id, r.id
)
UPDATE {table} AS t
SET detached_from = json_build_object(
    'install_name', substr(lm.managed_by, 5),
    'package_name', p.package_name,
    'detached_at', fa.created_at,
    'detached_by', fa.actor_user_id,
    'detached_by_email', fa.actor_email,
    'backfilled', true
)
FROM last_managed lm
LEFT JOIN first_after fa ON fa.resource_id = lm.resource_id
LEFT JOIN packages p ON p.name = substr(lm.managed_by, 5)
WHERE t.id = lm.resource_id
  AND t.managed_by IS NULL
  AND t.detached_from IS NULL
  AND lm.managed_by LIKE 'pkg:%'
  AND lm.action <> 'delete'
"""


def upgrade() -> None:
    op.add_column("config_revisions", sa.Column("cause", sa.Text(), nullable=True))
    for table, _kind in TABLES:
        op.add_column(table, sa.Column("detached_from", sa.JSON(), nullable=True))
    for table, kind in TABLES:
        op.execute(sa.text(BACKFILL.format(table=table)).bindparams(kind=kind))


def downgrade() -> None:
    for table, _kind in TABLES:
        op.drop_column(table, "detached_from")
    op.drop_column("config_revisions", "cause")
