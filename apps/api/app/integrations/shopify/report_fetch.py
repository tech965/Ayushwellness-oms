"""Fetch Shopify orders and variants into the reporting snapshot. READ-ONLY.

Only GraphQL **queries** are sent: any document containing a mutation is
refused before it leaves. Writes go only to `commerce_order_snapshots`,
`commerce_variant_snapshots` and the fetch-run log, never to OMS orders,
products or stock. No customer, address or price field is requested.

Two ways to choose orders:

* `fetch_updated_orders` (Delivered Products report, Shopify only): every order
  Shopify changed since a date, page by page. A delivery updates its order, so
  this holds every delivery from that date on.
* `fetch_orders` (RTO Products): the order numbers of parcels the courier
  snapshot shows as delivered, returned or "Self Fulfilled", in small batches.
  Resumable: orders already stored are skipped unless `refresh` is given.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import or_, select

from app.core.exceptions import IntegrationError
from app.integrations.shopify.errors import ShopifyApiError
from app.models.commerce_snapshot import CommerceOrderSnapshot, CommerceVariantSnapshot
from app.models.courier_snapshot import CourierFetchRun, CourierShipmentSnapshot

PROVIDER = "shopify"
SELF_FULFILLED = "SELF FULFILLED"  # courier status of an order shipped elsewhere
RUN_ORDERS = "shopify_orders"
RUN_PRODUCTS = "shopify_products"
RUN_UPDATED = "shopify_updated"  # a fetch of every order changed since a date
_MAX_CONSECUTIVE_FAILURES = 5
_FULFILMENT_PAGE = 10  # `Order.fulfillments` is a list: this many means "maybe more"

Execute = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]

_PAGE_INFO = "pageInfo { hasNextPage endCursor }"
_LINE = "id sku quantity title variantTitle variant { id sku product { id } }"
_PARCEL_LINE = "quantity lineItem { id }"
_EVENT = "status happenedAt"
_FULFILMENT_FIELDS = f"""
    id status displayStatus createdAt deliveredAt
    trackingInfo(first: 10) {{ number }}
    fulfillmentLineItems(first: $lines) {{ {_PAGE_INFO} edges {{ node {{ {_PARCEL_LINE} }} }} }}
    events(first: 20) {{ {_PAGE_INFO} edges {{ node {{ {_EVENT} }} }} }}
"""

_ORDER_FIELDS = f"""
  id name createdAt cancelledAt
  lineItems(first: $lines) {{ {_PAGE_INFO} edges {{ node {{ {_LINE} }} }} }}
  fulfillments(first: {_FULFILMENT_PAGE}) {{ {_FULFILMENT_FIELDS} }}
"""

ORDERS_BY_NAME = f"""
query ReportOrders($first: Int!, $query: String!, $lines: Int!) {{
  orders(first: $first, query: $query) {{
    edges {{ node {{ {_ORDER_FIELDS} }} }}
  }}
}}
"""

UPDATED_ORDERS = f"""
query ReportUpdatedOrders($first: Int!, $after: String, $query: String!, $lines: Int!) {{
  orders(first: $first, after: $after, query: $query, sortKey: UPDATED_AT) {{
    pageInfo {{ hasNextPage endCursor }}
    edges {{ node {{ {_ORDER_FIELDS} }} }}
  }}
}}
"""

# The rest of an order whose lists did not fit in the first reply.
ALL_FULFILMENTS = f"""
query ReportOrderFulfilments($id: ID!, $lines: Int!) {{
  order(id: $id) {{ fulfillments(first: 50) {{ {_FULFILMENT_FIELDS} }} }}
}}
"""


def _more(root: str, name: str, fields: str) -> str:
    return f"""
