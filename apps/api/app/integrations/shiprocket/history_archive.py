"""Shiprocket delivery / RTO history in a LOCAL SQLite file, for reconciliation.

Reads Shiprocket with GET requests only and never touches the OMS database,
stock or orders. Only these are kept: order and courier references, statuses,
dates and SKU quantities. No customer field and no scan text is stored.

Two behaviours of `GET /orders`, seen on the live account, shape the paging:
dates must be written `01-Dec-2025`, and for older (pre-2026) orders the
reported `total` is 0 although rows are returned.
"""

from __future__ import annotations

import asyncio
import calendar
import json
import sqlite3
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any

from app.integrations.shiprocket.normalizer import TRACKING_NORMALIZER, extract_tracking_events

PER_PAGE = 100
MAX_PAGES = 1000  # per month; a month that needs more is reported incomplete

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    sr_order_id TEXT PRIMARY KEY, channel_order_id TEXT, awb TEXT, status TEXT,
    created_at TEXT, picked_up_date TEXT, delivered_date TEXT, items TEXT);
CREATE TABLE IF NOT EXISTS months (month TEXT PRIMARY KEY, orders INTEGER, complete INTEGER);
CREATE TABLE IF NOT EXISTS scans (
    awb TEXT, at TEXT, status TEXT, mapped TEXT, UNIQUE (awb, at, status));
