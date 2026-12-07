"""Courier-declared return AWBs

Revision ID: f7a2c9e4b1d8
Revises: e5b1d7f3a9c4
Create Date: 2026-12-05 16:00:00.000000

Additive only: one new table, `shipment_return_awbs`, linking a separate
return-leg AWB to the original shipment. No existing table, column or row is
changed. Apply before the new API and worker code serves courier webhooks.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "f7a2c9e4b1d8"
down_revision: str | Sequence[str] | None = "e5b1d7f3a9c4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "shipment_return_awbs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "shipment_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("shipments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("return_awb", sa.String(64), nullable=False),
        sa.Column("source", sa.String(50), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("shipment_id", "return_awb", name="uq_shipment_return_awbs_pair"),
    )
    op.create_index(
        "ix_shipment_return_awbs_shipment_id", "shipment_return_awbs", ["shipment_id"]
    )
    op.create_index("ix_shipment_return_awbs_return_awb", "shipment_return_awbs", ["return_awb"])


def downgrade() -> None:
    op.drop_table("shipment_return_awbs")
