"""Fetch Shiprocket shipments into the reporting snapshot. READ-ONLY at Shiprocket.

Two steps, both resumable and safe to repeat:

1. `fetch_orders`: every page of `GET /orders` for a span of order-creation
   dates, one calendar month at a time. Gives AWB, status, Delivered / RTO
   dates and the order's SKU lines.
2. `fetch_tracking`: `GET /courier/track/awb/{awb}` for parcels delivered or
   returned in a date range, to take those dates from the tracking events.

Only `get(path, params)` is used, so nothing can be created or changed at the
courier. Writes go only to `courier_shipment_snapshots` and
`courier_fetch_runs`: never to orders, shipments, tracking events or stock.
Customer details in the responses are discarded.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import and_, or_, select

from app.core.exceptions import IntegrationError
from app.core.logging import get_logger
from app.core.timezone import IST_OFFSET
from app.integrations.shiprocket.errors import ShiprocketApiError
from app.integrations.shiprocket.normalizer import _parse_datetime
from app.models.courier_snapshot import CourierFetchRun, CourierShipmentSnapshot

logger = get_logger(__name__)

PROVIDER = "shiprocket"
MAX_PER_PAGE = 200  # confirmed live: larger values are capped at 200
_STOP_ERRORS = frozenset({"authentication_error", "authorization_error"})
_MAX_CONSECUTIVE_FAILURES = 10
_EXTRA_FORMATS = ("%d-%m-%Y %H:%M:%S", "%d %b %Y, %I:%M %p", "%d-%m-%Y")

Get = Callable[[str, dict[str, Any]], Awaitable[Any]]


def courier_time(value: Any) -> datetime | None:
    """A Shiprocket time (IST wall clock, no zone) as UTC. Blank or zero
    dates are None, never a made-up time."""
    text = str(value or "").strip()
    if not text or text.startswith(("0000", "00-00")) or text.upper() in ("NA", "N/A"):
        return None
    parsed = None
    for fmt in _EXTRA_FORMATS:
        try:
            parsed = datetime.strptime(text, fmt)
            break
        except ValueError:
            continue
    parsed = parsed or _parse_datetime(text)
    if parsed is None or parsed.year < 2000:
        return None
    if parsed.tzinfo is None:
        return (parsed - IST_OFFSET).replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _clean(value: Any, limit: int) -> str | None:
    text = str(value if value is not None else "").strip()
    return text[:limit] or None


def _lines(order: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for product in order.get("products") or []:
        if not isinstance(product, dict):
            continue
        try:
            quantity = int(product.get("quantity"))
        except (TypeError, ValueError):
            quantity = 0
        out.append(
            {
                "sku": _clean(product.get("channel_sku") or product.get("sku"), 120) or "",
                "name": _clean(product.get("name"), 300) or "",
                "quantity": max(quantity, 0),
            }
        )
    return out


def snapshot_rows(order: dict[str, Any]) -> list[dict[str, Any]]:
    """One row per shipment of one `GET /orders` record. No customer fields."""
    shipments = order.get("shipments")
    if isinstance(shipments, dict):
        shipments = [shipments]
    shipments = [s for s in shipments or [] if isinstance(s, dict) and s.get("id")]
    lines = _lines(order)
    rows = []
    for shipment in shipments:
        rows.append(
            {
                "provider": PROVIDER,
                "external_shipment_id": str(shipment["id"])[:64],
                "external_order_id": _clean(order.get("id"), 64),
                "channel_order_id": _clean(order.get("channel_order_id"), 120),
                "awb": _clean(shipment.get("awb"), 64),
                "order_status": (_clean(order.get("status"), 60) or "UNKNOWN").upper(),
                "shipments_in_order": len(shipments),
                "is_return": bool(order.get("is_return")),
                "lines": lines,
                "order_created_at": courier_time(order.get("created_at")),
                "delivered_at": courier_time(shipment.get("delivered_date")),
                "rto_initiated_at": courier_time(shipment.get("rto_initiated_date")),
                "rto_delivered_at": courier_time(shipment.get("rto_delivered_date")),
            }
        )
    return rows


def month_windows(start: date, end: date) -> Iterator[tuple[date, date]]:
    while start <= end:
        last = (start.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
        yield start, min(last, end)
        start = last + timedelta(days=1)


@dataclass
class FetchResult:
    pages: int = 0
    orders_read: int = 0
    shipments_saved: int = 0
    orders_without_shipment: int = 0
    complete: bool = True
    stopped_reason: str | None = None
    windows: list[dict[str, Any]] = field(default_factory=list)


async def _save(session: Any, rows: list[dict[str, Any]], now: datetime) -> int:
    """Insert or refresh by shipment id. Tracking dates already read are kept."""
    unique = {r["external_shipment_id"]: r for r in rows}
    if not unique:
        return 0
    found = {
        s.external_shipment_id: s
        for s in (
            await session.execute(
                select(CourierShipmentSnapshot).where(
                    CourierShipmentSnapshot.provider == PROVIDER,
                    CourierShipmentSnapshot.external_shipment_id.in_(unique),
                )
            )
        ).scalars()
    }
    for key, row in unique.items():
        existing = found.get(key)
        if existing is None:
            session.add(CourierShipmentSnapshot(id=uuid.uuid4(), fetched_at=now, **row))
            continue
        changed = any(
            getattr(existing, name) != row[name]
            for name in ("order_status", "awb", "delivered_at", "rto_delivered_at")
        )
        for name, value in row.items():
            setattr(existing, name, value)
        existing.fetched_at = now
        if changed:
            existing.tracking_checked_at = None  # read the history again
    return len(unique)


def _error_type(exc: Exception) -> str:
    if isinstance(exc, ShiprocketApiError):
        return exc.error_type
    if isinstance(exc, IntegrationError):
        return exc.details.get("error_type", "integration_error")
    return type(exc).__name__


async def fetch_orders(
    session_factory: Any,
    get: Get,
    created_from: date,
    created_to: date,
    *,
    per_page: int = MAX_PER_PAGE,
    pause_seconds: float = 0.5,
    progress: Callable[[str], None] = lambda _: None,
) -> FetchResult:
    """Every page of every month between the two dates. A window is complete
    only when the courier's own page count was reached."""
    result = FetchResult()
    for lo, hi in month_windows(created_from, created_to):
        run_id = uuid.uuid4()
        async with session_factory() as session:
            session.add(
                CourierFetchRun(
                    id=run_id, provider=PROVIDER, created_from=lo, created_to=hi,
                    started_at=datetime.now(UTC),
                )
            )
            await session.commit()
        page, pages, read, saved = 1, 0, 0, 0
        total_pages: int | None = None
        reported: int | None = None
        seen: set[str] = set()
        reason: str | None = None
        complete = False
        while True:
            if pages or result.pages:
                await asyncio.sleep(pause_seconds)
            try:
                body = await get(
                    "/orders",
                    {
                        "from": lo.isoformat(), "to": hi.isoformat(),
                        "per_page": per_page, "page": page,
                    },
                )
            except (ShiprocketApiError, IntegrationError) as exc:
                reason = _error_type(exc)
                break
            data = body.get("data") if isinstance(body, dict) else None
            if not isinstance(data, list):
                reason = "unexpected_response"
                break
            meta = (body.get("meta") or {}).get("pagination") or {}
            if meta.get("total") is not None:
                reported = int(meta["total"])
            if meta.get("total_pages") is not None:
                total_pages = int(meta["total_pages"])
            pages += 1
            rows: list[dict[str, Any]] = []
            for order in data:
                if not isinstance(order, dict):
                    continue
                key = str(order.get("id"))
                if key in seen:
                    continue  # new orders shift records onto the next page
                seen.add(key)
                made = snapshot_rows(order)
                result.orders_without_shipment += not made
                rows.extend(made)
            read = len(seen)
            async with session_factory() as session:
                saved += await _save(session, rows, datetime.now(UTC))
                await session.commit()
            progress(
                f"{lo:%Y-%m}: page {page}/{total_pages or '?'}; orders {read}/{reported or '?'}"
            )
            last_page = (
                page >= total_pages if total_pages is not None else len(data) < per_page
            )
            if last_page or not data:
                complete = last_page or total_pages in (None, 0)
                break
            page += 1
        async with session_factory() as session:
            run = await session.get(CourierFetchRun, run_id)
            run.finished_at = datetime.now(UTC)
            run.pages, run.total_pages, run.orders_reported = pages, total_pages, reported
            run.orders_read, run.shipments_saved = read, saved
            run.complete, run.stopped_reason = complete, reason
            await session.commit()
        result.pages += pages
        result.orders_read += read
        result.shipments_saved += saved
        result.complete = result.complete and complete
        result.windows.append(
            {
                "from": lo.isoformat(), "to": hi.isoformat(), "pages": pages,
                "total_pages": total_pages, "orders_reported": reported,
                "orders_read": read, "shipments": saved, "complete": complete,
                "stopped_reason": reason,
            }
        )
        if reason:
            result.stopped_reason = reason
            break
    return result


