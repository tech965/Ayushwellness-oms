"""Delivered & RTO Report: customer deliveries and returns by product and SKU,
warehouse 402.

STRICTLY READ ONLY. Nothing here writes a row or moves stock.

Sources (all already persisted):

* `shipment_events`            courier Delivered and RTO Delivered scans
* `courier_shipment_snapshots` Shiprocket's own record (`report_fetch`), see
                               `ims_delivery_sources`
* `ims_shipment_movements`     what each AWB deducted from warehouse 402, per
                               product, with the SKU breakdown staff confirmed
* `ims_shipment_return_lines`  what staff physically received back
* `ims_ledger`                 the stock rows the two above produced, used to
                               reconcile
* `ims_shipment_stock`         why a delivered shipment has no deduction

Definitions:

* **Delivered**: parcels delivered in the range (IST) whose contents are
  verified: by a warehouse 402 deduction, or else as `ims_delivery_sources`
  describes. Units without a recorded deduction are also shown separately.
  Counted once per parcel. Out for Delivery is not delivery.
* **Dates**: the first courier-timed tracking scan; otherwise the courier's
  order list; otherwise the time an untimed update arrived.
* **RTO received**: staff receipts confirmed in the range (IST), split into
  sellable and damaged. Units not received are "missing". A courier "RTO
  Delivered" is never counted as received; it is listed as awaiting.
* **Net delivered** = Delivered - RTO received (sellable + damaged).
* Quantities are in each product's approved counting unit. Different units are
  never added together.
* **Parent product**: the IMS stock product a conversion maps a SKU to (all its
  pack sizes share it). The product summary is the sum of that product's SKU
  rows, per unit.
* **Kits**: a kit SKU's units go to each component product, as the approved
  conversions say. The kit itself is not a product row, so no unit is counted
  twice. Its PACK count appears under every component, so pack counts are never
  added across SKUs or products.
* Anything that cannot be verified is an exception, never estimated. The
  courier's own pack counts are shown separately and are not stock figures.
"""

from __future__ import annotations

import uuid
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from io import BytesIO
from typing import Any

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from sqlalchemy import exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ValidationError
from app.core.timezone import ist_today, to_ist
from app.integrations.nimbuspost.normalizer import (
    NIMBUSPOST_SYNC_SOURCE,
    NIMBUSPOST_TRACKING_WEBHOOK_NORMALIZER,
)
from app.integrations.shiprocket.normalizer import (
    TRACKING_NORMALIZER,
    WEBHOOK_TRACKING_NORMALIZER,
)
from app.models.courier_snapshot import CourierShipmentSnapshot
from app.models.enums import ShipmentStatus
from app.models.ims import ImsItem, ImsLedger
from app.models.ims_rto import ImsRtoReceipt
from app.models.ims_shipment_stock import (
    KIND_DEDUCTION,
    KIND_RESTORATION,
    ImsShipmentMovement,
    ImsShipmentReturnLine,
    ImsShipmentStock,
)
from app.models.mixins import SourceSystem
from app.models.order import Order
from app.models.shipment import Shipment, ShipmentEvent
from app.services.ims_delhivery_report import DelhiveryDeliveryReport
from app.services.ims_delivery_sources import (
    BASIS_DEDUCTION,
    CourierSources,
    Parcel,
    Resolution,
    Scan,
    chunks,
    courier_scan,
    courier_view,
    ist_wall,
    status_category,
)
from app.services.ims_service import day_range_utc, display_name
from app.services.ims_shipment_stock_service import (
    NIMBUSPOST_EVENT_SOURCES,
    WAREHOUSE_CODE,
    activation_status,
    automatic_return_lines,
    relevant_event_filter,
    warehouse_402,
)

MIN_YEAR, MAX_YEAR = 2000, 2100
EXCEPTION_PREVIEW = 200
SCAN_BATCH = 500  # courier scan rows held in memory at a time
_SHIPMENT_TYPES = ("shipment_out", "shipment_return_in")
QUANTITY_FIELDS = (
    "delivered",
    "delivered_no_deduction",
    "rto_sellable",
    "rto_damaged",
    "rto_missing",
    "awaiting_receipt",
)

REASONS = {
    "not_processed": (
        "No Shiprocket record fetched, and never processed by warehouse 402 shipment stock"
    ),
    "unmatched_order": "AWB and order number not found in OMS orders",
    "split_order": "Order has several shipments; the contents of this AWB are not recorded",
    "incomplete_courier_lines": "Shiprocket order lines lack an SKU or quantity",
    "contents_mismatch": "Shiprocket order lines differ from the OMS order items",
    "handled_manually": "Stock was handled by hand by staff",
    "contents_unconfirmed": "Parcel contents were not confirmed",
    "no_deduction_recorded": "Contents confirmed, but no stock was deducted",
    "sku_not_approved": "Missing SKU mapping: no approved conversion",
    "delivered_without_pickup": "No courier pickup scan, so nothing was deducted",
    "unrecognised_courier_status": "Unrecognised courier status; held for review",
    "returned_without_deduction": "Returned without an earlier deduction",
    "dispatched_before_start": "Left the warehouse before the automation start time",
    "too_close_to_start_time": "Courier time too close to the start time to be proven after it",
    "no_reliable_pickup_scan": "No reliable pickup scan",
    "order_changed_reconfirm_contents": "Order changed; contents must be confirmed again",
    "allocation_exceeds_order": "Confirmed quantities exceed the order",
    "insufficient_stock": "Not enough warehouse 402 stock to deduct",
    "mapped_item_inactive": "The mapped stock item is inactive",
    "conflicting_count_units": "Conflicting counting units for one product",
    "warehouse_402_unavailable": "Warehouse 402 was unavailable",
    "source_warehouse_unavailable": "The supplying warehouse was unavailable",
    "cancelled_after_pickup": "Cancelled and picked up both reported",
    "other_warehouse": "Deduction recorded outside warehouse 402 (excluded)",
}
EVENT_LABELS = {"delivered": "Delivered", "courier_rto": "Courier RTO Delivered"}
DATE_SOURCES = {
    "courier_scan": "Courier tracking update",
    "tracking": "Shiprocket tracking history",
    "order_list": "Shiprocket order list",
    "arrival": "Time the update was received",
    "staff_receipt": "Staff receipt",
}


# --------------------------------------------------------------------- dates
def resolve_range(date_from: date | None, date_to: date | None) -> tuple[date, date]:
    """Default: the current IST month up to today."""
    today = ist_today()
    end = date_to or today
    start = date_from or end.replace(day=1)
    if start > end:
        raise ValidationError("'From' must not be after 'To'.")
    if start.year < MIN_YEAR or end.year > MAX_YEAR:
        raise ValidationError(f"Dates must be between {MIN_YEAR} and {MAX_YEAR}.")
    return start, end


def courier_event_ist(source: str, stored: datetime, raw: Any) -> tuple[datetime, bool]:
    """(IST wall-clock time of a scan, whether the courier supplied it).

    Shiprocket sends times without a zone, meaning IST. How such a value ends up
    in the database depends on the server's own time zone, so the courier's
    original text is read again here instead of converting the stored value.
    NimbusPost documents UTC."""
    payload = raw if isinstance(raw, dict) else {}
    if source == NIMBUSPOST_SYNC_SOURCE:
        # Pulled scans are stored only when the courier timed them.
        return ist_wall(stored), True
    if source in NIMBUSPOST_EVENT_SOURCES:
        parsed = NIMBUSPOST_TRACKING_WEBHOOK_NORMALIZER.normalize_event(payload)["event_timestamp"]
        return (ist_wall(parsed), True) if parsed else (ist_wall(stored), False)
    for normalizer in (TRACKING_NORMALIZER, WEBHOOK_TRACKING_NORMALIZER):
        parsed = normalizer.normalize_event(payload)["event_timestamp"]
        if parsed is not None:
            return (parsed if parsed.tzinfo is None else ist_wall(parsed)), True
    if source == "shiprocket_webhook":
        # No readable courier time: the webhook stored its arrival instant.
        return ist_wall(stored), False
    return stored.replace(tzinfo=None), True


