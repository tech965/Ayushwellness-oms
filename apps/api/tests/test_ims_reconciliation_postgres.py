"""The read-only integrity check on a real PostgreSQL (needs OMS_TEST_DATABASE_URL,
a DISPOSABLE database): `SET TRANSACTION READ ONLY` must really refuse writes, the
check must pass on a book built by the real deduction path, and it must find a
discrepancy there too. No constraint is weakened."""

from __future__ import annotations

import os

import pytest
from app.models.ims import ImsBalance
from app.models.ims_shipment_stock import ImsShipmentMovement
from app.services.ims_reconciliation import read_only, reconcile
from sqlalchemy import update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from tests.ims_shipment_stock_helpers import World, activate

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("OMS_TEST_DATABASE_URL"),
        reason="set OMS_TEST_DATABASE_URL to a disposable PostgreSQL to run",
    ),
]


async def _book(db: AsyncSession, monkeypatch) -> World:
    activate(monkeypatch)
    world = await World(db).setup()
    await world.item("SKU-A", stock=10)
    await world.approve("SKU-A", ("SKU-A", 1))
    _, awb = await world.parcel("SKU-A", 3)
    await world.travel(awb, "PICKED UP", "OUT FOR DELIVERY")
    return world


async def test_postgres_read_only_transaction_refuses_writes_and_check_is_clean(
    db_session: AsyncSession, monkeypatch
):
    world = await _book(db_session, monkeypatch)
    assert await world.balance("SKU-A") == 7
    async with read_only(db_session):
        assert (await reconcile(db_session))["ok"] is True
        with pytest.raises(DBAPIError, match="read-only"):
            await db_session.execute(update(ImsBalance).values(quantity=0))
    assert await world.balance("SKU-A") == 7  # nothing was written
    # the session is writable again afterwards
    await db_session.execute(update(ImsBalance).values(quantity=ImsBalance.quantity))
    await db_session.commit()


async def test_postgres_finds_a_discrepancy(db_session: AsyncSession, monkeypatch):
    await _book(db_session, monkeypatch)
    await db_session.execute(
        update(ImsShipmentMovement).values(quantity=ImsShipmentMovement.quantity + 1)
    )
    await db_session.commit()
    async with read_only(db_session):
        result = await reconcile(db_session)
    assert result["ok"] is False
    assert result["categories"] == {"movement_ledger_mismatch": 1}
