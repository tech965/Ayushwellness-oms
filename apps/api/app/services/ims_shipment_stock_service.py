"""Automatic warehouse 402 stock for Shiprocket and NimbusPost customer shipments.

Rules (see docs/inventory/warehouse-402-shipment-stock.md):

* OFF unless `activation_blockers` is empty. While off, the tracking pipeline
  never reaches the database through this module.
* Deduct once, ONLY on a persisted, courier-timed PICKED UP event at or after
  the start time (IMS_SHIPMENT_STOCK_START_AT), only the confirmed contents of
  that AWB, converted by approved SKU rules. All products of a shipment move
  together or not at all.
* Out for Delivery, Delivered, shipment creation and AWB assignment never
  deduct. A parcel that left without a pickup scan, an unrecognised status and
  every doubtful case deduct nothing; they are held for a person.
* A parcel picked up before the start time is never deducted.
* RTO DELIVERED (courier-timed, at or after the start time) credits back,
  automatically and once, exactly what was deducted for that AWB, into
  warehouse 402 (business rule, 11 Dec 2026: no staff confirmation). A return
  that cannot be matched safely to its deduction is held for review, and staff
  can still record it with `confirm_return`.
* Decisions are made from the persisted events and movements, never from
  `Shipment.current_status` alone (it only ever BLOCKS, e.g. cancelled).

Balances and ledger rows are written only through `IMSService`
(`_lock_balances`, `_draw`, `_move`) -- there is no second stock system. The
OMS box inventory and the OMS RTO workflow are not read or changed here.

Concurrency: every write takes, in this order, the order row, the shipment's
state row, then the IMS balance rows (in `_lock_balances`' fixed order). The
state-row lock serialises one shipment; the order-row lock serialises the
per-order quantity cap across its AWBs; unique constraints on the movements
are the final safety net.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import and_, case, func, or_, select, text
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import ConflictError, NotFoundError, ValidationError
from app.core.logging import get_logger
from app.core.timezone import ist_day_bounds_for_date
from app.integrations.nimbuspost.normalizer import (
    _TRACKING_STATUS_TO_SHIPMENT_STATUS as NIMBUSPOST_STATUS_CODES,
)
from app.integrations.nimbuspost.normalizer import (
    NIMBUSPOST_SYNC_SOURCE,
    NIMBUSPOST_TRACKING_WEBHOOK_NORMALIZER,
    normalize_tracking_status_code,
)
from app.integrations.shiprocket.normalizer import (
    _SHIPMENT_STATUS_MAP as SHIPROCKET_STATUS_MAP,
)
from app.integrations.shiprocket.normalizer import (
    TRACKING_NORMALIZER,
    WEBHOOK_TRACKING_NORMALIZER,
    normalize_shipment_status,
)
from app.models.audit_log import AuditLog
from app.models.auth import User
from app.models.commerce_snapshot import CommerceOrderSnapshot
from app.models.courier_snapshot import CourierShipmentSnapshot
from app.models.enums import ShipmentStatus
from app.models.ims import KIND_FINISHED, ImsBalance, ImsItem, ImsLedger
from app.models.ims_shipment_stock import (
    KIND_DEDUCTION,
    KIND_PRE_COUNT_RETURN,
    KIND_RESTORATION,
    STOCK_AWAITING_RETURN,
    STOCK_AWAITING_TRIGGER,
    STOCK_BLOCKED,
    STOCK_CANCELLED,
    STOCK_DEDUCTED,
    STOCK_NEEDS_REVIEW,
    STOCK_NOT_ELIGIBLE,
    STOCK_RETURN_CONFIRMED,
    ImsShipmentAllocationLine,
    ImsShipmentMovement,
    ImsShipmentReturnLine,
    ImsShipmentStock,
    ImsSkuUnitRule,
)
from app.models.inventory_architecture import Warehouse
from app.models.mixins import SourceSystem
from app.models.order import Order, OrderItem
from app.models.product import ProductVariant
from app.models.shipment import Shipment, ShipmentEvent
from app.services import ims_activation_service, ims_catalog
from app.services.audit_service import AuditService
from app.services.ims_service import IMSService, display_name, group_key, new_reference
from app.services.ims_sku_service import inactive_keys, sku_key

logger = get_logger(__name__)

WAREHOUSE_CODE = "402"
# Event sources written by the courier webhook and tracking refresh paths.
# Manually entered ("manual") events never move stock.
SHIPROCKET_EVENT_SOURCES = ("shiprocket", "shiprocket_webhook")
NIMBUSPOST_EVENT_SOURCES = ("nimbuspost_webhook",)
STOCK_EVENT_SOURCES = SHIPROCKET_EVENT_SOURCES + NIMBUSPOST_EVENT_SOURCES
# Written by the historical import; never moves stock (see history_import).
SHIPROCKET_HISTORY_SOURCE = "shiprocket_history"
# Naive Shiprocket times are now read as IST (`tracking_time`), but scans saved
# earlier hold the IST digits as UTC, and the IST reading is not confirmed by
# Shiprocket's documentation. So a Shiprocket time is only PROVEN to be after
# the start when it still is after subtracting the offset. NimbusPost documents
# `event_time` as UTC, so its times need no margin.
SHIPROCKET_CLOCK_MARGIN = timedelta(hours=5, minutes=30)
_COURIER_SOURCE_SYSTEMS = (SourceSystem.SHIPROCKET, SourceSystem.NIMBUSPOST)

_LEFT_WAREHOUSE = frozenset(
    {
        ShipmentStatus.PICKED_UP,
        ShipmentStatus.IN_TRANSIT,
        ShipmentStatus.OUT_FOR_DELIVERY,
        ShipmentStatus.DELIVERED,
        ShipmentStatus.NDR,
        ShipmentStatus.RTO_INITIATED,
        ShipmentStatus.RTO_DELIVERED,
    }
)
# Picked Up is the only stock trigger (business rule, 11 Dec 2026). Out for
# Delivery or Delivered without a pickup scan is held for review, never deducted.
_DEDUCTION_TRIGGERS = frozenset({ShipmentStatus.PICKED_UP})
# Older parcels whose state was settled under the earlier "created before
# activation" rule; re-evaluated under the pickup-time boundary.
_LEGACY_NOT_ELIGIBLE = "created_before_activation"
# Reason recorded on a parcel whose return was credited automatically.
AUTO_RETURN = "auto_rto_credit"
AUTO_RETURN_NOTE = "Automatic credit: courier reported RTO Delivered"
PRE_COUNT_RETURN = "pre_count_return_credit"
PRE_COUNT_NOTE = "Returned parcel that left the warehouse before the opening count"
# A stored courier time may be up to this far after the moment it was saved
# (clock differences) and still be read as unshifted.
_STORAGE_TOLERANCE = timedelta(minutes=2)
_RELEVANT = _LEFT_WAREHOUSE | {ShipmentStatus.CANCELLED}
# Documented Shiprocket wording that is known NOT to mean the courier has the
# parcel, but has no OMS status. Anything else unmapped is held for review.
_KNOWN_BEFORE_PICKUP = frozenset({"OUT FOR PICKUP"})
ACTION_STATUSES = (STOCK_BLOCKED, STOCK_NEEDS_REVIEW, STOCK_AWAITING_RETURN)
MAX_UNITS_PER_SALE = 10_000


# --------------------------------------------------------------- activation
def _instant(raw: str | None) -> datetime | None:
    """A configured ISO-8601 time as UTC; None when blank, invalid or without a zone."""
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return value.astimezone(UTC) if value.tzinfo else None


def start_at() -> datetime | None:
    return _instant(settings.IMS_SHIPMENT_STOCK_START_AT)


def count_at() -> datetime | None:
    return _instant(settings.IMS_SHIPMENT_STOCK_COUNT_AT)


def configuration_blockers() -> list[str]:
    """Settings-only checks (no database access)."""
    blockers = []
    if not settings.IMS_SHIPMENT_STOCK_ENABLED:
        blockers.append("Automation is switched off (IMS_SHIPMENT_STOCK_ENABLED).")
    if start_at() is None:
        blockers.append("No valid start time with a time zone (IMS_SHIPMENT_STOCK_START_AT).")
    elif start_at() > datetime.now(UTC):  # type: ignore[operator]
        blockers.append("The start time is still in the future.")
    counted = count_at()
    if counted is None:
        blockers.append(
            "No valid physical count time with a time zone (IMS_SHIPMENT_STOCK_COUNT_AT)."
        )
    elif counted > datetime.now(UTC):
        blockers.append("The physical count time is in the future.")
    elif start_at() is not None and start_at() < counted:  # type: ignore[operator]
        blockers.append("The start time is earlier than the physical stock count.")
    if not (settings.IMS_SHIPMENT_STOCK_COUNT_REFERENCE or "").strip():
        blockers.append(
            "No warehouse 402 stock count recorded (IMS_SHIPMENT_STOCK_COUNT_REFERENCE)."
        )
    if not settings.IMS_SHIPMENT_STOCK_TRACKING_MODE_VERIFIED:
        blockers.append(
            "API and worker tracking modes are not marked as verified "
            "(IMS_SHIPMENT_STOCK_TRACKING_MODE_VERIFIED)."
        )
    if settings.SHOPIFY_LIVE_MODE:
        blockers.append(
            "SHOPIFY_LIVE_MODE is on. Live mode does not store tracking events, "
            "which this automation requires."
        )
    return blockers


def is_configured() -> bool:
    return not configuration_blockers()


def own_fingerprint() -> str:
    """This process's stock settings, to compare with the other process's."""
    begin, counted = start_at(), count_at()
    return ims_activation_service.fingerprint(
        {
            "enabled": settings.IMS_SHIPMENT_STOCK_ENABLED,
            "start_at": begin.isoformat() if begin else None,
            "count_at": counted.isoformat() if counted else None,
            "count_reference": (settings.IMS_SHIPMENT_STOCK_COUNT_REFERENCE or "").strip(),
            "tracking_mode_verified": settings.IMS_SHIPMENT_STOCK_TRACKING_MODE_VERIFIED,
            "shopify_live_mode": settings.SHOPIFY_LIVE_MODE,
        }
    )


def courier_controls() -> dict[str, Any]:
    """What THIS process's settings allow, for the startup and worker logs."""
    return {
        "process": ims_activation_service.process_role(),
        "courier_tracking_ingestion": settings.COURIER_TRACKING_INGESTION_ENABLED,
        "oms_box_inventory": settings.OMS_BOX_INVENTORY_AUTOMATION_ENABLED,
        "warehouse_402_stock_enabled": settings.IMS_SHIPMENT_STOCK_ENABLED,
        "shopify_live_mode": settings.SHOPIFY_LIVE_MODE,
        "scheduled_tracking_refresh": settings.SHIPROCKET_TRACKING_SCHEDULE_ENABLED,
    }


async def publish_own_state(session: AsyncSession) -> None:
    await ims_activation_service.publish(session, mine=own_fingerprint(), enabled=is_configured())


async def activation_gate(session: AsyncSession) -> tuple[list[str], datetime | None]:
    """(why courier stock may not move, the moment from which it may). Both this
    process's settings and the other process's report must allow it."""
    blockers = configuration_blockers()
    if blockers:
        return blockers, None
    await publish_own_state(session)
    problems, since = await ims_activation_service.agreement(session, own_fingerprint())
    if problems:
        return problems, None
    begin = start_at()
    assert begin is not None
    return [], max(begin, since) if since else begin


async def warehouse_402(session: AsyncSession) -> Warehouse | None:
    """Looked up by code at run time; its database id is never assumed."""
    return (
        await session.execute(
            select(Warehouse).where(
                Warehouse.code == WAREHOUSE_CODE,
                Warehouse.is_ims.is_(True),
                Warehouse.is_active.is_(True),
            )
        )
    ).scalar_one_or_none()


async def supplying_warehouse(
    session: AsyncSession, state: ImsShipmentStock | None = None
) -> tuple[Warehouse | None, str]:
    """The warehouse a parcel's stock comes out of: ALWAYS warehouse 402, or
    None when it is missing or inactive (the movement is then held; no other
    warehouse is ever used). `state.source_warehouse_id` may still hold a value
    recorded by an earlier version; it is kept as history and never used."""
    return await warehouse_402(session), "warehouse_402"


def _require_402(warehouse: Warehouse | None, requested: uuid.UUID | None) -> None:
    """Shipment stock moves only in warehouse 402. A client that still names a
    warehouse must name 402 itself; anything else is refused."""
    if requested is not None and (warehouse is None or requested != warehouse.id):
        raise ValidationError(
            "Shipment stock is always deducted from and returned to warehouse 402."
        )


