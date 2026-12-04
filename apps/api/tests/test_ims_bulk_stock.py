"""Bulk stock entry: every row goes through the normal ledger, all rows or none."""

from __future__ import annotations

import uuid

import pytest
from app.core.exceptions import ValidationError
from app.models.ims import ImsAdjustment, ImsLedger
from app.services.ims_service import IMSService
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.ims_shipment_stock_helpers import World

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await World(db_session).setup()
    await w.item("BOTTLE-1")
    await w.item("JAR-1")
    await w.item("MYSTERY")
    await w.approve("BOTTLE-1", ("BOTTLE-1", 1), unit="Bottle")
    await w.approve("JAR-1", ("JAR-1", 1), unit="Jar")
    return w


async def _bulk(w: World, lines: list[dict], key: str | None = None):
    return await IMSService(w.db, await w.user()).bulk_stock_in(
        {"idempotency_key": key or uuid.uuid4().hex, "lines": lines, "reason": "Bulk test"}
    )


def _line(w: World, sku: str, warehouse, quantity: int, unit: str | None = None) -> dict:
    return {"warehouse_id": warehouse, "item_id": w.items[sku], "quantity": quantity, "unit": unit}


async def _balance(w: World, sku: str, warehouse) -> int:
    return int(
        await w.db.scalar(
            select(func.coalesce(func.sum(ImsLedger.quantity_delta), 0)).where(
                ImsLedger.item_id == w.items[sku], ImsLedger.warehouse_id == warehouse
            )
        )
    )


async def _count(w: World) -> tuple[int, int]:
    return (
        await w.db.scalar(select(func.count()).select_from(ImsAdjustment)),
        await w.db.scalar(select(func.count()).select_from(ImsLedger)),
    )


async def test_mixed_warehouses_and_products_land_in_the_right_balances(world: World):
    result = await _bulk(world, [
        _line(world, "BOTTLE-1", world.w251, 500, "Bottle"),
        _line(world, "JAR-1", world.w402, 200, "jar"),  # unit match ignores case
        _line(world, "BOTTLE-1", world.w402, 300),
        _line(world, "MYSTERY", world.w402, 7),  # no approved unit: none given
    ])
    assert result["replayed"] is False and result["count"] == 4
    assert len({r["reference_no"] for r in result["items"]}) == 4  # one receipt per row
    assert await _balance(world, "BOTTLE-1", world.w251) == 500
    assert await _balance(world, "BOTTLE-1", world.w402) == 300
    assert await _balance(world, "JAR-1", world.w402) == 200
    assert await _balance(world, "MYSTERY", world.w402) == 7
    rows = (await world.db.execute(select(ImsLedger))).scalars().all()
    assert all(r.movement_type == "inward" for r in rows)
    assert all(r.quantity_after == r.quantity_before + r.quantity_delta for r in rows)


async def test_invalid_rows_are_reported_by_row_and_nothing_is_saved(world: World):
    before = await _count(world)
    with pytest.raises(ValidationError) as caught:
        await _bulk(world, [
            _line(world, "BOTTLE-1", world.w251, 10),  # valid
            _line(world, "BOTTLE-1", world.w251, 5),  # same product and warehouse
            _line(world, "JAR-1", world.w402, 4, "Bottle"),  # wrong unit
            _line(world, "MYSTERY", world.w402, 3, "Box"),  # no approved unit
            _line(world, "JAR-1", uuid.uuid4(), 2),  # unknown warehouse
            _line(world, "JAR-1", world.w251, 0),  # bad quantity
        ])
    rows = {p["row"]: p["message"] for p in caught.value.details["rows"]}
    assert sorted(rows) == [2, 3, 4, 5, 6]
    assert "already appear" in rows[2] and "counted in 'Jar'" in rows[3]
    assert "no approved counting unit" in rows[4] and "whole number" in rows[6]
    assert await _count(world) == before
    assert await _balance(world, "BOTTLE-1", world.w251) == 0  # the valid row was not kept


