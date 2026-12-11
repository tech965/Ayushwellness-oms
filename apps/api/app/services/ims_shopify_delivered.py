"""Delivered Products, from Shopify only. READ ONLY: it reads the stored Shopify
orders, writes nothing, moves no stock and calls nobody.

* **Delivered**: a successful fulfilment whose current Shopify status is
  Delivered. "Fulfilled" is not delivered, and nothing else is counted.
* **Date**: Shopify's delivery time, else its first "Delivered" event (IST).
* **Quantity**: the quantity in that fulfilment, times the units in one pack of
  that exact SKU (`PRODUCTS`). Units are never added across Outer, Bottle and
  Jar. Each fulfilment counts once.
* **Products**: only the IMS products below, each shown even with nothing
  delivered. Anything else, and anything unclear, is a data exception.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime
from io import BytesIO
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.timezone import to_ist
from app.integrations.shopify.report_fetch import PROVIDER, RUN_UPDATED, parse_time
from app.models.commerce_snapshot import CommerceOrderSnapshot
from app.models.courier_snapshot import CourierFetchRun
from app.services import ims_catalog
from app.services.ims_sku_service import inactive_keys, registry
from app.services.ims_delivery_report import EXCEPTION_PREVIEW, _write, resolve_range

OUTER, BOTTLE, JAR = "Outer", "Bottle", "Jar"
UNITS = (OUTER, BOTTLE, JAR)


@dataclass(frozen=True)
class Product:
    category: str
    name: str
    unit: str
    skus: tuple[tuple[str, int], ...]  # (SKU, units in one pack)


def _sizes(stem: str, sizes: tuple[int, ...] = (30, 60, 90)) -> tuple[tuple[str, int], ...]:
    """The pack sizes of one product: the first is 1 unit, the next 2, then 3."""
    return tuple((f"{stem}-{size}", units) for units, size in enumerate(sizes, start=1))


_HERBAL = ims_catalog.HERBAL_MASALA
_AYUR = ims_catalog.AYURVEDIC_PRODUCTS
_NUTRA = ims_catalog.NUTRACEUTICAL_PRODUCTS

# The IMS products and the verified conversion of every SKU, approved by the
# business on 2 Dec 2026. A SKU that is not here is never converted or guessed.
# AW-BV-GM-60 is 2 jars: the "2 free" offer in its title may no longer apply.
PRODUCTS: tuple[Product, ...] = (
    Product(_HERBAL, "Paan Flavour", OUTER, _sizes("AW-HM-PN", (60, 120, 180))),
    Product(_HERBAL, "Gutka Flavour", OUTER, _sizes("AW-HM-CR", (60, 120, 180))),
    Product(_HERBAL, "Royal Tobacco Flavour", OUTER, _sizes("AW-HM-RG", (60, 120, 180))),
    Product(_AYUR, "Arjuna Plus Tablets", BOTTLE, _sizes("ARJ-PLS")),
    Product(_AYUR, "Vajrashakti Capsules", BOTTLE, _sizes("VJR-SKT")),
    Product(_AYUR, "Himalayan Shilajit Drops", BOTTLE, _sizes("AW-HS-DP", (30, 60))),
    # The 60 and 90 packs are retired (`ims_catalog.RETIRED_SKUS`) but old orders
    # still convert. A 100-count jar is 1 jar.
    Product(_NUTRA, "Sleep Gummies (30)", JAR, _sizes("AW-SG-GM")),
    Product(_NUTRA, "Sleep Gummies (100)", JAR, (("AW-SG-GM-100", 1),)),
    Product(_NUTRA, "Beauty Gummies", JAR, _sizes("AW-BV-GM", (30, 60))),
    Product(_NUTRA, "Lung Care Tablets", BOTTLE, _sizes("AW-LC-TB")),
    Product(_NUTRA, "Liver Care Tablets", BOTTLE, _sizes("AW-LD-TB")),
    Product(_NUTRA, "Immune Care Tablets", BOTTLE, _sizes("AW-IC-TB")),
    Product(_NUTRA, "Gut Fuel Capsules", BOTTLE, _sizes("AW-GF-CP")),
    Product(_NUTRA, "Dia Shield Tablets", BOTTLE, _sizes("AW-DS-TB", (20, 40, 60))),
    Product(_NUTRA, "Calcium + Vitamins", BOTTLE, _sizes("AW-CV-TB")),
    Product(_NUTRA, "Brain Fuel Capsules", BOTTLE, _sizes("AW-BF-CP")),
)
SKU_UNITS: dict[str, tuple[str, int]] = {
    sku: (p.unit, units) for p in PRODUCTS for sku, units in p.skus
}

# Warehouse stock (owner, 11 Dec 2026): every product is counted in Outers. The
# smallest pack of each product is 1 Outer (Herbal Masala 60 pouches, Brain Fuel
# 60 capsules, Arjuna 30 tablets, Shilajit 30 ml, gummies 30), the next pack 2 and
# the next 3. The store's Herbal Masala bulk order is "21 OUTERS".
STOCK_UNIT = OUTER
BULK_OUTERS: dict[str, tuple[str, int]] = {
    "Paan Flavour": ("AW-HM-PN-21", 21),
    "Gutka Flavour": ("AW-HM-CR-21", 21),
    "Royal Tobacco Flavour": ("AW-HM-RG-21", 21),
}


def stock_skus(product: Product) -> tuple[tuple[str, int], ...]:
    """Every SKU of `product` and the Outers one sale of it takes from stock."""
    bulk = BULK_OUTERS.get(product.name)
    return product.skus + ((bulk,) if bulk else ())


STOCK_OUTERS: dict[str, tuple[str, int]] = {
    sku: (p.name, units) for p in PRODUCTS for sku, units in stock_skus(p)
}

DELIVERED = "DELIVERED"
# Fulfilled, with no word from a courier about what happened next.
NO_DELIVERY_STATUS = {
    "", "FULFILLED", "MARKED_AS_FULFILLED", "CONFIRMED", "SUBMITTED",
    "LABEL_PURCHASED", "LABEL_PRINTED",
}

NO_SKU = "The Shopify item has no SKU"
BUNDLE = "Bundle or kit: not an IMS product"
UNKNOWN_SKU = "SKU has no verified IMS conversion"
INACTIVE_SKU = "SKU is deactivated in SKU Management"
SHARED_AWB = "The same AWB is on several Shopify orders"
SEVERAL_AWBS = "One Shopify fulfilment has several AWBs"
NO_ITEMS = "The delivered fulfilment lists no items"
OVER_ORDERED = "Delivered quantity is more than the ordered quantity"
CANCELLED_ORDER = "The order is cancelled in Shopify"
NO_TIME = "Delivered in Shopify without a delivery time (listed by order date)"
NO_STATUS = "Fulfilled, but Shopify has no delivery status (listed by fulfilment date)"


@dataclass(frozen=True)
class _Order:
    number: str
    created_at: datetime | None
    cancelled_at: datetime | None
    lines: list[dict[str, Any]]
    fulfillments: list[dict[str, Any]]


def _successful(order: _Order) -> list[dict[str, Any]]:
    """The order's successful fulfilments, each once."""
    found: dict[Any, dict[str, Any]] = {}
    for f in order.fulfillments:
        if f.get("status") != "SUCCESS":
            continue
        key = f.get("id") or (
            tuple(f.get("tracking") or []),
            tuple((x["line_id"], x["quantity"]) for x in f.get("lines") or []),
        )
        found.setdefault(key, f)
    return list(found.values())


