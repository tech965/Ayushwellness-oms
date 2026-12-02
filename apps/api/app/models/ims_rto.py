"""NimbusPost returns received WITHOUT a warehouse 402 deduction.

A return with a deduction stays in `ims_shipment_return_lines`; these tables
are only for parcels that physically came back although the IMS never took
their stock out. All three are append-only.

* `ImsRtoReceipt` / `ImsRtoReceiptLine` -- what staff physically received.
  Saving one changes NO stock balance and writes no ledger row.
* `ImsRtoReconciliation` -- one explicit decision per receipt about the stock
  figure, taken by an `ims.manage` user. Any stock change it makes goes through
  ordinary `ims_adjustments` rows.

As in `ims_shipment_stock`, `shipment_id` / `order_id` are plain UUIDs so these
audit rows never block or cascade from the OMS order and shipment workflows.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    String,
    Text,
    UniqueConstraint,
    event,
)
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.db.base import AwareDateTime, Base, JSONType, UUIDPrimaryKeyMixin

# Staff always choose one; there is no default.
RECONCILE_STILL_IN_STOCK = "still_in_stock"
RECONCILE_ALREADY_REMOVED = "already_removed"
RECONCILE_HANDLED_ELSEWHERE = "handled_elsewhere"
RECONCILE_DECISIONS = (
    RECONCILE_STILL_IN_STOCK,
    RECONCILE_ALREADY_REMOVED,
    RECONCILE_HANDLED_ELSEWHERE,
)


class ImsRtoReceipt(Base, UUIDPrimaryKeyMixin):
    """The one physical receipt of a returned parcel that had no deduction."""

    __tablename__ = "ims_rto_receipts"
    __table_args__ = (UniqueConstraint("shipment_id", name="uq_ims_rto_receipts_shipment"),)

    shipment_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    order_id: Mapped[uuid.UUID] = mapped_column(nullable=False, index=True)
    awb: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    warehouse_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("warehouses.id", ondelete="RESTRICT"), nullable=False
    )
    # The stored courier RTO Delivered scan that made the receipt possible.
    rto_event_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    rto_event_source: Mapped[str] = mapped_column(String(40), nullable=False)
    courier_event_at: Mapped[datetime] = mapped_column(AwareDateTime(), nullable=False)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    confirmed_by: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    confirmed_at: Mapped[datetime] = mapped_column(AwareDateTime(), nullable=False, index=True)


class ImsRtoReceiptLine(Base, UUIDPrimaryKeyMixin):
    """One product of a receipt, in its approved counting unit."""

    __tablename__ = "ims_rto_receipt_lines"
    __table_args__ = (
        UniqueConstraint("receipt_id", "product_key", name="uq_ims_rto_receipt_lines_product"),
        CheckConstraint("expected_quantity > 0", name="ck_ims_rto_receipt_lines_expected"),
        CheckConstraint(
            "sellable_quantity >= 0 AND damaged_quantity >= 0 AND missing_quantity >= 0",
            name="ck_ims_rto_receipt_lines_non_negative",
        ),
        CheckConstraint(
            "sellable_quantity + damaged_quantity + missing_quantity = expected_quantity",
            name="ck_ims_rto_receipt_lines_sum",
        ),
    )

    receipt_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("ims_rto_receipts.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    product_key: Mapped[str] = mapped_column(String(400), nullable=False)
    ims_item_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("ims_items.id", ondelete="RESTRICT"), nullable=False
    )
    count_unit: Mapped[str] = mapped_column(String(40), nullable=False)
    expected_quantity: Mapped[int] = mapped_column(BigInteger, nullable=False)
    sellable_quantity: Mapped[int] = mapped_column(BigInteger, nullable=False)
    damaged_quantity: Mapped[int] = mapped_column(BigInteger, nullable=False)
    missing_quantity: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # [{sku, order_item_id, sold_quantity, units_per_sale, units, rule_id}]
    sku_breakdown: Mapped[list] = mapped_column(JSONType, nullable=False)


class ImsRtoReconciliation(Base, UUIDPrimaryKeyMixin):
    __tablename__ = "ims_rto_reconciliations"
    __table_args__ = (
        UniqueConstraint("receipt_id", name="uq_ims_rto_reconciliations_receipt"),
        CheckConstraint(
            f"decision IN ({', '.join(repr(d) for d in RECONCILE_DECISIONS)})",
            name="ck_ims_rto_reconciliations_decision",
        ),
        CheckConstraint("length(note) > 0", name="ck_ims_rto_reconciliations_note"),
    )

    receipt_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("ims_rto_receipts.id", ondelete="RESTRICT"), nullable=False
    )
    decision: Mapped[str] = mapped_column(String(30), nullable=False)
    note: Mapped[str] = mapped_column(Text, nullable=False)
    # [{adjustment_id, reference_no, receipt_line_id, product, type, direction, quantity}]
    adjustments: Mapped[list] = mapped_column(JSONType, nullable=False)
    decided_by: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    decided_at: Mapped[datetime] = mapped_column(AwareDateTime(), nullable=False)


@event.listens_for(Session, "before_flush")
def _rto_records_are_append_only(session: Session, flush_context, instances) -> None:  # noqa: ANN001
    guarded = (ImsRtoReceipt, ImsRtoReceiptLine, ImsRtoReconciliation)
    for obj in list(session.dirty):
        if isinstance(obj, guarded) and session.is_modified(obj):
            raise ValueError("Return receipt and reconciliation records are immutable.")
    for obj in session.deleted:
        if isinstance(obj, guarded):
            raise ValueError("Return receipt and reconciliation records cannot be deleted.")