CREATE TABLE IF NOT EXISTS tracked (awb TEXT PRIMARY KEY, scans INTEGER);
"""


def open_store(path: str) -> sqlite3.Connection:
    store = sqlite3.connect(path)
    store.executescript(SCHEMA)
    return store


def months(first: str, last: str) -> Iterator[tuple[str, str, str]]:
    """(month, from, to) for every month `YYYY-MM` between the two, inclusive."""
    year, month = (int(x) for x in first.split("-"))
    while f"{year:04d}-{month:02d}" <= last:
        end = date(year, month, calendar.monthrange(year, month)[1])
        yield f"{year:04d}-{month:02d}", end.replace(day=1).strftime("%d-%b-%Y"), end.strftime(
            "%d-%b-%Y"
        )
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)


def minimal(order: dict[str, Any]) -> tuple[Any, ...]:
    """The only fields of an order that are ever stored."""
    shipments = order.get("shipments") or [{}]
    shipment = shipments[0] if isinstance(shipments, list) else shipments
    items = [
        [p.get("channel_sku") or p.get("sku"), p.get("quantity")]
        for p in order.get("products") or []
    ]
    return (
        str(order["id"]),
        order.get("channel_order_id"),
        shipment.get("awb") or None,
        str(order.get("status") or "").strip().upper().replace("_", " "),
        order.get("created_at"),
        order.get("picked_up_date") or None,
        order.get("delivered_date") or None,
        json.dumps(items),
    )


async def sync_month(
    client: Any, store: sqlite3.Connection, month: str, start: str, end: str, *, pause: float
) -> tuple[int, bool]:
    """Fetch one month of orders. Safe to repeat: orders are replaced by id.
    Returns (orders seen, whether the end of the list was reached)."""
    seen: set[str] = set()
    complete = False
    for page in range(1, MAX_PAGES + 1):
        body = await client.request(
            "GET", "/orders", params={"from": start, "to": end, "page": page, "per_page": PER_PAGE}
        )
        rows = body.get("data")
        if rows is None and "meta" in body:
            rows = []  # a month with no orders
        if not isinstance(rows, list):
            break  # an error message, not a page: never read as "no more orders"
        new = [minimal(r) for r in rows if str(r["id"]) not in seen]
        store.executemany("INSERT OR REPLACE INTO orders VALUES (?,?,?,?,?,?,?,?)", new)
        seen.update(r[0] for r in new)
        total = ((body.get("meta") or {}).get("pagination") or {}).get("total") or 0
        if len(rows) < PER_PAGE or (total and page * PER_PAGE >= int(total)):
            complete = True
            break
        await asyncio.sleep(pause)
    store.execute("INSERT OR REPLACE INTO months VALUES (?,?,?)", (month, len(seen), complete))
    store.commit()
    return len(seen), complete


async def sync_tracking(
    client: Any, store: sqlite3.Connection, *, limit: int, pause: float
) -> tuple[int, int]:
    """Scan history for delivered / RTO orders that have none stored yet.
    Returns (shipments fetched, failed). Run again to continue."""
    awbs = [
        r[0]
        for r in store.execute(
            "SELECT DISTINCT awb FROM orders WHERE awb IS NOT NULL "
            "AND (status = 'DELIVERED' OR status LIKE 'RTO%') "
            "AND awb NOT IN (SELECT awb FROM tracked) ORDER BY awb LIMIT ?",
            (limit,),
        )
    ]
    done = failed = 0
    for awb in awbs:
        try:
            body = await client.request("GET", f"/courier/track/awb/{awb}")
        except Exception:  # noqa: BLE001 - left untracked, so a later run retries it
            failed += 1
            continue
        events = [TRACKING_NORMALIZER.normalize_event(e) for e in extract_tracking_events(body)]
        rows = [
            (
                awb,
                e["event_timestamp"].isoformat(),
                str(e["status"]),
                e["mapped_status"].value if e["mapped_status"] else None,
            )
            for e in events
            if e["event_timestamp"] is not None
        ]
        store.executemany("INSERT OR IGNORE INTO scans VALUES (?,?,?,?)", rows)
        store.execute("INSERT OR REPLACE INTO tracked VALUES (?,?)", (awb, len(rows)))
        store.commit()
        done += 1
        await asyncio.sleep(pause)
    return done, failed


def report(store: sqlite3.Connection) -> dict[str, Any]:
    """Counts only: what is stored, and where tracking disagrees with the status."""
    mapped: dict[str, set[str]] = {}
    for awb, status in store.execute("SELECT awb, mapped FROM scans WHERE mapped IS NOT NULL"):
        mapped.setdefault(awb, set()).add(status)
    issues: Counter[str] = Counter()
    tracked = 0
    for awb, status, count in store.execute(
        "SELECT o.awb, o.status, t.scans FROM orders o JOIN tracked t ON t.awb = o.awb"
    ):
        tracked += 1
        seen = mapped.get(awb, set())
        if not count:
            issues["no_scans"] += 1
            continue
        if status == "DELIVERED" and "delivered" not in seen:
            issues["delivered_without_delivery_scan"] += 1
        if status == "RTO DELIVERED" and "rto_delivered" not in seen:
            issues["rto_delivered_without_return_scan"] += 1
        if not seen & {"picked_up", "out_for_delivery"}:
            issues["no_pickup_or_out_for_delivery_scan"] += 1
        if status == "DELIVERED" and "rto_delivered" in seen:
            issues["delivered_but_returned_scan"] += 1
    return {
        "months": store.execute("SELECT COUNT(*) FROM months").fetchone()[0],
        "incomplete_months": [
            r[0] for r in store.execute("SELECT month FROM months WHERE NOT complete")
        ],
        "orders": store.execute("SELECT COUNT(*) FROM orders").fetchone()[0],
        "orders_with_awb": store.execute("SELECT COUNT(awb) FROM orders").fetchone()[0],
        "statuses": dict(
            store.execute("SELECT status, COUNT(*) FROM orders GROUP BY status ORDER BY 2 DESC")
        ),
        "shipments_tracked": tracked,
        "tracking_issues": dict(issues),
    }


# --------------------------------------------------------------- OMS comparison
_FINAL = {"delivered", "rto_delivered"}
_IST = timezone(timedelta(hours=5, minutes=30))


def _list_time(value: str) -> datetime | None:
    """A date as `GET /orders` writes it (`06-01-2026 13:58:00`, India time), in UTC."""
    try:
        return datetime.strptime(value, "%d-%m-%Y %H:%M:%S").replace(tzinfo=_IST).astimezone(UTC)
    except ValueError:
        return None

_DATE_TOLERANCE_HOURS = 36  # the two sides record a day boundary in different zones


def compare(store: sqlite3.Connection, oms: Iterator[tuple[Any, ...]]) -> dict[str, Any]:
    """Counts only. `oms` yields (awb, current_status, actual_delivery_date) for
    every OMS shipment with an AWB. Shiprocket orders without an AWB, and
    cancelled / not-yet-shipped ones, are not expected in the OMS as shipments."""
    from app.integrations.shiprocket.normalizer import normalize_shipment_status

    theirs: dict[str, tuple[str | None, Any]] = {}
    for awb, status, delivered in store.execute(
        "SELECT awb, status, delivered_date FROM orders WHERE awb IS NOT NULL"
    ):
        mapped = normalize_shipment_status(status)
        theirs[awb] = (mapped.value if mapped else None, delivered)
    ours = {str(a): (getattr(s, "value", s), d) for a, s, d in oms}
    out: Counter[str] = Counter()
    pairs: Counter[str] = Counter()
    for awb, (status, delivered) in theirs.items():
        if awb not in ours:
            out["shiprocket_only"] += 1
            if status in _FINAL:
                out["shiprocket_only_final"] += 1
            continue
        out["in_both"] += 1
        mine, mine_delivered = ours[awb]
        if status is None:
            out["shiprocket_status_unmapped"] += 1
        elif status != mine:
            pairs[f"shiprocket {status} / oms {mine}"] += 1
        if status == "delivered" and mine == "delivered" and delivered and mine_delivered:
            when = _list_time(delivered)
            if when is not None:
                mine_utc = (
                    mine_delivered if mine_delivered.tzinfo else mine_delivered.replace(tzinfo=UTC)
                )
                if abs((mine_utc - when).total_seconds()) / 3600 > _DATE_TOLERANCE_HOURS:
                    out["delivered_date_differs"] += 1
        if status == "delivered" and mine == "delivered" and delivered and not mine_delivered:
            out["delivered_but_oms_has_no_delivery_date"] += 1
    out["oms_only"] = sum(1 for awb in ours if awb not in theirs)
    return {"counts": dict(out), "status_disagreements": dict(pairs.most_common(15))}
