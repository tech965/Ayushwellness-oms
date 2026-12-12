"""A day of Picked Up shipments reconciled against Warehouse 402's ledger.

32 parcels are picked up: most deduct, the rest are held with an exact reason,
duplicates change nothing, returns credit once, and a distributor dispatch from
another warehouse leaves 402 and the courier movements alone."""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime

import pytest
from app.models.ims import ImsBalance, ImsLedger
from app.services.ims_dispatch_service import DispatchService
from app.services.ims_shipment_stock_service import sweep
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.conftest import _TestSessionLocal
from tests.ims_shipment_stock_helpers import World, activate

pytestmark = pytest.mark.asyncio

OFD = "OUT FOR DELIVERY"
OPENING_402, OPENING_251 = 200, 60


@pytest.fixture(autouse=True)
def _active(monkeypatch):
    activate(monkeypatch)


async def _ledger_total(w: World, warehouse_id) -> int:
    return int(
        await w.db.scalar(
            select(func.coalesce(func.sum(ImsLedger.quantity_delta), 0)).where(
                ImsLedger.warehouse_id == warehouse_id
            )
        )
    )


async def _balance_total(w: World, warehouse_id) -> int:
    return int(
        await w.db.scalar(
            select(func.coalesce(func.sum(ImsBalance.quantity), 0)).where(
                ImsBalance.warehouse_id == warehouse_id
            )
        )
    )


async def test_thirty_two_pickups_reconcile_with_the_402_ledger(db_session: AsyncSession):
    w = await World(db_session).setup()
    await w.item("SKU-A", stock=OPENING_402, other_stock=OPENING_251)
    await w.approve("SKU-A", ("SKU-A", 3))  # one sale = 3 counted units
    await w.item("SKU-B", stock=1)
    await w.approve("SKU-B", ("SKU-B", 3))
    other_opening = await _balance_total(w, w.w251)

    parcels: list[tuple[str, object, str]] = []  # (expected, shipment_id, awb)

    async def add(expected: str, sku: str, quantity: int, **kwargs) -> None:
        shipment_id, awb = await w.parcel(sku, quantity, **kwargs)
        parcels.append((expected, shipment_id, awb))

    for _ in range(25):  # one pack each: 3 units
        await add("deducted", "SKU-A", 1)
    for _ in range(2):  # two packs each: 6 units
        await add("deducted", "SKU-A", 2)
    # SKU with no approved conversion: held, nothing deducted.
    await add("blocked:sku_not_approved", "SKU-X", 1)
    # An order line that carries no SKU at all: contents cannot be resolved.
    await add("blocked:contents_unconfirmed", "", 1, confirm=False)
    # Not enough stock in 402 for 3 units (only 1 there).
    await add("blocked:insufficient_stock", "SKU-B", 1)
    # One order with two AWBs and no per-parcel contents: never the whole order twice.
    order_id, _ = await w.order(("SKU-A", 4))
    for _ in range(2):
        shipment_id, awb = await w.shipment(order_id)
        parcels.append(("blocked:contents_unconfirmed", shipment_id, awb))
    assert len(parcels) == 32

    for _, _, awb in parcels:
        await w.travel(awb, "PICKED UP")
    # Duplicate pickup scans, later statuses and sweeps change nothing.
    for _, _, awb in parcels[:5]:
        await w.webhook(awb, "PICKED UP", 24)
        await w.webhook(awb, OFD, 30)
    await sweep(_TestSessionLocal)
    await sweep(_TestSessionLocal)

    deducted_units = 25 * 3 + 2 * 6
    assert await w.balance("SKU-A") == OPENING_402 - deducted_units
    assert await w.balance("SKU-B") == 1  # insufficient: untouched
    outcome: Counter[str] = Counter()
    for expected, shipment_id, _ in parcels:
        status, reason = await w.status(shipment_id)
        got = status if status == "deducted" else f"{status}:{reason}"
        outcome[got] += 1
        if expected == "deducted":
            assert got == "deducted", (expected, got)
            assert len(await w.movements(shipment_id)) == 1  # exactly once
        else:
            assert got == expected, (expected, got)
            assert await w.movements(shipment_id) == []
    assert outcome["deducted"] == 27

    # Returns: two delivered back credit once each, however often reported.
    returned = [p for p in parcels if p[0] == "deducted"][:2]
    for _, _, awb in returned:
        await w.travel(awb, "RTO INITIATED", "RTO DELIVERED", first_hour=60)
        await w.webhook(awb, "RTO DELIVERED", 90)
    await sweep(_TestSessionLocal)
    credited = 3 + 3
    assert await w.balance("SKU-A") == OPENING_402 - deducted_units + credited

    # A distributor dispatch from 251 never touches 402 or the courier movements.
    before_402 = await w.balance("SKU-A")
    movements_before = await db_session.scalar(
        select(func.count()).select_from(ImsLedger).where(ImsLedger.warehouse_id == w.w402)
    )
    await DispatchService(db_session, await w.user()).create(
        {
            "idempotency_key": "recon-1",
            "dispatched_at": datetime.now(UTC),
            "source_warehouse_id": w.w251,
            "distributor_name": "Reconciliation Distributors",
            "lines": [{"item_id": w.items["SKU-A"], "quantity": 10}],
        }
    )
    assert await w.balance("SKU-A") == before_402
    assert await w.balance("SKU-A", w.w251) == OPENING_251 - 10
    assert (
        await db_session.scalar(
            select(func.count()).select_from(ImsLedger).where(ImsLedger.warehouse_id == w.w402)
        )
        == movements_before
    )

    # Reconciliation: balance = opening + every ledger movement, in both warehouses.
    assert await _balance_total(w, w.w402) == await _ledger_total(w, w.w402)
    assert await _balance_total(w, w.w251) == await _ledger_total(w, w.w251)
    assert await _balance_total(w, w.w251) == other_opening - 10
    # Courier automation moved nothing outside 402.
    other_courier = await db_session.scalar(
        select(func.count())
        .select_from(ImsLedger)
        .where(
            ImsLedger.warehouse_id == w.w251,
            ImsLedger.movement_type.in_(("shipment_out", "shipment_return_in")),
        )
    )
    assert other_courier == 0
