"""Separate return-leg AWBs a courier declared for a shipment.

Kept apart from the OMS box RTO record, which is not created in tracking-only
operation. Rows come only from the courier's own `rto_awb` field. Two shipments
claiming one return AWB are both kept, so the lookup sees the conflict and
matches neither."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import ForeignKey, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import AwareDateTime, Base, UUIDPrimaryKeyMixin


class ShipmentReturnAwb(Base, UUIDPrimaryKeyMixin):
    __tablename__ = "shipment_return_awbs"
    __table_args__ = (
        UniqueConstraint("shipment_id", "return_awb", name="uq_shipment_return_awbs_pair"),
    )

    shipment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("shipments.id", ondelete="CASCADE"), nullable=False, index=True
    )
    return_awb: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    # Where the courier said so: webhook delivery or API sync.
    source: Mapped[str] = mapped_column(String(50), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        AwareDateTime(), server_default=func.now(), nullable=False
    )
