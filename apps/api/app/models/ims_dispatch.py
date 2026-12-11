"""Direct Distributor Dispatch: goods sent straight to a distributor from a
warehouse.

Saving a dispatch deducts its quantities from the source warehouse through the
stock ledger (`outward` movements carrying the dispatch `reference_no`); these
tables hold the business record. They are not a transfer and have no link to
shipments or any courier table. `stock_deducted` is false only for records saved
before dispatches deducted stock (they were history only and are never
back-filled).

Each line points at the IMS product that was picked (`item_id`) and also keeps a
snapshot of its name, SKU and the unit, so a later rename never rewrites an old
dispatch. The optional invoice/challan file lives in its own table so listing
dispatches never loads file contents.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import AwareDateTime, Base, TimestampMixin, UUIDPrimaryKeyMixin


class ImsDistributorDispatch(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "ims_distributor_dispatches"
    __table_args__ = (
        CheckConstraint("length(distributor_name) > 0", name="ck_ims_dd_distributor"),
        Index("ix_ims_dd_dispatched_at", "dispatched_at"),
        Index("ix_ims_dd_distributor_key", "distributor_key"),
    )

    reference_no: Mapped[str] = mapped_column(String(40), unique=True, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    dispatched_at: Mapped[datetime] = mapped_column(AwareDateTime(), nullable=False)
    source_warehouse_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("warehouses.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    # Stored details, not a foreign key: there is no distributor master table,
    # and the name must read the same years later.
    distributor_name: Mapped[str] = mapped_column(String(255), nullable=False)
    # Lower-case form of the name, for exact filtering and the suggestions list.
    distributor_key: Mapped[str] = mapped_column(String(255), nullable=False)
    # Invoice / challan / other reference number (optional).
    document_no: Mapped[str | None] = mapped_column(String(120), nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    stock_deducted: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )

    lines: Mapped[list[ImsDistributorDispatchLine]] = relationship(
        back_populates="dispatch",
        order_by="ImsDistributorDispatchLine.line_no",
        cascade="all, delete-orphan",
    )


class ImsDistributorDispatchLine(Base, UUIDPrimaryKeyMixin):
    __tablename__ = "ims_distributor_dispatch_lines"
    __table_args__ = (
        CheckConstraint("quantity > 0", name="ck_ims_ddl_qty"),
        CheckConstraint("length(product_name) > 0", name="ck_ims_ddl_product"),
        CheckConstraint("length(unit) > 0", name="ck_ims_ddl_unit"),
    )

    dispatch_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("ims_distributor_dispatches.id", ondelete="CASCADE"), nullable=False, index=True
    )
    line_no: Mapped[int] = mapped_column(Integer, nullable=False)
    # The product picked (identity only -- no stock is read or written).
    item_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("ims_items.id", ondelete="SET NULL"), nullable=True, index=True
    )
    # Snapshots, as recorded.
    product_name: Mapped[str] = mapped_column(String(500), nullable=False)
    sku: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)
    unit: Mapped[str] = mapped_column(String(30), nullable=False)
    quantity: Mapped[int] = mapped_column(BigInteger, nullable=False)

    dispatch: Mapped[ImsDistributorDispatch] = relationship(back_populates="lines")


class ImsDistributorDispatchInvoice(Base, UUIDPrimaryKeyMixin):
    """The uploaded invoice / challan file of one dispatch (at most one)."""

    __tablename__ = "ims_distributor_dispatch_invoices"
    __table_args__ = (CheckConstraint("size_bytes > 0", name="ck_ims_ddi_size"),)

    dispatch_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("ims_distributor_dispatches.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    content_type: Mapped[str] = mapped_column(String(100), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    content: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    uploaded_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    uploaded_at: Mapped[datetime] = mapped_column(
        AwareDateTime(), server_default=func.now(), nullable=False
    )
