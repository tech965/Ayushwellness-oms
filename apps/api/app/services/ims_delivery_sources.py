"""Courier shipment facts for the Delivered & RTO Report. READ ONLY.

Joins the Shiprocket snapshot (`report_fetch`) to OMS shipments and orders, and
works out what a parcel verifiably contained when warehouse 402 never deducted
it. Nothing is written and no stock is moved.

What counts as verified contents, without a deduction:

* staff-confirmed AWB contents, or
* an OMS order with exactly one shipment whose items equal the courier's order
  lines, SKU for SKU and quantity for quantity,

converted with the CURRENT approved SKU conversions. Anything else is an
exception with a reason; its quantity is never estimated or converted.
"""

from __future__ import annotations

import uuid
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.timezone import to_ist
from app.integrations.shiprocket.report_fetch import PROVIDER
from app.models.courier_snapshot import CourierFetchRun, CourierShipmentSnapshot
from app.models.enums import ShipmentStatus
from app.models.ims import KIND_FINISHED, ImsItem
from app.models.ims_shipment_stock import (
    ImsShipmentAllocationLine,
    ImsShipmentStock,
    ImsSkuUnitRule,
)
from app.models.order import Order, OrderItem
from app.models.shipment import Shipment
from app.services import ims_catalog
from app.services.ims_service import day_range_utc, group_key

CHUNK = 5000
# Orders can be delivered or returned long after they are placed.
LOOKBACK_DAYS = 60

BASIS_DEDUCTION = "Warehouse 402 deduction"
BASIS_CONFIRMED = "Staff-confirmed contents, no deduction"
BASIS_ORDER = "Shiprocket and OMS order agree, no deduction"


def chunks(values: Iterable[Any]) -> Iterator[list[Any]]:
    items = list(values)
    for start in range(0, len(items), CHUNK):
        yield items[start : start + CHUNK]


def ist_wall(value: datetime) -> datetime:
    """An aware instant as IST wall-clock time (no zone)."""
    return to_ist(value).replace(tzinfo=None)


@dataclass
class Scan:
    at: datetime  # IST wall clock
    courier_timed: bool = True
    source: str = "courier_scan"  # courier_scan | tracking | order_list | arrival


@dataclass(frozen=True)
class Contents:
    """The same facts a deduction movement carries, for a parcel without one.
    Never added to the database."""

    shipment_id: uuid.UUID  # the parcel key
    product_key: str
    ims_item_id: uuid.UUID
    count_unit: str
    sku_breakdown: tuple[dict[str, Any], ...]


@dataclass
class Parcel:
    key: uuid.UUID  # the OMS shipment id, else the snapshot row id
    shipment_id: uuid.UUID | None = None
    order_id: uuid.UUID | None = None
    snapshot: CourierShipmentSnapshot | None = None
    delivered: Scan | None = None
    returned: Scan | None = None


@dataclass
class Resolution:
    contents: list[Contents] = field(default_factory=list)
    basis: str | None = None
    code: str | None = None  # why the contents are not verified


def courier_scan(
    scan: Scan | None, tracking: datetime | None, listed: datetime | None
) -> Scan | None:
    """The date of one event. A tracking scan the courier timed (webhook or
    history) comes first, earliest wins; then the courier's order list; then
    the time an untimed update arrived."""
    timed = []
    if scan is not None and scan.courier_timed:
        timed.append(scan)
    if tracking is not None:
        timed.append(Scan(ist_wall(tracking), True, "tracking"))
    if timed:
        return min(timed, key=lambda s: s.at)
    if listed is not None:
        return Scan(ist_wall(listed), True, "order_list")
    if scan is not None:
        return Scan(scan.at, False, "arrival")
    return None


def status_category(snapshot: CourierShipmentSnapshot) -> str:
    status = snapshot.order_status.upper().replace("_", " ")
    if "CANCEL" in status:
        return "cancelled"
    if snapshot.rto_delivered_at or status == "RTO DELIVERED":
        return "rto_delivered"
    if status.startswith("RTO") or status.startswith("REACHED BACK AT"):
        return "rto_in_progress"
    if status == "DELIVERED":
        return "delivered"
    return "other"