query ReportMore($id: ID!, $after: String) {{
  {root}(id: $id) {{
    {name}(first: 100, after: $after) {{ {_PAGE_INFO} edges {{ node {{ {fields} }} }} }}
  }}
}}
"""


MORE_LINES = _more("order", "lineItems", _LINE)
MORE_PARCEL_LINES = _more("fulfillment", "fulfillmentLineItems", _PARCEL_LINE)
MORE_EVENTS = _more("fulfillment", "events", _EVENT)

PRODUCTS = """
query ReportProducts($first: Int!, $after: String) {
  products(first: $first, after: $after) {
    pageInfo { hasNextPage endCursor }
    edges { node {
      id title productType status
      variants(first: 100) {
        pageInfo { hasNextPage }
        edges { node { id sku title } }
      }
    } }
  }
}
"""


def read_only(execute: Execute) -> Execute:
    async def checked(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        if re.search(r"\bmutation\b", query, re.IGNORECASE):
            raise IntegrationError("Only Shopify queries are allowed here.")
        return await execute(query, variables)

    return checked


def numeric_id(gid: Any) -> str | None:
    """"gid://shopify/Product/123" -> "123"."""
    text = str(gid or "").rsplit("/", 1)[-1]
    return text or None


def parse_time(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(UTC)
    except ValueError:
        return None


def plain_number(name: Any) -> str:
    return str(name or "").strip().lstrip("#")


def _delivered_event(fulfillment: dict[str, Any]) -> str | None:
    """When the first "Delivered" event happened."""
    times = [
        (when, edge["node"]["happenedAt"])
        for edge in (fulfillment.get("events") or {}).get("edges") or []
        if edge["node"].get("status") == "DELIVERED"
        and (when := parse_time(edge["node"].get("happenedAt")))
    ]
    return min(times)[1] if times else None


def _cut(connection: Any) -> bool:
    return bool(((connection or {}).get("pageInfo") or {}).get("hasNextPage"))


def order_row(node: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """(stored row, whether any line list was cut short)."""
    cut = bool((node.get("lineItems") or {}).get("pageInfo", {}).get("hasNextPage"))
    lines = []
    for edge in (node.get("lineItems") or {}).get("edges") or []:
        item = edge["node"]
        variant = item.get("variant") or {}
        lines.append(
            {
                "line_id": numeric_id(item.get("id")),
                "sku": (item.get("sku") or variant.get("sku") or "").strip(),
                "variant_id": numeric_id(variant.get("id")),
                "product_id": numeric_id((variant.get("product") or {}).get("id")),
                "quantity": int(item.get("quantity") or 0),
                "title": (item.get("title") or "")[:300],
                "variant_title": (item.get("variantTitle") or "")[:300],
            }
        )
    fulfillments = []
    for f in node.get("fulfillments") or []:
        connection = f.get("fulfillmentLineItems") or {}
        cut = cut or bool(connection.get("pageInfo", {}).get("hasNextPage"))
        # Events matter only when Shopify gives no delivery time of its own.
        cut = cut or (not f.get("deliveredAt") and _cut(f.get("events")))
        fulfillments.append(
            {
                "id": numeric_id(f.get("id")),
                "status": f.get("status"),
                "created_at": f.get("createdAt"),
                "delivered_event_at": _delivered_event(f),
                "display_status": f.get("displayStatus"),
                "delivered_at": f.get("deliveredAt"),
                "tracking": [
                    str(t["number"]).strip()
                    for t in f.get("trackingInfo") or []
                    if t.get("number")
                ],
                "lines": [
                    {
                        "line_id": numeric_id((e["node"].get("lineItem") or {}).get("id")),
                        "quantity": int(e["node"].get("quantity") or 0),
                    }
                    for e in connection.get("edges") or []
                ],
            }
        )
    row = {
        "provider": PROVIDER,
        "external_order_id": numeric_id(node.get("id")) or "",
        "order_number": plain_number(node.get("name"))[:64],
        "order_created_at": parse_time(node.get("createdAt")),
        "cancelled_at": parse_time(node.get("cancelledAt")),
        "lines": lines,
        "fulfillments": fulfillments,
    }
    return row, cut


@dataclass
class OrderFetch:
    wanted: int = 0
    already_stored: int = 0
    requested: int = 0
    found: int = 0
    not_found: int = 0
    truncated: int = 0
    batches: int = 0
    stopped_reason: str | None = None
    missing: list[str] = field(default_factory=list)


async def wanted_numbers(session: Any) -> list[str]:
    """Order numbers of parcels delivered or returned, newest event first,
    then those the courier lists as shipped by the seller."""
    s = CourierShipmentSnapshot
    rows = await session.execute(
        select(s.channel_order_id, s.delivered_at, s.rto_initiated_at, s.rto_delivered_at).where(
            s.channel_order_id.is_not(None),
            s.is_return.is_(False),
            or_(
                s.delivered_at.is_not(None),
                s.rto_initiated_at.is_not(None),
                s.rto_delivered_at.is_not(None),
                s.order_status.like("RTO%"),
                s.order_status == SELF_FULFILLED,
            ),
        )
    )
    latest: dict[str, datetime] = {}
    floor = datetime(2000, 1, 1, tzinfo=UTC)
    for number, *dates in rows.all():
        key = plain_number(number)
        # Only plain order numbers can be searched safely.
        if not re.fullmatch(r"[A-Za-z0-9_-]+", key):
            continue
        newest = max((d for d in dates if d is not None), default=floor)
        latest[key] = max(newest, latest.get(key, floor))
    return sorted(latest, key=lambda k: (latest[k], k), reverse=True)


async def _save_orders(session_factory: Any, rows: dict[str, dict[str, Any]]) -> None:
    """Insert or replace stored orders, keyed by order number."""
    async with session_factory() as session:
        existing = {
            o.order_number: o
            for o in (
                await session.execute(
                    select(CommerceOrderSnapshot).where(
                        CommerceOrderSnapshot.provider == PROVIDER,
                        CommerceOrderSnapshot.order_number.in_(list(rows)),
                    )
                )
            ).scalars()
        }
        now = datetime.now(UTC)
        for number, row in rows.items():
            target = existing.get(number)
            if target is None:
                session.add(CommerceOrderSnapshot(id=uuid.uuid4(), fetched_at=now, **row))
            else:
                for name, value in row.items():
                    setattr(target, name, value)
                target.fetched_at = now
        await session.commit()


async def _log_run(session_factory: Any, provider: str, **values: Any) -> None:
    today = datetime.now(UTC).date()
    async with session_factory() as session:
        session.add(
            CourierFetchRun(
                id=uuid.uuid4(), provider=provider,
                created_from=values.pop("created_from", today),
                created_to=values.pop("created_to", today), **values,
            )
        )
        await session.commit()


async def fetch_orders(
    session_factory: Any,
    execute: Execute,
    *,
    batch: int = 25,
    lines: int = 15,
    limit: int | None = None,
    refresh: bool = False,
    pause_seconds: float = 0.3,
    progress: Callable[[str], None] = lambda _: None,
) -> OrderFetch:
    execute = read_only(execute)
    result = OrderFetch()
    started = datetime.now(UTC)
    async with session_factory() as session:
        numbers = await wanted_numbers(session)
        stored = set(
            (
                await session.execute(
                    select(CommerceOrderSnapshot.order_number).where(
                        CommerceOrderSnapshot.provider == PROVIDER
                    )
                )
            ).scalars()
        )
    result.wanted = len(numbers)
    targets = numbers if refresh else [n for n in numbers if n not in stored]
    result.already_stored = result.wanted - len(targets)
    if limit:
        targets = targets[:limit]
    dates: list[date] = []
    consecutive = 0
    for start in range(0, len(targets), batch):
        group = targets[start : start + batch]
        if start:
            await asyncio.sleep(pause_seconds)
        query = " OR ".join(f"name:{n}" for n in group)
        try:
            data = await execute(
                ORDERS_BY_NAME, {"first": len(group), "query": query, "lines": lines}
            )
        except (ShopifyApiError, IntegrationError) as exc:
            kind = getattr(exc, "error_type", None) or "integration_error"
            consecutive += 1
            if kind in ("authentication_error", "authorization_error") or (
                consecutive >= _MAX_CONSECUTIVE_FAILURES
            ):
                result.stopped_reason = f"{kind}: {exc.message[:200]}"
                break
            continue
        consecutive = 0
        result.batches += 1
        result.requested += len(group)
        wanted = set(group)
        rows: dict[str, dict[str, Any]] = {}
        for edge in (data.get("orders") or {}).get("edges") or []:
            row, cut = order_row(edge["node"])
            if row["order_number"] not in wanted:
                continue  # the search may match more than the number asked
            if cut:
                result.truncated += 1
                continue  # incomplete contents are never stored
            rows[row["order_number"]] = row
        await _save_orders(session_factory, rows)
        dates.extend(r["order_created_at"].date() for r in rows.values() if r["order_created_at"])
        result.found += len(rows)
        result.missing.extend(sorted(wanted - set(rows)))
        if result.batches % 25 == 0:
            progress(
                f"orders: batch {result.batches}; requested {result.requested}/{len(targets)}; "
                f"found {result.found}"
            )
    result.not_found = len(result.missing)
    today = datetime.now(UTC).date()
    await _log_run(
        session_factory, RUN_ORDERS, started_at=started, finished_at=datetime.now(UTC),
        created_from=min(dates, default=today), created_to=max(dates, default=today),
        pages=result.batches, orders_reported=result.wanted, orders_read=result.found,
        complete=result.stopped_reason is None and result.requested == len(targets),
        stopped_reason=(result.stopped_reason or "")[:300] or None,
    )
    return result


# ------------------------------------------------- every order changed since
async def _rest_of(
    execute: Execute, query: str, root: str, name: str, gid: str, connection: dict[str, Any]
) -> None:
    """Page through the rest of one list and append it to `connection`."""
    page = connection["pageInfo"]
    while page.get("hasNextPage"):
        data = await execute(query, {"id": gid, "after": page.get("endCursor")})
        more = data[root][name]
        connection["edges"].extend(more["edges"])
        previous, page = page.get("endCursor"), more["pageInfo"]
        if page.get("hasNextPage") and page.get("endCursor") == previous:
            raise IntegrationError("Shopify repeated a page of an order's items.")
    connection["pageInfo"] = page


async def complete_order(execute: Execute, node: dict[str, Any], lines: int) -> None:
    """Fetch whatever the page of orders cut short, so contents are whole."""
    if len(node.get("fulfillments") or []) >= _FULFILMENT_PAGE:
        data = await execute(ALL_FULFILMENTS, {"id": node["id"], "lines": lines})
        node["fulfillments"] = data["order"]["fulfillments"]
    if _cut(node.get("lineItems")):
        await _rest_of(execute, MORE_LINES, "order", "lineItems", node["id"], node["lineItems"])
    for f in node.get("fulfillments") or []:
        for query, name in (
            (MORE_PARCEL_LINES, "fulfillmentLineItems"),
            (MORE_EVENTS, "events"),
        ):
            if name == "events" and f.get("deliveredAt"):
                continue
            if _cut(f.get(name)):
                await _rest_of(execute, query, "fulfillment", name, f["id"], f[name])


@dataclass
class UpdatedFetch:
    since: date
    pages: int = 0
    orders: int = 0
    stored: int = 0
    incomplete: int = 0  # orders that could not be read whole, so not stored
    complete: bool = False
    stopped_reason: str | None = None


async def fetch_updated_orders(
    session_factory: Any,
    execute: Execute,
    *,
    since: date,
    page_size: int = 20,
    lines: int = 10,
    max_pages: int | None = None,
    pause_seconds: float = 0.3,
    progress: Callable[[str], None] = lambda _: None,
) -> UpdatedFetch:
    """Store every order Shopify changed on or after `since` (IST)."""
    execute = read_only(execute)
    result = UpdatedFetch(since=since)
    started = datetime.now(UTC)
    search = f"updated_at:>='{since.isoformat()}T00:00:00+05:30'"
    after: str | None = None
    failures = 0
    while max_pages is None or result.pages < max_pages:
        try:
            data = await execute(
                UPDATED_ORDERS,
                {"first": page_size, "after": after, "query": search, "lines": lines},
            )
            connection = data["orders"]
            rows: dict[str, dict[str, Any]] = {}
            incomplete = 0
            for edge in connection["edges"]:
                node = edge["node"]
                await complete_order(execute, node, lines)
                row, cut = order_row(node)
                if cut:
                    incomplete += 1
                    continue
                rows[row["order_number"]] = row
        except (ShopifyApiError, IntegrationError) as exc:
            kind = getattr(exc, "error_type", None) or "integration_error"
            failures += 1
            if kind in ("authentication_error", "authorization_error", "validation_error") or (
                failures >= _MAX_CONSECUTIVE_FAILURES
            ):
                result.stopped_reason = f"{kind}: {exc.message[:200]}"
                break
            await asyncio.sleep(pause_seconds * 5 * 2**failures)
            continue  # the same page again
        failures = 0
        await _save_orders(session_factory, rows)
        result.pages += 1
        result.orders += len(connection["edges"])
        result.stored += len(rows)
        result.incomplete += incomplete
        if result.pages % 25 == 0:
            progress(f"orders: page {result.pages}; read {result.orders}")
        page = connection["pageInfo"]
        if not page["hasNextPage"]:
            result.complete = not result.incomplete
            break
        after = page["endCursor"]
        await asyncio.sleep(pause_seconds)
    # `started_at` is the moment this run covers up to.
    await _log_run(
        session_factory, RUN_UPDATED, started_at=started, finished_at=datetime.now(UTC),
        created_from=since, pages=result.pages, orders_read=result.orders,
        shipments_saved=result.stored, complete=result.complete,
        stopped_reason=(result.stopped_reason or "")[:300] or None,
    )
    return result


@dataclass
class ProductFetch:
    pages: int = 0
    products: int = 0
    variants: int = 0
    truncated: int = 0
    complete: bool = False


async def fetch_products(
    session_factory: Any, execute: Execute, *, pause_seconds: float = 0.3
) -> ProductFetch:
    execute = read_only(execute)
    result = ProductFetch()
    started = datetime.now(UTC)
    after: str | None = None
    while True:
        data = await execute(PRODUCTS, {"first": 25, "after": after})
        connection = data.get("products") or {}
        result.pages += 1
        rows: dict[str, dict[str, Any]] = {}
        for edge in connection.get("edges") or []:
            product = edge["node"]
            result.products += 1
            variants = product.get("variants") or {}
            result.truncated += bool(variants.get("pageInfo", {}).get("hasNextPage"))
            for v in variants.get("edges") or []:
                variant = v["node"]
                key = numeric_id(variant.get("id"))
                rows[key] = {
                    "provider": PROVIDER,
                    "variant_id": key,
                    "product_id": numeric_id(product.get("id")),
                    "sku": (variant.get("sku") or "").strip()[:120] or None,
                    "variant_title": (variant.get("title") or "")[:300] or None,
                    "product_title": (product.get("title") or "")[:500],
                    "product_type": (product.get("productType") or "")[:255] or None,
                    "product_status": (product.get("status") or "").lower()[:20] or None,
                }
        async with session_factory() as session:
            existing = {
                v.variant_id: v
                for v in (
                    await session.execute(
                        select(CommerceVariantSnapshot).where(
                            CommerceVariantSnapshot.provider == PROVIDER,
                            CommerceVariantSnapshot.variant_id.in_(list(rows)),
                        )
                    )
                ).scalars()
            }
            now = datetime.now(UTC)
            for key, row in rows.items():
                target = existing.get(key)
                if target is None:
                    session.add(CommerceVariantSnapshot(id=uuid.uuid4(), fetched_at=now, **row))
                else:
                    for name, value in row.items():
                        setattr(target, name, value)
                    target.fetched_at = now
            await session.commit()
        result.variants += len(rows)
        page = connection.get("pageInfo") or {}
        if not page.get("hasNextPage"):
            result.complete = True
            break
        after = page.get("endCursor")
        await asyncio.sleep(pause_seconds)
    await _log_run(
        session_factory, RUN_PRODUCTS, started_at=started, finished_at=datetime.now(UTC),
        pages=result.pages, orders_read=result.products, shipments_saved=result.variants,
        complete=result.complete,
    )
    return result
