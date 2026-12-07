"""NimbusPost shipment and tracking import (Partner API v2). READ ONLY towards
NimbusPost: only `GET /v2/orders` and `GET /v2/tracking/{awb}` are called.

What it writes (and nothing else):

* a `Shipment` for a NimbusPost AWB that matches an OMS order and has none yet,
* `ShipmentEvent` rows for scans not already stored (`source="nimbuspost_sync"`),
* that shipment's status, milestone dates, location and courier.

Unlike `apply_tracking_event` (live tracking), it NEVER moves stock, creates or
changes RTO records, runs the warehouse 402 automation or touches orders.

Never overwritten: Shiprocket shipments, a stored AWB, milestone dates already
set, or a final status (delivered, RTO delivered, cancelled).

Matching, in order, never by name, phone or address:

1. AWB;
2. NimbusPost `order_id` of a shipment imported earlier;
3. OMS order number. When the two numbers differ only by a leading "#", the
   items' SKUs and quantities must also be identical. An order that already has
   another shipment that is not cancelled is left for a person to check.

Idempotent: a shipment is read again only when NimbusPost's order status or
update time changed, and a scan is stored once whether it arrived by webhook or
by this import.
"""

from __future__ import annotations

import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import IntegrationError
from app.core.logging import get_logger
from app.integrations.nimbuspost.client import NimbusPostClient
from app.integrations.nimbuspost.errors import NimbusPostApiError
from app.integrations.nimbuspost.normalizer import (
    NIMBUSPOST_SYNC_SOURCE,
    normalize_api_scan,
    parse_api_datetime,
)
from app.models.enums import ShipmentStatus, SyncType
from app.models.integration import Integration, SyncJob
from app.models.mixins import SourceSystem
from app.models.order import Order, OrderItem
from app.models.shipment import Shipment, ShipmentEvent
from app.repositories.courier import CourierRepository
from app.services import return_awb_service

logger = get_logger(__name__)

ENTITY_TYPE = "shipments"
PAGE_SIZE = 100  # the API allows up to 500
TIME_BUDGET_SECONDS = 480  # inside the worker's 600s soft limit
_STATE_KEY = "nimbuspost_sync_state"
_PAYLOAD_KEY = "nimbuspost"

_FINAL = frozenset(
    {ShipmentStatus.DELIVERED, ShipmentStatus.RTO_DELIVERED, ShipmentStatus.CANCELLED}
)
_LEFT_WAREHOUSE = frozenset(
    {
        ShipmentStatus.PICKED_UP,
        ShipmentStatus.IN_TRANSIT,
        ShipmentStatus.OUT_FOR_DELIVERY,
        ShipmentStatus.DELIVERED,
    }
)
# An order in this state is only "done" once the scan proving it has arrived.
_PROOF_SCAN = {"delivered": "DL", "rto_delivered": "RT-DL", "rto_acknowledged": "RT-DL"}
_CANCELLED_ORDER = frozenset({"cancelled", "cancellation_requested"})
# Every further request would fail the same way.
_STOP_ERROR_TYPES = frozenset({"authentication_error", "authorization_error", "http_429"})
_SAMPLES_PER_REASON = 5