def _ist_date(value: Any) -> date | None:
    moment = value if isinstance(value, datetime) else parse_time(value)
    if moment is None:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return to_ist(moment).date()


def delivered_on(fulfillment: dict[str, Any]) -> date | None:
    return _ist_date(fulfillment.get("delivered_at")) or _ist_date(
        fulfillment.get("delivered_event_at")
    )


def _reason_without_conversion(line: dict[str, Any]) -> str:
    if ims_catalog._is_bundle_or_kit(line.get("title") or ""):  # noqa: SLF001
        return BUNDLE
    return UNKNOWN_SKU if (line.get("sku") or "").strip() else NO_SKU


def _name(line: dict[str, Any]) -> str:
    variant = line.get("variant_title")
    title = line.get("title") or ""
    return f"{title} ({variant})" if variant and variant != "Default Title" else title


@dataclass
class Tally:
    packs: Counter  # SKU -> delivered packs
    exceptions: Counter  # (order number, SKU, product name, reason) -> quantity
    orders: set[str]
    fulfillments: int = 0


def tally(
    orders: list[_Order],
    date_from: date,
    date_to: date,
    inactive: frozenset[str] = frozenset(),
) -> Tally:
    """What was delivered between the two IST dates, and what could not be counted.
    A deactivated SKU is never counted in a product total; its quantity is kept as an
    exception so it is shown, not lost."""
    result = Tally(Counter(), Counter(), set())

    def inside(day: date | None) -> bool:
        return day is not None and date_from <= day <= date_to

    awb_orders: dict[str, set[str]] = defaultdict(set)
    for order in orders:
        for f in _successful(order):
            for awb in f.get("tracking") or []:
                awb_orders[awb].add(order.number)

    for order in orders:
        found = _successful(order)
        items = {line["line_id"]: line for line in order.lines}
        delivered = [f for f in found if f.get("display_status") == DELIVERED]
        shipped: Counter = Counter()  # line -> quantity in delivered fulfilments
        for f in delivered:
            for part in f.get("lines") or []:
                shipped[part["line_id"]] += part["quantity"]

        def exclude(
            fulfillment: dict[str, Any], reason: str, number: str, items: dict
        ) -> None:
            parts = fulfillment.get("lines") or []
            if not parts:
                result.exceptions[(number, "", "", reason)] += 0
            for part in parts:
                line = items.get(part["line_id"], {})
                key = (number, (line.get("sku") or "").strip(), _name(line), reason)
                result.exceptions[key] += part["quantity"]

        for f in found:
            status = f.get("display_status") or ""
            if status != DELIVERED:
                day = _ist_date(f.get("created_at")) or _ist_date(order.created_at)
                if status in NO_DELIVERY_STATUS and not order.cancelled_at and inside(day):
                    exclude(f, NO_STATUS, order.number, items)
                continue
            day = delivered_on(f)
            if day is None:
                if inside(_ist_date(order.created_at)):
                    exclude(f, NO_TIME, order.number, items)
                continue
            if not inside(day):
                continue
            tracking = set(f.get("tracking") or [])
            if order.cancelled_at:
                exclude(f, CANCELLED_ORDER, order.number, items)
            elif len(tracking) > 1:
                exclude(f, SEVERAL_AWBS, order.number, items)
            elif any(len(awb_orders[awb]) > 1 for awb in tracking):
                exclude(f, SHARED_AWB, order.number, items)
            elif not f.get("lines"):
                exclude(f, NO_ITEMS, order.number, items)
            else:
                result.orders.add(order.number)
                result.fulfillments += 1
                for part in f["lines"]:
                    line = items.get(part["line_id"])
                    quantity = part["quantity"]
                    if quantity <= 0:
                        continue
                    sku = (line.get("sku") or "").strip() if line else ""
                    if line is None:
                        reason = NO_ITEMS
                    elif shipped[part["line_id"]] > line["quantity"]:
                        reason = OVER_ORDERED
                    elif sku and sku.casefold() in inactive:
                        reason = INACTIVE_SKU
                    elif sku not in SKU_UNITS:
                        reason = _reason_without_conversion(line)
                    else:
                        result.packs[sku] += quantity
                        continue
                    key = (order.number, sku, _name(line or {}), reason)
                    result.exceptions[key] += quantity
    return result


