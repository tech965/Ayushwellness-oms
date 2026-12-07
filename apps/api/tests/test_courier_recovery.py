"""Interrupted, failed and repeated courier deliveries, and what staff may see."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from app.core.config import settings
from app.models.audit_log import AuditLog
from app.models.enums import ShipmentStatus, WebhookEventStatus
from app.models.integration import WebhookEvent
from app.models.shipment import Shipment, ShipmentEvent
from app.repositories.webhook_event import WebhookEventRepository
from app.services import courier_recovery_service as recovery
from app.services.shiprocket_webhook_service import ShiprocketWebhookService
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.ims_shipment_stock_helpers import courier_time
from tests.test_ims_courier_automation_e2e import HOOK, SECRET, SHIP, _data, _post, _setup

HEADERS = {"X-Api-Key": SECRET}


def _factory(db: AsyncSession):
    return async_sessionmaker(bind=db.bind, expire_on_commit=False)


async def _latest(db: AsyncSession) -> WebhookEvent:
    return (
        await db.execute(
            select(WebhookEvent)
            .order_by(WebhookEvent.received_at.desc())
            .limit(1)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()


async def _leave(db: AsyncSession, event_id, status, *, minutes: int = 30, attempts: int = 0):
    """As a process killed part way leaves a delivery."""
    await db.execute(
        update(WebhookEvent)
        .where(WebhookEvent.id == event_id)
        .values(
            status=status,
            retry_count=attempts,
            updated_at=datetime.now(UTC) - timedelta(minutes=minutes),
        )
    )
    await db.commit()


async def _interrupted(db: AsyncSession, make_client, monkeypatch, status):
    """A pickup webhook that was stored but never applied."""
    world = await _setup(db, monkeypatch)
    await world.item("SKU-A", stock=10)
    await world.approve("SKU-A", ("SKU-A", 1))
    shipment_id, awb = await world.parcel("SKU-A", 3)
    client = await make_client(db, permission_codes=["ims.read", "ims.stock.write", "ims.manage"])
    body = {"awb": awb, "current_status": "PICKED UP", "current_timestamp": courier_time(30)}

    real = ShiprocketWebhookService.apply_tracking_webhook

    async def dies(self, payload, **kwargs):
        raise RuntimeError("killed")

    monkeypatch.setattr(ShiprocketWebhookService, "apply_tracking_webhook", dies)
    await client.post(HOOK, json=body, headers=HEADERS)
    monkeypatch.setattr(ShiprocketWebhookService, "apply_tracking_webhook", real)
    event_id = (await _latest(db)).id
    await _leave(db, event_id, status)
    return world, client, awb, body, event_id


async def test_a_delivery_stuck_in_processing_is_listed_and_recovered_once(
    db_session: AsyncSession, make_authenticated_client, monkeypatch
) -> None:
    world, client, _, body, event_id = await _interrupted(
        db_session, make_authenticated_client, monkeypatch, WebhookEventStatus.PROCESSING
    )
    data = await _data(await client.get(f"{SHIP}/activity"))
    assert data["counts"]["stale"] == 1
    assert (data["unmatched"][0]["outcome"], data["unmatched"][0]["automatic_retry"]) == (
        "stale",
        True,
    )
    first = await recovery.recover_stale(_factory(db_session))
    second = await recovery.recover_stale(_factory(db_session))
    assert (first["applied"], second["applied"]) == (1, 0)
    assert await world.balance("SKU-A") == 7
    event = await _latest(db_session)
    assert (event.id, event.status) == (event_id, WebhookEventStatus.PROCESSED)
    assert event.payload == body  # the original is untouched
    assert (
        "courier.webhook_recovered"
        in (await db_session.execute(select(AuditLog.action))).scalars().all()
    )


async def test_a_courier_repeat_processes_an_interrupted_delivery_only_once(
    db_session: AsyncSession, make_authenticated_client, monkeypatch
) -> None:
    world, client, _, body, event_id = await _interrupted(
        db_session, make_authenticated_client, monkeypatch, WebhookEventStatus.RECEIVED
    )
    for _ in range(2):
        assert (await client.post(HOOK, json=body, headers=HEADERS)).status_code == 200
    assert await world.balance("SKU-A") == 7


async def test_a_delivery_still_being_processed_is_left_alone(
    db_session: AsyncSession, make_authenticated_client, monkeypatch
) -> None:
    world, client, _, body, event_id = await _interrupted(
        db_session, make_authenticated_client, monkeypatch, WebhookEventStatus.PROCESSING
    )
    await _leave(db_session, event_id, WebhookEventStatus.PROCESSING, minutes=0)
    assert (await recovery.recover_stale(_factory(db_session)))["applied"] == 0
    await client.post(HOOK, json=body, headers=HEADERS)
    assert await world.balance("SKU-A") == 10


async def test_only_one_caller_can_claim_a_delivery(
    db_session: AsyncSession, make_authenticated_client, monkeypatch
) -> None:
    *_, event_id = await _interrupted(
        db_session, make_authenticated_client, monkeypatch, WebhookEventStatus.PROCESSING
    )
    factory = _factory(db_session)
    async with factory() as one, factory() as two:
        assert await recovery.claim(one, event_id, WebhookEventStatus.PROCESSING, 0)
        assert not await recovery.claim(two, event_id, WebhookEventStatus.PROCESSING, 0)


async def test_automatic_attempts_stop(
    db_session: AsyncSession, make_authenticated_client, monkeypatch
) -> None:
    world, client, _, body, event_id = await _interrupted(
        db_session, make_authenticated_client, monkeypatch, WebhookEventStatus.PROCESSING
    )
    await _leave(
        db_session, event_id, WebhookEventStatus.PROCESSING, attempts=recovery.MAX_ATTEMPTS
    )
    assert (await recovery.recover_stale(_factory(db_session)))["gave_up"] == 1
    assert (await recovery.recover_stale(_factory(db_session)))["gave_up"] == 0
    await client.post(HOOK, json=body, headers=HEADERS)  # a courier repeat does nothing either
    assert await world.balance("SKU-A") == 10
    assert (await _latest(db_session)).status == WebhookEventStatus.FAILED


async def test_the_generic_recovery_leaves_courier_deliveries_alone(
    db_session: AsyncSession, make_authenticated_client, monkeypatch
) -> None:
    await _interrupted(
        db_session, make_authenticated_client, monkeypatch, WebhookEventStatus.RECEIVED
    )
    stuck = await WebhookEventRepository(db_session).get_stuck_received(
        received_before=datetime.now(UTC) + timedelta(minutes=1)
    )
    assert stuck == []


async def test_error_text_is_never_returned_and_dismissing_keeps_the_delivery(
    db_session: AsyncSession, make_authenticated_client, monkeypatch
) -> None:
    world = await _setup(db_session, monkeypatch)
    _, awb = await world.parcel("SKU-A", 1)
    client = await make_authenticated_client(
        db_session, permission_codes=["ims.read", "ims.manage"]
    )

    async def leaks(self, payload, **kwargs):
        raise RuntimeError("INSERT failed, parameters: ('customer 9999999999',)")

    monkeypatch.setattr(ShiprocketWebhookService, "apply_tracking_webhook", leaks)
    body = {"awb": awb, "current_status": "IN TRANSIT", "current_timestamp": courier_time(26)}
    await client.post(HOOK, json=body, headers=HEADERS)
    response = await client.get(f"{SHIP}/activity")
    assert "9999999999" not in response.text
    [row] = (await _data(response))["unmatched"]
    assert row["outcome"] == "failed" and "server log" in row["reason"]

    done = await _data(
        await client.post(
            f"{SHIP}/webhooks/{row['webhook_event_id']}/dismiss", json={"reason": "not ours"}
        )
    )
    assert done["dismissed"] == 1
    assert (await _data(await client.get(f"{SHIP}/activity")))["unmatched"] == []
    event = await _latest(db_session)
    assert event.payload == body and event.status == WebhookEventStatus.IGNORED


async def test_a_replayed_older_scan_never_moves_the_status_backwards(
    db_session: AsyncSession, make_authenticated_client, monkeypatch
) -> None:
    world = await _setup(db_session, monkeypatch)
    shipment_id, awb = await world.parcel("SKU-A", 1)
    client = await make_authenticated_client(db_session, permission_codes=["ims.read"])
    await _post(client, awb, "DELIVERED", 50)
    await _post(client, awb, "IN TRANSIT", 26)
    status = await db_session.scalar(
        select(Shipment.current_status)
        .where(Shipment.id == shipment_id)
        .execution_options(populate_existing=True)
    )
    assert status == ShipmentStatus.DELIVERED
    stored = await db_session.scalar(
        select(func.count())
        .select_from(ShipmentEvent)
        .where(ShipmentEvent.shipment_id == shipment_id)
    )
    assert stored == 2  # the late scan is still recorded


async def test_a_token_sent_in_the_body_is_not_stored(
    db_session: AsyncSession, make_authenticated_client, monkeypatch
) -> None:
    await _setup(db_session, monkeypatch)
    client = await make_authenticated_client(db_session, permission_codes=["ims.read"])
    body = {"awb": "X1", "current_status": "IN TRANSIT", "token": SECRET}
    assert (await client.post(HOOK, json=body)).status_code == 200
    assert "token" not in (await _latest(db_session)).payload


async def test_with_ingestion_off_deliveries_are_kept_and_applied_later(
    db_session: AsyncSession, make_authenticated_client, monkeypatch
) -> None:
    world = await _setup(db_session, monkeypatch)
    shipment_id, awb = await world.parcel("SKU-A", 1)
    client = await make_authenticated_client(
        db_session, permission_codes=["ims.read", "ims.stock.write"]
    )
    monkeypatch.setattr(settings, "COURIER_TRACKING_INGESTION_ENABLED", False)
    await _post(client, awb, "IN TRANSIT", 26)
    assert await db_session.scalar(select(func.count()).select_from(ShipmentEvent)) == 0
    [row] = (await _data(await client.get(f"{SHIP}/activity")))["unmatched"]
    assert row["reason"] == "tracking_ingestion_off"
    url = f"{SHIP}/webhooks/{row['webhook_event_id']}/retry"
    assert (await client.post(url)).status_code == 409
    monkeypatch.setattr(settings, "COURIER_TRACKING_INGESTION_ENABLED", True)
    assert (await _data(await client.post(url)))["applied"] == 1
