"""Monthly Order Cohort report. READ ONLY: it reads the stored Shopify orders and Shiprocket
shipments, writes nothing, moves no stock and calls nobody.

The cohort of a month is every Shopify order PLACED in that IST month, whenever it is delivered.
An order placed on 29 Nov and delivered on 3 Dec stays in November. Statuses are as of the last
Shopify and Shiprocket fetch, never live.

Quantities are in IMS units from the verified SKU table (`ims_shopify_delivered.PRODUCTS`):
Outer, Bottle and Jar are never added together. For every Shopify order line

    ordered = delivered + rto + out for delivery + in transit + processing + pending
              + cancelled + other

holds exactly, each parcel counted once however many AWBs, repeated webhooks or tracking events
there were. Anything the data cannot settle is a visible data exception, never a guess.

Status evidence, strongest first: delivered (Shopify, or Shiprocket with no contradiction), RTO
(Shiprocket; Shopify's "not delivered" alone is only an UNCONFIRMED RTO and goes to Other), then
the live stages. See `classify_parcel`.
"""

from __future__ import annotations

import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from io import BytesIO
from typing import Any

from openpyxl import Workbook
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ValidationError
from app.core.timezone import ist_day_bounds_for_date, to_ist
from app.integrations.shopify.report_fetch import (
    PROVIDER,
    RUN_ORDERS,
    RUN_PRODUCTS,
    RUN_UPDATED,
    parse_time,
)
from app.models.commerce_snapshot import CommerceOrderSnapshot
from app.models.courier_snapshot import CourierFetchRun, CourierShipmentSnapshot
from app.services.ims_shopify_delivered import (
    BUNDLE,
    NO_SKU,
    PRODUCTS,
    SKU_UNITS,
    UNITS,
    UNKNOWN_SKU,
    _Order,
    _successful,
    _table,
    coverage,
)

# --------------------------------------------------------------------------- vocabulary
DELIVERED, RTO, OFD = "delivered", "rto", "out_for_delivery"
IN_TRANSIT, PROCESSING, PENDING = "in_transit", "processing", "pending"
CANCELLED, OTHER = "cancelled", "other"
BUCKETS = (DELIVERED, PENDING, PROCESSING, IN_TRANSIT, OFD, RTO, CANCELLED, OTHER)
PARTIAL = "partially_delivered"
ORDER_STATUSES = (DELIVERED, PARTIAL, PENDING, PROCESSING, IN_TRANSIT, OFD, RTO, CANCELLED, OTHER)
LABELS = {
    DELIVERED: "Delivered",
    PARTIAL: "Partially delivered",
    PENDING: "Pending",
    PROCESSING: "Processing",
    IN_TRANSIT: "In transit",
    OFD: "Out for delivery",
    RTO: "RTO",
    CANCELLED: "Cancelled",
    OTHER: "Other / unclassified",
}
# Sub-statuses kept distinct inside a bucket.
ATTEMPTED = "delivery_attempted"  # inside in_transit
UNCONFIRMED_RTO = "unconfirmed_rto"  # inside other

# Data exceptions (the reason text is what users see, search and export).
R_UNCONFIRMED_RTO = "RTO not confirmed by courier"
R_CONFLICT = "Conflicting Shopify and Shiprocket statuses"
R_CANCEL_DELIVERED = (
    "Cancelled in Shopify, but a delivered parcel exists (cancellation/delivery conflict)"
)
R_CANCEL_ACTIVE = "Cancelled in Shopify, but the order has a shipment"
R_NO_STATUS = "Fulfilled without a confirmed delivery status"
R_NO_FULFILMENT = "Shiprocket shows a shipment but Shopify has no fulfilment"
R_LOST = "Courier reports the parcel lost, destroyed or untraceable"
R_UNKNOWN_STATUS = "Unrecognised Shopify delivery status"
R_SHARED_AWB = "The same AWB is on several Shopify orders (ambiguous shipment reference)"
R_SEVERAL_AWBS = "One Shopify fulfilment has several AWBs"
R_OVER = "Fulfilled quantity is more than the ordered quantity"
R_NO_ITEMS = "The fulfilment lists an item that is not on the order"
R_NO_LINES = "The order has no line items"
R_NO_TIME = "Delivered in Shopify without a delivery time"

# ---------------------------------------------------- Shopify / Shiprocket words
SH_DELIVERED = "DELIVERED"
SH_FAILED = {"NOT_DELIVERED", "FAILURE"}
SH_PROCESSING = {"CONFIRMED", "LABEL_PRINTED", "LABEL_PURCHASED", "SUBMITTED", "READY_FOR_PICKUP"}
SH_TRANSIT = {"IN_TRANSIT", "PICKED_UP", "DELAYED"}
SH_NO_STATUS = {"", "FULFILLED", "MARKED_AS_FULFILLED"}

SR_PREPICKUP = {
    "NEW",
    "OUT FOR PICKUP",
    "PICKUP SCHEDULED",
    "PICKUP GENERATED",
    "PICKUP QUEUED",
    "READY TO SHIP",
    "AWB ASSIGNED",
    "PICKUP EXCEPTION",
    "PICKUP RESCHEDULED",
}
SR_LOST = {"LOST", "DESTROYED", "UNTRACEABLE", "DAMAGED"}
SR_RTO_RETURNED = {"RTO DELIVERED", "REACHED BACK AT SELLER CITY"}
SR_RTO_MOVING = {"RTO IN TRANSIT", "RTO OFD"}


def sr_class(status: str | None) -> str:
    """The family of one Shiprocket status text."""
    s = (status or "").strip().upper()
    if s == "DELIVERED":
        return "delivered"
    if s.startswith("RTO") or s in SR_RTO_RETURNED:
        return "rto"
    if s == "OUT FOR DELIVERY":
        return "ofd"
    if s.startswith("UNDELIVERED"):
        return "attempt"
    if s in SR_PREPICKUP:
        return "prepickup"
    if s in SR_LOST:
        return "lost"
    if s in {"CANCELED", "CANCELLED"}:
        return "cancelled"
    if s == "SELF FULFILLED":
        return "self"
    return "transit" if s else "unknown"