def tracking_dates(body: Any) -> tuple[datetime | None, datetime | None]:
    """(first Delivered, first RTO Delivered) scans in one tracking response.
    Repeated scans do not matter: only the earliest of each is used. "Out for
    Delivery", "Undelivered" and "RTO ..." scans are never a delivery."""
    data = body.get("tracking_data") if isinstance(body, dict) else None
    activities = (data or {}).get("shipment_track_activities") or []
    found: dict[str, datetime] = {}
    for activity in activities:
        if not isinstance(activity, dict):
            continue
        label = str(activity.get("sr-status-label") or "").strip().upper().replace("_", " ")
        if label not in ("DELIVERED", "RTO DELIVERED"):
            continue
        at = courier_time(activity.get("date"))
        if at is not None and (label not in found or at < found[label]):
            found[label] = at
    return found.get("DELIVERED"), found.get("RTO DELIVERED")


@dataclass
class TrackingResult:
    targets: int = 0
    checked: int = 0
    with_event: int = 0
    without_event: int = 0
    failed: int = 0
    stopped_reason: str | None = None


def _range_filter(date_from: date, date_to: date):
    start = datetime.combine(date_from, datetime.min.time(), UTC) - IST_OFFSET
    end = datetime.combine(date_to + timedelta(days=1), datetime.min.time(), UTC) - IST_OFFSET
    return or_(
        *(
            and_(column >= start, column < end)
            for column in (
                CourierShipmentSnapshot.delivered_at,
                CourierShipmentSnapshot.rto_delivered_at,
            )
        )
    )


