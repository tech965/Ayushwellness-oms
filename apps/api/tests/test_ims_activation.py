"""Activation safety: the physical count, the start time, and an API and a worker
that must independently report the same enabled configuration."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest
from app.core.config import settings
from app.db.tables import table_exists
from app.models.ims_sku import ImsSku
from app.models.ims_stock_activation import ImsStockActivationState
from app.models.shipment import Shipment
from app.services import ims_activation_service as activation
from app.services import ims_shipment_stock_service as stock
from sqlalchemy import delete, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.ims_shipment_stock_helpers import START, World, activate

REAL_AGREEMENT = activation.agreement
IST = timezone(timedelta(hours=5, minutes=30))


@pytest.fixture(autouse=True)
def _real_check(monkeypatch):
    activate(monkeypatch)
    monkeypatch.setattr(activation, "agreement", REAL_AGREEMENT)
    yield
    activation.set_process_role("api")


async def _report(db: AsyncSession, role: str) -> None:
    activation.set_process_role(role)
    await stock.publish_own_state(db)
    activation.set_process_role("api")


async def _world(db: AsyncSession) -> World:
    world = await World(db).setup()
    await world.item("SKU-A", stock=10)
    await world.approve("SKU-A", ("SKU-A", 1))
    return world


async def _out_for_delivery(world: World) -> object:
    shipment_id, awb = await world.parcel("SKU-A", 3)
    await world.travel(awb, "PICKED UP", "OUT FOR DELIVERY")
    return shipment_id


@pytest.mark.parametrize(
    "name,value,expected",
    [
        (
            "IMS_SHIPMENT_STOCK_START_AT",
            (START - timedelta(days=1)).isoformat(),
            "earlier than the physical stock count",
        ),
        (
            "IMS_SHIPMENT_STOCK_START_AT",
            (datetime.now(UTC) + timedelta(days=1)).isoformat(),
            "still in the future",
        ),
        ("IMS_SHIPMENT_STOCK_START_AT", "2026-12-01T09:00:00", "No valid start time"),
        ("IMS_SHIPMENT_STOCK_COUNT_AT", "", "No valid physical count time"),
        ("IMS_SHIPMENT_STOCK_COUNT_AT", "2026-12-01T09:00:00", "No valid physical count time"),
        (
            "IMS_SHIPMENT_STOCK_COUNT_AT",
            (datetime.now(UTC) + timedelta(days=1)).isoformat(),
            "count time is in the future",
        ),
        ("IMS_SHIPMENT_STOCK_COUNT_REFERENCE", " ", "No warehouse 402 stock count"),
    ],
)
def test_an_unsafe_or_missing_setting_blocks(monkeypatch, name, value, expected) -> None:
    monkeypatch.setattr(settings, name, value)
    assert any(expected in b for b in stock.configuration_blockers())
    assert not stock.is_configured()


def test_the_same_instant_in_another_offset_is_the_same_configuration(monkeypatch) -> None:
    before = stock.own_fingerprint()
    monkeypatch.setattr(settings, "IMS_SHIPMENT_STOCK_START_AT", START.astimezone(IST).isoformat())
    assert stock.is_configured() and stock.own_fingerprint() == before
    monkeypatch.setattr(settings, "IMS_SHIPMENT_STOCK_COUNT_REFERENCE", "OTHER")
    assert stock.own_fingerprint() != before


async def test_stock_moves_only_when_both_processes_report_the_same(
    db_session: AsyncSession,
) -> None:
    world = await _world(db_session)
    await _report(db_session, "api")
    shipment_id = await _out_for_delivery(world)  # the worker has not reported
    assert await world.balance("SKU-A") == 10
    # The report times are kept to the second: make "before" unambiguous.
    await db_session.execute(
        update(Shipment).values(created_at=datetime.now(UTC) - timedelta(minutes=1))
    )
    await db_session.commit()
    await _report(db_session, "worker")
    await stock.ShipmentStockService(db_session).reconcile(shipment_id)
    # Both agree now. The parcel was picked up after the start time, so it is
    # deducted once, even though it was booked before both processes were on.
    assert await world.status(shipment_id) == ("deducted", None)
    assert await world.balance("SKU-A") == 7
    await stock.ShipmentStockService(db_session).reconcile(shipment_id)
    assert await world.balance("SKU-A") == 7
    await _out_for_delivery(world)
    assert await world.balance("SKU-A") == 4


async def test_a_worker_cannot_move_stock_while_the_api_is_off(
    db_session: AsyncSession, monkeypatch
) -> None:
    world = await _world(db_session)
    monkeypatch.setattr(settings, "IMS_SHIPMENT_STOCK_ENABLED", False)
    await _report(db_session, "api")  # what the API reports on start
    shipment_id = await _out_for_delivery(world)
    monkeypatch.setattr(settings, "IMS_SHIPMENT_STOCK_ENABLED", True)  # worker only
    activation.set_process_role("worker")
    factory = async_sessionmaker(bind=db_session.bind, expire_on_commit=False)
    result = await stock.sweep(factory)
    assert result["skipped"] == "not_confirmed"
    assert await stock.ShipmentStockService(db_session).reconcile(shipment_id) is None
    assert await world.balance("SKU-A") == 10


@pytest.mark.parametrize("fault", ["different", "old", "missing_row", "missing_table"])
async def test_any_doubt_about_the_other_process_fails_closed(
    db_session: AsyncSession, monkeypatch, fault
) -> None:
    world = await _world(db_session)
    await _report(db_session, "api")
    await _report(db_session, "worker")
    worker = ImsStockActivationState.role == "worker"
    if fault == "different":
        await db_session.execute(
            update(ImsStockActivationState).where(worker).values(fingerprint="x" * 64)
        )
    elif fault == "old":
        await db_session.execute(
            update(ImsStockActivationState)
            .where(worker)
            .values(seen_at=datetime.now(UTC) - activation.REPORT_TTL - timedelta(minutes=1))
        )
    elif fault == "missing_row":
        await db_session.execute(delete(ImsStockActivationState).where(worker))
    else:
        await db_session.execute(text("DROP TABLE ims_stock_activation_state"))
    await db_session.commit()
    await _out_for_delivery(world)
    assert await world.balance("SKU-A") == 10
    assert not (await stock.activation_status(db_session))["active"]


async def test_a_database_error_is_never_read_as_a_missing_table() -> None:
    class Broken:
        def begin_nested(self):
            raise OperationalError("select", {}, Exception("connection reset"))

    with pytest.raises(OperationalError):
        await table_exists(Broken(), ImsSku.id)


async def test_a_deactivated_pack_size_record_is_never_drawn_from(
    db_session: AsyncSession,
) -> None:
    await _report(db_session, "api")
    await _report(db_session, "worker")
    world = await World(db_session).setup()
    await world.item("PACK-30", product="prod", stock=1)
    await world.item("PACK-60", product="prod", stock=10)
    await world.approve("PACK-30", ("PACK-30", 1))
    db_session.add(
        ImsSku(sku="PACK-60", sku_key="pack-60", name="x", source="manual", is_active=False)
    )
    await db_session.commit()
    shipment_id, awb = await world.parcel("PACK-30", 3)
    await world.travel(awb, "PICKED UP", "OUT FOR DELIVERY")
    assert await world.status(shipment_id) == ("blocked", "insufficient_stock")
    assert await world.balance("PACK-60") == 10