def _rto_sub(sr_statuses: list[str]) -> str:
    texts = {(s or "").strip().upper() for s in sr_statuses}
    if texts & SR_RTO_RETURNED:
        return "rto_returned"
    if texts & SR_RTO_MOVING:
        return "rto_in_transit"
    return "rto_initiated"


@dataclass
class Parcel:
    awbs: tuple[str, ...]
    shopify_status: str
    sr_statuses: list[str]
    bucket: str
    sub: str
    source: str
    reasons: list[tuple[str, str]]  # (exception reason, detail)
    delivered_at: Any
    created_at: Any
    last_update: datetime | None
    lines: list[dict[str, Any]]


def classify_parcel(
    shopify: str | None, sr: list[str]
) -> tuple[str, str, str, list[tuple[str, str]]]:
    """(bucket, sub-status, source, exceptions) for ONE successful Shopify fulfilment, from its
    Shopify delivery status and the Shiprocket status of its AWB(s).

    1. Delivered wins when no other source contradicts it. Shopify DELIVERED against a Shiprocket
       RTO is a conflict (Other), never silently Delivered. Shiprocket-only delivery is Delivered.
    2. RTO needs Shiprocket. Shopify's NOT_DELIVERED alone is an UNCONFIRMED RTO (Other). If
       Shiprocket shows the parcel still moving, Shiprocket's stage is used and the difference is
       listed.
    3. Otherwise the more detailed Shiprocket stage is used; with no Shiprocket record the Shopify
       status decides. A fulfilled parcel with no delivery status is Other, never Delivered.
    """
    sh = (shopify or "").strip().upper()
    kinds = {sr_class(s) for s in sr}
    shown = ", ".join(sorted({(s or "").upper() for s in sr})) or "no Shiprocket record"
    detail = f"Shopify {sh or 'no status'}; Shiprocket {shown}"

    if "lost" in kinds:
        return OTHER, "lost_or_damaged", "Shiprocket", [(R_LOST, detail)]
    if sh == SH_DELIVERED and "rto" in kinds:
        return OTHER, "conflict", "Shopify + Shiprocket", [(R_CONFLICT, detail)]
    if sh in SH_FAILED and "delivered" in kinds:
        return OTHER, "conflict", "Shopify + Shiprocket", [(R_CONFLICT, detail)]
    if sh == SH_DELIVERED or "delivered" in kinds:
        source = (
            "Shopify + Shiprocket"
            if sh == SH_DELIVERED and "delivered" in kinds
            else ("Shopify" if sh == SH_DELIVERED else "Shiprocket")
        )
        return DELIVERED, "", source, []
    if "rto" in kinds:
        return RTO, _rto_sub(sr), "Shiprocket" + (" + Shopify" if sh in SH_FAILED else ""), []

    live = [k for k in ("ofd", "attempt", "transit", "prepickup") if k in kinds]
    if sh in SH_FAILED:
        if not live:
            return OTHER, UNCONFIRMED_RTO, "Shopify", [(R_UNCONFIRMED_RTO, detail)]
        reasons = [(R_CONFLICT, detail)]
    else:
        reasons = []
    if live:
        k = live[0]
        if k == "ofd":
            return OFD, "", "Shiprocket", reasons
        if k == "attempt" or (sh == "ATTEMPTED_DELIVERY" and k == "transit"):
            return IN_TRANSIT, ATTEMPTED, "Shiprocket", reasons
        if k == "prepickup":
            return PROCESSING, "", "Shiprocket", reasons
        return IN_TRANSIT, "", "Shiprocket", reasons

    # No usable Shiprocket evidence: the Shopify status decides.
    if sh == "OUT_FOR_DELIVERY":
        return OFD, "", "Shopify", []
    if sh == "ATTEMPTED_DELIVERY":
        return IN_TRANSIT, ATTEMPTED, "Shopify", []
    if sh in SH_TRANSIT:
        return IN_TRANSIT, "", "Shopify", []
    if sh in SH_PROCESSING:
        return PROCESSING, "", "Shopify", []
    if sh in SH_NO_STATUS or "self" in kinds:
        return OTHER, "no_delivery_status", "Shopify", [(R_NO_STATUS, detail)]
    return OTHER, "unrecognised_status", "Shopify", [(R_UNKNOWN_STATUS, detail)]


# --------------------------------------------------------------------------- result objects
@dataclass
class LineResult:
    line_id: str
    sku: str
    name: str
    ordered: int
    # (bucket, sub-status) -> packs
    allocation: Counter = field(default_factory=Counter)
    unit: str | None = None
    per_pack: int | None = None
    reason: str | None = None  # why the line has no IMS conversion

    def packs(self, bucket: str) -> int:
        return sum(n for (b, _), n in self.allocation.items() if b == bucket)

    def sub(self, bucket: str, sub: str) -> int:
        return self.allocation.get((bucket, sub), 0)


@dataclass
class OrderResult:
    number: str
    created_at: datetime | None
    day: date | None
    cancelled: bool
    status: str = OTHER
    status_sub: set[str] = field(default_factory=set)
    status_source: str = ""
    last_update: datetime | None = None
    lines: list[LineResult] = field(default_factory=list)
    parcels: list[Parcel] = field(default_factory=list)
    awbs: list[str] = field(default_factory=list)
    flags: list[tuple[str, str, str, int, str]] = field(
        default_factory=list
    )  # reason, sku, name, qty, detail


def _aware(value: Any) -> datetime | None:
    moment = value if isinstance(value, datetime) else parse_time(value)
    if moment is None:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _ist_iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return to_ist(_aware(value)).replace(tzinfo=None).isoformat(timespec="seconds") + "+05:30"