async def test_a_failure_part_way_rolls_back_every_row(world: World, monkeypatch):
    before = await _count(world)
    real = IMSService._move
    calls = {"n": 0}

    def flaky(self, *a, **k):
        calls["n"] += 1
        if calls["n"] == 3:
            raise ValidationError("boom")
        return real(self, *a, **k)

    monkeypatch.setattr(IMSService, "_move", flaky)
    with pytest.raises(ValidationError):
        await _bulk(world, [
            _line(world, "BOTTLE-1", world.w251, 10),
            _line(world, "BOTTLE-1", world.w402, 20),
            _line(world, "JAR-1", world.w402, 30),
        ])
    assert await _count(world) == before
    assert await _balance(world, "BOTTLE-1", world.w251) == 0


async def test_submitting_the_same_batch_twice_records_it_once(world: World):
    lines = [_line(world, "BOTTLE-1", world.w251, 40), _line(world, "JAR-1", world.w402, 60)]
    first = await _bulk(world, lines, key="batch-key-0001")
    again = await _bulk(world, lines, key="batch-key-0001")
    assert again["replayed"] is True
    refs = [r["reference_no"] for r in first["items"]]
    assert [r["reference_no"] for r in again["items"]] == refs
    assert await _balance(world, "BOTTLE-1", world.w251) == 40
    assert await _balance(world, "JAR-1", world.w402) == 60
    # A new batch with the same rows is a genuinely new receipt.
    await _bulk(world, lines)
    assert await _balance(world, "BOTTLE-1", world.w251) == 80


async def test_endpoint_needs_write_permission_and_validates(db_session, make_authenticated_client):
    w = await World(db_session).setup()
    await w.item("A-1")
    body = {"idempotency_key": uuid.uuid4().hex,
            "lines": [{"warehouse_id": str(w.w402), "item_id": str(w.items["A-1"]), "quantity": 5}]}
    viewer = await make_authenticated_client(
        db_session, permission_codes=["ims.read"], email="v@x.com")
    assert (await viewer.post("/api/v1/ims/stock/inward/bulk", json=body)).status_code == 403
    staff = await make_authenticated_client(
        db_session, permission_codes=["ims.read", "ims.stock.write"], email="s@x.com")
    url = "/api/v1/ims/stock/inward/bulk"
    assert (await staff.post(url, json={**body, "lines": []})).status_code == 422
    ok = await staff.post("/api/v1/ims/stock/inward/bulk", json=body)
    assert ok.status_code == 201 and ok.json()["data"]["count"] == 1
    bad = await staff.post("/api/v1/ims/stock/inward/bulk", json={
        **body, "idempotency_key": uuid.uuid4().hex,
        "lines": [{**body["lines"][0], "unit": "Box"}]})
    assert bad.status_code == 422
    assert bad.json()["error"]["details"]["rows"][0]["row"] == 1


async def test_approved_units_lookup(world: World):
    svc = IMSService(world.db, await world.user())
    units = await svc.approved_units(list(world.items.values()))
    assert units[str(world.items["BOTTLE-1"])] == "Bottle"
    assert units[str(world.items["JAR-1"])] == "Jar"
    assert units[str(world.items["MYSTERY"])] is None


async def test_approved_units_endpoint(db_session, make_authenticated_client):
    w = await World(db_session).setup()
    await w.item("A-1")
    await w.approve("A-1", ("A-1", 1), unit="Jar")
    viewer = await make_authenticated_client(
        db_session, permission_codes=["ims.read"], email="v@x.com")
    url = "/api/v1/ims/stock/approved-units"
    ok = await viewer.get(url, params={"item_ids": str(w.items["A-1"])})
    assert ok.json()["data"]["units"] == {str(w.items["A-1"]): "Jar"}
    assert (await viewer.get(url, params={"item_ids": "nope"})).status_code == 422
