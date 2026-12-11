"""Request schemas for Direct Distributor Dispatch (history only)."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, Field


class DispatchLineIn(BaseModel):
    # The product picked in the IMS product selector; its name and SKU are
    # snapshotted from the IMS record on the server.
    item_id: uuid.UUID
    quantity: int = Field(gt=0, le=10**12)
    # Not asked for on the form: finished goods are counted in units.
    unit: str | None = Field(default=None, max_length=30)


class DispatchCreate(BaseModel):
    idempotency_key: str = Field(min_length=8, max_length=100)
    dispatched_at: datetime
    source_warehouse_id: uuid.UUID
    distributor_name: str = Field(min_length=1, max_length=255)
    document_no: str | None = Field(default=None, max_length=120)
    notes: str | None = Field(default=None, max_length=5000)
    lines: list[DispatchLineIn] = Field(min_length=1, max_length=200)