def order_status(totals: Counter, ordered: int) -> tuple[str, str]:
    """One status per order from its pack quantities by bucket, and a sub-status.

    Precedence: any delivered quantity -> Delivered (nothing else open, bar cancelled) or Partially
    delivered; all cancelled -> Cancelled; else the most active live stage, then RTO, then Other
    (unresolved), then Processing, then Pending."""
    delivered = totals[DELIVERED]
    if ordered <= 0:
        return OTHER, "no_lines"
    if delivered:
        return (DELIVERED if delivered + totals[CANCELLED] == ordered else PARTIAL), ""
    if totals[CANCELLED] == ordered:
        return CANCELLED, ""
    for bucket in (OFD, IN_TRANSIT, RTO, OTHER, PROCESSING, PENDING):
        if totals[bucket]:
            return bucket, ""
    return OTHER, "unclassified"


# --------------------------------------------------------------------------- the calculation
@dataclass(frozen=True)
class Shipment:
    """What Shiprocket holds for one shipment."""

    awb: str | None
    order_number: str | None
    status: str
    checked_at: datetime | None = None
    fetched_at: datetime | None = None
    # When Shiprocket says it was delivered / came back (the tracking scan when it has one).
    delivered_at: datetime | None = None
    rto_delivered_at: datetime | None = None


@dataclass
class Cohort:
    orders: list[OrderResult]
    exceptions: Counter  # (order, sku, name, reason, detail, treatment) -> packs
    unmapped: Counter  # reason -> packs
    shipments_seen: int = 0


def _name(line: dict[str, Any]) -> str:
    variant = line.get("variant_title")
    title = line.get("title") or ""
    return f"{title} ({variant})" if variant and variant != "Default Title" else title


def _why_no_conversion(line: dict[str, Any]) -> str:
    from app.services import ims_catalog

    if ims_catalog._is_bundle_or_kit(line.get("title") or ""):  # noqa: SLF001
        return BUNDLE
    return UNKNOWN_SKU if (line.get("sku") or "").strip() else NO_SKU


def compute(orders: list[_Order], shipments: list[Shipment]) -> Cohort:
    """The cohort's orders with every line split exactly by delivery outcome."""
    by_awb: dict[str, list[Shipment]] = defaultdict(list)
    by_order: dict[str, list[Shipment]] = defaultdict(list)
    for s in shipments:
        if s.awb:
            by_awb[s.awb].append(s)
        if s.order_number:
            by_order[s.order_number].append(s)

    awb_orders: dict[str, set[str]] = defaultdict(set)
    for order in orders:
        for f in _successful(order):
            for awb in f.get("tracking") or []:
                awb_orders[awb].add(order.number)

    cohort = Cohort([], Counter(), Counter(), len(shipments))
    for order in orders:
        cohort.orders.append(_one_order(order, by_awb, by_order, awb_orders, cohort))
    return cohort