def attribute_return(
    breakdown: list[dict[str, Any]], sellable: int, damaged: int, missing: int
) -> list[tuple[tuple[str, ...], int, int, int]]:
    """[(skus, sellable, damaged, missing)] for one returned product.

    The receipt is per product. It belongs to one SKU when only one SKU was in
    that deduction, or when the whole quantity had the same outcome. Otherwise
    the split between SKUs is unknown and the SKUs stay together."""
    by_sku: dict[str, int] = defaultdict(int)
    for part in breakdown:
        by_sku[part["sku"]] += int(part["units"])
    if len(by_sku) == 1:
        return [((next(iter(by_sku)),), sellable, damaged, missing)]
    total = sum(by_sku.values())
    for outcome, value in enumerate((sellable, damaged, missing)):
        if value == total == sellable + damaged + missing:
            return [
                ((sku,), *(units if i == outcome else 0 for i in range(3)))
                for sku, units in sorted(by_sku.items())
            ]
    return [(tuple(sorted(by_sku)), sellable, damaged, missing)]


def kit_order_lines(movements: Iterable[ImsShipmentMovement]) -> set[tuple[uuid.UUID, str]]:
    """(shipment, order line) pairs sold as a kit: that one line's units were
    deducted from several products. A SKU remapped to another product between
    two shipments is not a kit."""
    products: dict[tuple[uuid.UUID, str], set[str]] = defaultdict(set)
    for movement in movements:
        for part in movement.sku_breakdown:
            if part.get("order_item_id"):
                key = (movement.shipment_id, part["order_item_id"])
                products[key].add(movement.product_key)
    return {key for key, found in products.items() if len(found) > 1}


def _totals(values: dict[str, int]) -> dict[str, int]:
    out = {field: values.get(field, 0) for field in QUANTITY_FIELDS}
    out["rto_received"] = out["rto_sellable"] + out["rto_damaged"]
    out["net_delivered"] = out["delivered"] - out["rto_received"]
    return out


@dataclass(frozen=True)
class _Key:
    skus: tuple[str, ...]
    product_key: str
    unit: str  # casefolded