class CourierSources:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # ------------------------------------------------------------- loading
    async def snapshots_in_window(
        self, date_from: date, date_to: date
    ) -> list[CourierShipmentSnapshot]:
        """Rows with any delivery / return date near the range (the exact IST
        test is applied afterwards)."""
        start, end = day_range_utc(date_from, date_to)
        margin = timedelta(days=2)
        s = CourierShipmentSnapshot
        dated = or_(
            *(
                and_(column >= start - margin, column < end + margin)
                for column in (
                    s.delivered_at,
                    s.tracking_delivered_at,
                    s.rto_delivered_at,
                    s.tracking_rto_delivered_at,
                    s.rto_initiated_at,
                )
            ),
            and_(
                func.upper(s.order_status).like("%CANCEL%"),
                s.order_created_at >= start,
                s.order_created_at < end,
            ),
        )
        rows = await self.session.execute(
            select(s).where(s.provider == PROVIDER, s.is_return.is_(False), dated)
        )
        return list(rows.scalars())

    async def snapshots_for_shipments(
        self, ids: Iterable[uuid.UUID]
    ) -> dict[uuid.UUID, CourierShipmentSnapshot]:
        """OMS shipment -> its snapshot row, by AWB then courier shipment id."""
        out: dict[uuid.UUID, CourierShipmentSnapshot] = {}
        s = CourierShipmentSnapshot
        for chunk in chunks(ids):
            for column, mine in (
                (s.awb, Shipment.awb),
                (s.external_shipment_id, Shipment.shiprocket_shipment_id),
            ):
                rows = await self.session.execute(
                    select(Shipment.id, s)
                    .join(s, column == mine)
                    .where(Shipment.id.in_(chunk), s.provider == PROVIDER, s.is_return.is_(False))
                )
                for shipment_id, snapshot in rows.all():
                    out.setdefault(shipment_id, snapshot)
        return out

    async def match(self, snapshots: list[CourierShipmentSnapshot]) -> list[Parcel]:
        """Each snapshot row as a parcel, matched to an OMS shipment (AWB, then
        courier shipment id) or else to an OMS order (order number, with or
        without the leading '#'). Nothing else is guessed."""
        by_awb: dict[str, tuple[uuid.UUID, uuid.UUID]] = {}
        by_ref: dict[str, tuple[uuid.UUID, uuid.UUID]] = {}
        for column, wanted, found in (
            (Shipment.awb, {s.awb for s in snapshots if s.awb}, by_awb),
            (
                Shipment.shiprocket_shipment_id,
                {s.external_shipment_id for s in snapshots},
                by_ref,
            ),
        ):
            for chunk in chunks(wanted):
                rows = await self.session.execute(
                    select(column, Shipment.id, Shipment.order_id).where(column.in_(chunk))
                )
                found.update({r[0]: (r[1], r[2]) for r in rows.all()})
        numbers = {s.channel_order_id for s in snapshots if s.channel_order_id}
        numbers |= {f"#{n}" for n in numbers if not n.startswith("#")}
        orders: dict[str, uuid.UUID] = {}
        for chunk in chunks(numbers):
            rows = await self.session.execute(
                select(Order.order_number, Order.id).where(Order.order_number.in_(chunk))
            )
            orders.update(dict(rows.all()))
        parcels = []
        for snap in snapshots:
            hit = (by_awb.get(snap.awb) if snap.awb else None) or by_ref.get(
                snap.external_shipment_id
            )
            if hit:
                parcels.append(Parcel(hit[0], hit[0], hit[1], snap))
                continue
            number = snap.channel_order_id or ""
            order_id = orders.get(number) or orders.get(f"#{number}")
            parcels.append(Parcel(snap.id, None, order_id, snap))
        return parcels

    # ------------------------------------------------------------ contents
    async def resolve(
        self, parcels: list[Parcel], oms_reasons: dict[uuid.UUID, str]
    ) -> dict[uuid.UUID, Resolution]:
        """Verified contents for parcels that have no warehouse 402 deduction."""
        shipment_ids = {p.shipment_id for p in parcels if p.shipment_id}
        order_ids = {p.order_id for p in parcels if p.order_id}
        confirmed: set[uuid.UUID] = set()
        allocation: dict[uuid.UUID, list[ImsShipmentAllocationLine]] = defaultdict(list)
        for chunk in chunks(shipment_ids):
            confirmed.update(
                (
                    await self.session.execute(
                        select(ImsShipmentStock.shipment_id).where(
                            ImsShipmentStock.shipment_id.in_(chunk),
                            ImsShipmentStock.contents_confirmed_at.is_not(None),
                        )
                    )
                ).scalars()
            )
            for line in (
                await self.session.execute(
                    select(ImsShipmentAllocationLine).where(
                        ImsShipmentAllocationLine.shipment_id.in_(chunk)
                    )
                )
            ).scalars():
                allocation[line.shipment_id].append(line)
        items: dict[uuid.UUID, list[tuple[uuid.UUID, str, int]]] = defaultdict(list)
        active_shipments: dict[uuid.UUID, int] = {}
        for chunk in chunks(order_ids):
            rows = await self.session.execute(
                select(OrderItem.order_id, OrderItem.id, OrderItem.sku, OrderItem.quantity)
                .where(OrderItem.order_id.in_(chunk))
                .order_by(OrderItem.sku, OrderItem.id)
            )
            for order_id, item_id, sku, quantity in rows.all():
                items[order_id].append((item_id, (sku or "").strip(), quantity))
            counts = await self.session.execute(
                select(Shipment.order_id, func.count())
                .where(
                    Shipment.order_id.in_(chunk),
                    Shipment.current_status != ShipmentStatus.CANCELLED,
                )
                .group_by(Shipment.order_id)
            )
            active_shipments.update(dict(counts.all()))

        planned: dict[uuid.UUID, tuple[str, list[tuple[str, int, str]]]] = {}
        out: dict[uuid.UUID, Resolution] = {}
        for p in parcels:
            lines = allocation.get(p.shipment_id) if p.shipment_id in confirmed else None
            if lines:
                planned[p.key] = (
                    BASIS_CONFIRMED,
                    [(a.sku, a.quantity, str(a.order_item_id)) for a in lines],
                )
                continue
            snap = p.snapshot
            if p.order_id is None:
                code = "unmatched_order"
            elif snap is None:
                code = oms_reasons.get(p.shipment_id, "not_processed")
            elif snap.shipments_in_order > 1 or active_shipments.get(p.order_id, 0) > 1:
                code = "split_order"
            elif not snap.lines or any(
                not line["sku"] or line["quantity"] <= 0 for line in snap.lines
            ):
                code = "incomplete_courier_lines"
            else:
                courier: Counter[str] = Counter()
                for line in snap.lines:
                    courier[line["sku"].strip()] += line["quantity"]
                ordered: Counter[str] = Counter()
                for _, sku, quantity in items.get(p.order_id, []):
                    ordered[sku] += quantity
                if courier == ordered:
                    planned[p.key] = (
                        BASIS_ORDER,
                        [(sku, qty, str(i)) for i, sku, qty in items[p.order_id]],
                    )
                    continue
                code = "contents_mismatch"
            out[p.key] = Resolution(code=code)

        skus = {sku for _, lines in planned.values() for sku, _, _ in lines}
        rules, rule_items = await self.rules(skus)
        for key, (basis, lines) in planned.items():
            out[key] = convert_lines(key, basis, lines, rules, rule_items)
        return out

    async def rules(
        self, skus: Iterable[str]
    ) -> tuple[dict[str, list[ImsSkuUnitRule]], dict[uuid.UUID, ImsItem]]:
        found: dict[str, list[ImsSkuUnitRule]] = defaultdict(list)
        for chunk in chunks(skus):
            rows = await self.session.execute(
                select(ImsSkuUnitRule)
                .where(ImsSkuUnitRule.sku.in_(chunk), ImsSkuUnitRule.revoked_at.is_(None))
                .order_by(ImsSkuUnitRule.sku, ImsSkuUnitRule.ims_item_id)
            )
            for rule in rows.scalars():
                found[rule.sku].append(rule)
        items: dict[uuid.UUID, ImsItem] = {}
        for chunk in chunks({r.ims_item_id for rs in found.values() for r in rs}):
            rows = await self.session.execute(select(ImsItem).where(ImsItem.id.in_(chunk)))
            items.update({i.id: i for i in rows.scalars()})
        return dict(found), items

    # ------------------------------------------------------------ coverage
    async def coverage(self, date_from: date, date_to: date) -> dict[str, Any]:
        """Which order-creation dates have been fetched completely."""
        runs = (
            await self.session.execute(
                select(CourierFetchRun)
                .where(CourierFetchRun.provider == PROVIDER)
                .order_by(CourierFetchRun.created_from, CourierFetchRun.started_at)
            )
        ).scalars().all()
        # The latest run of each window decides; adjoining complete ones merge.
        latest = {(r.created_from, r.created_to): r for r in
                  sorted(runs, key=lambda r: r.started_at)}
        spans: list[list[date]] = []
        for lo, hi in sorted(k for k, r in latest.items() if r.complete):
            if spans and lo <= spans[-1][1] + timedelta(days=1):
                spans[-1][1] = max(spans[-1][1], hi)
            else:
                spans.append([lo, hi])
        needed_from = date_from - timedelta(days=LOOKBACK_DAYS)
        containing = next((s for s in spans if s[0] <= date_to and s[1] >= date_from), None)
        finished = [r.finished_at for r in latest.values() if r.finished_at]
        return {
            "fetched": bool(runs),
            "spans": [{"from": lo.isoformat(), "to": hi.isoformat()} for lo, hi in spans],
            "covers_range": any(lo <= needed_from and hi >= date_to for lo, hi in spans),
            "orders_from": containing[0].isoformat() if containing else None,
            "needed_from": needed_from.isoformat(),
            "pages": sum(r.pages for r in latest.values()),
            "orders": sum(r.orders_read for r in latest.values()),
            "incomplete_windows": sum(not r.complete for r in latest.values()),
            "last_fetched_at": max(finished).isoformat() if finished else None,
        }


