"""Warehouse 402 customer-shipment stock (Shiprocket).

These tables sit beside the IMS ledger; they never hold a second stock
balance. Every quantity change still goes through `IMSService._lock_balances`
/ `_move`, which writes `ims_balances` and `ims_ledger`.

* `ImsSkuUnitRule` -- approved "one sold unit of this SKU = N IMS units of this
  product". No rule means blocked; there is no default conversion.
* `ImsShipmentStock` -- one workflow state row per shipment (AWB).
* `ImsShipmentAllocationLine` -- staff-confirmed contents of one AWB.
* `ImsShipmentMovement` -- one deduction or restoration per
  shipment + product + warehouse (append-only).
* `ImsShipmentReturnLine` -- what staff physically received back (append-only).

`shipment_id` / `order_id` / `order_item_id` are deliberately plain UUIDs, not
foreign keys: these audit rows must never block or cascade from the existing
OMS order and shipment workflows.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    event,
    func,
    text,
)
from sqlalchemy.orm import Mapped, Session, mapped_column, relationship

from app.db.base import AwareDateTime, Base, JSONType, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.ims import ImsItem

STOCK_AWAITING_TRIGGER = "awaiting_trigger"
STOCK_BLOCKED = "blocked"
STOCK_NEEDS_REVIEW = "needs_review"
STOCK_DEDUCTED = "deducted"
STOCK_AWAITING_RETURN = "awaiting_return_verification"
STOCK_RETURN_CONFIRMED = "return_confirmed"
STOCK_CANCELLED = "cancelled"
STOCK_NOT_ELIGIBLE = "not_eligible"

STOCK_STATUSES = (
    STOCK_AWAITING_TRIGGER,
    STOCK_BLOCKED,
    STOCK_NEEDS_REVIEW,
    STOCK_DEDUCTED,
    STOCK_AWAITING_RETURN,
    STOCK_RETURN_CONFIRMED,
    STOCK_CANCELLED,
    STOCK_NOT_ELIGIBLE,
)

KIND_DEDUCTION = "deduction"
KIND_RESTORATION = "restoration"
# Stock that came back from a parcel dispatched BEFORE the opening count: the
# count never held it and nothing was deducted, so there is no deduction to restore.
KIND_PRE_COUNT_RETURN = "pre_count_return"


class ImsSkuUnitRule(Base, UUIDPrimaryKeyMixin):
    """An approved conversion. Never edited: a change revokes the old rows and
    inserts new ones, so what applied to a past deduction stays visible. A SKU
    with several active rows is a kit made of several products."""

    __tablename__ = "ims_sku_unit_rules"
    __table_args__ = (
        CheckConstraint("units_per_sale > 0", name="ck_ims_sku_unit_rules_units"),
        CheckConstraint("length(sku) > 0", name="ck_ims_sku_unit_rules_sku"),
        CheckConstraint("length(count_unit) > 0", name="ck_ims_sku_unit_rules_count_unit"),
        Index(
            "uq_ims_sku_unit_rules_active",
            "sku",
            "ims_item_id",
            unique=True,
            postgresql_where=text("revoked_at IS NULL"),
            sqlite_where=text("revoked_at IS NULL"),
        ),
    )

    sku: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    ims_item_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("ims_items.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    count_unit: Mapped[str] = mapped_column(String(40), nullable=False)
    units_per_sale: Mapped[int] = mapped_column(Integer, nullable=False)
    note: Mapped[str | None] = mapped_column(String(500), nullable=True)
    approved_by: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    approved_at: Mapped[datetime] = mapped_column(AwareDateTime(), nullable=False)
    revoked_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
    )
    revoked_at: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)

    item: Mapped[ImsItem] = relationship()


class ImsShipmentStock(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Workflow state for one shipment. The row is also the per-shipment lock."""

    __tablename__ = "ims_shipment_stock"
    __table_args__ = (
        UniqueConstraint("shipment_id", name="uq_ims_shipment_stock_shipment"),
        CheckConstraint(
            f"status IN ({', '.join(repr(s) for s in STOCK_STATUSES)})",
            name="ck_ims_shipment_stock_status",
        ),
        Index("ix_ims_shipment_stock_status", "status"),
    )

    shipment_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    order_id: Mapped[uuid.UUID] = mapped_column(nullable=False, index=True)
    awb: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    status: Mapped[str] = mapped_column(
        String(40), nullable=False, default=STOCK_AWAITING_TRIGGER
    )
    reason_code: Mapped[str | None] = mapped_column(String(60), nullable=True)
    reason_detail: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    ofd_at: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    rto_delivered_at: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    contents_confirmed_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
    )
    contents_confirmed_at: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    deducted_at: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    return_confirmed_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
    )
    return_confirmed_at: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    return_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_evaluated_at: Mapped[datetime | None] = mapped_column(
        AwareDateTime(), nullable=True, index=True
    )
    # Stock-relevant scans seen by the last evaluation. The retry sweep looks
    # again when the stored scans differ (no timestamp race).
    scan_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    # Set when staff dealt with this parcel's stock by hand: automation never
    # touches it afterwards, even if a late scan arrives.
    manual_handled_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
    )
    manual_handled_at: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    manual_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The IMS warehouse that supplied this parcel, chosen by staff when they
    # confirm its contents. Empty means the earlier behaviour (warehouse 402).
    source_warehouse_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("warehouses.id", ondelete="RESTRICT"), nullable=True, index=True
    )


