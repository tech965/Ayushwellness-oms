"""Read-only courier monitoring for staff: damaged/lost parcels, NimbusPost
shipments that stopped updating, and integration setup checks.

Nothing here writes. Setup checks report whether a secret is configured,
never its value; alerts show order number and AWB only (no customer data).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.integrations.nimbuspost.normalizer import (
    NIMBUSPOST_SYNC_SOURCE,
    UNSUPPORTED_STATUS_CODES,
)
from app.models.enums import ShipmentStatus, SyncJobStatus, WebhookEventStatus
from app.models.integration import Integration, IntegrationCode, SyncError, SyncJob, WebhookEvent
from app.models.mixins import SourceSystem
from app.models.order import Order
from app.models.shipment import Shipment, ShipmentEvent

NIMBUSPOST_SOURCES = ("nimbuspost_webhook", NIMBUSPOST_SYNC_SOURCE)
_FINISHED = (ShipmentStatus.DELIVERED, ShipmentStatus.CANCELLED, ShipmentStatus.RTO_DELIVERED)
_CODE_LABEL = {"DG": "Damaged", "LT": "Lost"}
ALERT_LIMIT = 200


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


async def damaged_or_lost(session: AsyncSession) -> list[dict[str, Any]]:
    """Every NimbusPost damaged (DG) or lost (LT) scan, newest first."""
    code = ShipmentEvent.raw_payload["status_code"].as_string()
    rows = (
        await session.execute(
            select(ShipmentEvent, Shipment, Order.order_number)
            .join(Shipment, Shipment.id == ShipmentEvent.shipment_id)
            .outerjoin(Order, Order.id == Shipment.order_id)
            .where(
                ShipmentEvent.source.in_(NIMBUSPOST_SOURCES),
                code.in_(UNSUPPORTED_STATUS_CODES),
            )
            .order_by(ShipmentEvent.event_timestamp.desc())
            .limit(ALERT_LIMIT)
        )
    ).all()
    unique: dict[tuple, Any] = {}
    for row in rows:
        event, shipment = row[0], row[1]
        # The same scan may be stored by both the webhook and the sync.
        key = (shipment.id, (event.raw_payload or {}).get("status_code"), event.event_timestamp)
        unique.setdefault(key, row)
    return [
        {
            "kind": _CODE_LABEL.get((event.raw_payload or {}).get("status_code"), "Damaged/lost"),
            "courier": "NimbusPost",
            "shipment_id": str(shipment.id),
            "order_number": number,
            "awb": shipment.awb,
            "reported_at": _iso(event.event_timestamp),
            "courier_status": shipment.current_status.value,
            "message": event.description,
        }
        for event, shipment, number in unique.values()
    ]


async def stale_nimbuspost(session: AsyncSession, *, days: int | None = None) -> dict[str, Any]:
    """Unfinished NimbusPost shipments with no update for `days` days. NimbusPost
    update can be missed if webhooks are not delivered and the shipment sync is
    off or has not re-read the order."""
    days = days or settings.COURIER_STALE_UPDATE_DAYS
    cutoff = datetime.now(UTC) - timedelta(days=days)
    last_event = (
        select(ShipmentEvent.shipment_id, func.max(ShipmentEvent.created_at).label("last"))
        .where(ShipmentEvent.source.in_(NIMBUSPOST_SOURCES))
        .group_by(ShipmentEvent.shipment_id)
        .subquery()
    )
    last_seen = func.coalesce(last_event.c.last, Shipment.created_at)
    rows = (
        await session.execute(
            select(Shipment, Order.order_number, last_seen)
            .outerjoin(last_event, last_event.c.shipment_id == Shipment.id)
            .outerjoin(Order, Order.id == Shipment.order_id)
            .where(
                or_(
                    Shipment.source_system == SourceSystem.NIMBUSPOST,
                    last_event.c.shipment_id.is_not(None),
                ),
                Shipment.current_status.not_in(_FINISHED),
                last_seen < cutoff,
            )
            .order_by(last_seen.asc())
            .limit(ALERT_LIMIT)
        )
    ).all()
    return {
        "days": days,
        "items": [
            {
                "kind": "No update",
                "courier": "NimbusPost",
                "shipment_id": str(shipment.id),
                "order_number": number,
                "awb": shipment.awb,
                "reported_at": _iso(seen),
                "courier_status": shipment.current_status.value,
                "message": f"No NimbusPost update for more than {days} days.",
            }
            for shipment, number, seen in rows
        ],
    }


async def alerts(session: AsyncSession) -> dict[str, Any]:
    stale = await stale_nimbuspost(session)
    return {
        "damaged_or_lost": await damaged_or_lost(session),
        "stale": stale["items"],
        "stale_days": stale["days"],
        "limit": ALERT_LIMIT,
    }


# ------------------------------------------------------------------ setup
def _check(key: str, label: str, ok: bool | None, detail: str) -> dict[str, Any]:
    """ok: True passes, False needs action, None cannot be judged here."""
    return {"key": key, "label": label, "ok": ok, "detail": detail}


async def _webhooks(session: AsyncSession, integration: Integration | None) -> dict[str, Any]:
    if integration is None:
        return {"last_received_at": None, "last_7_days": {}}
    since = datetime.now(UTC) - timedelta(days=7)
    last = (
        await session.execute(
            select(func.max(WebhookEvent.received_at)).where(
                WebhookEvent.integration_id == integration.id
            )
        )
    ).scalar_one()
    counts = dict(
        (
            await session.execute(
                select(WebhookEvent.status, func.count())
                .where(
                    WebhookEvent.integration_id == integration.id, WebhookEvent.received_at >= since
                )
                .group_by(WebhookEvent.status)
            )
        ).all()
    )
    return {
        "last_received_at": _iso(last),
        "last_7_days": {getattr(k, "value", k): v for k, v in counts.items()},
    }


def _webhook_check(courier: str, hooks: dict[str, Any]) -> dict[str, Any]:
    failed = hooks["last_7_days"].get(WebhookEventStatus.FAILED.value, 0)
    if hooks["last_received_at"] is None:
        return _check(
            "webhook_received",
            f"{courier} webhooks received",
            False,
            "No webhook has ever been received. Check the webhook is registered "
            "with the courier and points at this API.",
        )
    return _check(
        "webhook_received",
        f"{courier} webhooks received",
        failed == 0,
        f"Last received {hooks['last_received_at']}; failed in the last 7 days: {failed}.",
    )


async def setup_status(session: AsyncSession) -> dict[str, Any]:
    integrations = {i.code: i for i in (await session.execute(select(Integration))).scalars()}
    live = settings.SHOPIFY_LIVE_MODE

    # Shiprocket
    sr = integrations.get(IntegrationCode.SHIPROCKET)
    sr_hooks = await _webhooks(session, sr)
    last_job = None
    if sr is not None:
        job = (
            await session.execute(
                select(SyncJob)
                .where(SyncJob.integration_id == sr.id)
                .order_by(SyncJob.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if job is not None:
            error = (
                await session.execute(
                    select(SyncError.error_type, SyncError.error_message)
                    .where(SyncError.sync_job_id == job.id)
                    .order_by(SyncError.created_at.desc())
                    .limit(1)
                )
            ).first()
            last_job = {
                "entity_type": job.entity_type,
                "status": getattr(job.status, "value", job.status),
                "completed_at": _iso(job.completed_at),
                "error_type": error[0] if error else None,
                "error_message": (error[1] if error else None),
            }
    shiprocket = [
        _check(
            "credentials",
            "Shiprocket login configured",
            bool(settings.SHIPROCKET_EMAIL and settings.SHIPROCKET_PASSWORD),
            "Set on the API and the worker; values are never shown.",
        ),
        _check(
            "integration",
            "Shiprocket integration record",
            sr is not None and sr.enabled,
            "Present and enabled."
            if sr and sr.enabled
            else "Missing or disabled: webhooks are refused and syncs are skipped.",
        ),
        _check(
            "status",
            "Shiprocket connection status",
            None if sr is None else getattr(sr.status, "value", sr.status) == "connected",
            "Not set up."
            if sr is None
            else f"{getattr(sr.status, 'value', sr.status)}"
            + (f"; last error: {sr.last_failure_message}" if sr.last_failure_message else ""),
        ),
        _check(
            "webhook_secret",
            "Shiprocket webhook token configured",
            bool((settings.SHIPROCKET_WEBHOOK_SECRET or "").strip()),
            "Without it every Shiprocket webhook is rejected (401).",
        ),
        _webhook_check("Shiprocket", sr_hooks),
        _check(
            "tracking_schedule",
            "Scheduled tracking refresh",
            None,
            "Not scheduled (awaiting approval). Tracking events arrive only through "
            "webhooks or a manually started refresh.",
        ),
    ]
    if last_job is not None:
        shiprocket.append(
            _check(
                "last_sync",
                "Latest Shiprocket sync",
                last_job["status"] != SyncJobStatus.FAILED.value,
                f"{last_job['entity_type']}: {last_job['status']}"
                + (
                    f" ({last_job['error_type']}: {last_job['error_message']})"
                    if last_job["error_message"]
                    else ""
                ),
            )
        )

    # NimbusPost
    np_ = integrations.get(IntegrationCode.NIMBUSPOST)
    np_hooks = await _webhooks(session, np_)
    nimbuspost = [
        _check(
            "integration",
            "NimbusPost integration record",
            np_ is not None,
            "Present."
            if np_ is not None
            else "Missing: every NimbusPost webhook is answered 404 and NimbusPost keeps retrying.",
        ),
        _check(
            "webhook_secret",
            "NimbusPost webhook signing secret configured",
            bool((settings.NIMBUSPOST_WEBHOOK_SECRET or "").strip()),
            "Without it every NimbusPost webhook is rejected (401).",
        ),
        _check(
            "api_credentials",
            "NimbusPost API key and secret configured",
            bool(settings.NIMBUSPOST_API_KEY and settings.NIMBUSPOST_API_SECRET),
            "Used for the connection test and the shipment sync.",
        ),
        _webhook_check("NimbusPost", np_hooks),
    ]
    common = [
        _check(
            "live_mode",
            "Tracking is stored (live mode off)",
            not live,
            "SHOPIFY_LIVE_MODE is on: courier webhooks are not stored, so statuses, "
            "history and warehouse 402 stock cannot update."
            if live
            else "SHOPIFY_LIVE_MODE is off on this API. Check the worker separately.",
        ),
    ]
    return {
        "checked_at": datetime.now(UTC).isoformat(),
        "scope": "This API process only. The worker's settings must be checked separately.",
        "common": common,
        "shiprocket": {"checks": shiprocket, "webhooks": sr_hooks, "last_sync": last_job},
        "nimbuspost": {"checks": nimbuspost, "webhooks": np_hooks},
    }