@dataclass
class SyncStats:
    fetched: int = 0
    matched: int = 0
    inserted: int = 0
    updated: int = 0
    unchanged: int = 0
    skipped: int = 0
    failed: int = 0
    events_added: int = 0
    pages: int = 0
    matched_by: Counter[str] = field(default_factory=Counter)
    skip_reasons: Counter[str] = field(default_factory=Counter)
    unknown_status_codes: Counter[str] = field(default_factory=Counter)
    # reason -> a few of the merchant's own order numbers (no customer data)
    skip_samples: dict[str, list[str]] = field(default_factory=dict)

    def skip(self, reason: str, order_number: str) -> None:
        self.skipped += 1
        self.skip_reasons[reason] += 1
        samples = self.skip_samples.setdefault(reason, [])
        if order_number and len(samples) < _SAMPLES_PER_REASON:
            samples.append(order_number)

    def merge(self, other: SyncStats) -> None:
        for name in (
            "fetched", "matched", "inserted", "updated", "unchanged", "skipped", "failed",
            "events_added", "pages",
        ):
            setattr(self, name, getattr(self, name) + getattr(other, name))
        self.matched_by.update(other.matched_by)
        self.skip_reasons.update(other.skip_reasons)
        self.unknown_status_codes.update(other.unknown_status_codes)
        for reason, numbers in other.skip_samples.items():
            samples = self.skip_samples.setdefault(reason, [])
            samples.extend(numbers[: _SAMPLES_PER_REASON - len(samples)])

    def as_dict(self) -> dict[str, Any]:
        return {
            "fetched": self.fetched,
            "matched": self.matched,
            "inserted": self.inserted,
            "updated": self.updated,
            "unchanged": self.unchanged,
            "skipped": self.skipped,
            "failed": self.failed,
            "events_added": self.events_added,
            "pages": self.pages,
            "matched_by": dict(self.matched_by),
            "skip_reasons": dict(self.skip_reasons),
            "skip_samples": self.skip_samples,
            "unknown_status_codes": dict(self.unknown_status_codes),
        }


@dataclass(frozen=True)
class RecordError:
    external_id: str
    error_type: str
    message: str


@dataclass
class SyncResult:
    stats: SyncStats
    # None once the last page has been processed.
    resume: dict[str, Any] | None
    stopped_reason: str | None = None


PageCallback = Callable[[SyncStats, list[RecordError], "dict[str, Any] | None"], Awaitable[None]]


def list_params(*, full: bool, now: datetime | None = None) -> dict[str, Any]:
    """Filters for `GET /v2/orders`. Full: all history. Otherwise: orders
    created within the lookback window."""
    params: dict[str, Any] = {
        "limit": PAGE_SIZE,
        "has_shipment": "true",
        "order_type": "b2c",
        "sort_order": "desc",
    }
    if not full:
        since = (now or datetime.now(UTC)) - timedelta(
            days=max(settings.NIMBUSPOST_SYNC_LOOKBACK_DAYS, 1)
        )
        params["date_field"] = "createdAt"
        params["date_from"] = since.replace(microsecond=0).isoformat()
    return params


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _event_key(status: str, when: datetime) -> tuple[str, datetime]:
    return status.strip().lower(), _aware(when).astimezone(UTC).replace(microsecond=0)


def _is_shiprocket(shipment: Shipment) -> bool:
    return bool(
        shipment.source_system == SourceSystem.SHIPROCKET or shipment.shiprocket_shipment_id
    )


def _sku_quantities(lines: list[tuple[Any, Any]]) -> Counter[str] | None:
    """SKU -> quantity, or None when any line cannot be compared."""
    total: Counter[str] = Counter()
    for sku, quantity in lines:
        if not _text(sku) or not isinstance(quantity, int) or quantity <= 0:
            return None
        total[_text(sku)] += quantity
    return total or None