def convert_lines(
    key: uuid.UUID,
    basis: str,
    lines: list[tuple[str, int, str]],
    rules: dict[str, list[ImsSkuUnitRule]],
    items: dict[uuid.UUID, ImsItem],
) -> Resolution:
    """Sold SKU quantities in counting units, per parent product. All or nothing."""
    if any(sku not in rules for sku, _, _ in lines):
        return Resolution(code="sku_not_approved")
    plan: dict[str, dict[str, Any]] = {}
    for sku, quantity, order_item_id in lines:
        for rule in rules[sku]:
            item = items[rule.ims_item_id]
            if not item.is_active or item.kind != KIND_FINISHED:
                return Resolution(code="mapped_item_inactive")
            entry = plan.setdefault(
                group_key(item), {"item": item.id, "unit": rule.count_unit, "parts": []}
            )
            if entry["unit"].casefold() != rule.count_unit.casefold():
                return Resolution(code="conflicting_count_units")
            entry["parts"].append(
                {
                    "sku": sku,
                    "order_item_id": order_item_id,
                    "sold_quantity": quantity,
                    "units_per_sale": rule.units_per_sale,
                    "units": quantity * rule.units_per_sale,
                    "rule_id": str(rule.id),
                }
            )
    return Resolution(
        contents=[
            Contents(key, product, e["item"], e["unit"], tuple(e["parts"]))
            for product, e in sorted(plan.items())
        ],
        basis=basis,
    )


