"""What the API and the worker each report about their own warehouse 402 stock
settings. Courier stock moves only while both report the same, enabled,
configuration (see `app.services.ims_activation_service`)."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import AwareDateTime, Base


class ImsStockActivationState(Base):
    __tablename__ = "ims_stock_activation_state"
    __table_args__ = (
        CheckConstraint("role IN ('api', 'worker')", name="ck_ims_stock_activation_role"),
    )

    role: Mapped[str] = mapped_column(String(10), primary_key=True)
    # Hash of the settings and of the stock rules version of that process.
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Since when this process has reported this same enabled configuration.
    enabled_since: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    seen_at: Mapped[datetime] = mapped_column(AwareDateTime(), nullable=False)
