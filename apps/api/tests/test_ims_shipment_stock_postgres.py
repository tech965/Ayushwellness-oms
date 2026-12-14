"""Real row-lock concurrency checks for warehouse 402 shipment stock.

Needs OMS_TEST_DATABASE_URL (a DISPOSABLE PostgreSQL); SQLite has no row
locks. Many independent sessions deliver, confirm and return at the same time;
stock must move exactly once and the ledger must reconcile with the balances.
"""

from __future__ import annotations

import asyncio
import os

import pytest
from app.core.exceptions import ConflictError
from app.models.ims import ImsBalance, ImsLedger
from app.models.ims_shipment_stock import ImsShipmentMovement, ImsShipmentReturnLine
from app.models.shipment import ShipmentEvent
from app.services.ims_shipment_stock_service import ShipmentStockService, sweep
from app.services.shiprocket_webhook_service import ShiprocketWebhookService
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.conftest import _engine
from tests.ims_shipment_stock_helpers import World, activate, courier_time, hold_automatic_rto

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("OMS_TEST_DATABASE_URL"),
        reason="set OMS_TEST_DATABASE_URL to a disposable PostgreSQL to run",
    ),
]

OFD = "OUT FOR DELIVERY"

# Like the app's `AsyncSessionLocal`: autoflush OFF. With it on, a flush can
# lock the state row by accident and hide a missing explicit lock.
_Session = async_sessionmaker(bind=_engine, expire_on_commit=False, autoflush=False)


@pytest.fixture(autouse=True)
def _active(monkeypatch):
    activate(monkeypatch)


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await World(db_session).setup()
    await w.item("SKU-A", stock=100, other_stock=50)
    await w.approve("SKU-A", ("SKU-A", 1))
    return w


async def _together(*jobs):
    return await asyncio.wait_for(asyncio.gather(*jobs, return_exceptions=True), timeout=60)


async def _deliver(awb: str, status: str, hours: float) -> None:
    async with _Session() as session:
        await ShiprocketWebhookService(session).apply_tracking_webhook(
            {"awb": awb, "current_status": status, "current_timestamp": courier_time(hours)}
        )


async def _reconcile(shipment_id) -> str | None:
    async with _Session() as session:
        return await ShipmentStockService(session).reconcile(shipment_id)


async def _count(db: AsyncSession, model, *conditions) -> int:
    return await db.scalar(select(func.count()).select_from(model).where(*conditions))


async def _assert_ledger_matches_balances(db: AsyncSession) -> None:
    ledger = {
        (w, i): int(q)
        for w, i, q in (
            await db.execute(
                select(
                    ImsLedger.warehouse_id, ImsLedger.item_id, func.sum(ImsLedger.quantity_delta)
                ).group_by(ImsLedger.warehouse_id, ImsLedger.item_id)
            )
        ).all()
    }
    for balance in (
        await db.execute(select(ImsBalance).execution_options(populate_existing=True))
    ).scalars():
        assert balance.quantity >= 0
        assert ledger.get((balance.warehouse_id, balance.item_id), 0) == balance.quantity


@pytest.mark.parametrize("round_", range(3))
async def test_simultaneous_duplicate_webhooks_deduct_once(world: World, round_):
    shipment_id, awb = await world.parcel(quantity=7)

    results = await _together(*[_deliver(awb, "PICKED UP", 48) for _ in range(10)])

    await _reconcile(shipment_id)  # what the retry worker would do
    assert await world.balance("SKU-A") == 93, results
    assert await world.balance("SKU-A", world.w251) == 50
    assert await _count(world.db, ImsShipmentMovement) == 1
    assert await _count(world.db, ImsLedger, ImsLedger.movement_type == "shipment_out") == 1
    await _assert_ledger_matches_balances(world.db)


@pytest.mark.parametrize("round_", range(3))
async def test_simultaneous_nimbuspost_webhooks_deduct_once(world: World, round_):
    from app.models.shipment import Shipment
    from app.services.nimbuspost_webhook_service import NimbusPostWebhookService

    from tests.test_ims_shipment_stock_nimbuspost import payload

    order_id, rows = await world.order(("SKU-A", 7))
    awb = f"NP{order_id.hex[:12].upper()}"
    shipment = Shipment(order_id=order_id, awb=awb, source_system="nimbuspost", external_id=awb)
    world.db.add(shipment)
    await world.db.commit()
    await world.confirm(shipment.id, {rows["SKU-A"]: 7})
    await NimbusPostWebhookService(world.db).apply_tracking_webhook(payload(awb, "PP", 24))
    shipment_id = shipment.id

    async def deliver():
        async with _Session() as session:
            await NimbusPostWebhookService(session).apply_tracking_webhook(
                payload(awb, "PKD", 48))

    results = await _together(*[deliver() for _ in range(10)])

    await _reconcile(shipment_id)
    assert await world.balance("SKU-A") == 93, results
    assert await _count(world.db, ImsShipmentMovement) == 1
    await _assert_ledger_matches_balances(world.db)


async def test_simultaneous_reconciles_of_one_shipment_deduct_once(world: World):
    shipment_id, _ = await world.parcel(quantity=7)
    world.db.add_all(
        ShipmentEvent(
            shipment_id=shipment_id, status=status, source="shiprocket",
            event_timestamp=__import__("datetime").datetime.fromisoformat(
                courier_time(hours) + "+00:00"),
        )
        for status, hours in (("PICKED UP", 24), (OFD, 48))
    )
    await world.db.commit()

    results = await _together(*[_reconcile(shipment_id) for _ in range(12)])

    assert results == ["deducted"] * 12
    assert await world.balance("SKU-A") == 93
    assert await _count(world.db, ImsShipmentMovement) == 1


