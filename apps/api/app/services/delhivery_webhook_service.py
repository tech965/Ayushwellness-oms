"""Matches a stored Delhivery scan to an OMS shipment and applies it.

Matching, in order, and nothing else (never name, phone or address):
  1. `AWB` -> `Shipment.awb`;
  2. `ReferenceNo` -> `Order.order_number`, only when that order has exactly
     one shipment and the shipment is safe to attach to (see `_safe_for_reference`).
A shipment is NEVER created here.

A shipment owned by the Shiprocket or NimbusPost integrations is not touched,
even when its AWB matches: those integrations own that parcel's state, and two
courier feeds with different vocabularies must not both write it.

Applying a scan goes through `apply_delhivery_tracking_event`, which never
touches stock.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.delhivery.normalizer import (
    WEBHOOK_SOURCE,
    extract_webhook_identifiers,
    normalize_webhook,
)
from app.integrations.delhivery.tracking import apply_delhivery_tracking_event
from app.models.mixins import SourceSystem
from app.models.shipment import Shipment
from app.repositories.order import OrderRepository
from app.repositories.shipment import ShipmentRepository
from app.services.rto_service import RTOService
from app.services.shipment_service import ShipmentService

_OTHER_COURIER_SOURCES = (SourceSystem.SHIPROCKET, SourceSystem.NIMBUSPOST)


@dataclass(frozen=True)
class DelhiveryMatchResult:
    matched: bool
    match_strategy: str
    shipment_id: uuid.UUID | None = None
    created_event: bool = False


def owned_by_other_courier(shipment: Shipment) -> bool:
    return bool(shipment.shiprocket_shipment_id) or shipment.source_system in _OTHER_COURIER_SOURCES


class DelhiveryWebhookService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.shipments = ShipmentRepository(session)
        self.orders = OrderRepository(session)
        self.shipment_service = ShipmentService(session)
        self.rto_service = RTOService(session)

    async def find_shipment(self, ids: dict[str, str | None]) -> tuple[Shipment | None, str]:
        awb = ids["awb"]
        if awb:
            shipment = await self.shipments.get_by_awb(awb)
            if shipment is not None:
                if owned_by_other_courier(shipment):
                    return None, "owned_by_other_courier_integration"
                return shipment, "awb"

        reference_no = ids["reference_no"]
        if reference_no:
            order = await self.orders.get_by_order_number(reference_no)
            if order is not None:
                existing = await self.shipments.list_for_order(order.id)
                if not existing:
                    return None, "order_has_no_shipment"
                if len(existing) > 1:
                    return None, "ambiguous_multiple_shipments_for_order"
                only = existing[0]
                if not self._safe_for_reference(only):
                    return None, "reference_no_conflicting_shipment"
                return only, "reference_no"
        return None, "unmatched"

    @staticmethod
    def _safe_for_reference(shipment: Shipment) -> bool:
        """The one shipment of the order may take a Delhivery scan by reference
        only if it has no AWB yet and no other courier integration owns it."""
        return shipment.awb is None and not owned_by_other_courier(shipment)

    async def apply(
        self, payload: dict[str, Any], *, source: str = WEBHOOK_SOURCE
    ) -> DelhiveryMatchResult:
        normalized = normalize_webhook(payload)
        if normalized is None:
            return DelhiveryMatchResult(matched=False, match_strategy="unusable_payload")

        ids = extract_webhook_identifiers(payload)
        shipment, strategy = await self.find_shipment(ids)
        if shipment is None:
            return DelhiveryMatchResult(matched=False, match_strategy=strategy)

        shipment_id = shipment.id
        if strategy == "reference_no" and ids["awb"]:
            # Only reachable for a shipment with no AWB: record the courier's.
            await self.shipment_service.update_shipment(shipment_id, actor=None, awb=ids["awb"])
            shipment = await self.shipments.get_by_id(shipment_id)

        created = await apply_delhivery_tracking_event(
            self.session,
            shipment,
            normalized,
            shipment_service=self.shipment_service,
            rto_service=self.rto_service,
            source=source,
        )
        return DelhiveryMatchResult(
            matched=True, match_strategy=strategy, shipment_id=shipment_id, created_event=created
        )