# ------------------------------------------------------------------- freshness
async def coverage(session: AsyncSession, date_from: date, date_to: date) -> dict[str, Any]:
    """Which delivery dates the completed Shopify fetches cover. A fetch holds
    every order changed from its start date until it began; runs that overlap
    are joined, and a gap starts again from the later run."""
    runs = (
        await session.execute(
            select(CourierFetchRun.created_from, CourierFetchRun.started_at)
            .where(CourierFetchRun.provider == RUN_UPDATED, CourierFetchRun.complete.is_(True))
            .order_by(CourierFetchRun.started_at)
        )
    ).all()
    start: date | None = None
    until: datetime | None = None
    for since, began in runs:
        apart = start is None or since > _ist_date(until)
        start = since if apart else min(start, since)
        until = began
    last_day = _ist_date(until)
    return {
        "fetched": start is not None,
        "covered_from": start.isoformat() if start else None,
        "covered_until": _iso(until),
        "covers_start": start is not None and start <= date_from,
        # False: the range ends on or after the day of the last fetch.
        "covers_end": last_day is not None and date_to < last_day,
    }


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return to_ist(value).replace(tzinfo=None).isoformat(timespec="seconds") + "+05:30"


# ------------------------------------------------------------------ other SKUs
STATUS_INACTIVE = "inactive"
STATUS_UNCONVERTED = "registered_no_conversion"
STATUS_UNREGISTERED = "unregistered"


