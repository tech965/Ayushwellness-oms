"""Real row-lock concurrency checks for NimbusPost return receipts,
reconciliation and webhook / sync deduplication.

Needs OMS_TEST_DATABASE_URL (a DISPOSABLE PostgreSQL); SQLite has no row locks.
"""

from __future__ import annotations

import asyncio
import os
import uuid

import pytest
from app.core.config import settings
from app.core.exceptions import ConflictError
from app.integrations.nimbuspost.sync import NimbusPostShipmentSync, list_params
from app.models.auth import User
from app.models.ims import ImsAdjustment, ImsLedger
from app.models.ims_rto import ImsRtoReceipt, ImsRtoReceiptLine, ImsRtoReconciliation
from app.models.ims_shipment_stock import ImsShipmentMovement
from app.models.order import Order
from app.models.shipment import Shipment, ShipmentEvent
from app.services.ims_rto_receipt_service import RtoReceiptService
from app.services.ims_shipment_stock_service import ShipmentStockService
from app.services.nimbuspost_webhook_service import NimbusPostWebhookService
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests.conftest import _engine
from tests.ims_shipment_stock_helpers import World, activate, hold_automatic_rto
from tests.test_ims_rto_receipts import receipt_lines, returned_parcel, twin
from tests.test_ims_shipment_stock_nimbuspost import nimbus_parcel, payload, send
from tests.test_ims_shipment_stock_postgres import (
    _assert_ledger_matches_balances,
    _count,
    _reconcile,
    _together,
)
from tests.test_nimbuspost_sync import FakeNimbus, record

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("OMS_TEST_DATABASE_URL"),
        reason="set OMS_TEST_DATABASE_URL to a disposable PostgreSQL to run",
    ),
]

# Like the app's `AsyncSessionLocal`: autoflush OFF.
_Session = async_sessionmaker(bind=_engine, expire_on_commit=False, autoflush=False)


@pytest.fixture(autouse=True)
def _active(monkeypatch):
    activate(monkeypatch)
    hold_automatic_rto(monkeypatch)


@pytest.fixture
async def world(db_session) -> World:
    w = await World(db_session).setup()
    await w.item("SKU-A", stock=100)
    await w.approve("SKU-A", ("SKU-A", 1))
    return w


async def _receive(user_id, shipment_id, lines):
    async with _Session() as session:
        actor = await session.get(User, user_id)
        return await RtoReceiptService(session, actor).receive(shipment_id, lines)


async def _decide(user_id, receipt_id, decision):
    async with _Session() as session:
        actor = await session.get(User, user_id)
        return await RtoReceiptService(session, actor).reconcile(receipt_id, decision, "checked")


async def _webhook(awb: str, code: str, hours: float):
    async with _Session() as session:
        await NimbusPostWebhookService(session).apply_tracking_webhook(payload(awb, code, hours))


def _split(results):
    return (
        [r for r in results if not isinstance(r, Exception)],
        [r for r in results if isinstance(r, Exception)],
    )


@pytest.mark.parametrize("round_", range(3))
async def test_simultaneous_receipts_record_one(world: World, round_):
    shipment_id, _, _ = await returned_parcel(world, ("SKU-A", 7))
    lines = await receipt_lines(world, shipment_id, {"SKU-A": (5, 1)})
    user_id = world.user_id

    ok, failed = _split(
        await _together(*[_receive(user_id, shipment_id, lines) for _ in range(10)])
    )

    assert len(ok) == 1 and all(isinstance(r, ConflictError) for r in failed), failed
    assert await _count(world.db, ImsRtoReceipt) == 1
    assert await _count(world.db, ImsRtoReceiptLine) == 1
    assert await world.balance("SKU-A") == 100


