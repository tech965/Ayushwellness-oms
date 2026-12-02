"""Delhivery parcels for the Delivered & RTO Report. STRICTLY READ ONLY.

A separate, additive section (`report["delhivery"]`). It never feeds the
report's delivered / RTO / net quantities, the Shiprocket parcel counts, the
reconciliation, or any other existing figure.

Why separate: those figures are built on warehouse 402 deductions and staff RTO
receipts, and Delhivery tracking deliberately moves no stock (see
`app.integrations.delhivery.tracking`). A Delhivery parcel therefore has no
verified contents and no stock effect, so it is reported here as what the
courier says happened, by day, and nothing more.

Counting rules (the same as the main report):
  * a parcel is counted once per event kind, on the day of its FIRST scan of
    that kind ever — repeats and later duplicates never count;
  * days are IST;
  * Out for Delivery is not delivery.
Events are read from `shipment_events` written by the Delhivery webhook and
poll; their status is mapped with Delhivery's own table (`StatusType` +
`Status`), never Shiprocket's words.
"""

from __future__ import annotations

import uuid
from collections import Counter, defaultdict
from datetime import date, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.delhivery.normalizer import (
    SYNC_SOURCE,
    WEBHOOK_SOURCE,
    normalize_status,
)
from app.models.enums import ShipmentStatus
from app.models.shipment import ShipmentEvent
from app.services.ims_delivery_sources import chunks, ist_wall
from app.services.ims_service import day_range_utc

DELHIVERY_EVENT_SOURCES = (WEBHOOK_SOURCE, SYNC_SOURCE)
# Cheap pre-filter on the stored StatusType: only these can be a delivery/return.
_RELEVANT_TYPES = ("DL", "RT")
_KINDS = {
    ShipmentStatus.DELIVERED: "delivered",
    ShipmentStatus.RTO_INITIATED: "rto_initiated",
    ShipmentStatus.RTO_DELIVERED: "rto_delivered",
}
NOTE = (
    "Delhivery parcels as the courier reports them, by IST day of the first scan. Not part of "
    "the delivered, RTO received or net quantities above: Delhivery tracking does not move "
    "warehouse 402 stock, so these parcels have no verified contents."
)


def scan_status(event: ShipmentEvent) -> ShipmentStatus | None:
    raw = event.raw_payload if isinstance(event.raw_payload, dict) else {}
    return normalize_status(event.status or "", str(raw.get("StatusType") or ""))


class DelhiveryDeliveryReport:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def _candidates(self, date_from: date, date_to: date) -> set[uuid.UUID]:
        start, end = day_range_utc(date_from, date_to)
        margin = timedelta(days=2)  # wider than any time-zone offset
        rows = await self.session.execute(
            select(ShipmentEvent.shipment_id)
            .where(
                ShipmentEvent.source.in_(DELHIVERY_EVENT_SOURCES),
                ShipmentEvent.raw_payload["StatusType"].as_string().in_(_RELEVANT_TYPES),
                ShipmentEvent.event_timestamp >= start - margin,
                ShipmentEvent.event_timestamp < end + margin,
            )
            .distinct()
        )
        return set(rows.scalars())

    async def build(self, date_from: date, date_to: date) -> dict[str, Any]:
        # shipment -> kind -> earliest scan day (IST). First scan EVER, so every
        # scan of the candidate shipment is read, not just those in the range.
        first: dict[uuid.UUID, dict[str, tuple[Any, date]]] = defaultdict(dict)
        for chunk in chunks(await self._candidates(date_from, date_to)):
            rows = await self.session.execute(
                select(ShipmentEvent).where(
                    ShipmentEvent.shipment_id.in_(chunk),
                    ShipmentEvent.source.in_(DELHIVERY_EVENT_SOURCES),
                )
            )
            for event in rows.scalars():
                kind = _KINDS.get(scan_status(event))
                if kind is None:
                    continue
                best = first[event.shipment_id].get(kind)
                if best is None or event.event_timestamp < best[0]:
                    first[event.shipment_id][kind] = (
                        event.event_timestamp,
                        ist_wall(event.event_timestamp).date(),
                    )

        daily: dict[date, Counter] = defaultdict(Counter)
        totals: Counter = Counter()
        for kinds in first.values():
            for kind, (_, day) in kinds.items():
                if date_from <= day <= date_to:
                    daily[day][kind] += 1
                    totals[kind] += 1

        return {
            "note": NOTE,
            "contents_verified": False,
            "parcels": {
                "delivered": totals["delivered"],
                "rto_initiated": totals["rto_initiated"],
                "rto_delivered": totals["rto_delivered"],
            },
            "daily": [
                {
                    "date": day.isoformat(),
                    "delivered": values["delivered"],
                    "rto_initiated": values["rto_initiated"],
                    "rto_delivered": values["rto_delivered"],
                }
                for day, values in sorted(daily.items())
            ],
        }