def _one_order(
    order: _Order,
    by_awb: dict[str, list[Shipment]],
    by_order: dict[str, list[Shipment]],
    awb_orders: dict[str, set[str]],
    cohort: Cohort,
) -> OrderResult:
    created = _aware(order.created_at)
    result = OrderResult(
        order.number,
        created,
        to_ist(created).date() if created else None,
        order.cancelled_at is not None,
    )
    lines: dict[str, LineResult] = {}
    for line in order.lines:
        sku = (line.get("sku") or "").strip()
        lr = LineResult(line["line_id"], sku, _name(line), int(line.get("quantity") or 0))
        if sku in SKU_UNITS:
            lr.unit, lr.per_pack = SKU_UNITS[sku]
        else:
            lr.reason = _why_no_conversion(line)
        lines[lr.line_id] = lr
        result.lines.append(lr)

    def flag(reason: str, sku: str, name: str, qty: int, detail: str = "") -> None:
        result.flags.append((reason, sku, name, qty, detail))

    used: Counter = Counter()
    matched_awbs: set[str] = set()
    for f in _successful(order):
        tracking = tuple(f.get("tracking") or [])
        matched_awbs.update(tracking)
        sr_rows = [s for awb in tracking for s in by_awb.get(awb, [])]
        sr_texts = [s.status for s in sr_rows]
        bucket, sub, source, reasons = classify_parcel(f.get("display_status"), sr_texts)
        if any(len(awb_orders[awb]) > 1 for awb in tracking):
            bucket, sub, source = OTHER, "ambiguous_reference", "Shopify"
            reasons = [*reasons, (R_SHARED_AWB, ", ".join(tracking))]
        elif len(tracking) > 1:
            reasons = [*reasons, (R_SEVERAL_AWBS, ", ".join(tracking))]
        if (
            bucket == DELIVERED
            and not (f.get("delivered_at") or f.get("delivered_event_at"))
            and (f.get("display_status") or "").upper() == SH_DELIVERED
        ):
            reasons = [*reasons, (R_NO_TIME, "Shopify has no delivery time for this parcel")]
        # The last status update: the delivery time for a delivered parcel; otherwise the latest
        # moment its status was checked (the fulfilment, or Shiprocket's last tracking check).
        delivered_times = [_aware(f.get("delivered_at")), _aware(f.get("delivered_event_at"))]
        if bucket == DELIVERED:
            delivered_times += [_aware(x.delivered_at) for x in sr_rows if x.delivered_at]
        returned_times = [_aware(x.rto_delivered_at) for x in sr_rows if x.rto_delivered_at]
        if bucket == DELIVERED and any(delivered_times):
            last = max(x for x in delivered_times if x)
        elif bucket == RTO and returned_times:
            last = max(returned_times)
        else:
            stamps = [_aware(f.get("created_at"))]
            for s in sr_rows:
                # Shiprocket's own tracking check when it has one, else when the shipment was read.
                stamps.append(_aware(s.checked_at) or _aware(s.fetched_at))
            last = max((x for x in stamps if x), default=None)
        parcel = Parcel(
            tracking,
            (f.get("display_status") or "").upper(),
            sr_texts,
            bucket,
            sub,
            source,
            reasons,
            f.get("delivered_at") or f.get("delivered_event_at"),
            f.get("created_at"),
            last,
            [],
        )
        result.parcels.append(parcel)
        result.awbs.extend(a for a in tracking if a not in result.awbs)

        for part in f.get("lines") or []:
            lr = lines.get(part["line_id"])
            quantity = int(part.get("quantity") or 0)
            if quantity <= 0:
                continue
            if lr is None:
                flag(R_NO_ITEMS, "", "", quantity, ", ".join(tracking))
                continue
            room = max(lr.ordered - used[lr.line_id], 0)
            take = min(quantity, room)
            if take:
                lr.allocation[(bucket, sub)] += take
                used[lr.line_id] += take
                parcel.lines.append({"line_id": lr.line_id, "sku": lr.sku, "packs": take})
            if quantity > take:
                flag(R_OVER, lr.sku, lr.name, quantity - take, ", ".join(tracking))
            for reason, detail in reasons:
                flag(reason, lr.sku, lr.name, take, detail)
        if not (f.get("lines") or []):
            for reason, detail in reasons:
                flag(reason, "", "", 0, detail)

    # What the parcels did not cover: cancelled, or still waiting.
    extra = [s for s in by_order.get(order.number, []) if not s.awb or s.awb not in matched_awbs]
    kinds = {sr_class(s.status) for s in extra}
    for lr in lines.values():
        left = lr.ordered - used[lr.line_id]
        if left <= 0:
            continue
        if result.cancelled:
            lr.allocation[(CANCELLED, "")] += left
        elif not kinds or kinds <= {"cancelled"}:
            lr.allocation[(PENDING, "")] += left
        elif kinds <= {"prepickup", "cancelled"}:
            lr.allocation[(PROCESSING, "")] += left
        else:
            lr.allocation[(OTHER, "shiprocket_without_fulfilment")] += left
            shown = ", ".join(sorted({s.status.upper() for s in extra}))
            flag(R_NO_FULFILMENT, lr.sku, lr.name, left, f"Shiprocket {shown}")

    if result.cancelled:
        delivered = sum(lr.packs(DELIVERED) for lr in lines.values())
        shipped = sum(
            lr.packs(b) for lr in lines.values() for b in (RTO, OFD, IN_TRANSIT, PROCESSING)
        )
        if delivered:
            for lr in lines.values():
                if lr.packs(DELIVERED):
                    flag(
                        R_CANCEL_DELIVERED,
                        lr.sku,
                        lr.name,
                        lr.packs(DELIVERED),
                        "delivered parcel kept",
                    )
        if shipped:
            for lr in lines.values():
                qty = sum(lr.packs(b) for b in (RTO, OFD, IN_TRANSIT, PROCESSING))
                if qty:
                    flag(R_CANCEL_ACTIVE, lr.sku, lr.name, qty, "")

    totals: Counter = Counter()
    ordered = 0
    for lr in lines.values():
        ordered += lr.ordered
        for (bucket, _), n in lr.allocation.items():
            totals[bucket] += n
    if not lines:
        flag(R_NO_LINES, "", "", 0, "")
    result.status, why = order_status(totals, ordered)
    if why:
        result.status_sub.add(why)
    wanted = DELIVERED if result.status in (DELIVERED, PARTIAL) else result.status
    sources = {p.source for p in result.parcels if p.bucket == wanted}
    for lr in lines.values():
        for (bucket, sub), n in lr.allocation.items():
            if bucket != wanted or not n:
                continue
            if sub:
                result.status_sub.add(sub)
            if not any(p.bucket == bucket for p in result.parcels):
                # Quantity no parcel covers: Shopify knows it is cancelled / unfulfilled;
                # Shiprocket is what says a shipment is being prepared (or has activity).
                sources.add(
                    "Shiprocket"
                    if bucket == PROCESSING or sub == "shiprocket_without_fulfilment"
                    else "Shopify"
                )
    result.status_source = " / ".join(sorted(sources)) or "Shopify"
    stamps = [p.last_update for p in result.parcels if p.last_update]
    stamps += [_aware(order.cancelled_at)] if order.cancelled_at else []
    result.last_update = max(stamps) if stamps else created

    # Exceptions and unmapped lines
    for reason, sku, name, qty, detail in result.flags:
        where = "Counted under " + _treatment(reason, result)
        cohort.exceptions[(order.number, sku, name, reason, detail, where)] += qty
    for lr in lines.values():
        if lr.reason:
            cohort.exceptions[
                (order.number, lr.sku, lr.name, lr.reason, "", "Not in the product quantities")
            ] += lr.ordered
            cohort.unmapped[lr.reason] += lr.ordered
    return result


def _treatment(reason: str, result: OrderResult) -> str:
    if reason in (
        R_UNCONFIRMED_RTO,
        R_CONFLICT,
        R_NO_STATUS,
        R_LOST,
        R_UNKNOWN_STATUS,
        R_SHARED_AWB,
        R_NO_FULFILMENT,
    ):
        return "Other"
    if reason == R_CANCEL_DELIVERED:
        return "Delivered"
    if reason in (R_CANCEL_ACTIVE, R_SEVERAL_AWBS, R_NO_TIME):
        return "its parcel's status"
    return "Other (not in the ordered quantity)" if reason in (R_OVER, R_NO_ITEMS) else "Other"


# --------------------------------------------------------------------------- the report
def parse_month(value: str | None) -> tuple[int, int]:
    """'2026-11' -> (2026, 11); the current IST month when omitted."""
    if not value:
        today = to_ist(datetime.now(UTC)).date()
        return today.year, today.month
    try:
        year, month = (int(x) for x in value.split("-"))
        date(year, month, 1)
    except (ValueError, TypeError) as exc:
        raise ValidationError("Month must look like 2026-11.") from exc
    if not 2020 <= year <= 2100:
        raise ValidationError("Month is out of range.")
    return year, month