def other_skus(exceptions: list[dict[str, Any]], registered: dict[str, Any]) -> list[dict[str, Any]]:
    """Delivered SKUs that are not in the product totals, with their packs: the
    deactivated ones, ones registered without a unit conversion (for example a
    manual SKU) and ones not registered at all. Packs are never converted."""
    found: dict[str, dict[str, Any]] = {}
    for x in exceptions:
        if x["reason"] not in (UNKNOWN_SKU, INACTIVE_SKU) or not x["sku"]:
            continue
        key = x["sku"].casefold()
        if x["reason"] == INACTIVE_SKU:
            status = STATUS_INACTIVE
        elif key in registered:
            status = STATUS_UNCONVERTED
        else:
            status = STATUS_UNREGISTERED
        row = found.setdefault(
            key, {"sku": x["sku"], "name": x["product_name"], "quantity": 0, "orders": set(),
                  "status": status},
        )
        row["quantity"] += x["quantity"]
        row["orders"].add(x["order_number"])
    return sorted(
        ({**r, "orders": len(r["orders"])} for r in found.values()),
        key=lambda r: (-r["quantity"], r["sku"]),
    )


# ---------------------------------------------------------------------- report
async def build(
    session: AsyncSession,
    *,
    date_from: date | None = None,
    date_to: date | None = None,
    full: bool = False,
) -> dict[str, Any]:
    date_from, date_to = resolve_range(date_from, date_to)
    s = CommerceOrderSnapshot
    rows = await session.execute(
        select(
            s.order_number, s.order_created_at, s.cancelled_at, s.lines, s.fulfillments
        ).where(s.provider == PROVIDER)
    )
    inactive = await inactive_keys(session)
    registered = await registry(session)
    found = tally([_Order(*row) for row in rows.all()], date_from, date_to, inactive)

    categories: dict[str, dict[str, Any]] = {}
    totals: Counter = Counter()
    for p in PRODUCTS:
        skus = [
            {
                "sku": sku,
                "units_per_pack": per_pack,
                "packs": found.packs[sku],
                "units": found.packs[sku] * per_pack,
            }
            for sku, per_pack in p.skus
        ]
        quantity = sum(x["units"] for x in skus)
        totals[p.unit] += quantity
        category = categories.setdefault(
            p.category, {"category": p.category, "units": Counter(), "products": []}
        )
        category["units"][p.unit] += quantity
        category["products"].append(
            {"name": p.name, "unit": p.unit, "quantity": quantity, "skus": skus}
        )

    def unit_list(counted: Counter) -> list[dict[str, Any]]:
        return [{"unit": u, "quantity": counted[u]} for u in UNITS if u in counted]

    exceptions = [
        {"order_number": number, "sku": sku, "product_name": name, "quantity": n, "reason": why}
        for (number, sku, name, why), n in sorted(
            found.exceptions.items(), key=lambda x: (x[0][3], x[0][0], x[0][1])
        )
    ]
    reasons: dict[str, Counter] = defaultdict(Counter)
    for row in exceptions:
        reasons[row["reason"]].update(rows=1, quantity=row["quantity"])
    other = other_skus(exceptions, registered)

    last_fetch = await session.scalar(
        select(func.max(CourierFetchRun.finished_at)).where(
            CourierFetchRun.provider == RUN_UPDATED, CourierFetchRun.complete.is_(True)
        )
    )
    stored = await session.scalar(select(func.count()).select_from(s).where(s.provider == PROVIDER))
    return {
        "source": "Shopify",
        "filters": {"date_from": date_from.isoformat(), "date_to": date_to.isoformat()},
        "generated_at": _iso(datetime.now(UTC)),
        "coverage": await coverage(session, date_from, date_to),
        "refresh": {"shopify_orders": _iso(last_fetch), "shopify_orders_stored": stored},
        "units": unit_list(totals),
        "orders": {"delivered": len(found.orders), "fulfillments": found.fulfillments},
        "categories": [{**c, "units": unit_list(c["units"])} for c in categories.values()],
        "other_skus": other,
        "exceptions": {
            "rows": exceptions if full else exceptions[:EXCEPTION_PREVIEW],
            "total": len(exceptions),
            "reasons": [
                {"reason": why, "rows": c["rows"], "quantity": c["quantity"]}
                for why, c in sorted(reasons.items(), key=lambda x: (-x[1]["quantity"], x[0]))
            ],
        },
    }