def courier_view(
    delivered: list[Parcel],
    returned: list[Parcel],
    in_progress: list[Parcel],
    cancelled: list[Parcel],
    verified: set[uuid.UUID],
    approved: set[str],
) -> tuple[list[dict[str, Any]], int]:
    """The courier's own order lines in PACKS, per SKU, verified or not.

    An order with several shipments is left out: which AWB held which line is
    not recorded, and counting the order for each would double it."""
    rows: dict[str, Counter] = defaultdict(Counter)
    names: dict[str, str] = {}
    split = 0
    for column, parcels in (
        ("delivered_packs", delivered),
        ("rto_delivered_packs", returned),
        ("rto_in_progress_packs", in_progress),
        ("cancelled_packs", cancelled),
    ):
        for parcel in parcels:
            snap = parcel.snapshot
            if snap is None:
                continue
            if snap.shipments_in_order > 1:
                split += 1
                continue
            for line in snap.lines:
                sku = line["sku"].strip() or "(no SKU)"
                names.setdefault(sku, ims_catalog.product_name(line["name"] or sku, sku))
                rows[sku][column] += line["quantity"]
                if column == "delivered_packs" and parcel.key in verified:
                    rows[sku]["verified_delivered_packs"] += line["quantity"]
    columns = (
        "delivered_packs",
        "verified_delivered_packs",
        "rto_delivered_packs",
        "rto_in_progress_packs",
        "cancelled_packs",
    )
    out = [
        {
            "sku": sku,
            "product": names[sku],
            "approved_conversion": sku in approved,
            **{c: values.get(c, 0) for c in columns},
        }
        for sku, values in rows.items()
    ]
    # The biggest movers first.
    out.sort(
        key=lambda r: (
            -r["delivered_packs"], -r["rto_delivered_packs"], -r["rto_in_progress_packs"],
            r["product"], r["sku"],
        )
    )
    return out, split
