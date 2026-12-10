"""Request bodies for warehouse 402 shipment stock. Quantities are strict
integers: a missing or fractional value is rejected, never defaulted."""

from __future__ import annotations

import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ContentLine(_Strict):
    order_item_id: uuid.UUID
    quantity: int = Field(strict=True, gt=0, le=1_000_000)


class ConfirmContentsRequest(_Strict):
    lines: list[ContentLine] = Field(min_length=1, max_length=200)
    # The staff member states these quantities are what is in this AWB.
    parcel_checked: bool
    # The IMS warehouse that supplied this parcel. Omitted: unchanged (an
    # unrecorded parcel keeps using warehouse 402).
    warehouse_id: uuid.UUID | None = None


class ReturnLine(_Strict):
    movement_id: uuid.UUID
    sellable_quantity: int = Field(strict=True, ge=0, le=1_000_000_000)
    damaged_quantity: int = Field(strict=True, ge=0, le=1_000_000_000)


class ConfirmReturnRequest(_Strict):
    lines: list[ReturnLine] = Field(min_length=1, max_length=200)
    # The staff member states they counted what physically arrived.
    physically_received: bool
    # The warehouse that physically received the parcel. Omitted: the warehouse
    # that supplied it (never assumed to be 402).
    warehouse_id: uuid.UUID | None = None
    notes: str | None = Field(default=None, max_length=2000)


class ManualHandlingRequest(_Strict):
    note: str = Field(min_length=3, max_length=2000)


class RtoReceiptLine(_Strict):
    product_key: str = Field(min_length=1, max_length=400)
    # What the screen showed: refused if the parcel's contents changed since.
    expected_quantity: int = Field(strict=True, gt=0, le=1_000_000_000)
    sellable_quantity: int = Field(strict=True, ge=0, le=1_000_000_000)
    damaged_quantity: int = Field(strict=True, ge=0, le=1_000_000_000)


class RtoReceiptRequest(_Strict):
    lines: list[RtoReceiptLine] = Field(min_length=1, max_length=200)
    # The staff member states they counted what physically arrived.
    physically_received: bool
    notes: str | None = Field(default=None, max_length=2000)


class RtoReconcileRequest(_Strict):
    # No default: the person deciding must choose.
    decision: Literal["still_in_stock", "already_removed", "handled_elsewhere"]
    note: str = Field(min_length=3, max_length=2000)
    confirmed: bool


class SkuComponent(_Strict):
    ims_item_id: uuid.UUID
    units_per_sale: int = Field(strict=True, ge=1, le=10_000)
    count_unit: str = Field(min_length=1, max_length=40)


class ApproveSkuRuleRequest(_Strict):
    sku: str = Field(min_length=1, max_length=120)
    components: list[SkuComponent] = Field(min_length=1, max_length=20)
    note: str | None = Field(default=None, max_length=500)


class ApplyVerifiedTableRequest(_Strict):
    confirmed: bool = False


class RevokeSkuRuleRequest(_Strict):
    sku: str = Field(min_length=1, max_length=120)


class LinkAwbRequest(_Strict):
    order_number: str = Field(min_length=1, max_length=100)
    # Exactly one of these: staff always say which parcel it is.
    shipment_id: uuid.UUID | None = None
    new_parcel: bool = False
    confirmed: bool = False


class ReasonRequest(_Strict):
    reason: str = Field(min_length=3, max_length=500)