# ----------------------------------------------------------------------- Excel
_HEAD_FILL = PatternFill("solid", fgColor="1F3A5F")


def _table(ws, header: list[str], rows: list[list[Any]], widths: list[int]) -> None:
    for column, (label, width) in enumerate(zip(header, widths, strict=True), start=1):
        cell = ws.cell(1, column, label)
        cell.font, cell.fill = Font(bold=True, color="FFFFFF"), _HEAD_FILL
        ws.column_dimensions[get_column_letter(column)].width = width
    for r, row in enumerate(rows, start=2):
        for column, value in enumerate(row, start=1):
            _write(ws.cell(r, column), value)
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(header))}{len(rows) + 1}"


def to_xlsx(report: dict[str, Any]) -> bytes:
    """Three sheets: Delivered Products, Other SKUs and Data Exceptions. Pass a `full` report."""
    lo, hi = (date.fromisoformat(report["filters"][k]) for k in ("date_from", "date_to"))
    period = f"{lo:%d-%m-%Y} to {hi:%d-%m-%Y}"
    wb = Workbook()
    ws = wb.active
    ws.title = "Delivered Products"
    rows = [
        [c["category"], p["name"], p["quantity"], p["unit"], period]
        for c in report["categories"]
        for p in c["products"]
    ]
    _table(
        ws,
        ["IMS Category", "IMS Product / Flavour", "Delivered Quantity", "Reporting Unit",
         "Selected Date Range"],
        rows, [26, 32, 20, 16, 26],
    )
    cover = report["coverage"]
    until = cover["covered_until"]
    if not cover["covers_start"]:
        note = "INCOMPLETE: Shopify orders have not been fetched for the start of this range."
    elif not cover["covers_end"]:
        note = f"Deliveries up to the last Shopify fetch: {until}."
    else:
        note = f"Shopify fetched up to {until}."
    _write(ws.cell(len(rows) + 3, 1), note)

    _table(
        wb.create_sheet("Other SKUs"),
        ["SKU", "Product Name", "Delivered Packs (not converted)", "Orders", "Status"],
        [
            [x["sku"], x["name"], x["quantity"], x["orders"], x["status"]]
            for x in report.get("other_skus", [])
        ],
        [24, 50, 30, 10, 28],
    )
    _table(
        wb.create_sheet("Data Exceptions"),
        ["Shopify Order Number", "SKU", "Product Name", "Quantity",
         "Reason for exclusion or mismatch"],
        [
            [x["order_number"], x["sku"] or None, x["product_name"], x["quantity"], x["reason"]]
            for x in report["exceptions"]["rows"]
        ],
        [22, 22, 60, 12, 70],
    )
    buffer = BytesIO()
    wb.save(buffer)
    return buffer.getvalue()
