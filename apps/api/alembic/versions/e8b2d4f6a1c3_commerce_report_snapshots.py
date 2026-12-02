"""sales-channel order and variant snapshots for the product reports

Revision ID: e8b2d4f6a1c3
Revises: d7a1c3e5f9b2
Create Date: 2026-12-01 20:00:00.000000

Additive only: two new reporting tables. No existing table or row is changed
and no stock is moved. Downgrade drops only these two tables, which can be
filled again from the sales channel.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "e8b2d4f6a1c3"
down_revision: str | Sequence[str] | None = "d7a1c3e5f9b2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _id() -> sa.Column:
    return sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False)


def _ts(name: str, *, nullable: bool = True) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def upgrade() -> None:
    op.create_table(
        "commerce_order_snapshots",
        _id(),
        sa.Column("provider", sa.String(20), nullable=False),
        sa.Column("external_order_id", sa.String(64), nullable=False),
        sa.Column("order_number", sa.String(64), nullable=False),
        _ts("order_created_at"),
        _ts("cancelled_at"),
        sa.Column("lines", postgresql.JSONB(), nullable=False),
        sa.Column("fulfillments", postgresql.JSONB(), nullable=False),
        _ts("fetched_at", nullable=False),
        sa.UniqueConstraint("provider", "order_number", name="uq_commerce_order_snapshot"),
    )
    op.create_table(
        "commerce_variant_snapshots",
        _id(),
        sa.Column("provider", sa.String(20), nullable=False),
        sa.Column("variant_id", sa.String(64), nullable=False),
        sa.Column("product_id", sa.String(64), nullable=False),
        sa.Column("sku", sa.String(120), nullable=True),
        sa.Column("variant_title", sa.String(300), nullable=True),
        sa.Column("product_title", sa.String(500), nullable=False),
        sa.Column("product_type", sa.String(255), nullable=True),
        sa.Column("product_status", sa.String(20), nullable=True),
        _ts("fetched_at", nullable=False),
        sa.UniqueConstraint("provider", "variant_id", name="uq_commerce_variant_snapshot"),
    )
    op.create_index("ix_commerce_variant_sku", "commerce_variant_snapshots", ["sku"])


def downgrade() -> None:
    op.drop_table("commerce_variant_snapshots")
    op.drop_table("commerce_order_snapshots")