async def test_competing_shipments_never_overdraw_402(world: World):
    parcels = [await world.parcel(quantity=30) for _ in range(6)]  # 180 wanted, 100 held
    await _together(*[_deliver(awb, "PICKED UP", 48) for _, awb in parcels])
    for shipment_id, _ in parcels:
        await _reconcile(shipment_id)

    states = [(await world.status(s))[0] for s, _ in parcels]
    assert sorted(states) == ["blocked"] * 3 + ["deducted"] * 3
    assert await world.balance("SKU-A") == 10
    assert await world.balance("SKU-A", world.w251) == 50
    await _assert_ledger_matches_balances(world.db)


async def test_opposite_product_orders_do_not_deadlock(world: World):
    await world.item("SKU-B", stock=100)
    await world.approve("SKU-B", ("SKU-B", 1))
    parcels = []
    for n in range(8):
        lines = [("SKU-A", 1), ("SKU-B", 1)]
        order_id, rows = await world.order(*(lines if n % 2 else lines[::-1]))
        shipment_id, awb = await world.shipment(order_id)
        await world.confirm(shipment_id, dict.fromkeys(rows.values(), 1))
        parcels.append((shipment_id, awb))

    results = await _together(*[_deliver(awb, "PICKED UP", 48) for _, awb in parcels])

    assert not [r for r in results if isinstance(r, Exception)], results
    assert (await world.balance("SKU-A"), await world.balance("SKU-B")) == (92, 92)


async def test_simultaneous_sweeps_deduct_each_shipment_once(world: World):
    parcels = [await world.parcel(quantity=5) for _ in range(4)]
    await ShipmentStockService(world.db, await world.user()).revoke_sku_rule("SKU-A")
    for _, awb in parcels:
        await world.travel(awb, "PICKED UP", OFD)
    await world.approve("SKU-A", ("SKU-A", 1))

    await _together(*[sweep(_Session) for _ in range(5)])

    assert await world.balance("SKU-A") == 80
    assert await _count(world.db, ImsShipmentMovement) == 4


async def test_simultaneous_return_confirmations_restore_once(world: World, monkeypatch):
    hold_automatic_rto(monkeypatch)  # a held return: staff record it, and only once
    shipment_id, awb = await world.parcel(quantity=9)
    await world.travel(awb, "PICKED UP", OFD, "RTO DELIVERED")
    [movement] = await world.movements(shipment_id)
    user_id = world.user_id

    async def confirm():
        async with _Session() as session:
            from app.models.auth import User

            service = ShipmentStockService(session, await session.get(User, user_id))
            await service.confirm_return(
                shipment_id,
                [{"movement_id": movement.id, "sellable_quantity": 8, "damaged_quantity": 1}],
            )

    results = await _together(*[confirm() for _ in range(8)])

    failures = [r for r in results if isinstance(r, Exception)]
    assert len(failures) == 7 and all(isinstance(r, ConflictError) for r in failures), results
    assert await world.balance("SKU-A") == 99
    assert await _count(world.db, ImsShipmentReturnLine) == 1
    await _assert_ledger_matches_balances(world.db)


@pytest.mark.parametrize("round_", range(3))
async def test_sibling_awbs_cannot_both_claim_the_whole_order(world: World, round_):
    order_id, rows = await world.order(("SKU-A", 10))
    siblings = [(await world.shipment(order_id))[0] for _ in range(2)]
    user_id = world.user_id

    async def claim(shipment_id):
        async with _Session() as session:
            from app.models.auth import User

            service = ShipmentStockService(session, await session.get(User, user_id))
            await service.confirm_contents(
                shipment_id, [{"order_item_id": rows["SKU-A"], "quantity": 10}]
            )

    results = await _together(*[claim(s) for s in siblings])

    assert sorted(isinstance(r, ConflictError) for r in results) == [False, True], results


async def test_simultaneous_rto_delivered_webhooks_credit_once(world: World):
    shipment_id, awb = await world.parcel(quantity=9)
    await world.travel(awb, "PICKED UP", OFD)
    assert await world.balance("SKU-A") == 91

    results = await _together(*[_deliver(awb, "RTO DELIVERED", 90 + i) for i in range(8)])

    assert not [r for r in results if isinstance(r, Exception)], results
    assert await world.balance("SKU-A") == 100  # the 9 deducted units, once
    assert len(await world.movements(shipment_id, "restoration")) == 1
    assert await _count(world.db, ImsLedger, ImsLedger.movement_type == "shipment_return_in") == 1
    assert await world.status(shipment_id) == ("return_confirmed", "auto_rto_credit")
    await _assert_ledger_matches_balances(world.db)


async def test_rto_delivered_racing_reconciles_and_sweeps_credits_once(world: World):
    shipment_id, awb = await world.parcel(quantity=5)
    await world.travel(awb, "PICKED UP", OFD)

    jobs = [_deliver(awb, "RTO DELIVERED", 90), _deliver(awb, "RTO DELIVERED", 91)]
    jobs += [_reconcile(shipment_id) for _ in range(4)] + [sweep(_Session) for _ in range(2)]
    results = await _together(*jobs)

    assert not [r for r in results if isinstance(r, Exception)], results
    assert await world.balance("SKU-A") == 100
    assert await world.balance("SKU-A", world.w251) == 50
    assert len(await world.movements(shipment_id, "restoration")) == 1
    await _assert_ledger_matches_balances(world.db)