class ImsShipmentAllocationLine(Base, UUIDPrimaryKeyMixin):
    """`quantity` is in SOLD units of the order line (not IMS units)."""

    __tablename__ = "ims_shipment_allocation_lines"
    __table_args__ = (
        UniqueConstraint(
            "shipment_id", "order_item_id", name="uq_ims_shipment_allocation_shipment_item"
        ),
        CheckConstraint("quantity > 0", name="ck_ims_shipment_allocation_qty"),
    )

    shipment_id: Mapped[uuid.UUID] = mapped_column(nullable=False, index=True)
    order_id: Mapped[uuid.UUID] = mapped_column(nullable=False, index=True)
    order_item_id: Mapped[uuid.UUID] = mapped_column(nullable=False, index=True)
    sku: Mapped[str] = mapped_column(String(120), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        AwareDateTime(), server_default=func.now(), nullable=False
    )


class ImsShipmentMovement(Base, UUIDPrimaryKeyMixin):
    """One product's deduction or restoration for one shipment. `quantity` is
    in IMS units and always positive; `movement_kind` gives the direction. The
    matching signed `ims_ledger` row(s) point back here."""

    __tablename__ = "ims_shipment_movements"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_ims_shipment_movements_key"),
        UniqueConstraint(
            "shipment_id",
            "product_key",
            "warehouse_id",
            "movement_kind",
            name="uq_ims_shipment_movements_once",
        ),
        CheckConstraint("quantity > 0", name="ck_ims_shipment_movements_qty"),
        CheckConstraint(
            f"movement_kind IN ('{KIND_DEDUCTION}', '{KIND_RESTORATION}', "
            f"'{KIND_PRE_COUNT_RETURN}')",
            name="ck_ims_shipment_movements_kind",
        ),
        CheckConstraint(
            f"(movement_kind = '{KIND_RESTORATION}') = (original_movement_id IS NOT NULL)",
            name="ck_ims_shipment_movements_original",
        ),
    )

    idempotency_key: Mapped[str] = mapped_column(String(500), nullable=False)
    movement_kind: Mapped[str] = mapped_column(String(20), nullable=False)
    shipment_id: Mapped[uuid.UUID] = mapped_column(nullable=False, index=True)
    order_id: Mapped[uuid.UUID] = mapped_column(nullable=False, index=True)
    awb: Mapped[str | None] = mapped_column(String(64), nullable=True)
    warehouse_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("warehouses.id", ondelete="RESTRICT"), nullable=False
    )
    product_key: Mapped[str] = mapped_column(String(400), nullable=False)
    ims_item_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("ims_items.id", ondelete="RESTRICT"), nullable=False
    )
    quantity: Mapped[int] = mapped_column(BigInteger, nullable=False)
    count_unit: Mapped[str] = mapped_column(String(40), nullable=False)
    # [{sku, order_item_id, sold_quantity, units_per_sale, units, rule_id}]
    sku_breakdown: Mapped[list] = mapped_column(JSONType, nullable=False)
    original_movement_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("ims_shipment_movements.id", ondelete="RESTRICT"), nullable=True
    )
    trigger_event_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    courier_event_at: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        AwareDateTime(), server_default=func.now(), nullable=False
    )

    item: Mapped[ImsItem] = relationship()


class ImsShipmentReturnLine(Base, UUIDPrimaryKeyMixin):
    """What warehouse staff received against one deduction. Only `sellable`
    goes back into stock. Unique per deduction: one final confirmation."""

    __tablename__ = "ims_shipment_return_lines"
    __table_args__ = (
        UniqueConstraint("deduction_movement_id", name="uq_ims_shipment_return_deduction"),
        CheckConstraint(
            "sellable_quantity >= 0 AND damaged_quantity >= 0 AND not_received_quantity >= 0",
            name="ck_ims_shipment_return_non_negative",
        ),
    )

    shipment_id: Mapped[uuid.UUID] = mapped_column(nullable=False, index=True)
    deduction_movement_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("ims_shipment_movements.id", ondelete="RESTRICT"), nullable=False
    )
    sellable_quantity: Mapped[int] = mapped_column(BigInteger, nullable=False)
    damaged_quantity: Mapped[int] = mapped_column(BigInteger, nullable=False)
    not_received_quantity: Mapped[int] = mapped_column(BigInteger, nullable=False)
    confirmed_by: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    confirmed_at: Mapped[datetime] = mapped_column(AwareDateTime(), nullable=False)


@event.listens_for(Session, "before_flush")
def _shipment_movements_are_append_only(session: Session, flush_context, instances) -> None:  # noqa: ANN001
    guarded = (ImsShipmentMovement, ImsShipmentReturnLine)
    for obj in list(session.dirty):
        if isinstance(obj, guarded) and session.is_modified(obj):
            raise ValueError("Shipment stock movement records are immutable.")
    for obj in session.deleted:
        if isinstance(obj, guarded):
            raise ValueError("Shipment stock movement records cannot be deleted.")