async def activation_status(session: AsyncSession) -> dict[str, Any]:
    blockers = configuration_blockers()
    warehouse = await warehouse_402(session)
    if warehouse is None:
        blockers.append("Warehouse 402 is missing or inactive in the IMS.")
    if not blockers:
        blockers, _ = await ims_activation_service.agreement(session, own_fingerprint())
    begin, counted = start_at(), count_at()
    return {
        "controls": {
            "courier_tracking_ingestion": settings.COURIER_TRACKING_INGESTION_ENABLED,
            "oms_box_inventory": settings.OMS_BOX_INVENTORY_AUTOMATION_ENABLED,
            "warehouse_402_stock": not blockers,
        },
        "count_at": counted.isoformat() if counted else None,
        "active": not blockers,
        "blockers": blockers,
        "start_at": begin.isoformat() if begin else None,
        "stock_count_reference": settings.IMS_SHIPMENT_STOCK_COUNT_REFERENCE or None,
        "warehouse_code": WAREHOUSE_CODE,
    }


# -------------------------------------------------------------- event facts
@dataclass(frozen=True)
class _Scan:
    event: ShipmentEvent
    status: ShipmentStatus
    # False when the time was not supplied by the courier (the webhook path
    # stamps "now" on a payload with no parsable time).
    courier_timed: bool


def scan_status(event: ShipmentEvent) -> ShipmentStatus | None:
    """What one stored event means, using that courier's own mapping.

    NimbusPost's stored status is free text; its reliable value is the
    `status_code` kept in the raw payload. An `order.updated` cancellation has
    only the word "cancelled". Anything else is unknown and moves nothing."""
    if event.source in SHIPROCKET_EVENT_SOURCES:
        return normalize_shipment_status(event.status)
    if event.source in NIMBUSPOST_EVENT_SOURCES:
        raw = event.raw_payload if isinstance(event.raw_payload, dict) else {}
        mapped = normalize_tracking_status_code(str(raw.get("status_code") or "").strip())
        if mapped is None and (event.status or "").strip().lower() == "cancelled":
            return ShipmentStatus.CANCELLED
        return mapped
    return None


def _shiprocket_label(event: ShipmentEvent) -> str:
    """Shiprocket's own meaning of a polled scan (`sr-status-label`), if any."""
    raw = event.raw_payload if isinstance(event.raw_payload, dict) else {}
    label = str(raw.get("sr-status-label") or "").strip().replace("_", " ")
    return "" if label.upper() == "NA" else label


def _contradicted_pickup(event: ShipmentEvent) -> bool:
    """A "picked up" read from the carrier's code while Shiprocket's own label
    says something this OMS does not understand. Never taken as a pickup."""
    if event.source not in SHIPROCKET_EVENT_SOURCES:
        return False
    label = _shiprocket_label(event)
    return bool(label) and normalize_shipment_status(label) is None


def unrecognised_status(event: ShipmentEvent) -> str | None:
    """The wording of a courier event whose meaning is unknown, else None.
    NimbusPost's `UNK`, damaged and lost codes are all unknown to stock."""
    if event.source not in STOCK_EVENT_SOURCES:
        return None
    status = scan_status(event)
    if status is not None and not (
        status == ShipmentStatus.PICKED_UP and _contradicted_pickup(event)
    ):
        return None
    if event.source in SHIPROCKET_EVENT_SOURCES:
        text_ = _shiprocket_label(event) or (event.status or "").strip()
        if text_.upper() in _KNOWN_BEFORE_PICKUP:
            return None
    else:
        raw = event.raw_payload if isinstance(event.raw_payload, dict) else {}
        text_ = str(raw.get("status_code") or "").strip() or (event.status or "").strip()
    return text_[:100] or "(blank)"


def is_nimbuspost_shipment(shipment: Shipment, events: list[ShipmentEvent]) -> bool:
    """A NimbusPost parcel with no sign of Shiprocket on it."""
    if shipment.shiprocket_shipment_id or shipment.source_system == SourceSystem.SHIPROCKET:
        return False
    if any(e.source.startswith("shiprocket") for e in events):
        return False
    return shipment.source_system == SourceSystem.NIMBUSPOST or any(
        e.source.startswith("nimbuspost") for e in events
    )


def rto_delivered_event(shipment: Shipment, events: list[ShipmentEvent]) -> ShipmentEvent | None:
    """The first stored courier RTO Delivered scan that allows a return to be
    received. For NimbusPost a scan pulled by the shipment sync counts too: it
    is evidence for a person to act on, and still never moves stock itself."""
    found = [e for e in events if scan_status(e) == ShipmentStatus.RTO_DELIVERED]
    if is_nimbuspost_shipment(shipment, events):
        found += [
            e
            for e in events
            if e.source == NIMBUSPOST_SYNC_SOURCE
            and isinstance(e.raw_payload, dict)
            and normalize_tracking_status_code(str(e.raw_payload.get("status_code") or "").strip())
            == ShipmentStatus.RTO_DELIVERED
        ]
    return min(found, key=lambda e: e.event_timestamp) if found else None


def relevant_event_filter(
    statuses: frozenset[ShipmentStatus] | set[ShipmentStatus], *, include_history: bool = False
):
    """SQL form of `scan_status(event) in statuses`. Imported history counts
    only for read-only reporting (`include_history`), never for stock."""
    shiprocket = [k for k, v in SHIPROCKET_STATUS_MAP.items() if v in statuses]
    shiprocket_sources = SHIPROCKET_EVENT_SOURCES + (
        (SHIPROCKET_HISTORY_SOURCE,) if include_history else ()
    )
    codes = [k for k, v in NIMBUSPOST_STATUS_CODES.items() if v in statuses]
    nimbus_sources = NIMBUSPOST_EVENT_SOURCES + (
        (NIMBUSPOST_SYNC_SOURCE,) if include_history else ()
    )
    nimbus = ShipmentEvent.raw_payload["status_code"].as_string().in_(codes)
    if ShipmentStatus.CANCELLED in statuses:
        nimbus = or_(nimbus, func.lower(func.trim(ShipmentEvent.status)) == "cancelled")
    return or_(
        and_(
            ShipmentEvent.source.in_(shiprocket_sources),
            func.upper(func.trim(ShipmentEvent.status)).in_(shiprocket),
        ),
        and_(ShipmentEvent.source.in_(nimbus_sources), nimbus),
    )


def _courier_timed(event: ShipmentEvent) -> bool:
    raw = event.raw_payload
    if event.source in NIMBUSPOST_EVENT_SOURCES:
        # The webhook path stamps "now" when `event_time` is missing or unreadable.
        if not isinstance(raw, dict):
            return False
        parsed = NIMBUSPOST_TRACKING_WEBHOOK_NORMALIZER.normalize_event(raw)
        return parsed["event_timestamp"] is not None
    if event.source != "shiprocket_webhook":
        return True  # tracking refresh drops events without a courier time
    if not isinstance(raw, dict):
        return False
    return any(
        n.normalize_event(raw)["event_timestamp"] is not None
        for n in (TRACKING_NORMALIZER, WEBHOOK_TRACKING_NORMALIZER)
    )


def _maybe_shifted(event: ShipmentEvent) -> bool:
    """True unless the event was saved after the courier time it carries. An
    IST time wrongly stored as UTC lies 5h30 in the future when it is saved
    promptly; a correctly stored time never lies after its own save time."""
    saved = event.created_at
    if saved is None:
        return True
    saved = saved if saved.tzinfo else saved.replace(tzinfo=UTC)
    when = event.event_timestamp
    when = when if when.tzinfo else when.replace(tzinfo=UTC)
    return when > saved + _STORAGE_TOLERANCE


def _first(scans: list[_Scan], status: ShipmentStatus) -> _Scan | None:
    found = [s for s in scans if s.status == status]
    return min(found, key=lambda s: s.event.event_timestamp) if found else None


def eligibility(scans: list[_Scan], shipment: Shipment, begin: datetime) -> tuple[str, str]:
    """("ok"|"not_eligible"|"review", reason). A shipment qualifies only with a
    courier-timed pickup scan proven to be after the start and no evidence that
    it had left the warehouse before it."""
    left = [s for s in scans if s.courier_timed and s.status in _LEFT_WAREHOUSE]
    earliest = min((s.event.event_timestamp for s in left), default=None)
    if (earliest is not None and earliest < begin) or (
        shipment.pickup_date is not None and shipment.pickup_date < begin
    ):
        return "not_eligible", "dispatched_before_start"
    if any(
        s.event.source in SHIPROCKET_EVENT_SOURCES
        and s.event.event_timestamp - SHIPROCKET_CLOCK_MARGIN < begin
        and _maybe_shifted(s.event)
        for s in left
    ):
        return "review", "too_close_to_start_time"
    if not any(s.status in _DEDUCTION_TRIGGERS for s in left):
        return "review", "no_reliable_pickup_scan"
    return "ok", ""


COURIER_LABEL = {"shiprocket": "Shiprocket", "nimbuspost": "NimbusPost"}


def looks_like_test_data(order_number: str | None, awb: str | None) -> bool:
    """Order numbers and AWBs used by seeded demo and test data. Only a label
    for screens (a "Test" badge); it never changes what is counted or moved."""
    text_ = f"{order_number or ''} {awb or ''}".upper()
    return "TEST" in text_ or "DEMO" in text_


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