def month_bounds(year: int, month: int) -> tuple[datetime, datetime, date, date]:
    """The IST month as UTC instants: [start, end). Plus its first and last IST dates."""
    first = date(year, month, 1)
    following = date(year + (month == 12), month % 12 + 1, 1)
    return (
        ist_day_bounds_for_date(first)[0],
        ist_day_bounds_for_date(following)[0],
        first,
        following - timedelta(days=1),
    )


def _zero() -> dict[str, int]:
    return dict.fromkeys(BUCKETS, 0)


def aggregate(cohort: Cohort, first: date, last: date) -> dict[str, Any]:
    """Summary, product and daily figures, all from the same order results."""
    status_counts = Counter(o.status for o in cohort.orders)
    attempted_orders = sum(
        1 for o in cohort.orders if o.status == IN_TRANSIT and ATTEMPTED in o.status_sub
    )
    other_subs: Counter = Counter()
    rto_subs: Counter = Counter()
    for o in cohort.orders:
        if o.status == OTHER:
            other_subs[next(iter(sorted(o.status_sub)), "other")] += 1
        if o.status == RTO:
            rto_subs[next(iter(sorted(o.status_sub)), "rto_initiated")] += 1

    products: dict[str, dict[str, Any]] = {}
    for p in PRODUCTS:
        products[p.name] = {
            "category": p.category,
            "name": p.name,
            "unit": p.unit,
            "skus": {
                sku: {
                    "sku": sku,
                    "units_per_pack": per,
                    "packs": 0,
                    "units": _zero(),
                    "ordered_units": 0,
                    "attempted_units": 0,
                    "unconfirmed_rto_units": 0,
                }
                for sku, per in p.skus
            },
        }
    by_sku_product = {sku: p.name for p in PRODUCTS for sku, _ in p.skus}
    by_unit: dict[str, dict[str, int]] = {u: _zero() | {"ordered": 0} for u in UNITS}
    daily: dict[date, Counter] = defaultdict(Counter)
    cursor = first
    while cursor <= last:
        daily[cursor] = Counter()
        cursor += timedelta(days=1)

    for order in cohort.orders:
        if order.day is not None:
            daily[order.day]["orders"] += 1
            daily[order.day][order.status] += 1
        for lr in order.lines:
            if lr.unit is None:
                continue
            cell = products[by_sku_product[lr.sku]]["skus"][lr.sku]
            cell["packs"] += lr.ordered
            cell["ordered_units"] += lr.ordered * lr.per_pack
            by_unit[lr.unit]["ordered"] += lr.ordered * lr.per_pack
            for (bucket, sub), n in lr.allocation.items():
                cell["units"][bucket] += n * lr.per_pack
                by_unit[lr.unit][bucket] += n * lr.per_pack
                if bucket == IN_TRANSIT and sub == ATTEMPTED:
                    cell["attempted_units"] += n * lr.per_pack
                if bucket == OTHER and sub == UNCONFIRMED_RTO:
                    cell["unconfirmed_rto_units"] += n * lr.per_pack

    categories: dict[str, dict[str, Any]] = {}
    for p in PRODUCTS:
        row = products[p.name]
        skus = list(row["skus"].values())
        ordered = sum(s["ordered_units"] for s in skus)
        buckets = {b: sum(s["units"][b] for s in skus) for b in BUCKETS}
        entry = {
            "name": p.name,
            "unit": p.unit,
            "ordered": ordered,
            **buckets,
            "delivery_attempted": sum(s["attempted_units"] for s in skus),
            "unconfirmed_rto": sum(s["unconfirmed_rto_units"] for s in skus),
            "remaining": ordered - buckets[DELIVERED] - buckets[CANCELLED],
            "packs_ordered": sum(s["packs"] for s in skus),
            "skus": [
                {
                    "sku": s["sku"],
                    "units_per_pack": s["units_per_pack"],
                    "packs_ordered": s["packs"],
                    "ordered": s["ordered_units"],
                    **s["units"],
                    "delivery_attempted": s["attempted_units"],
                    "unconfirmed_rto": s["unconfirmed_rto_units"],
                    "remaining": s["ordered_units"] - s["units"][DELIVERED] - s["units"][CANCELLED],
                }
                for s in skus
            ],
        }
        categories.setdefault(p.category, {"category": p.category, "products": []})[
            "products"
        ].append(entry)

    return {
        "orders_total": len(cohort.orders),
        "statuses": {s: status_counts.get(s, 0) for s in ORDER_STATUSES},
        "status_sub": {
            ATTEMPTED: attempted_orders,
            "other": dict(other_subs),
            "rto": dict(rto_subs),
        },
        "unit_totals": by_unit,
        "categories": list(categories.values()),
        "daily": [
            {
                "date": d.isoformat(),
                "orders": c["orders"],
                **{s: c.get(s, 0) for s in ORDER_STATUSES},
            }
            for d, c in sorted(daily.items())
        ],
        "unmapped": dict(cohort.unmapped),
    }


def _line_status(lr: LineResult) -> str:
    totals = Counter({b: lr.packs(b) for b in BUCKETS})
    return order_status(totals, lr.ordered)[0]


