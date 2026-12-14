"""Warehouse 402: allow the "pre_count_return" shipment movement kind

Revision ID: d8a4e2c6f1b9
Revises: c7f1a3e5b9d2
Create Date: 2026-12-14

A parcel that left before the opening stock count was never deducted, so its
RTO return cannot restore a deduction. It is recorded as its own movement kind.
This only widens a CHECK constraint; no row is read, changed or added, and no
stock moves in this migration. Downgrade restores the two-kind constraint and
fails if a pre_count_return row exists (they must be reversed first).
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "d8a4e2c6f1b9"
down_revision: str | None = "c7f1a3e5b9d2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_NAME = "ck_ims_shipment_movements_kind"


def upgrade() -> None:
    op.drop_constraint(_NAME, "ims_shipment_movements", type_="check")
    op.create_check_constraint(
        _NAME,
        "ims_shipment_movements",
        "movement_kind IN ('deduction', 'restoration', 'pre_count_return')",
    )


def downgrade() -> None:
    op.drop_constraint(_NAME, "ims_shipment_movements", type_="check")
    op.create_check_constraint(
        _NAME, "ims_shipment_movements", "movement_kind IN ('deduction', 'restoration')"
    )