class NimbusPostShipmentSync:
    def __init__(
        self, session: AsyncSession, client: NimbusPostClient, *, dry_run: bool = False
    ) -> None:
        self.session = session
        self.client = client
        # A dry run reads and matches exactly as a real run, and writes nothing.
        self.dry_run = dry_run

    # ------------------------------------------------------------- matching
    async def _by_awb(self, awb: str) -> Shipment | None:
        return (
            await self.session.execute(select(Shipment).where(Shipment.awb == awb))
        ).scalar_one_or_none()

    async def _match(
        self, order: dict[str, Any], awb: str, nimbus_order_id: str
    ) -> tuple[Shipment | None, uuid.UUID | None, str]:
        """(existing shipment, OMS order id, how it matched). Both None means
        skip, and the third value is then the reason."""
        shipment = await self._by_awb(awb)
        if shipment is not None:
            if _is_shiprocket(shipment):
                return None, None, "awb_belongs_to_shiprocket"
            return shipment, shipment.order_id, "awb"

        shipment = (
            await self.session.execute(
                select(Shipment).where(
                    Shipment.source_system == SourceSystem.NIMBUSPOST,
                    Shipment.external_id == nimbus_order_id,
                )
            )
        ).scalar_one_or_none()
        if shipment is not None:
            if shipment.awb and shipment.awb != awb:
                return None, None, "awb_changed"
            return shipment, shipment.order_id, "nimbuspost_order_id"

        number = _text(order.get("order_number"))
        if not number:
            return None, None, "no_order_number"
        bare = number.lstrip("#")
        rows = (
            await self.session.execute(
                select(Order.id, Order.order_number).where(
                    Order.order_number.in_({number, bare, f"#{bare}"})
                )
            )
        ).all()
        exact = [r for r in rows if r.order_number == number]
        found = exact or rows
        if not found:
            return None, None, "no_matching_order"
        if len(found) > 1:
            return None, None, "ambiguous_order_number"
        order_id = found[0].id
        matched_by = "order_number"
        if not exact:
            ours = (
                await self.session.execute(
                    select(OrderItem.sku, OrderItem.quantity).where(OrderItem.order_id == order_id)
                )
            ).all()
            theirs = [
                (i.get("sku"), i.get("qty"))
                for i in order.get("items") or []
                if isinstance(i, dict)
            ]
            expected = _sku_quantities([(r.sku, r.quantity) for r in ours])
            if expected is None or expected != _sku_quantities(theirs):
                return None, None, "order_number_not_verified_by_items"
            matched_by = "order_number_and_items"

        others = (
            await self.session.execute(select(Shipment).where(Shipment.order_id == order_id))
        ).scalars().all()
        active = [s for s in others if s.current_status != ShipmentStatus.CANCELLED]
        if any(_is_shiprocket(s) for s in active):
            return None, None, "order_has_shiprocket_shipment"
        if active:
            return None, None, "order_has_other_shipment"
        return None, order_id, matched_by

    # --------------------------------------------------------------- record
    async def process(self, order: dict[str, Any], stats: SyncStats) -> None:
        number = _text(order.get("order_number"))
        nimbus_order_id = _text(order.get("order_id"))
        booking = order.get("shipment") if isinstance(order.get("shipment"), dict) else {}
        awb = _text(booking.get("awb"))
        order_status = _text(order.get("order_status")).lower()
        if _text(order.get("order_type")).lower() not in ("", "b2c"):
            # Return and document orders are not customer deliveries.
            return stats.skip("not_a_forward_order", number)
        if not awb:
            return stats.skip("no_awb", number)
        if not nimbus_order_id:
            return stats.skip("no_order_id", number)
        if len(awb) > 64 or len(nimbus_order_id) > 255:
            return stats.skip("identifier_too_long", number)

        shipment, order_id, matched_by = await self._match(order, awb, nimbus_order_id)
        if order_id is None:
            return stats.skip(matched_by, number)
        if shipment is None and order_status in _CANCELLED_ORDER:
            return stats.skip("cancelled_before_import", number)

        events: list[ShipmentEvent] = []
        if shipment is not None:
            events = list(
                (
                    await self.session.execute(
                        select(ShipmentEvent).where(ShipmentEvent.shipment_id == shipment.id)
                    )
                ).scalars()
            )
            if any(e.source.startswith("shiprocket") for e in events):
                return stats.skip("awb_belongs_to_shiprocket", number)
        stats.matched += 1
        stats.matched_by[matched_by] += 1

        marker = {
            "awb": awb,
            "order_status": order_status,
            "order_updated_at": order.get("updated_at"),
            "shipment_updated_at": booking.get("updated_at"),
        }
        stored = ((shipment.raw_external_payload or {}) if shipment else {}).get(_PAYLOAD_KEY) or {}
        if shipment is not None and stored.get("marker") == marker:
            if not self.dry_run:
                await return_awb_service.record(
                    self.session, shipment, booking.get("rto_awb"), source=NIMBUSPOST_SYNC_SOURCE
                )
            stats.unchanged += 1
            return None

        response = await self.client.track_awb(awb)
        data = response.get("data") if isinstance(response, dict) else None
        if not isinstance(data, dict) or not isinstance(data.get("scans"), list):
            raise NimbusPostApiError(
                "NimbusPost tracking response has no scan list.", error_type="validation_error"
            )
        scans = [
            n
            for n in (normalize_api_scan(s) for s in data["scans"] if isinstance(s, dict))
            if n is not None
        ]
        scans.sort(key=lambda s: s["event_timestamp"])
        stats.unknown_status_codes.update(
            s["status_code"] or "(none)" for s in scans if s["mapped_status"] is None
        )

        if shipment is not None and not self.dry_run:
            # A webhook may have written while NimbusPost was being asked: lock
            # the shipment, then compare with what is stored now.
            shipment = (
                await self.session.execute(
                    select(Shipment)
                    .where(Shipment.id == shipment.id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).scalar_one()
            events = list(
                (
                    await self.session.execute(
                        select(ShipmentEvent)
                        .where(ShipmentEvent.shipment_id == shipment.id)
                        .execution_options(populate_existing=True)
                    )
                ).scalars()
            )

        seen = {_event_key(e.status, e.event_timestamp) for e in events}
        new_scans = []
        for scan in scans:
            key = _event_key(scan["status"], scan["event_timestamp"])
            if key not in seen:
                seen.add(key)
                new_scans.append(scan)

        created = shipment is None
        if shipment is None:
            shipment = Shipment(
                order_id=order_id,
                source_system=SourceSystem.NIMBUSPOST,
                external_id=nimbus_order_id,
                awb=awb,
                current_status=ShipmentStatus.PENDING,
            )
        changes = await self._changes(shipment, events, scans, booking, order_status)

        if created:
            stats.inserted += 1
        elif new_scans or changes:
            stats.updated += 1
        else:
            stats.unchanged += 1
        stats.events_added += len(new_scans)
        if self.dry_run:
            return None

        for name, value in changes.items():
            setattr(shipment, name, value)
        proof = _PROOF_SCAN.get(order_status)
        complete = proof is None or any(s["status_code"] == proof for s in scans)
        summary: dict[str, Any] = {
            "order_id": nimbus_order_id,
            "order_number": number,
            "order_status": order_status,
            "courier_name": _text(booking.get("courier_name")) or None,
            "rto_awb": _text(booking.get("rto_awb")) or None,
        }
        if complete:
            summary["marker"] = marker
        # Nested under one key: other couriers' code reads top-level keys such
        # as "order_id" from this column.
        shipment.raw_external_payload = {
            **(shipment.raw_external_payload or {}),
            _PAYLOAD_KEY: summary,
        }
        shipment.last_synced_at = datetime.now(UTC)
        self.session.add(shipment)
        await self.session.flush()
        for scan in new_scans:
            self.session.add(
                ShipmentEvent(
                    shipment_id=shipment.id,
                    external_event_id=None,
                    status=scan["status"],
                    location=scan["location"],
                    event_timestamp=scan["event_timestamp"],
                    description=scan["description"],
                    courier_name=summary["courier_name"],
                    source=NIMBUSPOST_SYNC_SOURCE,
                    raw_payload=scan["raw_payload"],
                )
            )
        await self.session.commit()
        await return_awb_service.record(
            self.session, shipment, summary["rto_awb"], source=NIMBUSPOST_SYNC_SOURCE
        )
        return None

    async def _changes(
        self,
        shipment: Shipment,
        events: list[ShipmentEvent],
        scans: list[dict[str, Any]],
        booking: dict[str, Any],
        order_status: str,
    ) -> dict[str, Any]:
        """Column updates. Empty values are filled; stored milestones and final
        statuses are never moved."""
        changes: dict[str, Any] = {}
        mapped = [s for s in scans if s["mapped_status"] is not None]
        left = [s["event_timestamp"] for s in mapped if s["mapped_status"] in _LEFT_WAREHOUSE]
        pickups = [
            s["event_timestamp"] for s in mapped if s["mapped_status"] == ShipmentStatus.PICKED_UP
        ]
        delivered = [
            s["event_timestamp"] for s in mapped if s["mapped_status"] == ShipmentStatus.DELIVERED
        ]
        if shipment.pickup_date is None and (pickups or left):
            changes["pickup_date"] = min(pickups or left)
        if shipment.actual_delivery_date is None and delivered:
            changes["actual_delivery_date"] = min(delivered)
        if shipment.expected_delivery_date is None:
            expected = parse_api_datetime(booking.get("edd"))
            if expected is not None:
                changes["expected_delivery_date"] = expected

        newest_stored = max((_aware(e.event_timestamp) for e in events), default=None)
        if scans and (newest_stored is None or scans[-1]["event_timestamp"] >= newest_stored):
            newest = scans[-1]
            current = shipment.last_tracking_update_at
            if current is None or _aware(current) < newest["event_timestamp"]:
                changes["last_tracking_update_at"] = newest["event_timestamp"]
            if newest["location"] and newest["location"] != shipment.current_location:
                changes["current_location"] = newest["location"]

        if shipment.current_status not in _FINAL:
            status = None
            if mapped and (
                newest_stored is None or mapped[-1]["event_timestamp"] >= newest_stored
            ):
                status = mapped[-1]["mapped_status"]
            if order_status == "cancelled" and status not in _FINAL:
                status = ShipmentStatus.CANCELLED
            if status is not None and status != shipment.current_status:
                changes["current_status"] = status

        name = _text(booking.get("courier_name"))
        if shipment.courier_id is None and name:
            courier = await CourierRepository(self.session).get_by_name_ci(name)
            if courier is not None:
                changes["courier_id"] = courier.id
        if shipment.awb is None:
            changes["awb"] = _text(booking.get("awb"))
        return changes

    # ----------------------------------------------------------------- pages
    async def run(
        self,
        params: dict[str, Any],
        *,
        cursor: str | None = None,
        on_page: PageCallback | None = None,
        max_pages: int | None = None,
        time_budget_seconds: float = TIME_BUDGET_SECONDS,
    ) -> SyncResult:
        """Walks `GET /v2/orders` from `cursor`. One bad record is counted and
        reported; a login, permission or rate-limit failure stops the run (after
        saving progress) by raising `IntegrationError`."""
        total = SyncStats()
        started = time.monotonic()
        resumed = cursor is not None
        while True:
            try:
                response = await self.client.list_orders(
                    {**params, **({"cursor": cursor} if cursor else {})}
                )
            except NimbusPostApiError as exc:
                if resumed and exc.code == "INVALID_CURSOR":
                    logger.warning("nimbuspost_sync_cursor_rejected")
                    cursor, resumed = None, False
                    continue
                raise IntegrationError(exc.message, details={"error_type": exc.error_type}) from exc
            resumed = False
            orders = response.get("data") if isinstance(response, dict) else None
            if not isinstance(orders, list):
                raise IntegrationError(
                    "NimbusPost order list response has no data list.",
                    details={"error_type": "validation_error"},
                )
            pagination = (response.get("meta") or {}).get("pagination") or {}
            next_cursor = pagination.get("next_cursor") or None

            page = SyncStats(pages=1)
            errors: list[RecordError] = []
            stop: NimbusPostApiError | None = None
            out_of_time = False
            for raw in orders:
                if time.monotonic() - started >= time_budget_seconds:
                    out_of_time = True
                    break
                page.fetched += 1
                record = raw if isinstance(raw, dict) else {}
                reference = _text(record.get("order_id")) or _text(record.get("order_number"))
                try:
                    await self.process(record, page)
                except NimbusPostApiError as exc:
                    await self.session.rollback()
                    if exc.error_type in _STOP_ERROR_TYPES:
                        stop = exc
                    page.failed += 1
                    errors.append(RecordError(reference, exc.error_type, exc.message))
                    if stop:
                        break
                except Exception as exc:  # noqa: BLE001 - one bad record must not end the run
                    await self.session.rollback()
                    logger.exception("nimbuspost_sync_record_failed", reference=reference)
                    page.failed += 1
                    errors.append(
                        RecordError(reference, "unexpected_error", type(exc).__name__)
                    )

            total.merge(page)
            # An unfinished page is read again next time; done records are cheap.
            unfinished = out_of_time or stop is not None
            following = cursor if unfinished else next_cursor
            more = unfinished or next_cursor is not None
            resume = {"params": params, "cursor": following} if more else None
            if on_page is not None:
                await on_page(page, errors, resume)
            if stop is not None:
                raise IntegrationError(stop.message, details={"error_type": stop.error_type})
            if not more:
                return SyncResult(total, None)
            if out_of_time or time.monotonic() - started >= time_budget_seconds:
                return SyncResult(total, resume, "time_budget")
            if max_pages is not None and total.pages >= max_pages:
                return SyncResult(total, resume, "page_limit")
            cursor = following


async def _integration_configuration(
    session: AsyncSession, integration_id: uuid.UUID
) -> tuple[Integration, dict[str, Any]]:
    integration = await session.get(Integration, integration_id, populate_existing=True)
    assert integration is not None
    return integration, dict(integration.configuration or {})


async def run_shipment_sync_job(
    sync_service: Any, job_id: uuid.UUID, client: NimbusPostClient
) -> None:
    """One `SyncJob`: continues an interrupted pass of the same mode, otherwise
    starts one. `sync_service` is the calling `SyncService` (passed in to avoid
    an import cycle)."""
    session: AsyncSession = sync_service.session
    job = await session.get(SyncJob, job_id)
    assert job is not None
    integration_id = job.integration_id
    full = job.sync_type == SyncType.FULL
    mode = "full" if full else "incremental"

    integration, configuration = await _integration_configuration(session, integration_id)
    if ENTITY_TYPE not in (configuration.get("backlog_complete") or {}):
        # Until a full pass really finishes, the scheduler must keep doing one.
        await sync_service._mark_backlog_complete(  # noqa: SLF001
            integration_id=integration_id, entity_type=ENTITY_TYPE, complete=False
        )
        integration, configuration = await _integration_configuration(session, integration_id)
    state = (configuration.get(_STATE_KEY) or {}).get(mode) or {}
    params = state.get("params") or list_params(full=full)
    total = SyncStats()

    async def on_page(
        page: SyncStats, errors: list[RecordError], resume: dict[str, Any] | None
    ) -> None:
        total.merge(page)
        for error in errors:
            await sync_service.record_error(
                job_id,
                entity_type=ENTITY_TYPE,
                external_id=error.external_id or None,
                error_type=error.error_type,
                error_message=error.message,
            )
        await sync_service.record_progress(
            job_id,
            received=page.fetched,
            created=page.inserted,
            updated=page.updated,
            skipped=page.skipped + page.unchanged,
            failed=page.failed,
        )
        current, config = await _integration_configuration(session, integration_id)
        states = dict(config.get(_STATE_KEY) or {})
        if resume is None:
            states.pop(mode, None)
        else:
            states[mode] = resume
        config[_STATE_KEY] = states
        current.configuration = config
        running = await session.get(SyncJob, job_id, populate_existing=True)
        assert running is not None
        running.job_metadata = {
            **(running.job_metadata or {}),
            _PAYLOAD_KEY: {**total.as_dict(), "more_pages": resume is not None},
        }
        await session.commit()

    result = await NimbusPostShipmentSync(session, client).run(
        params, cursor=state.get("cursor"), on_page=on_page
    )
    if full and result.resume is None:
        await sync_service._mark_backlog_complete(  # noqa: SLF001
            integration_id=integration_id, entity_type=ENTITY_TYPE, complete=True
        )
    logger.info(
        "nimbuspost_sync_finished",
        sync_job_id=str(job_id),
        mode=mode,
        stopped_reason=result.stopped_reason,
        **{k: v for k, v in result.stats.as_dict().items() if isinstance(v, int)},
    )