def order_dict(o: OrderResult) -> dict[str, Any]:
    lines = []
    for lr in o.lines:
        per = lr.per_pack
        row = {
            "sku": lr.sku,
            "product": lr.name,
            "mapped": lr.unit is not None,
            "unit": lr.unit,
            "units_per_pack": per,
            "ordered_packs": lr.ordered,
            "delivered_packs": lr.packs(DELIVERED),
            "remaining_packs": lr.ordered - lr.packs(DELIVERED) - lr.packs(CANCELLED),
            "buckets": {b: lr.packs(b) for b in BUCKETS if lr.packs(b)},
            "status": _line_status(lr),
            "reason": lr.reason,
        }
        if per:
            row |= {
                "ordered_units": lr.ordered * per,
                "delivered_units": row["delivered_packs"] * per,
                "remaining_units": row["remaining_packs"] * per,
            }
        lines.append(row)
    return {
        "order_number": o.number,
        "placed_at": _ist_iso(o.created_at),
        "placed_date": o.day.isoformat() if o.day else None,
        "status": o.status,
        "status_label": LABELS[o.status],
        "status_sub": sorted(o.status_sub),
        "status_source": o.status_source,
        "last_update": _ist_iso(o.last_update),
        "cancelled": o.cancelled,
        "awbs": o.awbs,
        "lines": lines,
        "fulfilments": [
            {
                "awbs": list(p.awbs),
                "shopify_status": p.shopify_status,
                "shiprocket_status": ", ".join(sorted({s.upper() for s in p.sr_statuses})) or None,
                "bucket": p.bucket,
                "sub": p.sub or None,
                "source": p.source,
                "delivered_at": _ist_iso(_aware(p.delivered_at)),
                "created_at": _ist_iso(_aware(p.created_at)),
                "items": p.lines,
            }
            for p in o.parcels
        ],
        "exceptions": sorted({r for r, *_ in o.flags}),
    }


def filter_orders(
    orders: list[OrderResult],
    *,
    q: str | None = None,
    product: str | None = None,
    sku: str | None = None,
    status: str | None = None,
    day: date | None = None,
) -> list[OrderResult]:
    needle = (q or "").strip().lower()
    out = []
    for o in orders:
        if needle and needle not in o.number.lower():
            continue
        if status and o.status != status:
            continue
        if day and o.day != day:
            continue
        if product and not any(lr.name == product or _product_of(lr) == product for lr in o.lines):
            continue
        if sku and not any(sku.lower() in lr.sku.lower() for lr in o.lines):
            continue
        out.append(o)
    return out


_PRODUCT_BY_SKU = {sku: p.name for p in PRODUCTS for sku, _ in p.skus}


def _product_of(lr: LineResult) -> str | None:
    return _PRODUCT_BY_SKU.get(lr.sku)


def exceptions_view(
    cohort: Cohort, *, q: str | None = None, full: bool = False, preview: int = 200
) -> dict[str, Any]:
    needle = (q or "").strip().lower()
    rows = []
    for (order, sku, name, reason, detail, treatment), qty in sorted(cohort.exceptions.items()):
        if needle and needle not in " ".join((order, sku, name, reason, detail)).lower():
            continue
        rows.append(
            {
                "order_number": order,
                "sku": sku,
                "product_name": name,
                "quantity": qty,
                "reason": reason,
                "detail": detail,
                "treatment": treatment,
            }
        )
    reasons: dict[str, dict[str, int]] = {}
    for r in rows:
        agg = reasons.setdefault(r["reason"], {"rows": 0, "quantity": 0})
        agg["rows"] += 1
        agg["quantity"] += r["quantity"]
    return {
        "rows": rows if full else rows[:preview],
        "total": len(rows),
        "reasons": [
            {"reason": k, **v} for k, v in sorted(reasons.items(), key=lambda kv: -kv[1]["rows"])
        ],
    }


# --------------------------------------------------------------------------- loading
async def _cohort_rows(session: AsyncSession, start: datetime, end: datetime) -> list[_Order]:
    s = CommerceOrderSnapshot
    found: list[_Order] = []
    after: tuple[Any, str] | None = None
    while True:
        stmt = (
            select(
                s.id, s.order_number, s.order_created_at, s.cancelled_at, s.lines, s.fulfillments
            )
            .where(s.provider == PROVIDER, s.order_created_at >= start, s.order_created_at < end)
            .order_by(s.order_created_at, s.id)
            .limit(2000)
        )
        if after is not None:
            stmt = stmt.where(
                or_(
                    s.order_created_at > after[0],
                    (s.order_created_at == after[0]) & (s.id > after[1]),
                )
            )
        page = (await session.execute(stmt)).all()
        if not page:
            break
        found += [
            _Order(r.order_number, r.order_created_at, r.cancelled_at, r.lines, r.fulfillments)
            for r in page
        ]
        after = (page[-1].order_created_at, page[-1].id)
        if len(page) < 2000:
            break
    return found


async def _shipments(session: AsyncSession, orders: list[_Order]) -> list[Shipment]:
    c = CourierShipmentSnapshot
    numbers = [o.number for o in orders]
    awbs = sorted({a for o in orders for f in _successful(o) for a in f.get("tracking") or []})
    seen: dict[Any, Shipment] = {}
    for column, values in ((c.channel_order_id, numbers), (c.awb, awbs)):
        for i in range(0, len(values), 800):
            rows = await session.execute(
                select(
                    c.external_shipment_id,
                    c.awb,
                    c.channel_order_id,
                    c.order_status,
                    c.tracking_checked_at,
                    c.fetched_at,
                    c.tracking_delivered_at,
                    c.delivered_at,
                    c.tracking_rto_delivered_at,
                    c.rto_delivered_at,
                ).where(c.is_return.is_(False), column.in_(values[i : i + 800]))
            )
            for r in rows:
                seen[r.external_shipment_id] = Shipment(
                    r.awb,
                    r.channel_order_id,
                    r.order_status,
                    r.tracking_checked_at,
                    r.fetched_at,
                    r.tracking_delivered_at or r.delivered_at,
                    r.tracking_rto_delivered_at or r.rto_delivered_at,
                )
    return list(seen.values())