@pytest.mark.parametrize("round_", range(3))
async def test_simultaneous_reconciliations_apply_one(world: World, round_):
    shipment_id, _, _ = await returned_parcel(world, ("SKU-A", 7))
    lines = await receipt_lines(world, shipment_id, {"SKU-A": (4, 2)})
    receipt = await _receive(world.user_id, shipment_id, lines)
    receipt_id, user_id = uuid.UUID(receipt["receipt_id"]), world.user_id
    before = await _count(world.db, ImsAdjustment)

    choices = ["still_in_stock", "already_removed", "handled_elsewhere"] * 3
    ok, failed = _split(
        await _together(*[_decide(user_id, receipt_id, c) for c in choices])
    )

    assert len(ok) == 1 and all(isinstance(r, ConflictError) for r in failed), failed
    assert await _count(world.db, ImsRtoReconciliation) == 1
    decision = ok[0]["reconciliation"]["decision"]
    expected = {"still_in_stock": (97, 2), "already_removed": (104, 1),
                "handled_elsewhere": (100, 0)}[decision]
    assert (await world.balance("SKU-A"),
            await _count(world.db, ImsAdjustment) - before) == expected
    await _assert_ledger_matches_balances(world.db)


async def test_competing_write_offs_never_overdraw(world: World):
    await world.item("SKU-LOW", stock=10)
    await world.approve("SKU-LOW", ("SKU-LOW", 1))
    receipts = []
    for _ in range(4):  # each would write off 4 of the 10 units
        shipment_id, _, _ = await returned_parcel(world, ("SKU-LOW", 4))
        lines = await receipt_lines(world, shipment_id, {"SKU-LOW": (0, 4)})
        receipts.append(uuid.UUID((await _receive(world.user_id, shipment_id, lines))
                                  ["receipt_id"]))
    user_id = world.user_id

    ok, failed = _split(
        await _together(*[_decide(user_id, r, "still_in_stock") for r in receipts])
    )

    assert (len(ok), len(failed)) == (2, 2), failed
    assert all(isinstance(r, ConflictError) for r in failed), failed
    assert await world.balance("SKU-LOW") == 2
    await _assert_ledger_matches_balances(world.db)


@pytest.mark.parametrize("first", ["deduction", "receipt"])
async def test_a_deduction_and_a_receipt_never_both_happen(
    world: World, monkeypatch, first
):
    # A pickup scan was stored while automation was off, so both a deduction
    # and a receipt are possible when it comes on.
    monkeypatch.setattr(settings, "IMS_SHIPMENT_STOCK_ENABLED", False)
    shipment_id, awb, _ = await returned_parcel(world, ("SKU-A", 7))
    await send(world.db, awb, "PKD", 23)
    lines = await receipt_lines(world, shipment_id, {"SKU-A": (7, 0)})
    activate(monkeypatch)
    user_id = world.user_id
    # Both read "no deduction" and then pause: only the row locks keep them apart.
    original = ShipmentStockService._movements

    async def slow(self, wanted):
        found = await original(self, wanted)
        await asyncio.sleep(0.5)
        return found

    monkeypatch.setattr(ShipmentStockService, "_movements", slow)

    async def later(job):
        await asyncio.sleep(0.2)
        return await job

    deduct, receive = _reconcile(shipment_id), _receive(user_id, shipment_id, lines)
    jobs = [deduct, later(receive)] if first == "deduction" else [receive, later(deduct)]

    results = await _together(*jobs)

    errors = [r for r in results if isinstance(r, Exception)]
    assert all(isinstance(r, ConflictError) for r in errors), errors
    receipts = await _count(world.db, ImsRtoReceipt)
    deductions = await _count(world.db, ImsShipmentMovement)
    assert (receipts, deductions) == ((0, 1) if first == "deduction" else (1, 0)), results
    assert await world.balance("SKU-A") == (93 if deductions else 100)
    await _assert_ledger_matches_balances(world.db)


