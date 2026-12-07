"""IMS SKU registry

Revision ID: d2f6b8a1c4e7
Revises: b6d8f0a2c4e6
Create Date: 2026-12-04 10:00:00.000000

Additive only: one new table, `ims_skus`. No existing table, column or row is
changed, nothing is back-filled and no stock moves. Rows are created by the
SKU Management "Fetch SKUs" action or typed in by a user. Downgrade drops only
this table.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "d2f6b8a1c4e7"
down_revision: str | Sequence[str] | None = "b6d8f0a2c4e6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "ims_skus",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("sku", sa.String(120), nullable=False),
        sa.Column("sku_key", sa.String(120), nullable=False),
        sa.Column("name", sa.String(500), nullable=False),
        sa.Column("category", sa.String(255), nullable=True),
        sa.Column("source", sa.String(10), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("catalog_product_id", sa.String(255), nullable=True),
        sa.Column("catalog_variant_id", sa.String(255), nullable=True),
        sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status_changed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status_reason", sa.String(500), nullable=True),
        sa.Column(
            "created_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "updated_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.CheckConstraint("source IN ('synced', 'manual')", name="ck_ims_skus_source"),
        sa.CheckConstraint("length(sku) > 0", name="ck_ims_skus_sku"),
        sa.UniqueConstraint("sku_key", name="uq_ims_skus_sku_key"),
    )


def downgrade() -> None:
    op.drop_table("ims_skus")
