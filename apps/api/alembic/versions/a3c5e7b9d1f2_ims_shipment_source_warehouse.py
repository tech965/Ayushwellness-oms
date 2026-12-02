"""Record which warehouse supplied each courier shipment

Revision ID: a3c5e7b9d1f2
Revises: f1a9c7d3b5e2
Create Date: 2026-12-02 15:00:00.000000

Additive only: one nullable column on `ims_shipment_stock`. No row is changed,
nothing is back-filled and no stock is moved. A shipment without a recorded
warehouse keeps the earlier behaviour (warehouse 402).

Downgrade refuses to run once any shipment has a recorded warehouse.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "a3c5e7b9d1f2"
down_revision: str | Sequence[str] | None = "f1a9c7d3b5e2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "ims_shipment_stock",
        sa.Column(
            "source_warehouse_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("warehouses.id", ondelete="RESTRICT"),
            nullable=True,
        ),
    )
    op.create_index(
        "ix_ims_shipment_stock_source_warehouse_id", "ims_shipment_stock", ["source_warehouse_id"]
    )


def downgrade() -> None:
    bind = op.get_bind()
    used = bind.execute(
        sa.text("SELECT count(*) FROM ims_shipment_stock WHERE source_warehouse_id IS NOT NULL")
    ).scalar()
    if used:
        raise RuntimeError(
            "Refusing to drop ims_shipment_stock.source_warehouse_id: shipments have a "
            "recorded supplying warehouse."
        )
    op.drop_index("ix_ims_shipment_stock_source_warehouse_id", table_name="ims_shipment_stock")
    op.drop_column("ims_shipment_stock", "source_warehouse_id")
