"""Read-only copy of courier shipment facts, for reporting.

Filled only by `app.integrations.shiprocket.report_fetch` from Shiprocket's
GET endpoints. It is a REPORTING CACHE: nothing here moves stock, changes an
order or shipment, or creates tracking events. No customer name, phone, email
or address is stored. All times are stored in UTC.
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import Boolean, Date, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import AwareDateTime, Base, JSONType, UUIDPrimaryKeyMixin


class CourierShipmentSnapshot(Base, UUIDPrimaryKeyMixin):
    """One courier shipment as the courier reported it at `fetched_at`."""

    __tablename__ = "courier_shipment_snapshots"
    __table_args__ = (
        UniqueConstraint(
            "provider", "external_shipment_id", name="uq_courier_snapshot_shipment"
        ),
        Index("ix_courier_snapshot_awb", "awb"),
        Index("ix_courier_snapshot_created", "order_created_at"),
        Index("ix_courier_snapshot_delivered", "delivered_at"),
        Index("ix_courier_snapshot_tracking_delivered", "tracking_delivered_at"),
        Index("ix_courier_snapshot_rto_delivered", "rto_delivered_at"),
        Index("ix_courier_snapshot_tracking_rto", "tracking_rto_delivered_at"),
        Index("ix_courier_snapshot_rto_initiated", "rto_initiated_at"),
    )

    provider: Mapped[str] = mapped_column(String(20), nullable=False)
    external_shipment_id: Mapped[str] = mapped_column(String(64), nullable=False)
    external_order_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # The sales channel's order number, as the courier holds it.
    channel_order_id: Mapped[str | None] = mapped_column(String(120), nullable=True)
    awb: Mapped[str | None] = mapped_column(String(64), nullable=True)
    order_status: Mapped[str] = mapped_column(String(60), nullable=False)
    shipments_in_order: Mapped[int] = mapped_column(Integer, nullable=False)
    is_return: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # [{sku, name, quantity}] -- the ORDER's lines, as the courier holds them.
    lines: Mapped[list] = mapped_column(JSONType, nullable=False)
    order_created_at: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    # Dates from the courier's order list.
    delivered_at: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    rto_initiated_at: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    rto_delivered_at: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    # First matching scan in the courier's tracking history (preferred).
    tracking_delivered_at: Mapped[datetime | None] = mapped_column(
        AwareDateTime(), nullable=True
    )
    tracking_rto_delivered_at: Mapped[datetime | None] = mapped_column(
        AwareDateTime(), nullable=True
    )
    tracking_checked_at: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(AwareDateTime(), nullable=False)


class CourierFetchRun(Base, UUIDPrimaryKeyMixin):
    """What one fetch covered, so a report can say whether a range is complete."""

    __tablename__ = "courier_fetch_runs"

    provider: Mapped[str] = mapped_column(String(20), nullable=False)
    # Order-creation dates asked for (courier's calendar, IST).
    created_from: Mapped[date] = mapped_column(Date, nullable=False)
    created_to: Mapped[date] = mapped_column(Date, nullable=False)
    started_at: Mapped[datetime] = mapped_column(AwareDateTime(), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    pages: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_pages: Mapped[int | None] = mapped_column(Integer, nullable=True)
    orders_reported: Mapped[int | None] = mapped_column(Integer, nullable=True)
    orders_read: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    shipments_saved: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    complete: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    stopped_reason: Mapped[str | None] = mapped_column(String(300), nullable=True)