async def fetch_tracking(
    session_factory: Any,
    get: Get,
    date_from: date,
    date_to: date,
    *,
    limit: int | None = None,
    pause_seconds: float = 0.5,
    time_budget_seconds: float | None = None,
    progress: Callable[[str], None] = lambda _: None,
) -> TrackingResult:
    """Tracking history for parcels delivered / RTO delivered in the range that
    have not been read yet. Resumable: each parcel is saved as it is read."""
    result = TrackingResult()
    async with session_factory() as session:
        query = (
            select(CourierShipmentSnapshot.id, CourierShipmentSnapshot.awb)
            .where(
                CourierShipmentSnapshot.provider == PROVIDER,
                CourierShipmentSnapshot.awb.is_not(None),
                CourierShipmentSnapshot.tracking_checked_at.is_(None),
                _range_filter(date_from, date_to),
            )
            .order_by(CourierShipmentSnapshot.external_shipment_id)
        )
        targets = (await session.execute(query.limit(limit) if limit else query)).all()
    result.targets = len(targets)
    started = asyncio.get_running_loop().time()
    consecutive = 0
    for index, (row_id, awb) in enumerate(targets):
        if (
            time_budget_seconds is not None
            and asyncio.get_running_loop().time() - started > time_budget_seconds
        ):
            result.stopped_reason = "time_budget"
            break
        if index:
            await asyncio.sleep(pause_seconds)
        try:
            body = await get(f"/courier/track/awb/{awb}", {})
        except (ShiprocketApiError, IntegrationError) as exc:
            kind = _error_type(exc)
            result.failed += 1
            consecutive += 1
            if kind in _STOP_ERRORS or consecutive >= _MAX_CONSECUTIVE_FAILURES:
                result.stopped_reason = kind
                break
            continue
        consecutive = 0
        delivered, returned = tracking_dates(body)
        async with session_factory() as session:
            row = await session.get(CourierShipmentSnapshot, row_id)
            row.tracking_delivered_at = delivered
            row.tracking_rto_delivered_at = returned
            row.tracking_checked_at = datetime.now(UTC)
            await session.commit()
        result.checked += 1
        if delivered or returned:
            result.with_event += 1
        else:
            result.without_event += 1
        if result.checked % 100 == 0:
            progress(f"tracking {result.checked}/{result.targets} (failed {result.failed})")
    return result