@pytest.mark.parametrize("round_", range(3))
async def test_simultaneous_webhooks_after_the_sync_store_one_and_deduct_once(
    world: World, round_
):
    shipment_id, awb, _ = await nimbus_parcel(world, ("SKU-A", 7))
    await send(world.db, awb, "PP", 24)
    scan = twin("PKD", 48)
    world.db.add(ShipmentEvent(
        shipment_id=shipment_id, status=scan["status"], source="nimbuspost_sync",
        raw_payload=scan,
        event_timestamp=__import__("datetime").datetime.fromisoformat(
            scan["timestamp"].replace("Z", "+00:00"))))
    await world.db.commit()

    results = await _together(*[_webhook(awb, "PKD", 48) for _ in range(10)])

    assert not _split(results)[1], results
    stored = await _count(
        world.db, ShipmentEvent, ShipmentEvent.shipment_id == shipment_id,
        ShipmentEvent.source == "nimbuspost_webhook", ShipmentEvent.status == "picked")
    assert stored == 1
    assert await world.balance("SKU-A") == 93
    assert await _count(world.db, ImsShipmentMovement) == 1
    await _assert_ledger_matches_balances(world.db)


@pytest.mark.parametrize("round_", range(8))
async def test_webhook_racing_the_sync_importer(world: World, round_):
    shipment_id, awb, order_id = await nimbus_parcel(world, ("SKU-A", 7))
    await send(world.db, awb, "PP", 24)
    number = (await world.db.get(Order, order_id)).order_number
    shipment = await world.db.get(Shipment, shipment_id)
    shipment.external_id = awb
    await world.db.commit()
    fake = FakeNimbus(
        [record(number, awb, "in transit", order_id=awb)],
        {awb: [twin("PP", 24), twin("PKD", 48)]})

    async def importer():
        async with _Session() as session:
            result = await NimbusPostShipmentSync(session, fake.client()).run(
                list_params(full=True))
            assert result.stats.failed == 0, result.stats

    jobs = [importer(), _webhook(awb, "PKD", 48), _webhook(awb, "PKD", 48)]

    results = await _together(*(jobs if round_ % 2 else jobs[::-1]))

    assert not _split(results)[1], results

    async def stored(source: str, status: str) -> int:
        return await _count(
            world.db, ShipmentEvent, ShipmentEvent.shipment_id == shipment_id,
            ShipmentEvent.source == source, ShipmentEvent.status == status)

    assert await stored("nimbuspost_webhook", "picked") == 1
    assert await stored("nimbuspost_sync", "picked") <= 1
    # The webhook already held "pending pickup": the sync never copies it.
    assert await stored("nimbuspost_sync", "pending pickup") == 0
    assert await world.balance("SKU-A") == 93
    assert await _count(world.db, ImsShipmentMovement) == 1
    assert await _count(world.db, ImsLedger, ImsLedger.movement_type == "shipment_out") == 1


async def test_a_deducted_return_confirmed_while_a_receipt_is_attempted(world: World):
    shipment_id, awb, _ = await nimbus_parcel(world, ("SKU-A", 7))
    for code, hours in (("PKD", 24), ("OFD", 25), ("RT-DL", 60)):
        await send(world.db, awb, code, hours)
    [movement] = await world.movements(shipment_id)
    user_id = world.user_id
    bogus = [{"product_key": "x", "expected_quantity": 7, "sellable_quantity": 7,
              "damaged_quantity": 0}]

    async def confirm():
        async with _Session() as session:
            actor = await session.get(User, user_id)
            await ShipmentStockService(session, actor).confirm_return(
                shipment_id,
                [{"movement_id": movement.id, "sellable_quantity": 7, "damaged_quantity": 0}])

    results = await _together(
        *[confirm() for _ in range(4)],
        *[_receive(user_id, shipment_id, bogus) for _ in range(4)])

    ok, failed = _split(results)
    assert len(ok) == 1 and all(isinstance(r, ConflictError) for r in failed), results
    assert await world.balance("SKU-A") == 100
    assert await _count(world.db, ImsRtoReceipt) == 0
    await _assert_ledger_matches_balances(world.db)
