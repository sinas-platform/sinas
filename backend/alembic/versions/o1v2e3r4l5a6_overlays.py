"""Overlays: an org's adaptation of a package's resource.

One row per target ({kind, install name, key}), with the declared package
name it binds to, its operations, and the last recorded status.

Revision ID: o1v2e3r4l5a6
Revises: d1e2t3a4c5h6
Create Date: 2026-12-21
"""
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "o1v2e3r4l5a6"
down_revision = "d1e2t3a4c5h6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "overlays",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("target_kind", sa.String(50), nullable=False),
        sa.Column("target_package", sa.String(255), nullable=False),
        sa.Column("target_key", sa.String(512), nullable=False),
        sa.Column("target_package_name", sa.String(255), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("operations", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(20), nullable=True),
        sa.Column("status_reason", sa.Text(), nullable=True),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("managed_by", sa.Text(), nullable=True),
        sa.Column("config_name", sa.Text(), nullable=True),
        sa.Column("config_checksum", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("target_kind", "target_package", "target_key", name="uq_overlay_target"),
    )
    op.create_index("ix_overlays_target_package", "overlays", ["target_package"])


def downgrade() -> None:
    op.drop_index("ix_overlays_target_package", table_name="overlays")
    op.drop_table("overlays")