async def freshness(
    session: AsyncSession, tracking_checked: datetime | None, first: date, last: date
) -> dict[str, Any]:
    async def run(provider: str) -> datetime | None:
        return await session.scalar(
            select(func.max(CourierFetchRun.finished_at)).where(
                CourierFetchRun.provider == provider, CourierFetchRun.complete.is_(True)
            )
        )

    stored = await session.scalar(
        select(func.max(CommerceOrderSnapshot.fetched_at)).where(
            CommerceOrderSnapshot.provider == PROVIDER
        )
    )
    shopify_orders = max(
        [x for x in (await run(RUN_UPDATED), await run(RUN_ORDERS), stored) if x], default=None
    )
    return {
        "shopify_orders": _ist_iso(shopify_orders),
        "shopify_products": _ist_iso(await run(RUN_PRODUCTS)),
        "shiprocket_orders": _ist_iso(await run("shiprocket")),
        "shiprocket_tracking": _ist_iso(tracking_checked),
        "coverage": await coverage(session, first, last),
        "note": (
            "The cohort holds every Shopify order placed in the month that has been fetched. "
            "Statuses are as of the last Shopify and Shiprocket fetch shown here, not live."
        ),
    }


# A short in-process cache: the same month is read again while someone types in a filter box.
# It is trusted only while the stored data is unchanged (the version below), so a fetch shows
# up at once, and never for longer than CACHE_SECONDS.
CACHE_SECONDS = 60.0
_CACHE: dict[tuple[int, int], tuple[float, tuple, Cohort, dict[str, Any], datetime | None]] = {}


def clear_cache() -> None:
    _CACHE.clear()


async def _version(session: AsyncSession, start: datetime, end: datetime) -> tuple:
    s, c = CommerceOrderSnapshot, CourierShipmentSnapshot
    orders = (
        await session.execute(
            select(func.count(), func.max(s.fetched_at)).where(
                s.provider == PROVIDER, s.order_created_at >= start, s.order_created_at < end
            )
        )
    ).one()
    ships = (
        await session.execute(
            select(func.count(), func.max(c.fetched_at), func.max(c.tracking_checked_at)).where(
                c.is_return.is_(False)
            )
        )
    ).one()
    return (*orders, *ships)


async def _computed(
    session: AsyncSession,
    key: tuple[int, int],
    start: datetime,
    end: datetime,
    first: date,
    last: date,
) -> tuple[Cohort, dict[str, Any], datetime | None]:
    version = await _version(session, start, end)
    hit = _CACHE.get(key)
    if hit and hit[1] == version and time.monotonic() - hit[0] < CACHE_SECONDS:
        return hit[2], hit[3], hit[4]
    orders = await _cohort_rows(session, start, end)
    shipments = await _shipments(session, orders)
    cohort = compute(orders, shipments)
    agg = aggregate(cohort, first, last)
    tracking = max((x.checked_at for x in shipments if x.checked_at), default=None)
    if len(_CACHE) >= 6:
        _CACHE.pop(min(_CACHE, key=lambda k: _CACHE[k][0]))
    _CACHE[key] = (time.monotonic(), version, cohort, agg, tracking)
    return cohort, agg, tracking


async def available_months(session: AsyncSession) -> list[dict[str, Any]]:
    """Months (IST) that have stored Shopify orders, newest first, with their order counts."""
    s = CommerceOrderSnapshot
    if session.bind is not None and session.bind.dialect.name == "sqlite":
        month = func.strftime("%Y-%m", s.order_created_at, "+5 hours", "+30 minutes")
    else:
        month = func.to_char(func.timezone("Asia/Kolkata", s.order_created_at), "YYYY-MM")
    rows = (
        await session.execute(
            select(month.label("m"), func.count().label("n"))
            .where(s.provider == PROVIDER, s.order_created_at.is_not(None))
            .group_by(month)
            .order_by(month.desc())
        )
    ).all()
    out = []
    for m, n in rows:
        year, mon = (int(x) for x in m.split("-"))
        out.append({"month": m, "label": date(year, mon, 1).strftime("%B %Y"), "orders": n})
    return out


async def build(
    session: AsyncSession,
    month: str | None,
    *,
    q: str | None = None,
    product: str | None = None,
    sku: str | None = None,
    status: str | None = None,
    day: date | None = None,
    exception_q: str | None = None,
    page: int = 1,
    page_size: int = 50,
    full: bool = False,
) -> dict[str, Any]:
    if status and status not in ORDER_STATUSES:
        raise ValidationError("Unknown status.")
    year, mon = parse_month(month)
    start, end, first, last = month_bounds(year, mon)
    cohort, agg, tracking = await _computed(session, (year, mon), start, end, first, last)
    chosen = filter_orders(cohort.orders, q=q, product=product, sku=sku, status=status, day=day)
    page_size = max(1, min(page_size, 200))
    shown = chosen if full else chosen[(page - 1) * page_size : page * page_size]
    return {
        "month": f"{year:04d}-{mon:02d}",
        "label": first.strftime("%B %Y"),
        "filters": {
            "q": q,
            "product": product,
            "sku": sku,
            "status": status,
            "date": day.isoformat() if day else None,
            "exception_q": exception_q,
        },
        "boundaries": {
            "start_ist": f"{first.isoformat()}T00:00:00+05:30",
            "end_ist": f"{last.isoformat()}T23:59:59+05:30",
            "start_utc": start.isoformat(),
            "end_utc": end.isoformat(),
        },
        "generated_at": _ist_iso(datetime.now(UTC)),
        **agg,
        "orders": {
            "rows": [order_dict(o) for o in shown],
            "total": len(chosen),
            "page": page,
            "page_size": page_size,
        },
        "exceptions": exceptions_view(cohort, q=exception_q, full=full),
        "refresh": await freshness(session, tracking, first, last),
        "shipments_considered": cohort.shipments_seen,
    }


