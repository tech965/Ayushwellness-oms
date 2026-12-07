"""Real PostgreSQL concurrency for courier recovery, tracking-event idempotency
and the activation check. Needs OMS_TEST_DATABASE_URL (a DISPOSABLE database)."""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta

import pytest
from app.models.enums import WebhookEventStatus
from app.models.ims_shipment_stock import ImsShipmentMovement
from app.models.integration import Integration, IntegrationCode, IntegrationType, WebhookEvent
from app.models.shipment import ShipmentEvent
from app.services import courier_recovery_service as recovery
from app.services import ims_activation_service as activation
from app.services import ims_shipment_stock_service as stock
from app.services.shiprocket_webhook_service import ShiprocketWebhookService
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.conftest import _engine
from tests.ims_shipment_stock_helpers import World, activate, courier_time

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("OMS_TEST_DATABASE_URL"),
        reason="set OMS_TEST_DATABASE_URL to a disposable PostgreSQL to run",
    ),
]

_Session = async_sessionmaker(bind=_engine, expire_on_commit=False, autoflush=False)
REAL_AGREEMENT = activation.agreement


@pytest.fixture(autouse=True)
def _active(monkeypatch):
    activate(monkeypatch)


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await World(db_session).setup()
    await w.item("SKU-A", stock=100)
    await w.approve("SKU-A", ("SKU-A", 1))
    return w


async def _together(*jobs):
    return await asyncio.wait_for(asyncio.gather(*jobs, return_exceptions=True), timeout=60)


def _payload(awb: str, status: str, hours: float) -> dict:
    return {"awb": awb, "current_status": status, "current_timestamp": courier_time(hours)}


async def _apply(awb: str, status: str, hours: float) -> None:
    async with _Session() as session:
        await ShiprocketWebhookService(session).apply_tracking_webhook(_payload(awb, status, hours))


async def _count(db: AsyncSession, model) -> int:
    return await db.scalar(select(func.count()).select_from(model))


@pytest.mark.parametrize("round_", range(3))
async def test_competing_recoveries_apply_an_interrupted_delivery_once(
    world: World, round_
) -> None:
    _, awb = await world.parcel("SKU-A", 4)
    integration = Integration(
        code=IntegrationCode.SHIPROCKET,
        name="Shiprocket",
        type=IntegrationType.COURIER,
        enabled=True,
    )
    world.db.add(integration)
    await world.db.flush()
    long_ago = datetime.now(UTC) - timedelta(hours=1)
    world.db.add(
        WebhookEvent(
            integration_id=integration.id,
            event_type="shipment.tracking_update",
            external_event_id=f"e-{round_}",
            external_resource_id=awb,
            received_at=long_ago,
            updated_at=long_ago,
            status=WebhookEventStatus.PROCESSING,
            payload=_payload(awb, "PICKED UP", 30),
        )
    )
    await world.db.commit()
    results = await _together(*(recovery.recover_stale(_Session) for _ in range(4)))
    assert all(isinstance(r, dict) for r in results), results
    assert sum(r["applied"] for r in results) == 1
    assert await world.balance("SKU-A") == 96
    assert await _count(world.db, ImsShipmentMovement) == 1


@pytest.mark.parametrize("round_", range(3))
async def test_a_webhook_and_a_refresh_store_one_scan_once(world: World, round_) -> None:
    from app.integrations.shiprocket.normalizer import TRACKING_NORMALIZER
    from app.integrations.shiprocket.sync import apply_tracking_event
    from app.models.shipment import Shipment
    from app.services.inventory_service import InventoryService
    from app.services.rto_service import RTOService
    from app.services.shipment_service import ShipmentService

    shipment_id, awb = await world.parcel("SKU-A", 2)
    scan = {"date": courier_time(30), "sr-status-label": "PICKED UP", "status": "X-1"}

    async def polled() -> None:
        async with _Session() as session:
            await apply_tracking_event(
                session,
                await session.get(Shipment, shipment_id),
                TRACKING_NORMALIZER.normalize_event(scan),
                shipment_service=ShipmentService(session),
                rto_service=RTOService(session),
                inventory_service=InventoryService(session),
            )
            await stock.run_shipment_stock_hook(session, shipment_id)

    results = await _together(
        _apply(awb, "PICKED UP", 30), polled(), _apply(awb, "PICKED UP", 30), polled()
    )
    assert not [r for r in results if isinstance(r, Exception)], results
    stored = await world.db.scalar(
        select(func.count())
        .select_from(ShipmentEvent)
        .where(ShipmentEvent.status == "PICKED UP")
    )
    assert stored == 1
    assert await world.balance("SKU-A") == 98


async def test_the_activation_report_holds_under_concurrent_writers(
    world: World, monkeypatch
) -> None:
    monkeypatch.setattr(activation, "agreement", REAL_AGREEMENT)

    async def report() -> None:
        async with _Session() as session:
            await stock.publish_own_state(session)

    results = await _together(*(report() for _ in range(6)))
    assert not [r for r in results if isinstance(r, Exception)], results
    problems, _ = await REAL_AGREEMENT(world.db, stock.own_fingerprint())
    assert problems == ["The worker has not reported its stock settings."]