class ShipmentStockService:
    def __init__(self, session: AsyncSession, actor: User | None = None) -> None:
        self.session = session
        self.actor = actor
        self.activated_at: datetime | None = None
        self.ims = IMSService(session, actor)
        self.audit = AuditService(session)

    # ------------------------------------------------------------ loading
    async def _shipment(self, shipment_id: uuid.UUID) -> Shipment:
        shipment = (
            await self.session.execute(
                select(Shipment)
                .where(Shipment.id == shipment_id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if shipment is None:
            raise NotFoundError("Shipment not found.")
        return shipment

    async def _events(self, shipment_id: uuid.UUID) -> list[ShipmentEvent]:
        return list(
            (
                await self.session.execute(
                    select(ShipmentEvent)
                    .where(ShipmentEvent.shipment_id == shipment_id)
                    .order_by(ShipmentEvent.event_timestamp, ShipmentEvent.created_at)
                    .execution_options(populate_existing=True)
                )
            ).scalars()
        )

    @staticmethod
    def _scans(events: list[ShipmentEvent]) -> list[_Scan]:
        scans = []
        for event in events:
            status = scan_status(event)
            if status == ShipmentStatus.PICKED_UP and _contradicted_pickup(event):
                continue
            if status in _RELEVANT:
                scans.append(_Scan(event, status, _courier_timed(event)))
        return scans

    @staticmethod
    def _is_courier_shipment(shipment: Shipment, events: list[ShipmentEvent]) -> bool:
        return bool(
            shipment.source_system in _COURIER_SOURCE_SYSTEMS
            or shipment.shiprocket_shipment_id
            or any(e.source in STOCK_EVENT_SOURCES for e in events)
        )

    async def _items_of_order(self, order_id: uuid.UUID) -> list[OrderItem]:
        return list(
            (
                await self.session.execute(
                    select(OrderItem)
                    .where(OrderItem.order_id == order_id)
                    .order_by(OrderItem.sku, OrderItem.id)
                    .execution_options(populate_existing=True)
                )
            ).scalars()
        )

    async def _movements(self, shipment_id: uuid.UUID) -> list[ImsShipmentMovement]:
        return list(
            (
                await self.session.execute(
                    select(ImsShipmentMovement)
                    .where(ImsShipmentMovement.shipment_id == shipment_id)
                    .order_by(ImsShipmentMovement.product_key, ImsShipmentMovement.movement_kind)
                )
            ).scalars()
        )

    async def _allocation(self, shipment_id: uuid.UUID) -> list[ImsShipmentAllocationLine]:
        return list(
            (
                await self.session.execute(
                    select(ImsShipmentAllocationLine)
                    .where(ImsShipmentAllocationLine.shipment_id == shipment_id)
                    .order_by(ImsShipmentAllocationLine.sku)
                )
            ).scalars()
        )

    async def _state(self, shipment_id: uuid.UUID) -> ImsShipmentStock | None:
        return (
            await self.session.execute(
                select(ImsShipmentStock)
                .where(ImsShipmentStock.shipment_id == shipment_id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()

    # ------------------------------------------------------------ locking
    async def _lock(self, shipment: Shipment) -> ImsShipmentStock:
        """Order row, then this shipment's state row (created if missing)."""
        dialect = self.session.get_bind().dialect.name
        if dialect == "postgresql":
            # Never wait for ever behind a stuck transaction; the retry sweep
            # picks the shipment up again.
            await self.session.execute(text("SET LOCAL lock_timeout = '15s'"))
        await self.session.execute(
            select(Order.id).where(Order.id == shipment.order_id).with_for_update()
        )
        insert = (postgresql if dialect == "postgresql" else sqlite).insert(ImsShipmentStock)
        await self.session.execute(
            insert.values(
                id=uuid.uuid4(),
                shipment_id=shipment.id,
                order_id=shipment.order_id,
                awb=shipment.awb,
                status=STOCK_AWAITING_TRIGGER,
            ).on_conflict_do_nothing(index_elements=["shipment_id"])
        )
        return (
            await self.session.execute(
                select(ImsShipmentStock)
                .where(ImsShipmentStock.shipment_id == shipment.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one()

    # ------------------------------------------------------- per-order cap
    async def _allocated_elsewhere(
        self, order_id: uuid.UUID, shipment_id: uuid.UUID
    ) -> dict[uuid.UUID, int]:
        """Sold units already confirmed on the order's OTHER AWBs. An AWB stops
        counting once its return is confirmed (the goods may be re-shipped), or
        if it was cancelled without ever being deducted."""
        lines = (
            (
                await self.session.execute(
                    select(ImsShipmentAllocationLine).where(
                        ImsShipmentAllocationLine.order_id == order_id,
                        ImsShipmentAllocationLine.shipment_id != shipment_id,
                    )
                )
            )
            .scalars()
            .all()
        )
        if not lines:
            return {}
        ids = {line.shipment_id for line in lines}
        states = {
            s.shipment_id: s
            for s in (
                await self.session.execute(
                    select(ImsShipmentStock).where(ImsShipmentStock.shipment_id.in_(ids))
                )
            ).scalars()
        }
        cancelled = set(
            (
                await self.session.execute(
                    select(Shipment.id).where(
                        Shipment.id.in_(ids),
                        Shipment.current_status == ShipmentStatus.CANCELLED,
                    )
                )
            ).scalars()
        )
        totals: dict[uuid.UUID, int] = defaultdict(int)
        for line in lines:
            state = states.get(line.shipment_id)
            if state is not None and state.return_confirmed_at is not None:
                continue
            if line.shipment_id in cancelled and (state is None or state.deducted_at is None):
                continue
            totals[line.order_item_id] += line.quantity
        return dict(totals)

    async def _active_rules(self, skus: set[str]) -> dict[str, list[ImsSkuUnitRule]]:
        rules: dict[str, list[ImsSkuUnitRule]] = defaultdict(list)
        if skus:
            rows = await self.session.execute(
                select(ImsSkuUnitRule)
                .where(ImsSkuUnitRule.sku.in_(skus), ImsSkuUnitRule.revoked_at.is_(None))
                .order_by(ImsSkuUnitRule.sku, ImsSkuUnitRule.ims_item_id)
            )
            for rule in rows.scalars():
                rules[rule.sku].append(rule)
        return dict(rules)

    # ------------------------------------------------------------ evaluate
    async def reconcile(self, shipment_id: uuid.UUID) -> str | None:
        """Bring one shipment's stock in line with its persisted tracking.
        Idempotent. Returns the resulting state, or None when automation is off
        or there is nothing to track. Owns its transaction."""
        if not is_configured():
            return None
        try:
            blocked_by, self.activated_at = await activation_gate(self.session)
            if blocked_by:
                logger.warning("ims_shipment_stock_not_confirmed", problems=blocked_by)
                await self.session.rollback()
                return None
            shipment = await self._shipment(shipment_id)
            events = await self._events(shipment_id)
            if (
                not self._scans(events)
                and not any(unrecognised_status(e) for e in events)
                and await self._state(shipment_id) is None
            ):
                await self.session.rollback()
                return None
            state = await self._lock(shipment)
            # Re-read after the locks: another worker may have just committed.
            shipment = await self._shipment(shipment_id)
            events = await self._events(shipment_id)
            scans = self._scans(events)
            unknown = sorted({u for e in events if (u := unrecognised_status(e))})
            await self._evaluate(state, shipment, scans, unknown)
            state.scan_count = len(scans)
            state.last_evaluated_at = datetime.now(UTC)
            state.awb = shipment.awb
            status = state.status
            await self.session.commit()
            return status
        except Exception:
            await self.session.rollback()
            raise

    def _set(
        self,
        state: ImsShipmentStock,
        status: str,
        reason: str | None = None,
        detail: dict | None = None,
    ) -> None:
        state.status = status
        state.reason_code = reason
        state.reason_detail = detail

    async def _evaluate(
        self,
        state: ImsShipmentStock,
        shipment: Shipment,
        scans: list[_Scan],
        unknown: list[str],
    ) -> None:
        # Only a pickup timed by the courier proves the handover.
        pickup = _first([s for s in scans if s.courier_timed], ShipmentStatus.PICKED_UP)
        ofd = _first(scans, ShipmentStatus.OUT_FOR_DELIVERY)
        delivered = _first(scans, ShipmentStatus.DELIVERED)
        returned = _first(scans, ShipmentStatus.RTO_DELIVERED)
        cancelled = (
            _first(scans, ShipmentStatus.CANCELLED) is not None
            or shipment.current_status == ShipmentStatus.CANCELLED
        )
        state.ofd_at = ofd.event.event_timestamp if ofd else None
        state.rto_delivered_at = returned.event.event_timestamp if returned else None

        # What has already moved decides first -- never the current status.
        moved = await self._movements(shipment.id)
        if any(m.movement_kind == KIND_DEDUCTION for m in moved):
            if state.return_confirmed_at is not None:
                self._set(
                    state,
                    STOCK_RETURN_CONFIRMED,
                    AUTO_RETURN if state.return_confirmed_by is None else None,
                )
            elif returned:
                await self._auto_credit(state, shipment, returned, moved)
            elif cancelled:
                self._set(state, STOCK_NEEDS_REVIEW, "cancelled_after_deduction")
            else:
                self._set(state, STOCK_DEDUCTED)
            return

        if any(m.movement_kind == KIND_PRE_COUNT_RETURN for m in moved):
            self._set(state, STOCK_RETURN_CONFIRMED, PRE_COUNT_RETURN)
            return

        # Received back without a deduction (`ims_rto_receipt_service`): the
        # parcel is closed to automation for good, so a late scan cannot take
        # stock for goods that are already in the warehouse.
        if state.return_confirmed_at is not None:
            self._set(state, STOCK_RETURN_CONFIRMED, "received_without_deduction")
            return

        if state.manual_handled_at is not None:
            self._set(state, STOCK_NOT_ELIGIBLE, "handled_manually")
            return

        begin = start_at()
        assert begin is not None  # guaranteed by is_configured()
        # The boundary is the courier's pickup time, not when the OMS record was
        # created: a parcel picked up before the start is never deducted.
        verdict, why = eligibility(scans, shipment, begin)
        if verdict == "not_eligible":
            self._set(state, STOCK_NOT_ELIGIBLE, why)
            return
        if pickup is None:
            if returned:
                self._set(state, STOCK_NEEDS_REVIEW, "returned_without_deduction")
            elif delivered:
                self._set(state, STOCK_NEEDS_REVIEW, "delivered_without_pickup")
            elif any(s.status in _LEFT_WAREHOUSE for s in scans):
                # Signs it left, but no pickup to rely on: never guessed.
                self._set(state, STOCK_NEEDS_REVIEW, why or "no_reliable_pickup_scan")
            elif cancelled:
                self._set(state, STOCK_CANCELLED)
            elif unknown:
                self._set(
                    state,
                    STOCK_NEEDS_REVIEW,
                    "unrecognised_courier_status",
                    {"statuses": unknown},
                )
            else:
                self._set(state, STOCK_AWAITING_TRIGGER)
            return
        if cancelled:
            self._set(state, STOCK_NEEDS_REVIEW, "cancelled_after_pickup")
            return
        if verdict != "ok":
            self._set(state, STOCK_NEEDS_REVIEW, why)
            return
        await self._deduct(state, shipment, pickup, returned is not None)

    async def _deduct(
        self, state: ImsShipmentStock, shipment: Shipment, pickup: _Scan, already_returned: bool
    ) -> None:
        allocation = await self._allocation(shipment.id)
        if state.contents_confirmed_at is None and not allocation:
            allocation = await self._contents_from_order(state, shipment)
        if state.contents_confirmed_at is None or not allocation:
            self._set(state, STOCK_BLOCKED, "contents_unconfirmed")
            return

        items = {i.id: i for i in await self._items_of_order(shipment.order_id)}
        stale = [
            a.sku
            for a in allocation
            if a.order_item_id not in items or items[a.order_item_id].sku.strip() != a.sku
        ]
        if stale:
            self._set(state, STOCK_BLOCKED, "order_changed_reconfirm_contents", {"skus": stale})
            return
        elsewhere = await self._allocated_elsewhere(shipment.order_id, shipment.id)
        over = [
            a.sku
            for a in allocation
            if a.quantity + elsewhere.get(a.order_item_id, 0) > items[a.order_item_id].quantity
        ]
        if over:
            self._set(state, STOCK_BLOCKED, "allocation_exceeds_order", {"skus": over})
            return

        rules = await self._active_rules({a.sku for a in allocation})
        unmapped = sorted({a.sku for a in allocation} - set(rules))
        if unmapped:
            self._set(state, STOCK_BLOCKED, "sku_not_approved", {"skus": unmapped})
            return
        rule_items = {
            i.id: i
            for i in (
                await self.session.execute(
                    select(ImsItem).where(
                        ImsItem.id.in_({r.ims_item_id for rs in rules.values() for r in rs})
                    )
                )
            ).scalars()
        }
        unusable = sorted(
            sku
            for sku, rs in rules.items()
            if any(
                not rule_items[r.ims_item_id].is_active
                or rule_items[r.ims_item_id].kind != KIND_FINISHED
                for r in rs
            )
        )
        if unusable:
            self._set(state, STOCK_BLOCKED, "mapped_item_inactive", {"skus": unusable})
            return

        # A SKU deactivated in SKU Management takes no new stock movement: neither
        # the SKU sold nor the stock record it maps to.
        blocked = await inactive_keys(self.session)
        deactivated = sorted(
            {sku for sku in rules if sku_key(sku) in blocked}
            | {i.sku for i in rule_items.values() if sku_key(i.sku) in blocked}
        )
        if deactivated:
            self._set(state, STOCK_BLOCKED, "sku_deactivated", {"skus": deactivated})
            return

        # One movement per PRODUCT: pack sizes of a product share one stock.
        plan: dict[str, dict[str, Any]] = {}
        for line in allocation:
            for rule in rules[line.sku]:
                item = rule_items[rule.ims_item_id]
                entry = plan.setdefault(
                    group_key(item),
                    {"item": item, "quantity": 0, "unit": rule.count_unit, "breakdown": []},
                )
                if entry["unit"].casefold() != rule.count_unit.casefold():
                    self._set(
                        state,
                        STOCK_BLOCKED,
                        "conflicting_count_units",
                        {"product": display_name(item)},
                    )
                    return
                units = line.quantity * rule.units_per_sale
                entry["quantity"] += units
                entry["breakdown"].append(
                    {
                        "sku": line.sku,
                        "order_item_id": str(line.order_item_id),
                        "sold_quantity": line.quantity,
                        "units_per_sale": rule.units_per_sale,
                        "units": units,
                        "rule_id": str(rule.id),
                    }
                )

        warehouse, basis = await supplying_warehouse(self.session, state)
        if warehouse is None:
            self._set(state, STOCK_BLOCKED, "warehouse_402_unavailable")
            return
        for entry in plan.values():
            # A deactivated pack-size record of the product is never drawn from.
            entry["members"] = [
                m
                for m in await self.ims._product_items(entry["item"])  # noqa: SLF001
                if sku_key(m.sku) not in blocked
            ]
        # All balance rows are locked in one call, in one fixed order.
        locked = await self.ims._lock_balances(  # noqa: SLF001
            (warehouse.id, m.id) for entry in plan.values() for m in entry["members"]
        )
        short = []
        for entry in plan.values():
            available = sum(int(locked[(warehouse.id, m.id)].quantity) for m in entry["members"])
            if available < entry["quantity"]:
                short.append(
                    {
                        "product": display_name(entry["item"]),
                        "available": available,
                        "required": entry["quantity"],
                    }
                )
        if short:
            self._set(state, STOCK_BLOCKED, "insufficient_stock", {"products": short})
            return

        now = datetime.now(UTC)
        reference = new_reference("SHP")
        for key, entry in sorted(plan.items()):
            movement = ImsShipmentMovement(
                id=uuid.uuid4(),
                idempotency_key=f"{shipment.id}:{warehouse.id}:{key}:{KIND_DEDUCTION}",
                movement_kind=KIND_DEDUCTION,
                shipment_id=shipment.id,
                order_id=shipment.order_id,
                awb=shipment.awb,
                warehouse_id=warehouse.id,
                product_key=key,
                ims_item_id=entry["item"].id,
                quantity=entry["quantity"],
                count_unit=entry["unit"],
                sku_breakdown=entry["breakdown"],
                trigger_event_id=pickup.event.id,
                courier_event_at=pickup.event.event_timestamp,
                actor_user_id=self.actor.id if self.actor else None,
            )
            self.session.add(movement)
            await self.session.flush()  # the unique key rejects a second deduction here
            for item, amount in self.ims._draw(  # noqa: SLF001
                locked, warehouse.id, entry["members"], entry["quantity"]
            ):
                self.ims._move(  # noqa: SLF001
                    locked[(warehouse.id, item.id)],
                    -amount,
                    "shipment_out",
                    item=item,
                    reference_no=reference,
                    occurred_at=now,
                    notes=self._note(
                        "Courier pickup"
                        if pickup.status == ShipmentStatus.PICKED_UP
                        else "Courier out for delivery (no pickup scan)",
                        shipment,
                    ),
                    shipment_movement_id=movement.id,
                )
        state.deducted_at = now
        self._set(state, STOCK_AWAITING_RETURN if already_returned else STOCK_DEDUCTED)
        await self.audit.record(
            user=self.actor,
            action="ims.shipment_stock_deducted",
            entity_type="shipment",
            entity_id=str(shipment.id),
            new_value={
                "reference_no": reference,
                "awb": shipment.awb,
                "order_id": str(shipment.order_id),
                "warehouse_id": str(warehouse.id),
                "warehouse_basis": basis,
                "products": [
                    {"product": key, "units": e["quantity"], "unit": e["unit"]}
                    for key, e in sorted(plan.items())
                ],
            },
        )

    async def _contents_from_order(
        self, state: ImsShipmentStock, shipment: Shipment
    ) -> list[ImsShipmentAllocationLine]:
        """The parcel's contents taken from its OMS order, only when that is
        certain: the order has this one shipment (AWB) and nothing else, nothing
        of it is allocated to another AWB, and every line has a SKU and a
        quantity. Anything else (a split order, a line without SKU) still needs
        staff to confirm the contents. Recorded in the audit as automatic."""
        others = await self.session.scalar(
            select(func.count())
            .select_from(Shipment)
            .where(Shipment.order_id == shipment.order_id, Shipment.id != shipment.id)
        )
        if others:
            return []
        if await self._allocated_elsewhere(shipment.order_id, shipment.id):
            return []
        # An AWB that staff linked to this order by hand (`courier_link_service`)
        # was not matched by the OMS itself: its contents stay a staff decision.
        linked_by_hand = await self.session.scalar(
            select(func.count())
            .select_from(AuditLog)
            .where(
                AuditLog.action == "courier.awb_linked",
                AuditLog.entity_type == "shipment",
                AuditLog.entity_id == str(shipment.id),
            )
        )
        if linked_by_hand:
            return []
        if await self._other_parcels_on_record(shipment):
            return []
        items = await self._items_of_order(shipment.order_id)
        if not items or any(not (i.sku or "").strip() or i.quantity <= 0 for i in items):
            return []
        lines = [
            ImsShipmentAllocationLine(
                shipment_id=shipment.id,
                order_id=shipment.order_id,
                order_item_id=i.id,
                sku=i.sku.strip(),
                quantity=i.quantity,
            )
            for i in items
        ]
        self.session.add_all(lines)
        state.contents_confirmed_by = None
        state.contents_confirmed_at = datetime.now(UTC)
        await self.session.flush()
        await self.audit.record(
            user=None,
            action="ims.shipment_contents_from_order",
            entity_type="shipment",
            entity_id=str(shipment.id),
            new_value={
                "reason": "single_parcel_order",
                "lines": [{"sku": line.sku, "quantity": line.quantity} for line in lines],
            },
        )
        return sorted(lines, key=lambda line: line.sku)

    async def _other_parcels_on_record(self, shipment: Shipment) -> bool:
        """Whether stored Shopify fulfilments or courier records show this order
        shipped in more than one parcel (or under another AWB) although the OMS
        holds only this one. Then the order's contents are not this parcel's."""
        awb = (shipment.awb or "").strip()
        order = await self.session.get(Order, shipment.order_id)
        number = ((order.order_number if order else "") or "").strip().lstrip("#")
        if number:
            snapshot = (
                await self.session.execute(
                    select(CommerceOrderSnapshot).where(
                        CommerceOrderSnapshot.provider == "shopify",
                        CommerceOrderSnapshot.order_number == number,
                    )
                )
            ).scalar_one_or_none()
            if snapshot is not None:
                tracking = {
                    str(t).strip()
                    for f in snapshot.fulfillments or []
                    if isinstance(f, dict) and f.get("status") != "CANCELLED"
                    for t in f.get("tracking") or []
                    if str(t).strip()
                }
                if tracking - {awb}:
                    return True
        if awb:
            counts = (
                await self.session.execute(
                    select(CourierShipmentSnapshot.shipments_in_order).where(
                        CourierShipmentSnapshot.awb == awb
                    )
                )
            ).scalars().all()
            if any((n or 0) > 1 for n in counts):
                return True
        return False

    @staticmethod
    def _note(event: str, shipment: Shipment) -> str:
        return f"{event} · AWB {shipment.awb or 'n/a'} · shipment {shipment.id}"

    # ----------------------------------------------------- staff: contents
    async def confirm_contents(
        self,
        shipment_id: uuid.UUID,
        lines: list[dict[str, Any]],
        *,
        warehouse_id: uuid.UUID | None = None,
    ) -> dict[str, Any]:
        """Staff state what is physically in this AWB. Never changes stock by
        itself; `reconcile` deducts afterwards if every other rule is met."""
        if self.actor is None:
            raise ValidationError("A signed-in user must confirm parcel contents.")
        try:
            shipment = await self._shipment(shipment_id)
            events = await self._events(shipment_id)
            if not self._is_courier_shipment(shipment, events):
                raise ValidationError("Only Shiprocket and NimbusPost shipments are handled here.")
            state = await self._lock(shipment)
            # A returned NimbusPost parcel can still be described after manual
            # handling: that is needed to receive it, and moves no stock.
            if state.manual_handled_at is not None and not (
                is_nimbuspost_shipment(shipment, events)
                and rto_delivered_event(shipment, events) is not None
            ):
                raise ConflictError("This shipment was marked as handled manually.")
            if any(m.movement_kind == KIND_DEDUCTION for m in await self._movements(shipment_id)):
                raise ConflictError(
                    "Stock has already been deducted for this shipment, so its contents "
                    "can no longer be changed."
                )
            if state.return_confirmed_at is not None:
                raise ConflictError(
                    "This parcel's return has already been received, so its contents can "
                    "no longer be changed."
                )
            _require_402(await warehouse_402(self.session), warehouse_id)
            items = {i.id: i for i in await self._items_of_order(shipment.order_id)}
            if not lines:
                raise ValidationError("Enter the quantity of at least one item in this parcel.")
            ids = [line["order_item_id"] for line in lines]
            if len(set(ids)) != len(ids):
                raise ValidationError("Each order line can appear only once.")
            elsewhere = await self._allocated_elsewhere(shipment.order_id, shipment.id)
            for line in lines:
                item = items.get(line["order_item_id"])
                if item is None:
                    raise ValidationError("That item does not belong to this shipment's order.")
                quantity = line["quantity"]
                if not isinstance(quantity, int) or isinstance(quantity, bool) or quantity <= 0:
                    raise ValidationError("Quantities must be whole numbers above zero.")
                if not (item.sku or "").strip():
                    raise ValidationError(f"{item.product_name} has no SKU.")
                remaining = item.quantity - elsewhere.get(item.id, 0)
                if quantity > remaining:
                    raise ConflictError(
                        f"{item.sku}: only {max(remaining, 0)} of {item.quantity} ordered "
                        "are not already confirmed on another AWB of this order."
                    )
            previous = await self._allocation(shipment_id)
            for old in previous:
                await self.session.delete(old)
            await self.session.flush()
            for line in lines:
                self.session.add(
                    ImsShipmentAllocationLine(
                        shipment_id=shipment.id,
                        order_id=shipment.order_id,
                        order_item_id=line["order_item_id"],
                        sku=items[line["order_item_id"]].sku.strip(),
                        quantity=line["quantity"],
                    )
                )
            state.contents_confirmed_by = self.actor.id
            state.contents_confirmed_at = datetime.now(UTC)
            previous_warehouse = state.source_warehouse_id
            await self.audit.record(
                user=self.actor,
                action="ims.shipment_contents_confirmed",
                entity_type="shipment",
                entity_id=str(shipment.id),
                previous_value={
                    "lines": [{"sku": a.sku, "quantity": a.quantity} for a in previous],
                    "source_warehouse_id": str(previous_warehouse) if previous_warehouse else None,
                },
                new_value={
                    "source_warehouse_id": str(state.source_warehouse_id)
                    if state.source_warehouse_id
                    else None,
                    "lines": [
                        {
                            "sku": items[line["order_item_id"]].sku,
                            "quantity": line["quantity"],
                        }
                        for line in lines
                    ],
                },
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError("The contents were changed at the same time. Reload.") from exc
        except Exception:
            await self.session.rollback()
            raise
        try:
            await self.reconcile(shipment_id)
        except Exception:  # noqa: BLE001 - the contents ARE saved; the sweep retries stock
            logger.exception("ims_shipment_stock_failed", shipment_id=str(shipment_id))
        return await self.detail(shipment_id)

    # ------------------------------------------------------ staff: returns
    # ------------------------------------------------ returns (shared)
    async def _drawn(
        self, deductions: dict[uuid.UUID, ImsShipmentMovement]
    ) -> tuple[dict[uuid.UUID, list[tuple[uuid.UUID, int]]], dict[uuid.UUID, ImsItem]]:
        """Per deduction, the (stock record, units) its ledger rows took out."""
        ledger = (
            (
                await self.session.execute(
                    select(ImsLedger)
                    .where(ImsLedger.shipment_movement_id.in_(deductions))
                    .order_by(ImsLedger.item_id)
                )
            )
            .scalars()
            .all()
        )
        drawn: dict[uuid.UUID, list[tuple[uuid.UUID, int]]] = defaultdict(list)
        for row in ledger:
            drawn[row.shipment_movement_id].append((row.item_id, -row.quantity_delta))
        item_rows = {
            i.id: i
            for i in (
                await self.session.execute(
                    select(ImsItem).where(ImsItem.id.in_({r.item_id for r in ledger}))
                )
            ).scalars()
        }
        return drawn, item_rows

    async def _restore(
        self,
        shipment: Shipment,
        state: ImsShipmentStock,
        warehouse: Warehouse,
        original: ImsShipmentMovement,
        quantity: int,
        *,
        drawn: dict[uuid.UUID, list[tuple[uuid.UUID, int]]],
        item_rows: dict[uuid.UUID, ImsItem],
        locked: dict,
        reference: str,
        now: datetime,
        actor_id: uuid.UUID | None,
        event_text: str,
    ) -> None:
        """One restoration movement against one deduction, refilling the same
        stock records it drew from. Its unique key rejects a second one."""
        restoration = ImsShipmentMovement(
            id=uuid.uuid4(),
            idempotency_key=(
                f"{shipment.id}:{warehouse.id}:{original.product_key}:{KIND_RESTORATION}"
            ),
            movement_kind=KIND_RESTORATION,
            shipment_id=shipment.id,
            order_id=shipment.order_id,
            awb=shipment.awb,
            warehouse_id=warehouse.id,
            product_key=original.product_key,
            ims_item_id=original.ims_item_id,
            quantity=quantity,
            count_unit=original.count_unit,
            sku_breakdown=original.sku_breakdown,
            original_movement_id=original.id,
            courier_event_at=state.rto_delivered_at,
            actor_user_id=actor_id,
        )
        self.session.add(restoration)
        await self.session.flush()
        left = quantity
        # Refill in the order stock was drawn (`_product_items`): the mapped
        # record first, then the other pack sizes by rank.
        for item_id, amount in sorted(
            drawn[original.id],
            key=lambda d, first=original.ims_item_id: (
                d[0] != first,
                ims_catalog.pack_rank(item_rows[d[0]].sku),
                item_rows[d[0]].name,
            ),
        ):
            take = min(amount, left)
            if not take:
                continue
            self.ims._move(  # noqa: SLF001
                locked[(warehouse.id, item_id)],
                take,
                "shipment_return_in",
                item=item_rows[item_id],
                reference_no=reference,
                occurred_at=now,
                notes=self._note(event_text, shipment),
                shipment_movement_id=restoration.id,
            )
            left -= take
        if left:
            raise ConflictError(
                "The ledger does not account for the deducted quantity; nothing was restored."
            )

    async def _auto_credit(
        self,
        state: ImsShipmentStock,
        shipment: Shipment,
        returned: _Scan,
        moved: list[ImsShipmentMovement],
    ) -> None:
        """Courier RTO Delivered: credit back exactly what was deducted for this
        AWB, once, into warehouse 402. Anything doubtful is held (the parcel
        stays awaiting return with a reason) and staff can still record it."""

        def hold(reason: str, detail: dict | None = None) -> None:
            self._set(state, STOCK_AWAITING_RETURN, reason, detail)

        begin = start_at()
        assert begin is not None
        if not returned.courier_timed:
            return hold("rto_time_unproven")
        if returned.event.event_timestamp < begin:
            return hold("rto_before_start")
        deductions = {m.id: m for m in moved if m.movement_kind == KIND_DEDUCTION}
        restored = {
            m.original_movement_id for m in moved if m.movement_kind == KIND_RESTORATION
        }
        if restored:
            # Only staff `confirm_return` restores otherwise, and it sets
            # return_confirmed_at; a restoration without it is never topped up.
            return hold("rto_partly_restored")
        warehouse = await warehouse_402(self.session)
        if warehouse is None:
            return hold("warehouse_402_unavailable")
        if any(m.warehouse_id != warehouse.id for m in deductions.values()):
            return hold("rto_other_warehouse")
        if state.contents_confirmed_by is None:
            # Contents taken from the OMS order: only reliable while the order
            # still has this one AWB.
            others = await self.session.scalar(
                select(func.count())
                .select_from(Shipment)
                .where(Shipment.order_id == shipment.order_id, Shipment.id != shipment.id)
            )
            if others:
                return hold("rto_multi_parcel_order")
        drawn, item_rows = await self._drawn(deductions)
        if any(sum(n for _, n in drawn[m.id]) != m.quantity for m in deductions.values()):
            return hold("rto_ledger_mismatch")
        inactive = sorted({display_name(i) for i in item_rows.values() if not i.is_active})
        if inactive:
            return hold("rto_item_inactive", {"products": inactive})

        state.rto_delivered_at = state.rto_delivered_at or returned.event.event_timestamp
        locked = await self.ims._lock_balances(  # noqa: SLF001
            (warehouse.id, item_id) for rows in drawn.values() for item_id, _ in rows
        )
        now = datetime.now(UTC)
        reference = new_reference("RTO")
        for original in sorted(deductions.values(), key=lambda m: m.product_key):
            await self._restore(
                shipment, state, warehouse, original, original.quantity,
                drawn=drawn, item_rows=item_rows, locked=locked, reference=reference,
                now=now, actor_id=None, event_text="RTO Delivered (automatic)",
            )
        state.return_confirmed_by = None
        state.return_confirmed_at = now
        state.return_notes = AUTO_RETURN_NOTE
        self._set(state, STOCK_RETURN_CONFIRMED, AUTO_RETURN)
        await self.audit.record(
            user=None,
            action="ims.shipment_return_credited_automatically",
            entity_type="shipment",
            entity_id=str(shipment.id),
            new_value={
                "reference_no": reference,
                "awb": shipment.awb,
                "warehouse_id": str(warehouse.id),
                "rto_delivered_at": returned.event.event_timestamp.isoformat(),
                "products": [
                    {"product": m.product_key, "units": m.quantity, "unit": m.count_unit}
                    for m in sorted(deductions.values(), key=lambda m: m.product_key)
                ],
            },
        )

    async def credit_pre_count_return(
        self, shipment_id: uuid.UUID, counted_at: datetime, *, apply: bool
    ) -> dict[str, Any]:
        """Return of a parcel that left the warehouse BEFORE the opening stock
        count. The count never held those goods and nothing was deducted, so the
        courier's RTO Delivered brings real extra stock into warehouse 402: the
        same SKUs and units the sale would have deducted, once. Anything doubtful
        is held and reported, never guessed. With apply=False nothing is written."""
        out: dict[str, Any] = {"shipment_id": str(shipment_id), "result": "held"}

        def held(reason: str) -> dict[str, Any]:
            out["reason"] = reason
            return out

        begin = start_at()
        if begin is None:
            raise ValidationError("IMS_SHIPMENT_STOCK_START_AT must be configured")
        shipment = await self._shipment(shipment_id)
        out["awb"] = shipment.awb
        events = await self._events(shipment_id)
        if not self._is_courier_shipment(shipment, events):
            return held("not_a_courier_shipment")
        scans = self._scans(events)
        returned = _first(scans, ShipmentStatus.RTO_DELIVERED)
        if returned is None or not returned.courier_timed:
            return held("rto_time_unproven")
        if returned.event.event_timestamp < begin:
            return held("rto_before_start")
        # A preview takes no lock and writes nothing, so it can run read-only.
        state = await self._lock(shipment) if apply else await self._state(shipment.id)
        moved = await self._movements(shipment.id)
        if any(m.movement_kind == KIND_PRE_COUNT_RETURN for m in moved):
            out["result"] = "already_credited"
            return out
        if moved:
            return held("stock_already_moved")
        if state is not None and (
            state.return_confirmed_at is not None or state.manual_handled_at is not None
        ):
            return held("return_already_recorded")
        left = [
            s.event.event_timestamp
            for s in scans
            if s.courier_timed
            and s.status in _LEFT_WAREHOUSE
            and s.status != ShipmentStatus.RTO_DELIVERED  # the return is no proof of leaving
        ]
        if shipment.pickup_date is not None:
            left.append(shipment.pickup_date)
        if not left:
            return held("no_proof_it_left_before_count")
        out["left_at"] = _iso(min(left))
        if min(left) >= counted_at:
            return held("left_after_count")
        others = await self.session.scalar(
            select(func.count())
            .select_from(Shipment)
            .where(Shipment.order_id == shipment.order_id, Shipment.id != shipment.id)
        )
        if (
            others
            or await self._allocated_elsewhere(shipment.order_id, shipment.id)
            or await self._other_parcels_on_record(shipment)
        ):
            return held("order_has_other_parcels")
        items = await self._items_of_order(shipment.order_id)
        if not items or any(not (i.sku or "").strip() or i.quantity <= 0 for i in items):
            return held("line_without_sku")
        skus = {i.sku.strip() for i in items}
        rules = await self._active_rules(skus)
        unmapped = sorted(skus - set(rules))
        if unmapped:
            out["skus"] = unmapped
            return held("sku_not_approved")
        rule_items = {
            i.id: i
            for i in (
                await self.session.execute(
                    select(ImsItem).where(
                        ImsItem.id.in_({r.ims_item_id for rs in rules.values() for r in rs})
                    )
                )
            ).scalars()
        }
        blocked = await inactive_keys(self.session)
        if any(
            not i.is_active or i.kind != KIND_FINISHED or sku_key(i.sku) in blocked
            for i in rule_items.values()
        ) or any(sku_key(sku) in blocked for sku in rules):
            return held("mapped_item_inactive")
        plan: dict[str, dict[str, Any]] = {}
        for line in items:
            for rule in rules[line.sku.strip()]:
                item = rule_items[rule.ims_item_id]
                entry = plan.setdefault(
                    group_key(item),
                    {"item": item, "quantity": 0, "unit": rule.count_unit, "breakdown": []},
                )
                if entry["unit"].casefold() != rule.count_unit.casefold():
                    return held("conflicting_count_units")
                units = line.quantity * rule.units_per_sale
                entry["quantity"] += units
                entry["breakdown"].append(
                    {
                        "sku": line.sku.strip(),
                        "order_item_id": str(line.id),
                        "sold_quantity": line.quantity,
                        "units_per_sale": rule.units_per_sale,
                        "units": units,
                        "rule_id": str(rule.id),
                    }
                )
        warehouse = await warehouse_402(self.session)
        if warehouse is None:
            return held("warehouse_402_unavailable")
        out["products"] = [
            {"product": k, "sku": e["item"].sku, "units": e["quantity"], "unit": e["unit"]}
            for k, e in sorted(plan.items())
        ]
        out["rto_delivered_at"] = _iso(returned.event.event_timestamp)
        if not apply:
            out["result"] = "would_credit"
            return out
        locked = await self.ims._lock_balances(  # noqa: SLF001
            (warehouse.id, e["item"].id) for e in plan.values()
        )
        now = datetime.now(UTC)
        reference = new_reference("RTO")
        for key, entry in sorted(plan.items()):
            movement = ImsShipmentMovement(
                id=uuid.uuid4(),
                idempotency_key=f"{shipment.id}:{warehouse.id}:{key}:{KIND_PRE_COUNT_RETURN}",
                movement_kind=KIND_PRE_COUNT_RETURN,
                shipment_id=shipment.id,
                order_id=shipment.order_id,
                awb=shipment.awb,
                warehouse_id=warehouse.id,
                product_key=key,
                ims_item_id=entry["item"].id,
                quantity=entry["quantity"],
                count_unit=entry["unit"],
                sku_breakdown=entry["breakdown"],
                trigger_event_id=returned.event.id,
                courier_event_at=returned.event.event_timestamp,
                actor_user_id=self.actor.id if self.actor else None,
            )
            self.session.add(movement)
            await self.session.flush()  # the unique key rejects a second credit here
            self.ims._move(  # noqa: SLF001
                locked[(warehouse.id, entry["item"].id)],
                entry["quantity"],
                "shipment_return_in",
                item=entry["item"],
                reference_no=reference,
                occurred_at=now,
                notes=self._note("RTO Delivered (parcel left before the opening count)", shipment),
                shipment_movement_id=movement.id,
            )
        state.rto_delivered_at = returned.event.event_timestamp
        state.return_confirmed_by = None
        state.return_confirmed_at = now
        state.return_notes = PRE_COUNT_NOTE
        self._set(state, STOCK_RETURN_CONFIRMED, PRE_COUNT_RETURN)
        await self.audit.record(
            user=self.actor,
            action="ims.shipment_pre_count_return_credited",
            entity_type="shipment",
            entity_id=str(shipment.id),
            new_value={
                "reference_no": reference,
                "awb": shipment.awb,
                "warehouse_id": str(warehouse.id),
                "left_at": out["left_at"],
                "counted_at": counted_at.isoformat(),
                "rto_delivered_at": out["rto_delivered_at"],
                "products": out["products"],
            },
        )
        out["result"] = "credited"
        out["reference_no"] = reference
        return out

    async def confirm_return(
        self,
        shipment_id: uuid.UUID,
        lines: list[dict[str, Any]],
        notes: str | None = None,
        *,
        warehouse_id: uuid.UUID | None = None,
    ) -> dict[str, Any]:
        """The one final receipt for a returned parcel. Restores only the
        sellable units, into warehouse 402 only, linked to the original
        deduction. The same stock records the units were drawn from are
        refilled."""
        if self.actor is None:
            raise ValidationError("A signed-in user must confirm a return.")
        try:
            shipment = await self._shipment(shipment_id)
            state = await self._lock(shipment)
            if state.return_confirmed_at is not None:
                raise ConflictError("This return has already been confirmed.")
            returned = rto_delivered_event(shipment, await self._events(shipment_id))
            if returned is None:
                raise ConflictError("The courier has not reported RTO Delivered for this shipment.")
            state.rto_delivered_at = state.rto_delivered_at or returned.event_timestamp
            deductions = {
                m.id: m
                for m in await self._movements(shipment_id)
                if m.movement_kind == KIND_DEDUCTION
            }
            if not deductions:
                raise ConflictError(
                    "No stock was deducted for this shipment, so there is nothing to restore."
                )
            ids = [line["movement_id"] for line in lines]
            if len(set(ids)) != len(ids) or set(ids) != set(deductions):
                raise ValidationError(
                    "Confirm every deducted product exactly once, entering 0 where "
                    "nothing was received."
                )
            for line in lines:
                sellable, damaged = line["sellable_quantity"], line["damaged_quantity"]
                for value in (sellable, damaged):
                    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                        raise ValidationError("Quantities must be whole numbers, 0 or more.")
                deducted = deductions[line["movement_id"]].quantity
                if sellable + damaged > deducted:
                    raise ConflictError(
                        f"Sellable plus damaged ({sellable + damaged}) is more than the "
                        f"{deducted} units deducted."
                    )
            warehouse = await warehouse_402(self.session)
            if warehouse is None:
                raise ConflictError("Warehouse 402 is missing or inactive; the return is held.")
            _require_402(warehouse, warehouse_id)
            if any(m.warehouse_id != warehouse.id for m in deductions.values()):
                # Only possible for a deduction made by an earlier version in
                # another warehouse: never credited to 402, a person looks.
                raise ConflictError(
                    "This parcel was deducted from a warehouse other than 402, so its return "
                    "is held for review and nothing was credited."
                )

            drawn, item_rows = await self._drawn(deductions)
            inactive = [display_name(i) for i in item_rows.values() if not i.is_active]
            if inactive:
                raise ConflictError(
                    f"The stock record for {', '.join(sorted(set(inactive)))} is inactive. "
                    "Reactivate it, then confirm the return."
                )
            locked = await self.ims._lock_balances(  # noqa: SLF001
                (warehouse.id, item_id) for rows in drawn.values() for item_id, _ in rows
            )

            now = datetime.now(UTC)
            reference = new_reference("RTO")
            summary = []
            for line in sorted(lines, key=lambda x: deductions[x["movement_id"]].product_key):
                original = deductions[line["movement_id"]]
                sellable, damaged = line["sellable_quantity"], line["damaged_quantity"]
                missing = original.quantity - sellable - damaged
                self.session.add(
                    ImsShipmentReturnLine(
                        shipment_id=shipment.id,
                        deduction_movement_id=original.id,
                        sellable_quantity=sellable,
                        damaged_quantity=damaged,
                        not_received_quantity=missing,
                        confirmed_by=self.actor.id,
                        confirmed_at=now,
                    )
                )
                summary.append(
                    {
                        "product": original.product_key,
                        "sellable": sellable,
                        "damaged": damaged,
                        "not_received": missing,
                    }
                )
                if sellable == 0:
                    continue
                await self._restore(
                    shipment, state, warehouse, original, sellable,
                    drawn=drawn, item_rows=item_rows, locked=locked, reference=reference,
                    now=now, actor_id=self.actor.id, event_text="Return received",
                )
            state.return_confirmed_by = self.actor.id
            state.return_confirmed_at = now
            state.return_notes = (notes or "").strip() or None
            state.last_evaluated_at = now
            self._set(state, STOCK_RETURN_CONFIRMED)
            await self.audit.record(
                user=self.actor,
                action="ims.shipment_return_confirmed",
                entity_type="shipment",
                entity_id=str(shipment.id),
                new_value={
                    "reference_no": reference,
                    "awb": shipment.awb,
                    "receiving_warehouse_id": str(warehouse.id),
                    "lines": summary,
                },
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError("This return was already confirmed.") from exc
        except Exception:
            await self.session.rollback()
            raise
        return await self.detail(shipment_id)

    # ------------------------------------------------ staff: manual handling
    async def mark_handled_manually(self, shipment_id: uuid.UUID, note: str) -> dict[str, Any]:
        """For a flagged parcel whose stock staff correct themselves. Final:
        without it a late scan could deduct the same parcel a second time."""
        if self.actor is None:
            raise ValidationError("A signed-in user is required.")
        note = (note or "").strip()
        if len(note) < 3:
            raise ValidationError("Write what was done by hand.")
        try:
            shipment = await self._shipment(shipment_id)
            if not self._is_courier_shipment(shipment, await self._events(shipment_id)):
                raise ValidationError("Only Shiprocket and NimbusPost shipments are handled here.")
            state = await self._lock(shipment)
            if state.manual_handled_at is not None:
                raise ConflictError("This shipment is already marked as handled manually.")
            if any(m.movement_kind == KIND_DEDUCTION for m in await self._movements(shipment_id)):
                raise ConflictError(
                    "Stock was already deducted automatically. Use the return receipt, or "
                    "an IMS stock adjustment for anything else."
                )
            if state.return_confirmed_at is not None:
                raise ConflictError("This parcel's return has already been received.")
            now = datetime.now(UTC)
            state.manual_handled_by = self.actor.id
            state.manual_handled_at = now
            state.manual_note = note[:2000]
            state.last_evaluated_at = now
            self._set(state, STOCK_NOT_ELIGIBLE, "handled_manually")
            await self.audit.record(
                user=self.actor,
                action="ims.shipment_stock_handled_manually",
                entity_type="shipment",
                entity_id=str(shipment.id),
                new_value={"note": note[:2000], "awb": shipment.awb},
            )
            await self.session.commit()
        except Exception:
            await self.session.rollback()
            raise
        return await self.detail(shipment_id)

    # ------------------------------------------------------------- queries
    async def list_shipments(
        self, *, view: str = "action", q: str | None = None, page: int = 1, page_size: int = 25
    ) -> dict[str, Any]:
        stmt = select(ImsShipmentStock, Order.order_number).outerjoin(
            Order, Order.id == ImsShipmentStock.order_id
        )
        if view == "action":
            stmt = stmt.where(
                or_(
                    ImsShipmentStock.status.in_(ACTION_STATUSES),
                    (ImsShipmentStock.status == STOCK_AWAITING_TRIGGER)
                    & ImsShipmentStock.contents_confirmed_at.is_(None),
                )
            )
        elif view != "all":
            stmt = stmt.where(ImsShipmentStock.status == view)
        if q and q.strip():
            like = f"%{q.strip()}%"
            stmt = stmt.where(or_(ImsShipmentStock.awb.ilike(like), Order.order_number.ilike(like)))
        total = (
            await self.session.execute(select(func.count()).select_from(stmt.subquery()))
        ).scalar_one()
        rows = (
            await self.session.execute(
                stmt.order_by(ImsShipmentStock.updated_at.desc(), ImsShipmentStock.id)
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        ).all()
        counts = dict(
            (
                await self.session.execute(
                    select(ImsShipmentStock.status, func.count()).group_by(ImsShipmentStock.status)
                )
            ).all()
        )
        return {
            "items": [self._state_dict(s, number) for s, number in rows],
            "total_items": total,
            "page": page,
            "page_size": page_size,
            "counts": counts,
        }

    async def lookup(self, q: str) -> list[dict[str, Any]]:
        """Courier shipments by AWB or order number, including ones not yet
        tracked here, so contents can be confirmed before delivery."""
        needle = q.strip()
        if len(needle) < 3:
            raise ValidationError("Enter at least 3 characters of an AWB or order number.")
        like = f"%{needle}%"
        rows = (
            await self.session.execute(
                select(Shipment, Order.order_number)
                .join(Order, Order.id == Shipment.order_id)
                .where(
                    or_(Shipment.awb.ilike(like), Order.order_number.ilike(like)),
                    or_(
                        Shipment.source_system.in_(_COURIER_SOURCE_SYSTEMS),
                        Shipment.shiprocket_shipment_id.is_not(None),
                    ),
                )
                .order_by(Shipment.created_at.desc())
                .limit(20)
            )
        ).all()
        return [
            {
                "shipment_id": str(s.id),
                "awb": s.awb,
                "order_number": number,
                "courier_status": s.current_status.value,
            }
            for s, number in rows
        ]

    @staticmethod
    def _state_dict(state: ImsShipmentStock, order_number: str | None) -> dict[str, Any]:
        return {
            "shipment_id": str(state.shipment_id),
            "order_id": str(state.order_id),
            "order_number": order_number,
            "awb": state.awb,
            "status": state.status,
            "reason_code": state.reason_code,
            "reason_detail": state.reason_detail,
            "contents_confirmed_at": _iso(state.contents_confirmed_at),
            "ofd_at": _iso(state.ofd_at),
            "deducted_at": _iso(state.deducted_at),
            "rto_delivered_at": _iso(state.rto_delivered_at),
            "return_confirmed_at": _iso(state.return_confirmed_at),
            "return_notes": state.return_notes,
            "manual_handled_at": _iso(state.manual_handled_at),
            "manual_note": state.manual_note,
            "source_warehouse_id": str(state.source_warehouse_id)
            if state.source_warehouse_id
            else None,
        }

    async def detail(self, shipment_id: uuid.UUID) -> dict[str, Any]:
        shipment = await self._shipment(shipment_id)
        events = await self._events(shipment_id)
        if not self._is_courier_shipment(shipment, events):
            raise ValidationError("Only Shiprocket and NimbusPost shipments are handled here.")
        state = await self._state(shipment_id)
        order = (
            await self.session.execute(select(Order).where(Order.id == shipment.order_id))
        ).scalar_one()
        items = await self._items_of_order(shipment.order_id)
        allocation = {a.order_item_id: a.quantity for a in await self._allocation(shipment_id)}
        elsewhere = await self._allocated_elsewhere(shipment.order_id, shipment.id)
        rules = await self._active_rules({i.sku.strip() for i in items})
        movements = await self._movements(shipment_id)
        names = {
            i.id: display_name(i)
            for i in (
                await self.session.execute(
                    select(ImsItem).where(
                        ImsItem.id.in_(
                            {m.ims_item_id for m in movements}
                            | {r.ims_item_id for rs in rules.values() for r in rs}
                        )
                    )
                )
            ).scalars()
        }
        returns = {
            r.deduction_movement_id: r
            for r in (
                await self.session.execute(
                    select(ImsShipmentReturnLine).where(
                        ImsShipmentReturnLine.shipment_id == shipment_id
                    )
                )
            ).scalars()
        }
        shipment_count = (
            await self.session.execute(
                select(func.count())
                .select_from(Shipment)
                .where(
                    Shipment.order_id == shipment.order_id,
                    Shipment.current_status != ShipmentStatus.CANCELLED,
                )
            )
        ).scalar_one()
        deducted = any(m.movement_kind == KIND_DEDUCTION for m in movements)
        received = bool(state and state.return_confirmed_at)
        manual = bool(state and state.manual_handled_at)
        returned = rto_delivered_event(shipment, events)
        describable = returned is not None and is_nimbuspost_shipment(shipment, events)

        item_rows = []
        for item in items:
            remaining = max(item.quantity - elsewhere.get(item.id, 0), 0)
            item_rows.append(
                {
                    "order_item_id": str(item.id),
                    "sku": item.sku,
                    "product_name": item.product_name,
                    "ordered_quantity": item.quantity,
                    "confirmed_on_other_awbs": elsewhere.get(item.id, 0),
                    "remaining_quantity": remaining,
                    "confirmed_quantity": allocation.get(item.id),
                    # A starting point for staff on a single-AWB order only. It
                    # is never used until a person confirms it.
                    "suggested_quantity": remaining if shipment_count == 1 else None,
                    "conversions": [
                        {
                            "product": names.get(r.ims_item_id),
                            "units_per_sale": r.units_per_sale,
                            "count_unit": r.count_unit,
                        }
                        for r in rules.get(item.sku.strip(), [])
                    ],
                }
            )
        base = (
            self._state_dict(state, order.order_number)
            if state is not None
            else {
                "shipment_id": str(shipment.id),
                "order_id": str(shipment.order_id),
                "order_number": order.order_number,
                "awb": shipment.awb,
                "status": None,
                "reason_code": None,
                "reason_detail": None,
                "contents_confirmed_at": None,
                "ofd_at": None,
                "deducted_at": None,
                "rto_delivered_at": None,
                "return_confirmed_at": None,
                "return_notes": None,
                "manual_handled_at": None,
                "manual_note": None,
                "source_warehouse_id": None,
            }
        )
        source, basis = await supplying_warehouse(self.session, state)
        return {
            **base,
            "source_warehouse": {
                "id": str(source.id) if source else None,
                "code": source.code if source else None,
                "name": source.name if source else None,
                "basis": basis,
            },
            "courier_status": shipment.current_status.value,
            "active_shipments_for_order": shipment_count,
            "contents_locked": deducted or received or (manual and not describable),
            "can_mark_manual": not (deducted or received or manual),
            "can_confirm_return": bool(
                deducted and state is not None and not received and returned is not None
            ),
            "order_items": item_rows,
            "movements": [
                {
                    "movement_id": str(m.id),
                    "kind": m.movement_kind,
                    "product": names.get(m.ims_item_id, m.product_key),
                    "quantity": m.quantity,
                    "count_unit": m.count_unit,
                    "skus": sorted({b["sku"] for b in m.sku_breakdown}),
                    "created_at": _iso(m.created_at),
                    "return": (
                        {
                            "sellable_quantity": returns[m.id].sellable_quantity,
                            "damaged_quantity": returns[m.id].damaged_quantity,
                            "not_received_quantity": returns[m.id].not_received_quantity,
                        }
                        if m.id in returns
                        else None
                    ),
                }
                for m in movements
            ],
            "events": [
                {
                    "status": e.status,
                    "source": e.source,
                    "event_timestamp": _iso(e.event_timestamp),
                    "counts_for_stock": scan_status(e) in _RELEVANT,
                    "meaning": (m.value if (m := scan_status(e)) else None),
                }
                for e in reversed(events)
            ],
        }

    # ------------------------------------------------------- audit history
    async def movement_history(
        self,
        *,
        shipment_id: uuid.UUID | None = None,
        q: str | None = None,
        kind: str | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        page: int = 1,
        page_size: int = 50,
    ) -> dict[str, Any]:
        """One row per stock record changed by a shipment, newest first, read
        from the append-only ledger and its shipment movement. Warehouse 402
        only. Nothing is derived from courier status: a row exists only when
        stock actually moved.

        `kind`: "deduction" or "restoration" (a confirmed RTO receipt). Dates are
        IST calendar days. `q` searches order number, AWB, product and SKU.
        Previous/new stock are that warehouse 402 stock record's own balance.
        A product held under several pack-size records has one row per record
        that changed. `totals` cover the same filtered set."""
        if kind not in (None, KIND_DEDUCTION, KIND_RESTORATION):
            raise ValidationError("kind must be 'deduction' or 'restoration'.")
        stmt = (
            select(
                ImsLedger,
                ImsShipmentMovement,
                ImsItem,
                Order.order_number,
                Warehouse.code,
                Shipment.source_system,
            )
            .join(ImsShipmentMovement, ImsShipmentMovement.id == ImsLedger.shipment_movement_id)
            .join(ImsItem, ImsItem.id == ImsLedger.item_id)
            .join(Warehouse, Warehouse.id == ImsLedger.warehouse_id)
            .outerjoin(Order, Order.id == ImsShipmentMovement.order_id)
            .outerjoin(Shipment, Shipment.id == ImsShipmentMovement.shipment_id)
            .where(Warehouse.code == WAREHOUSE_CODE)
        )
        if shipment_id:
            stmt = stmt.where(ImsShipmentMovement.shipment_id == shipment_id)
        if kind:
            stmt = stmt.where(ImsShipmentMovement.movement_kind == kind)
        if date_from:
            stmt = stmt.where(ImsLedger.occurred_at >= ist_day_bounds_for_date(date_from)[0])
        if date_to:
            stmt = stmt.where(ImsLedger.occurred_at < ist_day_bounds_for_date(date_to)[1])
        if q and q.strip():
            like = f"%{q.strip()}%"
            stmt = stmt.where(
                or_(
                    ImsShipmentMovement.awb.ilike(like),
                    Order.order_number.ilike(like),
                    ImsItem.name.ilike(like),
                    ImsItem.sku.ilike(like),
                )
            )
        ids = stmt.with_only_columns(ImsLedger.id)
        total = (
            await self.session.execute(select(func.count()).select_from(ids.subquery()))
        ).scalar_one()
        deducted, added = (
            await self.session.execute(
                select(
                    func.coalesce(
                        func.sum(
                            case((ImsLedger.quantity_delta < 0, -ImsLedger.quantity_delta), else_=0)
                        ),
                        0,
                    ),
                    func.coalesce(
                        func.sum(
                            case((ImsLedger.quantity_delta > 0, ImsLedger.quantity_delta), else_=0)
                        ),
                        0,
                    ),
                ).where(ImsLedger.id.in_(ids))
            )
        ).one()
        rows = (
            await self.session.execute(
                stmt.order_by(ImsLedger.occurred_at.desc(), ImsLedger.id)
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        ).all()
        movements = [r[1] for r in rows]
        line_ids = {uuid.UUID(b["order_item_id"]) for m in movements for b in m.sku_breakdown}
        # The OMS product each sold line belongs to, when it is linked.
        oms_products = dict(
            (
                await self.session.execute(
                    select(OrderItem.id, ProductVariant.product_id)
                    .join(ProductVariant, ProductVariant.id == OrderItem.product_variant_id)
                    .where(OrderItem.id.in_(line_ids))
                )
            ).all()
        )
        triggers = dict(
            (
                await self.session.execute(
                    select(ShipmentEvent.id, ShipmentEvent.source).where(
                        ShipmentEvent.id.in_(
                            {m.trigger_event_id for m in movements if m.trigger_event_id}
                        )
                    )
                )
            ).all()
        )
        actors = await self.ims._names(  # noqa: SLF001
            {row[0].actor_user_id for row in rows} - {None}
        )
        # A restoration points back at the deduction it returns.
        originals = {m.original_movement_id for m in movements if m.original_movement_id}
        original_refs: dict[uuid.UUID, str | None] = {}
        if originals:
            original_refs = dict(
                (
                    await self.session.execute(
                        select(ImsLedger.shipment_movement_id, func.min(ImsLedger.reference_no))
                        .where(ImsLedger.shipment_movement_id.in_(originals))
                        .group_by(ImsLedger.shipment_movement_id)
                    )
                ).all()
            )
        return {
            "items": [
                {
                    "ledger_id": str(ledger.id),
                    "original_movement_id": str(movement.original_movement_id)
                    if movement.original_movement_id
                    else None,
                    "original_reference_no": original_refs.get(movement.original_movement_id),
                    "movement_id": str(movement.id),
                    "event_type": ledger.movement_type,
                    "trigger": triggers.get(movement.trigger_event_id)
                    if movement.movement_kind == KIND_DEDUCTION
                    else "staff_return_receipt",
                    "order_id": str(movement.order_id),
                    "order_number": order_number,
                    "shipment_id": str(movement.shipment_id),
                    "awb": movement.awb,
                    "product_id": str(item.id),
                    "product": display_name(item),
                    "oms_product_ids": sorted(
                        {
                            str(oms_products[uuid.UUID(b["order_item_id"])])
                            for b in movement.sku_breakdown
                            if uuid.UUID(b["order_item_id"]) in oms_products
                        }
                    ),
                    "skus": sorted({b["sku"] for b in movement.sku_breakdown}),
                    "sku": item.sku,
                    "kind": movement.movement_kind,
                    "courier": COURIER_LABEL.get(
                        str(getattr(source_system, "value", source_system))
                    ),
                    "looks_like_test_data": looks_like_test_data(order_number, movement.awb),
                    "warehouse_id": str(ledger.warehouse_id),
                    "warehouse_code": code,
                    "quantity": abs(ledger.quantity_delta),
                    "quantity_change": ledger.quantity_delta,
                    "count_unit": movement.count_unit,
                    "previous_stock": ledger.quantity_before,
                    "new_stock": ledger.quantity_after,
                    "reference_no": ledger.reference_no,
                    "actor": actors.get(ledger.actor_user_id),
                    "courier_event_at": _iso(movement.courier_event_at),
                    "occurred_at": _iso(ledger.occurred_at),
                }
                for ledger, movement, item, order_number, code, source_system in rows
            ],
            "total_items": total,
            "totals": {"deducted_units": int(deducted), "added_units": int(added)},
            "page": page,
            "page_size": page_size,
        }

    async def history_summary(self) -> dict[str, Any]:
        """The few numbers for the Courier Stock Automation summary box. Cheap by
        design (grouped counts, no listings), read-only, warehouse 402 only, from
        the ledger rows that courier shipments wrote."""
        base = (
            select(
                ImsLedger.movement_type, func.count(), func.sum(func.abs(ImsLedger.quantity_delta))
            )
            .join(Warehouse, Warehouse.id == ImsLedger.warehouse_id)
            .where(
                Warehouse.code == WAREHOUSE_CODE,
                ImsLedger.shipment_movement_id.is_not(None),
            )
            .group_by(ImsLedger.movement_type)
        )
        by_type = {t: (int(n), int(u or 0)) for t, n, u in (await self.session.execute(base)).all()}
        out = by_type.get("shipment_out", (0, 0))
        back = by_type.get("shipment_return_in", (0, 0))
        awaiting = (
            await self.session.execute(
                select(func.count())
                .select_from(ImsShipmentStock)
                .where(ImsShipmentStock.status == STOCK_AWAITING_RETURN)
            )
        ).scalar_one()
        test_entries = (
            await self.session.execute(
                select(func.count())
                .select_from(ImsLedger)
                .join(ImsShipmentMovement, ImsShipmentMovement.id == ImsLedger.shipment_movement_id)
                .outerjoin(Order, Order.id == ImsShipmentMovement.order_id)
                .where(
                    or_(
                        Order.order_number.ilike("%test%"),
                        Order.order_number.ilike("%demo%"),
                        ImsShipmentMovement.awb.ilike("%test%"),
                        ImsShipmentMovement.awb.ilike("%demo%"),
                    )
                )
            )
        ).scalar_one()
        return {
            "warehouse_code": WAREHOUSE_CODE,
            "deductions": {"entries": out[0], "units": out[1]},
            "additions": {"entries": back[0], "units": back[1]},
            "awaiting_receipt": int(awaiting),
            "test_entries": int(test_entries),
        }

    # ----------------------------------------------------------- SKU rules
    async def list_sku_rules(self) -> list[dict[str, Any]]:
        """Every SKU the OMS knows (catalogue, confirmed parcels, rules), with
        its approved conversion or none."""
        names: dict[str, str] = {}
        for sku, title in (
            await self.session.execute(select(ProductVariant.sku, ProductVariant.title))
        ).all():
            names[sku.strip()] = title or ""
        for (sku,) in (
            await self.session.execute(select(ImsShipmentAllocationLine.sku).distinct())
        ).all():
            names.setdefault(sku, "")
        active = (
            (
                await self.session.execute(
                    select(ImsSkuUnitRule).where(ImsSkuUnitRule.revoked_at.is_(None))
                )
            )
            .scalars()
            .all()
        )
        by_sku: dict[str, list[ImsSkuUnitRule]] = defaultdict(list)
        for rule in active:
            by_sku[rule.sku].append(rule)
            names.setdefault(rule.sku, "")
        items = {
            i.id: i
            for i in (
                await self.session.execute(
                    select(ImsItem).where(ImsItem.id.in_({r.ims_item_id for r in active}))
                )
            ).scalars()
        }
        return [
            {
                "sku": sku,
                "variant_title": names[sku] or None,
                "approved": bool(by_sku.get(sku)),
                "components": [
                    {
                        "ims_item_id": str(r.ims_item_id),
                        "product": display_name(items[r.ims_item_id]),
                        "units_per_sale": r.units_per_sale,
                        "count_unit": r.count_unit,
                        "approved_at": _iso(r.approved_at),
                    }
                    for r in by_sku.get(sku, [])
                ],
            }
            for sku in sorted(names)
            if sku
        ]

    async def approve_sku_rule(
        self, sku: str, components: list[dict[str, Any]], note: str | None = None
    ) -> None:
        """Replace a SKU's conversion. Several components describe a kit."""
        if self.actor is None:
            raise ValidationError("A signed-in user must approve a conversion.")
        sku = sku.strip()
        if not sku:
            raise ValidationError("A SKU is required.")
        if not components:
            raise ValidationError("Add at least one product and its units per sale.")
        try:
            ids = [c["ims_item_id"] for c in components]
            if len(set(ids)) != len(ids):
                raise ValidationError("A product can appear only once for a SKU.")
            items = await self.ims._items(ids)  # noqa: SLF001
            if any(i.kind != KIND_FINISHED for i in items.values()):
                raise ValidationError("Only finished products can be mapped, not packaging.")
            if len({group_key(i) for i in items.values()}) != len(items):
                raise ValidationError(
                    "Two entries are pack sizes of the same product; add it once."
                )
            others = (
                await self.session.execute(
                    select(ImsSkuUnitRule, ImsItem)
                    .join(ImsItem, ImsItem.id == ImsSkuUnitRule.ims_item_id)
                    .where(ImsSkuUnitRule.revoked_at.is_(None), ImsSkuUnitRule.sku != sku)
                )
            ).all()
            unit_of = {group_key(item): rule.count_unit for rule, item in others}
            for component in components:
                units = component["units_per_sale"]
                unit = (component["count_unit"] or "").strip()
                if (
                    not isinstance(units, int)
                    or isinstance(units, bool)
                    or not 1 <= units <= MAX_UNITS_PER_SALE
                ):
                    raise ValidationError("Units per sale must be a whole number above zero.")
                if not unit:
                    raise ValidationError("Name the unit the IMS counts this product in.")
                item = items[component["ims_item_id"]]
                existing = unit_of.get(group_key(item))
                if existing and existing.casefold() != unit.casefold():
                    raise ConflictError(
                        f"{display_name(item)} is already counted in '{existing}' for another "
                        f"SKU. One product has one counting unit."
                    )
            previous = await self._revoke(sku)
            now = datetime.now(UTC)
            for component in components:
                self.session.add(
                    ImsSkuUnitRule(
                        sku=sku,
                        ims_item_id=component["ims_item_id"],
                        count_unit=component["count_unit"].strip(),
                        units_per_sale=component["units_per_sale"],
                        note=(note or "").strip() or None,
                        approved_by=self.actor.id,
                        approved_at=now,
                    )
                )
            await self.audit.record(
                user=self.actor,
                action="ims.sku_unit_rule_approved",
                entity_type="ims_sku_unit_rule",
                entity_id=sku,
                previous_value={"components": previous},
                new_value={
                    "components": [
                        {
                            "ims_item_id": str(c["ims_item_id"]),
                            "units_per_sale": c["units_per_sale"],
                            "count_unit": c["count_unit"].strip(),
                        }
                        for c in components
                    ]
                },
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError("This SKU was changed at the same time. Reload.") from exc
        except Exception:
            await self.session.rollback()
            raise

    async def verified_table_plan(self) -> dict[str, Any]:
        """What applying the business-verified SKU table to the stock rules would do.
        Read-only.

        Every product is counted in Outers (owner, 11 Dec 2026): its smallest pack is
        1 Outer, the next 2, the next 3; Herbal Masala bulk orders are 21 Outers
        (`ims_shopify_delivered.stock_skus`). Every SKU of a product converts to the
        one pack record that holds the product's warehouse 402 stock, else to its
        1-Outer pack record. A product is HELD when that record is missing or
        ambiguous (several records hold its stock, or the base record is
        duplicated). An approved rule that differs from the table is REPLACED."""
        from app.services.ims_shopify_delivered import PRODUCTS, STOCK_UNIT, stock_skus

        items = (
            (
                await self.session.execute(
                    select(ImsItem).where(
                        ImsItem.kind == KIND_FINISHED, ImsItem.is_active.is_(True)
                    )
                )
            )
            .scalars()
            .all()
        )
        by_sku: dict[str, list[ImsItem]] = defaultdict(list)
        for item in items:
            if item.sku:
                by_sku[item.sku.strip()].append(item)
        rules: dict[str, list[ImsSkuUnitRule]] = defaultdict(list)
        for rule in (
            await self.session.execute(
                select(ImsSkuUnitRule).where(ImsSkuUnitRule.revoked_at.is_(None))
            )
        ).scalars():
            rules[rule.sku].append(rule)
        wh = await warehouse_402(self.session)
        stocked: set[uuid.UUID] = set()
        if wh is not None:
            stocked = set(
                (
                    await self.session.execute(
                        select(ImsBalance.item_id).where(
                            ImsBalance.warehouse_id == wh.id, ImsBalance.quantity > 0
                        )
                    )
                ).scalars()
            )
        entries = []
        for product in PRODUCTS:
            base = product.skus[0][0]
            held = None
            # The stock may sit on any pack record (Herbal Masala: the 180-pack one).
            pack_records = {r.id: r for sku, _ in stock_skus(product) for r in by_sku.get(sku, [])}
            holding = [r for r in pack_records.values() if r.id in stocked]
            records = holding if holding else by_sku.get(base, [])
            if len(holding) > 1:
                held = (
                    f"{product.name} stock is split across {len(holding)} pack records "
                    f"({', '.join(sorted((r.sku or '').strip() for r in holding))}); "
                    "move it onto one record first."
                )
            elif not records:
                held = f"No active IMS stock record for {product.name} ({base})."
            elif len(records) > 1:
                held = f"{base} is on {len(records)} IMS stock records; merge them first."
            stock_sku = (records[0].sku or base).strip() if records and not held else base
            for sku, units in stock_skus(product):
                existing = rules.get(sku, [])
                state, reason = "ready", None
                if held:
                    state, reason = "held", held
                elif existing:
                    same = (
                        len(existing) == 1
                        and existing[0].ims_item_id == records[0].id
                        and existing[0].units_per_sale == units
                        and existing[0].count_unit.casefold() == STOCK_UNIT.casefold()
                    )
                    state = "approved" if same else "replace"
                    reason = (
                        None
                        if same
                        else "An approved rule differs from the verified table; it is replaced."
                    )
                entries.append(
                    {
                        "sku": sku,
                        "product": product.name,
                        "category": product.category,
                        "unit": STOCK_UNIT,
                        "units_per_sale": units,
                        "stock_sku": stock_sku,
                        "stock_item_id": str(records[0].id) if records and not held else None,
                        "state": state,
                        "reason": reason,
                    }
                )
        counts = defaultdict(int)
        for e in entries:
            counts[e["state"]] += 1
        return {"items": entries, "counts": dict(counts)}

    async def apply_verified_table(self) -> dict[str, Any]:
        """Approve every "ready" SKU of `verified_table_plan` and replace every
        differing rule ("replace"), through the normal approval (same validation,
        audit and one-unit-per-product rule; the previous rule is revoked and kept
        in the audit). Held and already approved SKUs are not touched."""
        if self.actor is None:
            raise ValidationError("A signed-in user must approve conversions.")
        plan = await self.verified_table_plan()
        approved, failed = [], []
        for entry in plan["items"]:
            if entry["state"] not in ("ready", "replace"):
                continue
            try:
                await self.approve_sku_rule(
                    entry["sku"],
                    [
                        {
                            "ims_item_id": uuid.UUID(entry["stock_item_id"]),
                            "units_per_sale": entry["units_per_sale"],
                            "count_unit": entry["unit"],
                        }
                    ],
                    "From the verified SKU table: every product counted in Outers "
                    "(owner, 11 Dec 2026).",
                )
                approved.append(entry["sku"])
            except (ConflictError, ValidationError) as exc:
                failed.append({"sku": entry["sku"], "reason": str(exc)})
        return {"approved": approved, "failed": failed, "plan": await self.verified_table_plan()}

    async def _revoke(self, sku: str) -> list[dict[str, Any]]:
        rows = (
            (
                await self.session.execute(
                    select(ImsSkuUnitRule)
                    .where(ImsSkuUnitRule.sku == sku, ImsSkuUnitRule.revoked_at.is_(None))
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        now = datetime.now(UTC)
        previous = []
        for row in rows:
            previous.append(
                {
                    "ims_item_id": str(row.ims_item_id),
                    "units_per_sale": row.units_per_sale,
                    "count_unit": row.count_unit,
                }
            )
            row.revoked_at = now
            row.revoked_by = self.actor.id if self.actor else None
        await self.session.flush()
        return previous

    async def revoke_sku_rule(self, sku: str) -> None:
        previous = await self._revoke(sku.strip())
        if not previous:
            await self.session.rollback()
            raise NotFoundError("This SKU has no approved conversion.")
        await self.audit.record(
            user=self.actor,
            action="ims.sku_unit_rule_revoked",
            entity_type="ims_sku_unit_rule",
            entity_id=sku.strip(),
            previous_value={"components": previous},
        )
        await self.session.commit()


# ------------------------------------------------------------ entry points
@dataclass(frozen=True)
class AutoReturnLine:
    """An automatic RTO credit read like a staff return line: everything
    deducted came back sellable. There is no person, so no return-line row."""

    shipment_id: uuid.UUID
    deduction_movement_id: uuid.UUID
    sellable_quantity: int
    confirmed_at: datetime
    damaged_quantity: int = 0
    not_received_quantity: int = 0
    confirmed_by: uuid.UUID | None = None


async def automatic_return_lines(
    session: AsyncSession,
    *,
    warehouse_id: uuid.UUID | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    deduction_ids: Any = None,
) -> list[tuple[AutoReturnLine, ImsShipmentMovement]]:
    """(automatic credit, its deduction) for reports that read staff receipts.
    An automatic credit is a restoration with no user and no return line."""
    from sqlalchemy.orm import aliased  # noqa: PLC0415

    restoration = aliased(ImsShipmentMovement)
    stmt = (
        select(restoration, ImsShipmentMovement)
        .join(ImsShipmentMovement, ImsShipmentMovement.id == restoration.original_movement_id)
        .where(
            restoration.movement_kind == KIND_RESTORATION,
            restoration.actor_user_id.is_(None),
            ~select(ImsShipmentReturnLine.id)
            .where(ImsShipmentReturnLine.deduction_movement_id == ImsShipmentMovement.id)
            .exists(),
        )
    )
    if warehouse_id is not None:
        stmt = stmt.where(ImsShipmentMovement.warehouse_id == warehouse_id)
    if start is not None:
        stmt = stmt.where(restoration.created_at >= start)
    if end is not None:
        stmt = stmt.where(restoration.created_at < end)
    if deduction_ids is not None:
        stmt = stmt.where(ImsShipmentMovement.id.in_(list(deduction_ids)))
    return [
        (
            AutoReturnLine(
                shipment_id=deduction.shipment_id,
                deduction_movement_id=deduction.id,
                sellable_quantity=back.quantity,
                confirmed_at=back.created_at,
            ),
            deduction,
        )
        for back, deduction in (
            await session.execute(stmt.order_by(restoration.created_at, restoration.product_key))
        ).all()
    ]


async def run_shipment_stock_hook(session: AsyncSession, shipment_id: uuid.UUID) -> None:
    """Called by the Shiprocket webhook and tracking-refresh paths AFTER their
    tracking writes are committed. Runs in its own session and never raises, so
    it cannot undo or block tracking. A missed run is retried by `sweep`."""
    if not is_configured():
        return  # off: no database access at all
    try:
        async with AsyncSession(bind=session.bind, expire_on_commit=False) as own:
            await ShipmentStockService(own).reconcile(shipment_id)
    except Exception:  # noqa: BLE001 - stock must never break tracking ingestion
        logger.exception("ims_shipment_stock_failed", shipment_id=str(shipment_id))


async def sweep(session_factory: Any, *, limit: int = 500) -> dict[str, Any]:
    """Retry safety net: interrupted hooks, blocked shipments whose problem has
    since been fixed, and late events. Each shipment is its own transaction;
    the least recently evaluated go first, so none is starved."""
    if not is_configured():
        return {"skipped": "inactive", "evaluated": 0, "failed": 0}
    begin = start_at()
    assert begin is not None
    async with session_factory() as session:
        blocked_by, _ = await activation_gate(session)
    if blocked_by:
        return {"skipped": "not_confirmed", "evaluated": 0, "failed": 0}
    async with session_factory() as session:
        ids = (
            (
                await session.execute(
                    select(ShipmentEvent.shipment_id)
                    .outerjoin(
                        ImsShipmentStock,
                        ImsShipmentStock.shipment_id == ShipmentEvent.shipment_id,
                    )
                    .where(
                        relevant_event_filter(_RELEVANT),
                        or_(
                            ImsShipmentStock.id.is_(None),
                            ImsShipmentStock.status.not_in(
                                (STOCK_RETURN_CONFIRMED, STOCK_NOT_ELIGIBLE)
                            ),
                            ImsShipmentStock.reason_code == _LEGACY_NOT_ELIGIBLE,
                        ),
                    )
                    .group_by(
                        ShipmentEvent.shipment_id,
                        ImsShipmentStock.id,
                        ImsShipmentStock.status,
                        ImsShipmentStock.reason_code,
                        ImsShipmentStock.scan_count,
                        ImsShipmentStock.last_evaluated_at,
                    )
                    # Never looked at, blocked (the cause may be fixed), or new scans.
                    # Settled shipments are skipped, so they cannot starve the rest.
                    .having(
                        func.max(ShipmentEvent.created_at) >= begin,
                        or_(
                            ImsShipmentStock.id.is_(None),
                            ImsShipmentStock.status == STOCK_BLOCKED,
                            ImsShipmentStock.reason_code == _LEGACY_NOT_ELIGIBLE,
                            func.count(ShipmentEvent.id) != ImsShipmentStock.scan_count,
                        ),
                    )
                    .order_by(
                        ImsShipmentStock.last_evaluated_at.asc().nulls_first(),
                        ShipmentEvent.shipment_id,
                    )
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
    evaluated = failed = 0
    for shipment_id in ids:
        try:
            async with session_factory() as session:
                await ShipmentStockService(session).reconcile(shipment_id)
            evaluated += 1
        except Exception:  # noqa: BLE001 - one shipment must not stop the sweep
            failed += 1
            logger.exception("ims_shipment_stock_sweep_failed", shipment_id=str(shipment_id))
    return {"evaluated": evaluated, "failed": failed}
