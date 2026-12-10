"""What the courier integration has actually done, for staff, and the Retry and
Dismiss review actions for a delivery that was not applied.

The view is built from stored webhooks, tracking events and shipment stock, so
it shows waiting work while the stock automation is off too. Raw processing
errors are never returned: they can contain customer data and stay in the
database and server log.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import String, and_, case, cast, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import ConflictError, NotFoundError, ValidationError
from app.core.logging import get_logger
from app.models.audit_log import AuditLog
from app.models.auth import User
from app.models.enums import ShipmentStatus, WebhookEventStatus
from app.models.ims_shipment_stock import (
    KIND_DEDUCTION,
    KIND_RESTORATION,
    STOCK_BLOCKED,
    STOCK_CANCELLED,
    STOCK_NEEDS_REVIEW,
    STOCK_NOT_ELIGIBLE,
    ImsShipmentMovement,
    ImsShipmentStock,
)
from app.models.integration import Integration, IntegrationCode, WebhookEvent
from app.models.order import Order
from app.models.shipment import Shipment, ShipmentEvent
from app.services.audit_service import AuditService
from app.services.courier_recovery_service import (
    COURIERS,
    MAX_ATTEMPTS,
    UNMATCHED,
    claim,
    is_stale,
    needs_action_condition,
    process_claimed,
)
from app.services.ims_shipment_stock_service import (
    _RELEVANT,
    SHIPROCKET_EVENT_SOURCES,
    STOCK_EVENT_SOURCES,
    relevant_event_filter,
    scan_status,
)

logger = get_logger(__name__)

DUPLICATE_ACTION = "courier.webhook_duplicate_ignored"
DISMISSED = "dismissed_by_staff"
LIMIT = 50
PAGE_SIZE = 25


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


async def record_duplicate(
    session: AsyncSession, webhook_event_id: uuid.UUID, courier: str
) -> None:
    """Notes an ignored repeat delivery. Never raises: the courier must still
    get its acknowledgement."""
    try:
        await AuditService(session).record(
            user=None,
            action=DUPLICATE_ACTION,
            entity_type="webhook_event",
            entity_id=str(webhook_event_id),
            metadata={"courier": courier},
        )
        await session.commit()
    except Exception:  # noqa: BLE001
        await session.rollback()
        logger.exception("courier_duplicate_not_recorded", webhook_event_id=str(webhook_event_id))


def _outcome(event: WebhookEvent) -> tuple[str, str | None]:
    """(outcome, reason). The reason is a fixed code or sentence, never error text."""
    message = event.error_message or ""
    if event.status == WebhookEventStatus.PROCESSED:
        return "matched", None
    if event.status == WebhookEventStatus.FAILED:
        return "failed", (
            f"Processing failed. An administrator can find delivery {str(event.id)[:8]} "
            "in the server log."
        )
    if event.status == WebhookEventStatus.IGNORED:
        if message.startswith(UNMATCHED):
            return "unmatched", message[len(UNMATCHED) :]
        return ("ignored", DISMISSED) if message.startswith(DISMISSED) else ("ignored", None)
    if is_stale(event):
        return "stale", "Processing was interrupted before it finished."
    return "pending", None


def _delivery(event: WebhookEvent, code: IntegrationCode) -> dict[str, Any]:
    """Only courier identifiers and status: never the rest of the payload,
    which carries customer details."""
    payload = event.payload if isinstance(event.payload, dict) else {}
    outcome, reason = _outcome(event)
    channel_order = payload.get("order_id") or payload.get("order_number")
    awb = str(payload.get("awb") or payload.get("awb_code") or "").strip() or None
    return {
        "webhook_event_id": str(event.id),
        "courier": COURIERS[code],
        "awb": awb,
        "courier_order": str(channel_order) if channel_order else None,
        "courier_status": str(payload.get("current_status") or payload.get("status") or "") or None,
        "received_at": _iso(event.received_at),
        "outcome": outcome,
        "reason": reason,
        "attempts": event.retry_count,
        "automatic_retry": outcome == "stale" and event.retry_count < MAX_ATTEMPTS,
        "can_link": outcome == "unmatched" and code == IntegrationCode.SHIPROCKET and bool(awb),
    }


def _deliveries():  # noqa: ANN202
    return (
        select(WebhookEvent, Integration.code)
        .join(Integration, Integration.id == WebhookEvent.integration_id)
        .where(Integration.code.in_(list(COURIERS)))
        .order_by(WebhookEvent.received_at.desc(), WebhookEvent.id)
    )


def _has_movement(kind: str):  # noqa: ANN202
    return exists(
        select(1).where(
            ImsShipmentMovement.shipment_id == Shipment.id,
            ImsShipmentMovement.movement_kind == kind,
        )
    )


def _has_event(statuses: frozenset[ShipmentStatus] | set[ShipmentStatus]):  # noqa: ANN202
    return exists(
        select(1).where(ShipmentEvent.shipment_id == Shipment.id, relevant_event_filter(statuses))
    )


async def _waiting_parcels(session: AsyncSession, page: int, *conditions: Any) -> dict[str, Any]:
    stmt = (
        select(Shipment, Order.order_number, ImsShipmentStock)
        .join(Order, Order.id == Shipment.order_id)
        .outerjoin(ImsShipmentStock, ImsShipmentStock.shipment_id == Shipment.id)
        .where(*conditions)
    )
    total = (
        await session.execute(
            select(func.count()).select_from(stmt.with_only_columns(Shipment.id).subquery())
        )
    ).scalar_one()
    rows = (
        await session.execute(
            stmt.order_by(Shipment.updated_at.desc(), Shipment.id)
            .offset((page - 1) * PAGE_SIZE)
            .limit(PAGE_SIZE)
        )
    ).all()
    return {
        "total": total,
        "items": [
            {
                "shipment_id": str(shipment.id),
                "order_number": number,
                "awb": shipment.awb,
                "courier_status": shipment.current_status.value,
                "stock_status": state.status if state else None,
                "reason_code": state.reason_code if state else None,
            }
            for shipment, number, state in rows
        ],
    }


async def _open_groups(
    session: AsyncSession, page: int
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Deliveries needing review, one entry per courier and AWB (newest first).

    Grouped in the database. A busy account has tens of thousands of failed or
    unmatched deliveries (47,609 on the live data); reading every one into the
    application to count them made this page take over 30 seconds, longer than
    the browser waits. Only the requested page and three counts leave the database.

    Returns (the page: id of the newest delivery and how many there are for that
    AWB, counts: groups / failed / stale)."""
    key = func.coalesce(
        func.nullif(WebhookEvent.external_resource_id, ""), cast(WebhookEvent.id, String)
    )
    by_group = (Integration.code, key)
    ranked = (
        select(
            WebhookEvent.id.label("id"),
            WebhookEvent.status.label("status"),
            WebhookEvent.received_at.label("received_at"),
            func.row_number()
            .over(
                partition_by=by_group, order_by=(WebhookEvent.received_at.desc(), WebhookEvent.id)
            )
            .label("rn"),
            func.count().over(partition_by=by_group).label("n"),
        )
        .join(Integration, Integration.id == WebhookEvent.integration_id)
        .where(Integration.code.in_(list(COURIERS)), needs_action_condition())
        .subquery()
    )
    newest = (
        select(ranked.c.id, ranked.c.status, ranked.c.received_at, ranked.c.n)
        .where(ranked.c.rn == 1)
        .subquery()
    )
    total, failed, stale = (
        await session.execute(
            select(
                func.count(),
                func.coalesce(
                    func.sum(case((newest.c.status == WebhookEventStatus.FAILED, 1), else_=0)), 0
                ),
                func.coalesce(
                    func.sum(
                        case(
                            (
                                newest.c.status.in_(
                                    (WebhookEventStatus.RECEIVED, WebhookEventStatus.PROCESSING)
                                ),
                                1,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ),
            ).select_from(newest)
        )
    ).one()
    rows = (
        await session.execute(
            select(newest.c.id, newest.c.n)
            .order_by(newest.c.received_at.desc(), newest.c.id)
            .offset((page - 1) * PAGE_SIZE)
            .limit(PAGE_SIZE)
        )
    ).all()
    return (
        [{"id": event_id, "deliveries": n} for event_id, n in rows],
        {"groups": int(total), "failed": int(failed), "stale": int(stale)},
    )


async def activity(
    session: AsyncSession,
    *,
    unmatched_page: int = 1,
    contents_page: int = 1,
    returns_page: int = 1,
) -> dict[str, Any]:
    from app.services import courier_link_service

    events = (
        await session.execute(
            select(ShipmentEvent, Shipment.awb, Order.order_number, ImsShipmentStock)
            .join(Shipment, Shipment.id == ShipmentEvent.shipment_id)
            .outerjoin(Order, Order.id == Shipment.order_id)
            .outerjoin(ImsShipmentStock, ImsShipmentStock.shipment_id == Shipment.id)
            .where(ShipmentEvent.source.in_(STOCK_EVENT_SOURCES))
            .order_by(ShipmentEvent.created_at.desc(), ShipmentEvent.event_timestamp.desc())
            .limit(LIMIT)
        )
    ).all()
    other_events = (
        await session.execute(
            select(func.count())
            .select_from(ShipmentEvent)
            .where(ShipmentEvent.source.not_in(STOCK_EVENT_SOURCES))
        )
    ).scalar_one()

    # Contents still to be confirmed: a courier parcel that has left or is
    # leaving, with nothing deducted and no decision recorded for it.
    pending_contents = await _waiting_parcels(
        session,
        contents_page,
        _has_event(_RELEVANT - {ShipmentStatus.CANCELLED}),
        Shipment.current_status != ShipmentStatus.CANCELLED,
        ~_has_movement(KIND_DEDUCTION),
        or_(
            ImsShipmentStock.id.is_(None),
            and_(
                ImsShipmentStock.contents_confirmed_at.is_(None),
                ImsShipmentStock.return_confirmed_at.is_(None),
                ImsShipmentStock.status.not_in((STOCK_NOT_ELIGIBLE, STOCK_CANCELLED)),
            ),
        ),
    )
    pending_returns = await _waiting_parcels(
        session,
        returns_page,
        _has_movement(KIND_DEDUCTION),
        _has_event({ShipmentStatus.RTO_DELIVERED}),
        ImsShipmentStock.return_confirmed_at.is_(None),
    )

    recent = (await session.execute(_deliveries().limit(LIMIT))).all()
    shown, group_counts = await _open_groups(session, unmatched_page)
    details = {
        event.id: (event, code)
        for event, code in (
            await session.execute(
                _deliveries().where(WebhookEvent.id.in_([g["id"] for g in shown]))
            )
        ).all()
    }
    unmatched = [{**_delivery(*details[g["id"]]), "deliveries": g["deliveries"]} for g in shown]
    failed = group_counts["failed"]
    stale = group_counts["stale"]

    kinds = dict(
        (
            await session.execute(
                select(ImsShipmentMovement.movement_kind, func.count()).group_by(
                    ImsShipmentMovement.movement_kind
                )
            )
        ).all()
    )
    states = dict(
        (
            await session.execute(
                select(ImsShipmentStock.status, func.count()).group_by(ImsShipmentStock.status)
            )
        ).all()
    )
    since = datetime.now(UTC) - timedelta(days=7)
    duplicates = (
        await session.execute(
            select(func.count())
            .select_from(AuditLog)
            .where(AuditLog.action == DUPLICATE_ACTION, AuditLog.created_at >= since)
        )
    ).scalar_one()

    return {
        "counts": {
            "deductions": kinds.get(KIND_DEDUCTION, 0),
            "restorations": kinds.get(KIND_RESTORATION, 0),
            "blocked": states.get(STOCK_BLOCKED, 0),
            "needs_review": states.get(STOCK_NEEDS_REVIEW, 0),
            "pending_contents": pending_contents["total"],
            "pending_returns": pending_returns["total"],
            "unmatched": group_counts["groups"] - failed - stale,
            "failed": failed,
            "stale": stale,
            "open_deliveries": group_counts["groups"],
            "duplicates_7_days": duplicates,
            "other_source_events": other_events,
        },
        "page_size": PAGE_SIZE,
        "courier_events": [
            {
                "shipment_id": str(event.shipment_id),
                "order_number": number,
                "awb": awb,
                "courier": "Shiprocket"
                if event.source in SHIPROCKET_EVENT_SOURCES
                else "NimbusPost",
                "status": event.status,
                "meaning": (m.value if (m := scan_status(event)) else None),
                "event_at": _iso(event.event_timestamp),
                "received_at": _iso(event.created_at),
                "stock_status": state.status if state else None,
                "reason_code": state.reason_code if state else None,
            }
            for event, awb, number, state in events
        ],
        "webhooks": [_delivery(event, code) for event, code in recent],
        "unmatched": unmatched,
        "pending_contents": pending_contents["items"],
        "pending_returns": pending_returns["items"],
        "linked": await courier_link_service.recent_links(session),
    }


async def _same_awb(
    session: AsyncSession, webhook_event_id: uuid.UUID
) -> tuple[IntegrationCode, list[tuple]]:
    """Every delivery needing review for the same courier and AWB, oldest first."""
    row = (
        await session.execute(
            _deliveries().where(WebhookEvent.id == webhook_event_id, needs_action_condition())
        )
    ).first()
    if row is None:
        raise NotFoundError("This delivery is not waiting for review. Reload the list.")
    chosen, code = row
    same = (
        WebhookEvent.external_resource_id == chosen.external_resource_id
        if chosen.external_resource_id
        else WebhookEvent.id == chosen.id
    )
    queue = [
        (e.id, e.status, e.retry_count, e.event_type, dict(e.payload), e.received_at)
        for e, _ in (
            await session.execute(
                _deliveries().where(Integration.code == code, same, needs_action_condition())
            )
        ).all()
    ]
    queue.sort(key=lambda item: item[5])
    return code, queue


async def replay(session: AsyncSession, webhook_event_id: uuid.UUID, actor: User) -> dict[str, Any]:
    """Applies every delivery needing review for the same AWB, oldest first,
    exactly as the webhook endpoint would."""
    if settings.SHOPIFY_LIVE_MODE:
        raise ConflictError("Live mode does not store tracking, so nothing can be applied.")
    if not settings.COURIER_TRACKING_INGESTION_ENABLED:
        raise ConflictError("Courier tracking ingestion is switched off.")
    actor_id = actor.id
    code, queue = await _same_awb(session, webhook_event_id)
    result: dict[str, Any] = {
        "applied": 0,
        "unmatched": 0,
        "failed": 0,
        "skipped": 0,
        "reason": None,
        "shipment_id": None,
    }
    for event_id, status, attempts, event_type, payload, received_at in queue:
        if not await claim(session, event_id, status, attempts):
            result["skipped"] += 1  # another process took it
            continue
        outcome, match = await process_claimed(
            session, code, event_id, event_type, payload, received_at
        )
        result[outcome] += 1
        if outcome == "applied":
            result["shipment_id"] = str(match.shipment_id)
        elif match is not None:
            result["reason"] = match.match_strategy
    await AuditService(session).record(
        user=await session.get(User, actor_id),
        action="courier.webhook_replayed",
        entity_type="webhook_event",
        entity_id=str(webhook_event_id),
        new_value=result,
    )
    await session.commit()
    return result


async def dismiss(
    session: AsyncSession, webhook_event_id: uuid.UUID, reason: str, actor: User
) -> dict[str, Any]:
    """Takes an AWB's open deliveries off the review list. The deliveries and
    their payloads are kept; nothing is applied."""
    reason = reason.strip()
    if len(reason) < 3:
        raise ValidationError("Say why these deliveries are being dismissed.")
    actor_id = actor.id
    _, queue = await _same_awb(session, webhook_event_id)
    dismissed = []
    for event_id, status, attempts, *_ in queue:
        if not await claim(session, event_id, status, attempts):
            continue
        event = await session.get(WebhookEvent, event_id, populate_existing=True)
        event.status = WebhookEventStatus.IGNORED
        event.error_message = f"{DISMISSED}: {reason}"[:1000]
        dismissed.append(str(event_id))
    await AuditService(session).record(
        user=await session.get(User, actor_id),
        action="courier.webhook_dismissed",
        entity_type="webhook_event",
        entity_id=str(webhook_event_id),
        new_value={"reason": reason[:500], "deliveries": dismissed},
    )
    await session.commit()
    return {"dismissed": len(dismissed)}