class DeliveryReport:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # ------------------------------------------------------------- loading
    async def _scan_candidates(
        self, status: ShipmentStatus, date_from: date, date_to: date
    ) -> set[uuid.UUID]:
        """Shipments with an OMS courier scan of `status` near the range."""
        start, end = day_range_utc(date_from, date_to)
        margin = timedelta(days=2)  # wider than any time-zone offset
        rows = await self.session.execute(
            select(ShipmentEvent.shipment_id)
            .where(
                relevant_event_filter({status}, include_history=True),
                ShipmentEvent.event_timestamp >= start - margin,
                ShipmentEvent.event_timestamp < end + margin,
            )
            .distinct()
        )
        return set(rows.scalars())

    async def _first_scans(
        self, status: ShipmentStatus, ids: Iterable[uuid.UUID]
    ) -> dict[uuid.UUID, Scan]:
        """shipment -> its FIRST scan of `status` ever. Repeats never count."""
        first: dict[uuid.UUID, Scan] = {}
        for chunk in chunks(ids):
            # Streamed: raw courier payloads can be large, and holding every
            # matching one at once can exhaust the API server's memory.
            rows = await self.session.stream(
                select(
                    ShipmentEvent.shipment_id,
                    ShipmentEvent.source,
                    ShipmentEvent.event_timestamp,
                    ShipmentEvent.raw_payload,
                )
                .where(
                    relevant_event_filter({status}, include_history=True),
                    ShipmentEvent.shipment_id.in_(chunk),
                )
                .execution_options(yield_per=SCAN_BATCH)
            )
            async for shipment_id, source, stored, raw in rows:
                at, timed = courier_event_ist(source, stored, raw)
                best = first.get(shipment_id)
                # A courier-supplied time always beats an arrival time.
                if best is None or (not timed, at) < (not best.courier_timed, best.at):
                    first[shipment_id] = Scan(at, timed, "courier_scan" if timed else "arrival")
        return first

    async def _movements(
        self, column: Any, ids: Iterable[uuid.UUID], kind: str
    ) -> list[ImsShipmentMovement]:
        out: list[ImsShipmentMovement] = []
        for chunk in chunks(ids):
            out.extend(
                (
                    await self.session.execute(
                        select(ImsShipmentMovement)
                        .where(column.in_(chunk), ImsShipmentMovement.movement_kind == kind)
                        .order_by(ImsShipmentMovement.product_key, ImsShipmentMovement.id)
                    )
                ).scalars()
            )
        return out

    async def _ledger_by_movement(self, ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, int]:
        """movement -> units its warehouse ledger rows moved (always positive)."""
        out: dict[uuid.UUID, int] = {}
        warehouse = self.warehouse_id
        for chunk in chunks(ids):
            rows = await self.session.execute(
                select(ImsLedger.shipment_movement_id, func.sum(ImsLedger.quantity_delta))
                .where(
                    ImsLedger.shipment_movement_id.in_(chunk),
                    ImsLedger.warehouse_id == warehouse,
                    ImsLedger.movement_type.in_(_SHIPMENT_TYPES),
                )
                .group_by(ImsLedger.shipment_movement_id)
            )
            out.update({movement: abs(int(total)) for movement, total in rows.all()})
        return out

    async def _reasons(self, ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, str]:
        ids = list(ids)
        found: dict[uuid.UUID, str] = dict.fromkeys(ids, "not_processed")
        for chunk in chunks(ids):
            states = await self.session.execute(
                select(ImsShipmentStock).where(ImsShipmentStock.shipment_id.in_(chunk))
            )
            for state in states.scalars():
                if state.manual_handled_at is not None:
                    code = "handled_manually"
                elif state.reason_code:
                    code = state.reason_code
                elif state.contents_confirmed_at is None:
                    code = "contents_unconfirmed"
                else:
                    code = "no_deduction_recorded"
                found[state.shipment_id] = code
        return found

    async def _undated(self, status: ShipmentStatus) -> int:
        """Courier shipments showing `status` with no courier scan: they cannot
        be dated, so they are in no date range."""
        scanned = exists().where(
            ShipmentEvent.shipment_id == Shipment.id,
            relevant_event_filter({status}, include_history=True),
        )
        return await self.session.scalar(
            select(func.count())
            .select_from(Shipment)
            .where(
                Shipment.current_status == status,
                or_(
                    Shipment.source_system.in_(
                        (SourceSystem.SHIPROCKET, SourceSystem.NIMBUSPOST)
                    ),
                    Shipment.shiprocket_shipment_id.is_not(None),
                ),
                ~scanned,
                ~exists().where(
                    CourierShipmentSnapshot.awb == Shipment.awb,
                    (
                        CourierShipmentSnapshot.delivered_at
                        if status == ShipmentStatus.DELIVERED
                        else CourierShipmentSnapshot.rto_delivered_at
                    ).is_not(None),
                ),
            )
        )

    # ---------------------------------------------------------------- main
    async def _parcels(self, date_from: date, date_to: date) -> dict[uuid.UUID, Parcel]:
        """Every parcel with a delivery or return near the range, from OMS
        courier scans and the Shiprocket snapshot, each dated once."""
        sources = CourierSources(self.session)
        parcels: dict[uuid.UUID, Parcel] = {}
        for parcel in await sources.match(await sources.snapshots_in_window(date_from, date_to)):
            parcels.setdefault(parcel.key, parcel)
        for status in (ShipmentStatus.DELIVERED, ShipmentStatus.RTO_DELIVERED):
            for sid in await self._scan_candidates(status, date_from, date_to):
                parcels.setdefault(sid, Parcel(sid, sid))
        bare = [p.key for p in parcels.values() if p.shipment_id and p.snapshot is None]
        for sid, snapshot in (await sources.snapshots_for_shipments(bare)).items():
            parcels[sid].snapshot = snapshot
        shipment_ids = [p.shipment_id for p in parcels.values() if p.shipment_id]
        for chunk in chunks([p.key for p in parcels.values() if p.shipment_id and not p.order_id]):
            rows = await self.session.execute(
                select(Shipment.id, Shipment.order_id).where(Shipment.id.in_(chunk))
            )
            for sid, order_id in rows.all():
                parcels[sid].order_id = order_id
        delivered = await self._first_scans(ShipmentStatus.DELIVERED, shipment_ids)
        returned = await self._first_scans(ShipmentStatus.RTO_DELIVERED, shipment_ids)

        def in_range(scan: Scan | None) -> Scan | None:
            return scan if scan and date_from <= scan.at.date() <= date_to else None

        for p in parcels.values():
            snap = p.snapshot
            listed = snap.delivered_at if snap else None
            if snap and status_category(snap) in ("rto_delivered", "rto_in_progress"):
                # The parcel came back: a delivery date on the order list alone
                # does not show it reached the customer.
                listed = None
            p.delivered = in_range(
                courier_scan(
                    delivered.get(p.shipment_id),
                    snap.tracking_delivered_at if snap else None,
                    listed,
                )
            )
            p.returned = in_range(
                courier_scan(
                    returned.get(p.shipment_id),
                    snap.tracking_rto_delivered_at if snap else None,
                    snap.rto_delivered_at if snap else None,
                )
            )
        return parcels

    async def build(
        self,
        *,
        date_from: date | None = None,
        date_to: date | None = None,
        include_audit: bool = False,
        full_exceptions: bool = False,
    ) -> dict[str, Any]:
        date_from, date_to = resolve_range(date_from, date_to)
        start, end = day_range_utc(date_from, date_to)
        warehouse = await warehouse_402(self.session)
        # An id that matches nothing when the warehouse is missing.
        self.warehouse_id = warehouse.id if warehouse else uuid.UUID(int=0)
        status = await activation_status(self.session)
        sources = CourierSources(self.session)

        parcels = await self._parcels(date_from, date_to)
        delivered_scans = {k: p.delivered for k, p in parcels.items() if p.delivered}
        rto_scans = {k: p.returned for k, p in parcels.items() if p.returned}
        in_scope = set(delivered_scans) | set(rto_scans)

        deductions = await self._movements(
            ImsShipmentMovement.shipment_id,
            [k for k in in_scope if parcels[k].shipment_id],
            KIND_DEDUCTION,
        )
        at_402: dict[uuid.UUID, list[ImsShipmentMovement]] = defaultdict(list)
        elsewhere: set[uuid.UUID] = set()
        for movement in deductions:
            if movement.warehouse_id == self.warehouse_id:
                at_402[movement.shipment_id].append(movement)
            else:
                elsewhere.add(movement.shipment_id)
        elsewhere -= set(at_402)

        # Parcels without a deduction: verified contents, or the reason why not.
        undeducted = [
            parcels[k] for k in in_scope if k not in at_402 and k not in elsewhere
        ]
        reasons = await self._reasons(
            p.shipment_id for p in undeducted if p.shipment_id
        )
        resolved = await sources.resolve(undeducted, reasons)
        for key in elsewhere:
            resolved[key] = Resolution(code="other_warehouse")

        def contents_of(key: uuid.UUID) -> tuple[list[Any], str | None]:
            if key in at_402:
                return list(at_402[key]), BASIS_DEDUCTION
            found = resolved[key]
            return list(found.contents), found.basis

        receipts = (
            await self.session.execute(
                select(ImsShipmentReturnLine, ImsShipmentMovement)
                .join(
                    ImsShipmentMovement,
                    ImsShipmentMovement.id == ImsShipmentReturnLine.deduction_movement_id,
                )
                .where(
                    ImsShipmentReturnLine.confirmed_at >= start,
                    ImsShipmentReturnLine.confirmed_at < end,
                    ImsShipmentMovement.warehouse_id == self.warehouse_id,
                )
                .order_by(ImsShipmentReturnLine.confirmed_at, ImsShipmentMovement.product_key)
            )
        ).all()
        # Automatic RTO credits count as receipts of everything deducted.
        receipts = [
            *receipts,
            *await automatic_return_lines(
                self.session, warehouse_id=self.warehouse_id, start=start, end=end
            ),
        ]

        # Courier RTO Delivered in the range with no staff receipt (as of now).
        rto_deductions = [m for key in rto_scans for m in at_402.get(key, [])]
        received_ids: set[uuid.UUID] = set()
        for chunk in chunks(m.id for m in rto_deductions):
            received_ids.update(
                (
                    await self.session.execute(
                        select(ImsShipmentReturnLine.deduction_movement_id).where(
                            ImsShipmentReturnLine.deduction_movement_id.in_(chunk)
                        )
                    )
                ).scalars()
            )
            received_ids.update(
                line.deduction_movement_id
                for line, _ in await automatic_return_lines(self.session, deduction_ids=chunk)
            )
        awaiting: list[Any] = [m for m in rto_deductions if m.id not in received_ids]
        # Received without a deduction: not awaiting. Their quantities are in the
        # Delivered & RTO Products report; this one only counts the parcels.
        without_deduction: set[uuid.UUID] = set()
        for chunk in chunks(rto_scans):
            without_deduction.update(
                (
                    await self.session.execute(
                        select(ImsRtoReceipt.shipment_id).where(
                            ImsRtoReceipt.shipment_id.in_(chunk)
                        )
                    )
                ).scalars()
            )
        awaiting += [
            m
            for key in rto_scans
            if key not in at_402 and key not in without_deduction
            for m in resolved[key].contents
        ]

        # ------------------------------------------------------ quantities
        sums: dict[_Key, Counter] = defaultdict(Counter)
        daily: dict[tuple[date, str], Counter] = defaultdict(Counter)
        delivered_packs: Counter = Counter()
        awaiting_packs: Counter = Counter()
        pack_sizes: dict[_Key, set[int]] = defaultdict(set)
        kit_keys: set[_Key] = set()
        counted_delivered = [k for k in delivered_scans if contents_of(k)[0]]
        kit_lines = kit_order_lines(
            [
                *(m for found in at_402.values() for m in found),
                *(m for r in resolved.values() for m in r.contents),
                *(m for _, m in receipts),
            ]
        )
        units: dict[str, str] = {}
        item_of: dict[str, uuid.UUID] = {}
        entries: list[dict[str, Any]] = []  # one per parcel + SKU, for the audit

        def add(
            movement: Any,
            skus: tuple[str, ...],
            day: date,
            event: str,
            basis: str | None,
            source: str,
            **quantities: int,
        ) -> _Key:
            unit = movement.count_unit.casefold()
            units.setdefault(unit, movement.count_unit)
            item_of.setdefault(movement.product_key, movement.ims_item_id)
            key = _Key(skus, movement.product_key, unit)
            sums[key].update(quantities)
            daily[(day, unit)].update(quantities)
            for part in movement.sku_breakdown:
                if part["sku"] in skus:
                    if part.get("units_per_sale"):
                        pack_sizes[key].add(int(part["units_per_sale"]))
                    if (movement.shipment_id, part.get("order_item_id")) in kit_lines:
                        kit_keys.add(key)
            entries.append(
                {
                    "date": day,
                    "event": event,
                    "parcel": movement.shipment_id,
                    "key": key,
                    "quantities": quantities,
                    "basis": basis,
                    "date_source": source,
                    "note": "",
                }
            )
            return key

        for key_ in sorted(counted_delivered, key=lambda k: (delivered_scans[k].at, str(k))):
            scan = delivered_scans[key_]
            movements, basis = contents_of(key_)
            for movement in movements:
                for part in movement.sku_breakdown:
                    quantity = int(part["units"])
                    extra = {} if key_ in at_402 else {"delivered_no_deduction": quantity}
                    key = add(
                        movement,
                        (part["sku"],),
                        scan.at.date(),
                        "Delivered",
                        basis,
                        scan.source,
                        delivered=quantity,
                        **extra,
                    )
                    delivered_packs[key] += int(part["sold_quantity"])
                    if scan.source == "arrival":
                        entries[-1]["note"] = "Dated by the time the update was received"

        for line, movement in receipts:
            day = to_ist(line.confirmed_at).date()
            parts = attribute_return(
                movement.sku_breakdown,
                line.sellable_quantity,
                line.damaged_quantity,
                line.not_received_quantity,
            )
            for skus, sellable, damaged, missing in parts:
                add(
                    movement,
                    skus,
                    day,
                    "RTO physically received",
                    BASIS_DEDUCTION,
                    "staff_receipt",
                    rto_sellable=sellable,
                    rto_damaged=damaged,
                    rto_missing=missing,
                )
                if len(skus) > 1:
                    entries[-1]["note"] = "Split between these SKUs is not recorded"

        for movement in awaiting:
            scan = rto_scans[movement.shipment_id]
            basis = contents_of(movement.shipment_id)[1]
            for part in movement.sku_breakdown:
                key = add(
                    movement,
                    (part["sku"],),
                    scan.at.date(),
                    "Courier RTO Delivered, awaiting receipt",
                    basis,
                    scan.source,
                    awaiting_receipt=int(part["units"]),
                )
                awaiting_packs[key] += int(part["sold_quantity"])

        # ------------------------------------------------------ exceptions
        missing_delivered = [k for k in delivered_scans if k not in counted_delivered]
        missing_rto = [
            k for k in rto_scans if not contents_of(k)[0] and k not in without_deduction
        ]
        refs = await self._references(parcels, in_scope)
        exceptions = []
        summary: dict[tuple[str, str], Counter] = defaultdict(Counter)
        for event, keys, scans in (
            ("delivered", missing_delivered, delivered_scans),
            ("courier_rto", missing_rto, rto_scans),
        ):
            for key_ in keys:
                code = resolved[key_].code or "not_processed"
                snap = parcels[key_].snapshot
                lines = (
                    snap.lines if snap is not None and snap.shipments_in_order == 1 else []
                )
                packs = sum(line["quantity"] for line in lines)
                summary[(event, code)].update(shipments=1, packs=packs)
                order_number, awb = refs.get(key_, (None, None))
                exceptions.append(
                    {
                        "event": event,
                        "code": code,
                        "label": REASONS.get(code, code.replace("_", " ").capitalize()),
                        "date": scans[key_].at.date().isoformat(),
                        "awb": awb,
                        "order_number": order_number,
                        "contents": "; ".join(
                            f"{line['sku'] or '(no SKU)'} × {line['quantity']}" for line in lines
                        ),
                    }
                )
        exceptions.sort(
            key=lambda e: (e["event"], e["code"], e["date"], e["awb"] or "")
        )
        incomplete = [
            {
                "event": event,
                "code": code,
                "label": REASONS.get(code, code.replace("_", " ").capitalize()),
                "shipments": values["shipments"],
                "packs": values["packs"],
            }
            for (event, code), values in sorted(
                summary.items(), key=lambda x: (x[0][0] != "delivered", -x[1]["shipments"], x[0])
            )
        ]

        items = await self._item_names(set(item_of.values()))
        reconciliation = await self._reconcile(
            date_from,
            date_to,
            delivered=[m for k in counted_delivered for m in at_402.get(k, [])],
            receipts=[(line, movement) for line, movement in receipts],
            undeducted=[
                m for k in counted_delivered if k not in at_402 for m in resolved[k].contents
            ],
        )
        names = {key: items.get(item_id, key) for key, item_id in item_of.items()}

        rows = []
        product_sums: dict[tuple[str, str], Counter] = defaultdict(Counter)
        for key, values in sums.items():
            attributed = len(key.skus) == 1
            product_sums[(key.product_key, key.unit)].update(values)
            rows.append(
                {
                    "key": f"{'+'.join(key.skus)}|{key.product_key}|{key.unit}",
                    "product_key": key.product_key,
                    "product": names[key.product_key],
                    "sku": " + ".join(key.skus),
                    "sku_attributed": attributed,
                    "unit": units[key.unit],
                    # Packs are sold units of the SKU. Staff count returns in
                    # stock units, so returned packs are not recorded.
                    "units_per_pack": sorted(pack_sizes[key]) if attributed else [],
                    "delivered_packs": delivered_packs[key] if attributed else None,
                    "awaiting_packs": awaiting_packs[key] if attributed else None,
                    "kit_component": key in kit_keys,
                    **_totals(values),
                    "warehouse_code": WAREHOUSE_CODE,
                }
            )

        keys_of: dict[tuple[str, str], list[_Key]] = defaultdict(list)
        for key in sums:
            keys_of[(key.product_key, key.unit)].append(key)
        products = []
        for (product_key, unit), values in product_sums.items():
            keys = keys_of[(product_key, unit)]
            products.append(
                {
                    "key": f"{product_key}|{unit}",
                    "product_key": product_key,
                    "product": names[product_key],
                    "unit": units[unit],
                    "skus": sorted({sku for k in keys for sku in k.skus}),
                    "packs": [
                        {
                            "sku": k.skus[0],
                            "units_per_pack": sorted(pack_sizes[k]),
                            "delivered_packs": delivered_packs[k],
                            "awaiting_packs": awaiting_packs[k],
                            "kit_component": k in kit_keys,
                        }
                        for k in sorted(keys, key=lambda k: k.skus)
                        if len(k.skus) == 1
                    ],
                    "kit_component": any(k in kit_keys for k in keys),
                    "unsplit_returns": any(len(k.skus) > 1 for k in keys),
                    **_totals(values),
                    "warehouse_code": WAREHOUSE_CODE,
                }
            )
        products.sort(
            key=lambda p: (
                p["unit"], -p["delivered"], -p["rto_received"], p["product"], p["product_key"]
            )
        )
        # SKU rows follow their parent product, in the summary's order.
        position = {(p["product_key"], p["unit"]): i for i, p in enumerate(products)}
        rows.sort(
            key=lambda r: (
                position[(r["product_key"], r["unit"])], not r["sku_attributed"], r["sku"]
            )
        )

        by_unit: dict[str, Counter] = defaultdict(Counter)
        monthly: dict[tuple[str, str], Counter] = defaultdict(Counter)
        for (day, unit), values in daily.items():
            by_unit[unit].update(values)
            monthly[(f"{day:%Y-%m}", unit)].update(values)

        returned_ids: set[uuid.UUID] = set()
        for chunk in chunks(counted_delivered):
            returned_ids.update(
                (
                    await self.session.execute(
                        select(ImsShipmentReturnLine.shipment_id).where(
                            ImsShipmentReturnLine.shipment_id.in_(chunk)
                        )
                    )
                ).scalars()
            )
        report: dict[str, Any] = {
            "filters": {"date_from": date_from.isoformat(), "date_to": date_to.isoformat()},
            "generated_at": f"{ist_wall(datetime.now(UTC)):%Y-%m-%dT%H:%M:%S}+05:30",
            "warehouse": {
                "code": WAREHOUSE_CODE,
                "name": warehouse.name if warehouse else None,
                "available": warehouse is not None,
            },
            "automation": {"active": status["active"], "start_at": status["start_at"]},
            "units": [
                {"unit": units[u], **_totals(by_unit[u])} for u in sorted(by_unit)
            ],
            "products": products,
            "rows": rows,
            "daily": [
                {"date": day.isoformat(), "unit": units[unit], **_totals(values)}
                for (day, unit), values in sorted(daily.items())
            ],
            "monthly": [
                {"month": month, "unit": units[unit], **_totals(values)}
                for (month, unit), values in sorted(monthly.items())
            ],
            "shipments": {
                "delivered_counted": len(counted_delivered),
                "delivered_with_deduction": sum(k in at_402 for k in counted_delivered),
                "delivered_without_deduction": sum(
                    k not in at_402 for k in counted_delivered
                ),
                "delivered_incomplete": len(missing_delivered),
                "rto_received": len({m.shipment_id for _, m in receipts}),
                "courier_rto_delivered": len(rto_scans),
                "awaiting_receipt": len({m.shipment_id for m in awaiting}),
                "courier_rto_incomplete": len(missing_rto),
                "rto_received_without_deduction": len(without_deduction),
            },
            "incomplete": incomplete,
            "exceptions": exceptions if full_exceptions else exceptions[:EXCEPTION_PREVIEW],
            "exceptions_total": len(exceptions),
            "courier": await self._courier(
                sources, date_from, date_to, parcels, delivered_scans, rto_scans,
                set(counted_delivered),
            ),
            # Additive and separate: never part of any figure above or below.
            "delhivery": await DelhiveryDeliveryReport(self.session).build(date_from, date_to),
            "warnings": {
                "delivered_undated": await self._undated(ShipmentStatus.DELIVERED),
                "rto_delivered_undated": await self._undated(ShipmentStatus.RTO_DELIVERED),
                "delivered_dated_by_arrival": sum(
                    delivered_scans[k].source == "arrival" for k in counted_delivered
                ),
                "delivered_and_returned": len(returned_ids),
                "unattributed_returns": sum(
                    1
                    for e in entries
                    if e["event"] == "RTO physically received" and len(e["key"].skus) > 1
                ),
            },
            "reconciliation": reconciliation,
        }
        if include_audit:
            report["audit"] = self._audit(
                entries,
                names,
                units,
                refs
                | await self._references(
                    parcels, {e["parcel"] for e in entries} - set(refs)
                ),
                [("delivered", k, delivered_scans[k]) for k in missing_delivered]
                + [("courier_rto", k, rto_scans[k]) for k in missing_rto],
                resolved,
                at_402,
            )
        return report

    async def _references(
        self, parcels: dict[uuid.UUID, Parcel], keys: Iterable[uuid.UUID]
    ) -> dict[uuid.UUID, tuple[str | None, str | None]]:
        """parcel -> (order number, AWB): the OMS record, else the courier's."""
        out: dict[uuid.UUID, tuple[str | None, str | None]] = {}
        keys = list(keys)
        for key in keys:
            parcel = parcels.get(key)
            snap = parcel.snapshot if parcel else None
            if snap is not None:
                out[key] = (snap.channel_order_id, snap.awb)
        for chunk in chunks(keys):  # also receipts for parcels outside the scans
            rows = await self.session.execute(
                select(Shipment.id, Order.order_number, Shipment.awb)
                .outerjoin(Order, Order.id == Shipment.order_id)
                .where(Shipment.id.in_(chunk))
            )
            out.update({r[0]: (r[1], r[2]) for r in rows.all()})
        return out

    async def _courier(
        self,
        sources: CourierSources,
        date_from: date,
        date_to: date,
        parcels: dict[uuid.UUID, Parcel],
        delivered_scans: dict[uuid.UUID, Scan],
        rto_scans: dict[uuid.UUID, Scan],
        verified: set[uuid.UUID],
    ) -> dict[str, Any]:
        """What the courier reports for the range, whether or not OMS and
        warehouse 402 can verify it."""

        def on(value: datetime | None) -> bool:
            return value is not None and date_from <= ist_wall(value).date() <= date_to

        listed = [p for p in parcels.values() if p.snapshot is not None]
        in_progress = [
            p for p in listed
            if status_category(p.snapshot) == "rto_in_progress" and on(p.snapshot.rto_initiated_at)
        ]
        cancelled = [
            p for p in listed
            if status_category(p.snapshot) == "cancelled" and on(p.snapshot.order_created_at)
        ]
        delivered = [parcels[k] for k in delivered_scans]
        returned = [parcels[k] for k in rto_scans]
        skus = {
            line["sku"].strip()
            for p in [*delivered, *returned, *in_progress, *cancelled]
            if p.snapshot is not None
            for line in p.snapshot.lines
        }
        approved = set((await sources.rules(skus))[0])
        rows, split = courier_view(
            delivered, returned, in_progress, cancelled, verified, approved
        )
        events = [(p, p.delivered) for p in delivered] + [(p, p.returned) for p in returned]
        in_scope = {p.key: p for p, _ in events}.values()
        daily: dict[date, Counter] = defaultdict(Counter)
        for name, found, scans in (
            ("delivered", delivered, delivered_scans),
            ("rto_delivered", returned, rto_scans),
        ):
            for p in found:
                daily[scans[p.key].at.date()][name] += 1
        differ = 0
        for p in listed:
            for scan, tracking, from_list in (
                (p.delivered, p.snapshot.tracking_delivered_at, p.snapshot.delivered_at),
                (p.returned, p.snapshot.tracking_rto_delivered_at, p.snapshot.rto_delivered_at),
            ):
                if scan and tracking and from_list:
                    differ += ist_wall(tracking).date() != ist_wall(from_list).date()
        with_snapshot = [p for p in in_scope if p.snapshot is not None]
        return {
            "coverage": await sources.coverage(date_from, date_to),
            "parcels": {
                "delivered": len(delivered),
                "rto_delivered": len(returned),
                "rto_in_progress": len(in_progress),
                "cancelled": len(cancelled),
                "from_courier_snapshot": len(with_snapshot),
                "split_orders_without_pack_counts": split,
            },
            "matched": {
                "delivered": sum(p.order_id is not None for p in delivered),
                "rto_delivered": sum(p.order_id is not None for p in returned),
                "unmatched_awbs": sum(p.order_id is None for p in in_scope),
            },
            "tracking": {
                "checked": sum(p.snapshot.tracking_checked_at is not None for p in with_snapshot),
                "pending": sum(p.snapshot.tracking_checked_at is None for p in with_snapshot),
            },
            "date_sources": dict(Counter(scan.source for _, scan in events)),
            "date_disagreements": differ,
            "skus": rows,
            "skus_without_conversion": sum(not r["approved_conversion"] for r in rows),
            "daily": [
                {
                    "date": day.isoformat(),
                    "delivered": values["delivered"],
                    "rto_delivered": values["rto_delivered"],
                }
                for day, values in sorted(daily.items())
            ],
        }

    async def _item_names(self, ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
        out: dict[uuid.UUID, str] = {}
        for chunk in chunks(ids):
            rows = await self.session.execute(select(ImsItem).where(ImsItem.id.in_(chunk)))
            out.update({i.id: display_name(i) for i in rows.scalars()})
        return out

    # ------------------------------------------------------ reconciliation
    async def _reconcile(
        self,
        date_from: date,
        date_to: date,
        *,
        delivered: list[ImsShipmentMovement],
        receipts: list[tuple[ImsShipmentReturnLine, ImsShipmentMovement]],
        undeducted: list[Any],
    ) -> dict[str, Any]:
        """Per product: the report's quantities against the warehouse 402
        ledger rows behind them, plus everything the ledger dates in the range."""
        start, end = day_range_utc(date_from, date_to)
        sums: dict[tuple[str, str], Counter] = defaultdict(Counter)
        meta: dict[tuple[str, str], dict[str, Any]] = {}

        def entry(movement: ImsShipmentMovement) -> Counter:
            key = (movement.product_key, movement.count_unit.casefold())
            found = meta.setdefault(
                key, {"item": movement.ims_item_id, "unit": movement.count_unit, "skus": set()}
            )
            found["skus"].update(b["sku"] for b in movement.sku_breakdown)
            return sums[key]

        backing = await self._ledger_by_movement(m.id for m in delivered)
        for movement in delivered:
            counter = entry(movement)
            counter["delivered"] += sum(int(b["units"]) for b in movement.sku_breakdown)
            counter["ledger_delivered"] += backing.get(movement.id, 0)

        # Shown beside the ledger figures; there is no ledger row to compare.
        for contents in undeducted:
            entry(contents)["without_deduction"] += sum(
                int(b["units"]) for b in contents.sku_breakdown
            )

        originals = {movement.id: movement for _, movement in receipts}
        restorations = await self._movements(
            ImsShipmentMovement.original_movement_id, originals, KIND_RESTORATION
        )
        restored = await self._ledger_by_movement(m.id for m in restorations)
        for line, movement in receipts:
            entry(movement)["rto_sellable"] += line.sellable_quantity
        for restoration in restorations:
            counter = entry(originals[restoration.original_movement_id])
            counter["ledger_rto"] += restored.get(restoration.id, 0)

        in_range = (
            await self.session.execute(
                select(ImsShipmentMovement, ImsLedger.movement_type, ImsLedger.quantity_delta)
                .join(
                    ImsShipmentMovement,
                    ImsShipmentMovement.id == ImsLedger.shipment_movement_id,
                )
                .where(
                    ImsLedger.warehouse_id == self.warehouse_id,
                    ImsLedger.movement_type.in_(_SHIPMENT_TYPES),
                    ImsLedger.occurred_at >= start,
                    ImsLedger.occurred_at < end,
                )
            )
        ).all()
        for movement, movement_type, delta in in_range:
            field = "ledger_out" if movement_type == "shipment_out" else "ledger_in"
            entry(movement)[field] += abs(int(delta))

        elsewhere = await self.session.scalar(
            select(func.count())
            .select_from(ImsLedger)
            .where(
                ImsLedger.warehouse_id != self.warehouse_id,
                ImsLedger.movement_type.in_(_SHIPMENT_TYPES),
                ImsLedger.occurred_at >= start,
                ImsLedger.occurred_at < end,
            )
        )
        names = await self._item_names({m["item"] for m in meta.values()})
        rows = []
        for key, values in sums.items():
            delivered_gap = values["delivered"] - values["ledger_delivered"]
            rto_gap = values["rto_sellable"] - values["ledger_rto"]
            # Receipts and their ledger rows carry the same instant.
            period_gap = values["rto_sellable"] - values["ledger_in"]
            rows.append(
                {
                    "product": names.get(meta[key]["item"], key[0]),
                    "skus": ", ".join(sorted(meta[key]["skus"])),
                    "unit": meta[key]["unit"],
                    "delivered": values["delivered"],
                    "delivered_without_deduction": values["without_deduction"],
                    "ledger_delivered_deductions": values["ledger_delivered"],
                    "delivered_difference": delivered_gap,
                    "rto_sellable": values["rto_sellable"],
                    "ledger_rto_restorations": values["ledger_rto"],
                    "rto_difference": rto_gap,
                    "ledger_deducted_in_range": values["ledger_out"],
                    "ledger_restored_in_range": values["ledger_in"],
                    "matched": not (delivered_gap or rto_gap or period_gap),
                }
            )
        rows.sort(key=lambda r: (r["matched"], r["product"], r["unit"]))
        return {
            "rows": rows,
            "mismatches": sum(not r["matched"] for r in rows),
            "other_warehouse_ledger_rows": elsewhere,
        }

    # --------------------------------------------------------------- audit
    @staticmethod
    def _audit(
        entries: list[dict[str, Any]],
        names: dict[str, str],
        units: dict[str, str],
        refs: dict[uuid.UUID, tuple[str | None, str | None]],
        not_counted: list[tuple[str, uuid.UUID, Scan]],
        resolved: dict[uuid.UUID, Resolution],
        deducted: dict[uuid.UUID, Any],
    ) -> list[dict[str, Any]]:
        out = []
        for e in entries:
            order_number, awb = refs.get(e["parcel"], (None, None))
            awaiting = "awaiting_receipt" in e["quantities"]
            out.append(
                {
                    "date": e["date"].isoformat(),
                    "event": e["event"],
                    "counted": not awaiting,
                    "order_number": order_number,
                    "awb": awb,
                    "basis": e["basis"],
                    "deduction": "Recorded" if e["basis"] == BASIS_DEDUCTION else "Missing",
                    "date_source": DATE_SOURCES[e["date_source"]],
                    "sku": " + ".join(e["key"].skus),
                    "product": names[e["key"].product_key],
                    "unit": units[e["key"].unit],
                    **{f: e["quantities"].get(f) for f in QUANTITY_FIELDS},
                    "note": e["note"],
                }
            )
        for event, key, scan in not_counted:
            order_number, awb = refs.get(key, (None, None))
            code = resolved[key].code or "not_processed"
            out.append(
                {
                    "date": scan.at.date().isoformat(),
                    "event": EVENT_LABELS[event],
                    "counted": False,
                    "order_number": order_number,
                    "awb": awb,
                    "basis": "Not verified",
                    "deduction": "Recorded" if key in deducted else "Missing",
                    "date_source": DATE_SOURCES[scan.source],
                    "sku": None,
                    "product": None,
                    "unit": None,
                    **dict.fromkeys(QUANTITY_FIELDS),
                    "note": f"Incomplete: {REASONS.get(code, code)}",
                }
            )
        out.sort(key=lambda r: (r["date"], r["awb"] or "", r["sku"] or "", r["event"]))
        return out


# --------------------------------------------------------------------- Excel
_TITLE = Font(bold=True, size=15, color="1F3A5F")
_BOLD = Font(bold=True)
_HEAD_FILL = PatternFill("solid", fgColor="1F3A5F")
_HEAD_FONT = Font(bold=True, color="FFFFFF")
_TOTAL_FILL = PatternFill("solid", fgColor="E8EEF6")
_BAD_FILL = PatternFill("solid", fgColor="F8D7DA")
_LINE = Side(style="thin", color="D0D7E2")
_BORDER = Border(left=_LINE, right=_LINE, top=_LINE, bottom=_LINE)

_QUANTITY_COLUMNS = (
    ("delivered", "Delivered (units)"),
    ("delivered_no_deduction", "Of which no 402 deduction recorded (units)"),
    ("rto_sellable", "RTO sellable (units)"),
    ("rto_damaged", "RTO damaged / unsellable (units)"),
    ("rto_missing", "RTO missing (units)"),
    ("rto_received", "RTO physically received (units)"),
    ("net_delivered", "Net delivered (units)"),
    ("awaiting_receipt", "Courier RTO Delivered, awaiting receipt (units, not counted)"),
)
DEFINITIONS = (
    "Delivered: parcels delivered in the range (IST) with verified contents. Units with no "
    "recorded warehouse 402 deduction are included and also shown separately. No stock was "
    "moved or back-filled for them.",
    "Verified without a deduction: staff-confirmed AWB contents, or an OMS order with one "
    "shipment whose items equal the Shiprocket order lines; converted with the current approved "
    "SKU conversions.",
    "RTO physically received = sellable + damaged, dated by the staff receipt. A courier RTO "
    "Delivered alone is not a receipt.",
    "Net delivered = Delivered − RTO physically received. It can be negative when returns of "
    "earlier dispatches arrive in the range.",
    "Units are each product's approved counting unit. Different units are never added together.",
    "Product Summary adds the SKU Breakdown rows of each parent product, within one unit.",
    "Packs are units sold of a SKU. Never add pack counts across SKUs or products: a kit pack "
    "appears under every product it contains.",
    "Shiprocket SKU Packs are the courier's order lines, including unverified parcels. They are "
    "not stock figures and are not part of the totals above.",
)


def _write(cell, value: Any) -> None:
    if isinstance(value, str):
        cell.value = ILLEGAL_CHARACTERS_RE.sub("", value)
        cell.data_type = "s"  # courier or catalogue text is never a formula
    else:
        cell.value = value


def _sheet(wb: Workbook, name: str, report: dict[str, Any]):
    ws = wb.create_sheet(name[:31])
    f = report["filters"]
    lo, hi = (date.fromisoformat(f[k]) for k in ("date_from", "date_to"))
    generated = datetime.fromisoformat(report["generated_at"])
    for text, font in (
        (f"Delivered & RTO Report — {name}", _TITLE),
        (f"Date range: {lo:%d-%m-%Y} to {hi:%d-%m-%Y} (IST, both days included)", _BOLD),
        (f"Generated: {generated:%d-%m-%Y %H:%M} IST", None),
        (f"Warehouse: {report['warehouse']['code']} only", None),
    ):
        ws.append([text])
        if font:
            ws.cell(ws.max_row, 1).font = font
    ws.append([])
    return ws


def _table(
    ws,
    columns: list[str],
    rows: list[list[Any]],
    *,
    totals: list[list[Any]] | None = None,
    bad: set[int] | None = None,
    empty: str = "No records in this date range.",
) -> int:
    """Write one table; returns its header row number."""
    head = ws.max_row + 1
    for index, label in enumerate(columns, start=1):
        cell = ws.cell(head, index, label)
        cell.font, cell.fill, cell.border = _HEAD_FONT, _HEAD_FILL, _BORDER
        cell.alignment = Alignment(wrap_text=True, vertical="center")
    if not rows:
        ws.cell(head + 1, 1, empty).font = Font(italic=True)
        return head
    marked = [(row, False, i in (bad or set())) for i, row in enumerate(rows)]
    marked += [(row, True, False) for row in totals or []]
    for offset, (row, is_total, is_bad) in enumerate(marked, start=1):
        for index, value in enumerate(row, start=1):
            cell = ws.cell(head + offset, index)
            _write(cell, value)
            cell.border = _BORDER
            if isinstance(value, int) and not isinstance(value, bool):
                cell.number_format = "#,##0;-#,##0;0"
            if is_total:
                cell.font, cell.fill = _BOLD, _TOTAL_FILL
            elif is_bad:
                cell.fill = _BAD_FILL
    return head


def _widths(ws, widths: list[int]) -> None:
    for index, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(index)].width = width
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True


