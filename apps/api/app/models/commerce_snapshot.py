"""Read-only copy of sales-channel order and product facts, for reporting.

Filled only by `app.integrations.shopify.report_fetch` using Shopify queries.
It is a REPORTING CACHE: nothing here changes an OMS order, a Shopify order or
any stock. No customer name, email, phone, address or price is requested or
stored. All times are stored in UTC.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Index, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import AwareDateTime, Base, JSONType, UUIDPrimaryKeyMixin


class CommerceOrderSnapshot(Base, UUIDPrimaryKeyMixin):
    __tablename__ = "commerce_order_snapshots"
    __table_args__ = (
        UniqueConstraint("provider", "order_number", name="uq_commerce_order_snapshot"),
        # The monthly order cohort report filters on the order's creation time.
        Index(
            "ix_commerce_order_snapshots_provider_created", "provider", "order_created_at"
        ),
    )

    provider: Mapped[str] = mapped_column(String(20), nullable=False)
    external_order_id: Mapped[str] = mapped_column(String(64), nullable=False)
    # The order name without its leading "#", as couriers hold it.
    order_number: Mapped[str] = mapped_column(String(64), nullable=False)
    order_created_at: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    # [{line_id, sku, variant_id, product_id, quantity, title, variant_title}]
    lines: Mapped[list] = mapped_column(JSONType, nullable=False)
    # [{status, display_status, tracking: [awb], lines: [{line_id, quantity}]}]
    fulfillments: Mapped[list] = mapped_column(JSONType, nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(AwareDateTime(), nullable=False)


class CommerceVariantSnapshot(Base, UUIDPrimaryKeyMixin):
    __tablename__ = "commerce_variant_snapshots"
    __table_args__ = (
        UniqueConstraint("provider", "variant_id", name="uq_commerce_variant_snapshot"),
        Index("ix_commerce_variant_sku", "sku"),
    )

    provider: Mapped[str] = mapped_column(String(20), nullable=False)
    variant_id: Mapped[str] = mapped_column(String(64), nullable=False)
    product_id: Mapped[str] = mapped_column(String(64), nullable=False)
    sku: Mapped[str | None] = mapped_column(String(120), nullable=True)
    variant_title: Mapped[str | None] = mapped_column(String(300), nullable=True)
    product_title: Mapped[str] = mapped_column(String(500), nullable=False)
    product_type: Mapped[str | None] = mapped_column(String(255), nullable=True)
    product_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(AwareDateTime(), nullable=False)
