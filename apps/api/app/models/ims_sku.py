"""The IMS SKU registry: which SKUs the IMS works with.

`synced` rows come from the OMS product catalogue; `manual` rows were typed in.
Deactivating a SKU only stops NEW stock being recorded for it and removes it
from active reports: the stock ledger and every order stay exactly as they were.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import AwareDateTime, Base, TimestampMixin, UUIDPrimaryKeyMixin

SOURCE_SYNCED = "synced"
SOURCE_MANUAL = "manual"


class ImsSku(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "ims_skus"
    __table_args__ = (
        CheckConstraint("source IN ('synced', 'manual')", name="ck_ims_skus_source"),
        CheckConstraint("length(sku) > 0", name="ck_ims_skus_sku"),
        UniqueConstraint("sku_key", name="uq_ims_skus_sku_key"),
    )

    sku: Mapped[str] = mapped_column(String(120), nullable=False)
    # Lower-case form of `sku`: two codes differing only in case are one SKU.
    sku_key: Mapped[str] = mapped_column(String(120), nullable=False)
    name: Mapped[str] = mapped_column(String(500), nullable=False)
    category: Mapped[str | None] = mapped_column(String(255), nullable=True)
    source: Mapped[str] = mapped_column(String(10), nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    catalog_product_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    catalog_variant_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    last_synced_at: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    status_changed_at: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    status_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    updated_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