def _quantities(row: dict[str, Any]) -> list[int]:
    return [row[key] for key, _ in _QUANTITY_COLUMNS]


def _pack_list(packs: list[dict[str, Any]], field: str) -> str:
    return "; ".join(
        f"{p['sku']}: {p[field]}{' (kit)' if p['kit_component'] else ''}"
        for p in packs
        if p[field]
    )


def _product_note(row: dict[str, Any]) -> str:
    notes = []
    if row["kit_component"]:
        notes.append("Includes units from kits")
    if row["unsplit_returns"]:
        notes.append("Includes a return not split between SKUs")
    return "; ".join(notes)


def _sku_note(row: dict[str, Any]) -> str:
    if not row["sku_attributed"]:
        return "Return split between these SKUs is not recorded"
    if row["kit_component"]:
        return "Kit: the same packs are listed under each product of the kit"
    return ""


def to_xlsx(report: dict[str, Any]) -> bytes:
    wb = Workbook()
    wb.remove(wb.active)
    labels = [label for _, label in _QUANTITY_COLUMNS]
    totals = report["units"]

    # 1. Monthly summary, with what the figures do and do not cover.
    ws = _sheet(wb, "Monthly Summary", report)
    _table(
        ws,
        ["Month", "Unit", *labels],
        [
            [f"{date.fromisoformat(m['month'] + '-01'):%b %Y}", m["unit"], *_quantities(m)]
            for m in report["monthly"]
        ],
        totals=[["Range total", u["unit"], *_quantities(u)] for u in totals],
    )
    ws.append([])
    ws.append(["Data completeness"])
    ws.cell(ws.max_row, 1).font = _BOLD
    s, w = report["shipments"], report["warnings"]
    c = report["courier"]
    cover = c["coverage"]
    completeness = [
        [
            "Shiprocket data fetched for orders created",
            "; ".join(f"{x['from']} to {x['to']}" for x in cover["spans"]) or "Not fetched",
        ],
        [
            f"Selected range fully covered (needs orders from {cover['needed_from']})",
            "Yes" if cover["covers_range"] else "NO — figures may be incomplete",
        ],
        ["Courier delivered parcels in range", c["parcels"]["delivered"]],
        ["Courier RTO Delivered parcels in range", c["parcels"]["rto_delivered"]],
        ["Courier RTO in progress (initiated in range)", c["parcels"]["rto_in_progress"]],
        ["Courier cancelled (ordered in range)", c["parcels"]["cancelled"]],
        ["Delivered parcels matched to an OMS order", c["matched"]["delivered"]],
        ["RTO Delivered parcels matched to an OMS order", c["matched"]["rto_delivered"]],
        ["Delivered / RTO parcels with no OMS match", c["matched"]["unmatched_awbs"]],
        ["SKUs without an approved conversion", c["skus_without_conversion"]],
        ["Tracking history still to be read (parcels)", c["tracking"]["pending"]],
        ["Delivered shipments counted", s["delivered_counted"]],
        ["  of which with a recorded 402 deduction", s["delivered_with_deduction"]],
        ["  of which with no recorded deduction", s["delivered_without_deduction"]],
        ["Delivered shipments NOT counted (incomplete)", s["delivered_incomplete"]],
        ["Shipments with a physical RTO receipt", s["rto_received"]],
        [
            "RTO Delivered parcels received without a deduction (quantities not in this report)",
            s.get("rto_received_without_deduction", 0),
        ],
        ["Courier RTO Delivered shipments awaiting receipt", s["awaiting_receipt"]],
        ["Courier RTO Delivered shipments NOT countable (incomplete)", s["courier_rto_incomplete"]],
        *[
            [f"  Not counted — {EVENT_LABELS[i['event']]}: {i['label']}", i["shipments"]]
            for i in report["incomplete"]
        ],
        [
            "Delivered status with no courier scan, any date (cannot be dated)",
            w["delivered_undated"],
        ],
        [
            "RTO Delivered status with no courier scan, any date (cannot be dated)",
            w["rto_delivered_undated"],
        ],
        ["Delivered parcels dated by the time the update arrived", w["delivered_dated_by_arrival"]],
        ["Delivered parcels that also have a return receipt (check)", w["delivered_and_returned"]],
        ["Returns that cannot be split between SKUs", w["unattributed_returns"]],
        ["Reconciliation mismatches", report["reconciliation"]["mismatches"]],
    ]
    _table(ws, ["Measure", "Shipments / count"], completeness)
    ws.append([])
    ws.append(["Definitions"])
    ws.cell(ws.max_row, 1).font = _BOLD
    for line in DEFINITIONS:
        ws.append([line])
    _widths(ws, [62, 26, 18, 20, 18, 22, 18, 22, 18, 30])
    ws.freeze_panes = "A7"

    # 2. Product summary: every SKU grouped under its parent product.
    code = report["warehouse"]["code"]
    ws = _sheet(wb, "Product Summary", report)
    columns = [
        "Product name", "Unit", *labels, "SKUs", "Delivered packs by SKU",
        "Awaiting receipt packs by SKU", "Warehouse", "Note",
    ]
    head = _table(
        ws,
        columns,
        [
            [
                p["product"], p["unit"], *_quantities(p), ", ".join(p["skus"]),
                _pack_list(p["packs"], "delivered_packs"),
                _pack_list(p["packs"], "awaiting_packs"), p["warehouse_code"], _product_note(p),
            ]
            for p in report["products"]
        ],
        totals=[["Total", u["unit"], *_quantities(u), "", "", "", code, ""] for u in totals],
    )
    if report["products"]:
        last = get_column_letter(len(columns))
        ws.auto_filter.ref = f"A{head}:{last}{head + len(report['products'])}"
    _widths(ws, [38, 10, 14, 20, 14, 18, 14, 18, 14, 26, 36, 36, 30, 12, 44])
    ws.freeze_panes = f"C{head + 1}"

    # 3. The SKUs behind each product.
    ws = _sheet(wb, "SKU Breakdown", report)
    columns = [
        "Product name", "SKU", "Unit", *labels, "Units per pack", "Delivered packs",
        "Awaiting receipt packs", "Kit component", "Warehouse", "Note",
    ]
    head = _table(
        ws,
        columns,
        [
            [
                r["product"], r["sku"], r["unit"], *_quantities(r),
                r["units_per_pack"][0]
                if len(r["units_per_pack"]) == 1
                else ", ".join(map(str, r["units_per_pack"])),
                r["delivered_packs"], r["awaiting_packs"],
                "Yes" if r["kit_component"] else "No", r["warehouse_code"], _sku_note(r),
            ]
            for r in report["rows"]
        ],
        totals=[
            ["Total", "", u["unit"], *_quantities(u), "", None, None, "", code, ""]
            for u in totals
        ],
    )
    if report["rows"]:
        last = get_column_letter(len(columns))
        ws.auto_filter.ref = f"A{head}:{last}{head + len(report['rows'])}"
    _widths(ws, [38, 24, 10, 14, 20, 14, 18, 14, 18, 14, 26, 14, 14, 18, 14, 12, 56])
    ws.freeze_panes = f"D{head + 1}"

    # 4. Daily.
    ws = _sheet(wb, "Daily Summary", report)
    ws.append(["Days with no delivery, receipt or courier return are not listed."])
    head = _table(
        ws,
        ["Date (IST)", "Unit", *labels],
        [
            [f"{date.fromisoformat(d['date']):%d-%m-%Y}", d["unit"], *_quantities(d)]
            for d in report["daily"]
        ],
        totals=[["Range total", u["unit"], *_quantities(u)] for u in totals],
    )
    ws.append([])
    ws.append(["Shiprocket parcels by day (counts of parcels, whether or not verified)"])
    ws.cell(ws.max_row, 1).font = _BOLD
    courier_days = report["courier"]["daily"]
    _table(
        ws,
        ["Courier date (IST)", "Delivered parcels", "RTO Delivered parcels"],
        [
            [
                f"{date.fromisoformat(d['date']):%d-%m-%Y}", d["delivered"], d["rto_delivered"]
            ]
            for d in courier_days
        ],
        totals=[
            [
                "Range total",
                sum(d["delivered"] for d in courier_days),
                sum(d["rto_delivered"] for d in courier_days),
            ]
        ],
    )
    _widths(ws, [20, 12, 14, 20, 14, 18, 14, 18, 14, 30])
    ws.freeze_panes = f"C{head + 1}"

    # 5. Reconciliation.
    rec = report["reconciliation"]
    ws = _sheet(wb, "Warehouse 402 Reconciliation", report)
    ws.append(
        [
            f"{rec['mismatches']} product(s) mismatched. Shipment stock rows outside warehouse "
            f"402 in this range: {rec['other_warehouse_ledger_rows']} (excluded)."
        ]
    )
    ws.append(
        [
            "The last two quantity columns are every warehouse 402 shipment ledger entry dated in "
            "the range, including parcels not yet delivered. Manual transfers are not included."
        ]
    )
    head = _table(
        ws,
        [
            "Product name", "SKUs", "Unit", "Delivered with deduction (units)",
            "Ledger deductions for those parcels (units)", "Difference",
            "RTO sellable in report (units)", "Ledger restorations for those receipts (units)",
            "Difference", "All 402 shipment deductions dated in range (units)",
            "All 402 return restorations dated in range (units)", "Result",
            "Delivered with no recorded deduction (units, nothing to compare)",
        ],
        [
            [
                r["product"], r["skus"], r["unit"], r["delivered"],
                r["ledger_delivered_deductions"], r["delivered_difference"], r["rto_sellable"],
                r["ledger_rto_restorations"], r["rto_difference"], r["ledger_deducted_in_range"],
                r["ledger_restored_in_range"], "Matched" if r["matched"] else "MISMATCH",
                r["delivered_without_deduction"],
            ]
            for r in rec["rows"]
        ],
        bad={i for i, r in enumerate(rec["rows"]) if not r["matched"]},
    )
    _widths(ws, [38, 28, 10, 16, 20, 12, 16, 20, 12, 22, 22, 12, 28])
    ws.freeze_panes = f"D{head + 1}"

    # 6. The courier's own pack counts.
    ws = _sheet(wb, "Shiprocket SKU Packs", report)
    ws.append(
        [
            "Shiprocket order lines in PACKS, including parcels not verified against OMS. "
            "Not stock figures. Orders with several shipments are left out."
        ]
    )
    head = _table(
        ws,
        [
            "Product name", "SKU", "Delivered (packs)", "Delivered and verified (packs)",
            "RTO Delivered, courier (packs)", "RTO in progress (packs)", "Cancelled (packs)",
            "Approved conversion",
        ],
        [
            [
                r["product"], r["sku"], r["delivered_packs"], r["verified_delivered_packs"],
                r["rto_delivered_packs"], r["rto_in_progress_packs"], r["cancelled_packs"],
                "Yes" if r["approved_conversion"] else "MISSING",
            ]
            for r in report["courier"]["skus"]
        ],
    )
    if report["courier"]["skus"]:
        ws.auto_filter.ref = f"A{head}:H{head + len(report['courier']['skus'])}"
    _widths(ws, [44, 28, 18, 28, 28, 22, 18, 22])
    ws.freeze_panes = f"C{head + 1}"

    # 7. Everything that could not be verified.
    ws = _sheet(wb, "Exceptions", report)
    _table(
        ws,
        ["Event", "Reason", "Parcels", "Shiprocket packs"],
        [
            [EVENT_LABELS[i["event"]], i["label"], i["shipments"], i["packs"]]
            for i in report["incomplete"]
        ],
        empty="No exceptions in this date range.",
    )
    ws.append([])
    head = _table(
        ws,
        [
            "Event", "Reason", "Date (IST)", "AWB", "Order ID",
            "Shiprocket order lines (SKU × packs)",
        ],
        [
            [
                EVENT_LABELS[e["event"]], e["label"],
                f"{date.fromisoformat(e['date']):%d-%m-%Y}", e["awb"], e["order_number"],
                e["contents"],
            ]
            for e in report["exceptions"]
        ],
        empty="No exceptions in this date range.",
    )
    _widths(ws, [24, 70, 14, 22, 22, 60])

    # 8. Optional traceability.
    if "audit" in report:
        ws = _sheet(wb, "Audit (Order & AWB)", report)
        head = _table(
            ws,
            [
                "Date (IST)", "Event", "Counted", "Order ID", "AWB", "Contents verified by",
                "402 deduction", "Date taken from", "SKU", "Product name", "Unit",
                "Delivered (units)", "Of which no deduction (units)", "RTO sellable (units)",
                "RTO damaged (units)",
                "RTO missing (units)", "Awaiting receipt (units)", "Note",
            ],
            [
                [
                    f"{date.fromisoformat(a['date']):%d-%m-%Y}", a["event"],
                    "Yes" if a["counted"] else "No", a["order_number"], a["awb"], a["basis"],
                    a["deduction"], a["date_source"], a["sku"], a["product"], a["unit"],
                    *(a[f] for f in QUANTITY_FIELDS), a["note"],
                ]
                for a in report["audit"]
            ],
        )
        if report["audit"]:
            ws.auto_filter.ref = f"A{head}:R{head + len(report['audit'])}"
        _widths(ws, [14, 38, 10, 18, 20, 40, 14, 28, 24, 36, 10, 14, 18, 14, 14, 14, 16, 60])
        ws.freeze_panes = f"A{head + 1}"

    buffer = BytesIO()
    wb.save(buffer)
    return buffer.getvalue()
