"""Historical Shiprocket tracking import: events and missing dates ONLY.

Unlike `apply_tracking_event` (live tracking), this NEVER:
  * deducts or adds stock (no `apply_dispatch`, no reservations, no IMS hook),
  * creates or changes RTO records,
  * changes `current_status`, AWB, courier, order data or existing dates.

It only:
  * appends `ShipmentEvent` rows that are not already stored (same duplicate
    rule as live tracking: courier event id, else status + time), and
  * fills `pickup_date`, `actual_delivery_date` and `expected_delivery_date`
    when they are still empty.

Re-running it changes nothing further (idempotent). Events it stores are
marked `source="shiprocket_history"`, which the warehouse 402 stock automation
does NOT count, so imported history can never move stock later either.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import IntegrationError
from app.core.logging import get_logger
from app.integrations.shiprocket.normalizer import TRACKING_NORMALIZER, extract_tracking_events
from app.models.enums import ShipmentStatus
from app.models.shipment import Shipment, ShipmentEvent
from app.repositories.shipment import ShipmentEventRepository

logger = get_logger(__name__)

HISTORY_SOURCE = "shiprocket_history"
_LEFT_WAREHOUSE = frozenset(
    {
        ShipmentStatus.PICKED_UP,
        ShipmentStatus.IN_TRANSIT,
        ShipmentStatus.OUT_FOR_DELIVERY,
        ShipmentStatus.DELIVERED,
    }
)
_STOP_ERROR_TYPES = frozenset({"authentication_error", "authorization_error"})


@dataclass
class ImportResult:
    shipments_checked: int = 0
    events_added: int = 0
    dates_filled: int = 0
    failed: list[dict[str, str]] = field(default_factory=list)
    last_shipment_id: str | None = None
    stopped_reason: str | None = None


def _as_aware(value: datetime) -> datetime:
    from datetime import UTC

    return value if value.tzinfo else value.replace(tzinfo=UTC)


async def candidates(
    session: AsyncSession, *, after: uuid.UUID | None, limit: int
) -> list[tuple[uuid.UUID, str]]:
    """Shipments with an AWB, in id order after `after` (to resume)."""
    stmt = select(Shipment.id, Shipment.awb).where(Shipment.awb.is_not(None))
    if after is not None:
        stmt = stmt.where(Shipment.id > after)
    return [(r[0], r[1]) for r in (await session.execute(stmt.order_by(Shipment.id).limit(limit)))]


async def import_shipment_history(
    session: AsyncSession, shipment_id: uuid.UUID, raw_response: dict[str, Any]
) -> tuple[int, int]:
    """Store one shipment's history. Returns (events added, dates filled).
    One transaction: all of it is stored, or none."""
    events_repo = ShipmentEventRepository(session)
    shipment = (
        await session.execute(select(Shipment).where(Shipment.id == shipment_id).with_for_update())
    ).scalar_one()
    added = 0
    pickups: list[datetime] = []
    left: list[datetime] = []
    delivered: list[datetime] = []
    expected: list[datetime] = []
    try:
        for raw in extract_tracking_events(raw_response):
            normalized = TRACKING_NORMALIZER.normalize_event(raw)
            when = normalized["event_timestamp"]
            if when is None:
                continue  # never invent a time for history
            duplicate = await events_repo.find_duplicate(
                shipment_id=shipment_id,
                external_event_id=normalized["external_event_id"],
                status=normalized["status"],
                event_timestamp=when,
            )
            if duplicate is None:
                session.add(
                    ShipmentEvent(
                        shipment_id=shipment_id,
                        external_event_id=normalized["external_event_id"],
                        status=normalized["status"],
                        location=normalized["location"],
                        event_timestamp=when,
                        description=normalized["description"],
                        courier_name=normalized["courier_name"],
                        source=HISTORY_SOURCE,
                        raw_payload=normalized["raw_payload"],
                    )
                )
                await session.flush()
                added += 1
            mapped = normalized["mapped_status"]
            aware = _as_aware(when)
            if mapped == ShipmentStatus.PICKED_UP:
                pickups.append(aware)
            if mapped in _LEFT_WAREHOUSE:
                left.append(aware)
            if mapped == ShipmentStatus.DELIVERED:
                delivered.append(aware)
            if normalized.get("expected_delivery_date"):
                expected.append(_as_aware(normalized["expected_delivery_date"]))

        filled = 0
        # Only empty dates are filled; nothing already stored is moved.
        if shipment.pickup_date is None and (pickups or left):
            shipment.pickup_date = min(pickups or left)
            filled += 1
        if shipment.actual_delivery_date is None and delivered:
            shipment.actual_delivery_date = min(delivered)
            filled += 1
        if shipment.expected_delivery_date is None and expected:
            shipment.expected_delivery_date = max(expected)
            filled += 1
        await session.commit()
        return added, filled
    except Exception:
        await session.rollback()
        raise


async def run_import(
    session_factory: Any,
    adapter: Any,
    *,
    after: uuid.UUID | None = None,
    limit: int = 100,
    pause_seconds: float = 0.5,
    time_budget_seconds: float = 420,
) -> ImportResult:
    """Import up to `limit` shipments, one at a time, each in its own session
    and transaction. Stops on login/permission errors or the time budget, and
    reports `last_shipment_id` so the next run can resume after it."""
    result = ImportResult()
    started = time.monotonic()
    async with session_factory() as session:
        targets = await candidates(session, after=after, limit=limit)
    for index, (shipment_id, awb) in enumerate(targets):
        if time.monotonic() - started > time_budget_seconds:
            result.stopped_reason = "time_budget"
            break
        if index and pause_seconds > 0:
            await asyncio.sleep(pause_seconds)
        try:
            raw = await adapter.get_tracking(awb)
            async with session_factory() as session:
                added, filled = await import_shipment_history(session, shipment_id, raw)
            result.events_added += added
            result.dates_filled += filled
        except IntegrationError as exc:
            error_type = exc.details.get("error_type", "integration_error")
            if error_type in _STOP_ERROR_TYPES:
                result.stopped_reason = f"{error_type}: {exc.message}"
                break
            result.failed.append({"shipment_id": str(shipment_id), "error": exc.message})
        except Exception as exc:  # noqa: BLE001 - one bad shipment must not stop the import
            logger.exception("shiprocket_history_import_failed", shipment_id=str(shipment_id))
            result.failed.append({"shipment_id": str(shipment_id), "error": type(exc).__name__})
        result.shipments_checked += 1
        result.last_shipment_id = str(shipment_id)
    return result
