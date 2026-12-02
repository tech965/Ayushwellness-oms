"""NimbusPost return receipts without a deduction, and their reconciliation

Revision ID: f1a9c7d3b5e2
Revises: e8b2d4f6a1c3
Create Date: 2026-12-02 10:00:00.000000

Additive only: three new tables. No existing table or row is changed, nothing
is back-filled and no stock is moved.

Downgrade refuses to run once any receipt exists: it is the only record of what
physically came back.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "f1a9c7d3b5e2"
down_revision: str | Sequence[str] | None = "e8b2d4f6a1c3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _uuid() -> postgresql.UUID:
    return postgresql.UUID(as_uuid=True)


def _id() -> sa.Column:
    return sa.Column("id", _uuid(), primary_key=True, nullable=False)


def _ts(name: str) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=False)


def _fk(name: str, target: str) -> sa.Column:
    return sa.Column(name, _uuid(), sa.ForeignKey(target, ondelete="RESTRICT"), nullable=False)


def upgrade() -> None:
    op.create_table(
        "ims_rto_receipts",
        _id(),
        sa.Column("shipment_id", _uuid(), nullable=False),
        sa.Column("order_id", _uuid(), nullable=False),
        sa.Column("awb", sa.String(64), nullable=True),
        _fk("warehouse_id", "warehouses.id"),
        sa.Column("rto_event_id", _uuid(), nullable=False),
        sa.Column("rto_event_source", sa.String(40), nullable=False),
        _ts("courier_event_at"),
        sa.Column("notes", sa.Text(), nullable=True),
        _fk("confirmed_by", "users.id"),
        _ts("confirmed_at"),
        sa.UniqueConstraint("shipment_id", name="uq_ims_rto_receipts_shipment"),
    )
    for column in ("order_id", "awb", "confirmed_at"):
        op.create_index(f"ix_ims_rto_receipts_{column}", "ims_rto_receipts", [column])

    op.create_table(
        "ims_rto_receipt_lines",
        _id(),
        _fk("receipt_id", "ims_rto_receipts.id"),
        sa.Column("product_key", sa.String(400), nullable=False),
        _fk("ims_item_id", "ims_items.id"),
        sa.Column("count_unit", sa.String(40), nullable=False),
        sa.Column("expected_quantity", sa.BigInteger(), nullable=False),
        sa.Column("sellable_quantity", sa.BigInteger(), nullable=False),
        sa.Column("damaged_quantity", sa.BigInteger(), nullable=False),
        sa.Column("missing_quantity", sa.BigInteger(), nullable=False),
        sa.Column("sku_breakdown", postgresql.JSONB(), nullable=False),
        sa.UniqueConstraint(
            "receipt_id", "product_key", name="uq_ims_rto_receipt_lines_product"
        ),
        sa.CheckConstraint("expected_quantity > 0", name="ck_ims_rto_receipt_lines_expected"),
        sa.CheckConstraint(
            "sellable_quantity >= 0 AND damaged_quantity >= 0 AND missing_quantity >= 0",
            name="ck_ims_rto_receipt_lines_non_negative",
        ),
        sa.CheckConstraint(
            "sellable_quantity + damaged_quantity + missing_quantity = expected_quantity",
            name="ck_ims_rto_receipt_lines_sum",
        ),
    )
    op.create_index(
        "ix_ims_rto_receipt_lines_receipt_id", "ims_rto_receipt_lines", ["receipt_id"]
    )

    op.create_table(
        "ims_rto_reconciliations",
        _id(),
        _fk("receipt_id", "ims_rto_receipts.id"),
        sa.Column("decision", sa.String(30), nullable=False),
        sa.Column("note", sa.Text(), nullable=False),
        sa.Column("adjustments", postgresql.JSONB(), nullable=False),
        _fk("decided_by", "users.id"),
        _ts("decided_at"),
        sa.UniqueConstraint("receipt_id", name="uq_ims_rto_reconciliations_receipt"),
        sa.CheckConstraint(
            "decision IN ('still_in_stock', 'already_removed', 'handled_elsewhere')",
            name="ck_ims_rto_reconciliations_decision",
        ),
        sa.CheckConstraint("length(note) > 0", name="ck_ims_rto_reconciliations_note"),
    )


def downgrade() -> None:
    received = (
        op.get_bind().execute(sa.text("SELECT count(*) FROM ims_rto_receipts")).scalar_one()
    )
    if received:
        raise RuntimeError(
            f"Refusing to downgrade: {received} return receipt(s) exist. "
            "Leave the tables in place."
        )
    for table in ("ims_rto_reconciliations", "ims_rto_receipt_lines", "ims_rto_receipts"):
        op.drop_table(table)