# --------------------------------------------------------------------------- Excel
def to_xlsx(report: dict[str, Any]) -> bytes:
    """Six sheets, from the same figures the page shows (pass a `full` report)."""
    wb = Workbook()
    st = report["statuses"]
    ws = wb.active
    ws.title = "Monthly Summary"
    b, rf = report["boundaries"], report["refresh"]
    rows: list[list[Any]] = [
        ["Month", report["label"]],
        ["Order placement window (IST)", f"{b['start_ist']} to {b['end_ist']}"],
        ["Order placement window (UTC)", f"{b['start_utc']} to {b['end_utc']} (end excluded)"],
        ["Report generated at", report["generated_at"]],
        ["Shopify orders last refreshed", rf["shopify_orders"]],
        ["Shopify products last refreshed", rf["shopify_products"]],
        ["Shiprocket orders last refreshed", rf["shiprocket_orders"]],
        ["Shiprocket tracking last refreshed", rf["shiprocket_tracking"]],
        ["Note", rf["note"]],
        ["", ""],
        ["Total orders placed", report["orders_total"]],
        *[[LABELS[s], st[s]] for s in ORDER_STATUSES],
        ["  of In transit: delivery attempted", report["status_sub"][ATTEMPTED]],
        ["", ""],
    ]
    for unit in UNITS:
        rows.append([f"Ordered quantity ({unit})", report["unit_totals"][unit]["ordered"]])
    _table(ws, ["Measure", "Value"], rows, [44, 70])

    cols = [
        "IMS Category",
        "Product",
        "Unit",
        "Ordered",
        "Delivered",
        "Pending",
        "Processing",
        "In transit",
        "of which delivery attempted",
        "Out for delivery",
        "RTO",
        "Cancelled",
        "Other",
        "of which unconfirmed RTO",
        "Remaining",
    ]
    prod_rows = [
        [
            c["category"],
            p["name"],
            p["unit"],
            p["ordered"],
            p[DELIVERED],
            p[PENDING],
            p[PROCESSING],
            p[IN_TRANSIT],
            p["delivery_attempted"],
            p[OFD],
            p[RTO],
            p[CANCELLED],
            p[OTHER],
            p["unconfirmed_rto"],
            p["remaining"],
        ]
        for c in report["categories"]
        for p in c["products"]
    ]
    _table(
        wb.create_sheet("Product-wise Quantities"),
        cols,
        prod_rows,
        [26, 28, 10, 12, 12, 12, 12, 12, 14, 14, 10, 12, 10, 14, 12],
    )

    _table(
        wb.create_sheet("Daily Order Breakdown"),
        ["Order date (IST)", "Orders placed", *[LABELS[s] for s in ORDER_STATUSES]],
        [[d["date"], d["orders"], *[d[s] for s in ORDER_STATUSES]] for d in report["daily"]],
        [16, 14] + [14] * len(ORDER_STATUSES),
    )

    detail = []
    for o in report["orders"]["rows"]:
        for ln in o["lines"]:
            detail.append(
                [
                    o["order_number"],
                    o["placed_at"],
                    ln["product"],
                    ln["sku"] or None,
                    ln["ordered_packs"],
                    ln.get("units_per_pack"),
                    ln.get("ordered_units"),
                    ln["unit"],
                    ln["delivered_packs"],
                    ln.get("delivered_units"),
                    ln.get("remaining_units"),
                    LABELS[ln["status"]],
                    o["status_label"],
                    "; ".join(
                        f"{', '.join(f['awbs']) or 'no AWB'}: Shopify {f['shopify_status'] or '-'}"
                        f" / Shiprocket {f['shiprocket_status'] or '-'} -> {LABELS[f['bucket']]}"
                        for f in o["fulfilments"]
                    )
                    or "No fulfilment",
                    ", ".join(o["awbs"]) or None,
                    o["status_source"],
                    o["last_update"],
                ]
            )
    _table(
        wb.create_sheet("Individual Order Details"),
        [
            "Shopify Order",
            "Placed (IST)",
            "Product",
            "SKU",
            "Ordered packs",
            "Units per pack",
            "Ordered quantity",
            "Unit",
            "Delivered packs",
            "Delivered quantity",
            "Remaining quantity",
            "Line status",
            "Order status",
            "Fulfilment details",
            "AWB",
            "Status source",
            "Last status evidence (IST)",
        ],
        detail,
        [16, 22, 40, 18, 14, 12, 14, 8, 14, 14, 14, 18, 18, 70, 28, 22, 24],
    )

    sku_rows = [
        [
            c["category"],
            p["name"],
            s["sku"],
            s["packs_ordered"],
            s["units_per_pack"],
            p["unit"],
            s["ordered"],
            s[DELIVERED],
            s[PENDING],
            s[PROCESSING],
            s[IN_TRANSIT],
            s["delivery_attempted"],
            s[OFD],
            s[RTO],
            s[CANCELLED],
            s[OTHER],
            s["unconfirmed_rto"],
            s["remaining"],
        ]
        for c in report["categories"]
        for p in c["products"]
        for s in p["skus"]
    ]
    _table(
        wb.create_sheet("SKU Breakdown"),
        [
            "IMS Category",
            "Product",
            "SKU",
            "Packs ordered",
            "Units per pack",
            "Unit",
            "Ordered quantity",
            "Delivered",
            "Pending",
            "Processing",
            "In transit",
            "of which delivery attempted",
            "Out for delivery",
            "RTO",
            "Cancelled",
            "Other",
            "of which unconfirmed RTO",
            "Remaining",
        ],
        sku_rows,
        [26, 28, 18, 14, 12, 8, 14, 12, 10, 12, 10, 14, 14, 8, 10, 8, 14, 12],
    )
    _table(
        wb.create_sheet("Data Exceptions"),
        [
            "Shopify Order Number",
            "SKU",
            "Product Name",
            "Quantity (packs)",
            "Reason",
            "Detail",
            "Treatment in this report",
        ],
        [
            [
                x["order_number"],
                x["sku"] or None,
                x["product_name"],
                x["quantity"],
                x["reason"],
                x["detail"] or None,
                x["treatment"],
            ]
            for x in report["exceptions"]["rows"]
        ],
        [22, 20, 56, 16, 70, 60, 36],
    )
    buffer = BytesIO()
    wb.save(buffer)
    return buffer.getvalue()
