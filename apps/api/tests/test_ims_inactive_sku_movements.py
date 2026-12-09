"""Deactivated SKUs: no new stock, but existing goods can move and come back."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest
from app.models.audit_log import AuditLog
from app.models.ims import ImsLedger
from app.models.ims_sku import ImsSku
from app.services import ims_catalog
from sqlalchemy import func, select

from tests.test_ims import _product, _seed_catalog, _seed_stock, _setup


def _today() -> date:
    """Today in India. The IMS date ranges use the IST calendar, and the machine clock may be UTC,
    which is a day behind between 18:30 and midnight UTC."""
    return datetime.now(ZoneInfo("Asia/Kolkata")).date()

pytestmark = pytest.mark.asyncio
IMS = "/api/v1/ims"


@pytest.fixture(autouse=True)
def _fresh_catalog():
    ims_catalog.clear_cache()
    yield
    ims_catalog.clear_cache()


async def _world(db, client):
    await _seed_catalog(db, [_product("9001", "Tonic", "Misc", [("tv", "TONIC-1")])])
    mgr, wh = await _setup(db, client)
    item = (await mgr.post(f"{IMS}/items/finished", json={"product_id": "9001", "variant_id": "tv"})
            ).json()["data"]["id"]
    await _seed_stock(mgr, wh["251"], item, 20)
    await mgr.post(f"{IMS}/skus/sync")
    row = (await mgr.get(f"{IMS}/skus")).json()["data"]["items"][0]
    off = await mgr.patch(f"{IMS}/skus/{row['id']}/status", json={"is_active": False})
    assert off.status_code == 200
    return mgr, wh, item


async def _balances(db, item):
    rows = await db.execute(
        select(ImsLedger.warehouse_id, func.sum(ImsLedger.quantity_delta))
        .where(ImsLedger.item_id == uuid.UUID(item))
        .group_by(ImsLedger.warehouse_id)
    )
    return {str(w): int(n) for w, n in rows.all()}


async def _still_inactive(db):
    return (await db.execute(select(ImsSku.is_active))).scalar_one() is False


async def test_opening_stock_is_refused(db_session, make_authenticated_client):
    mgr, wh, item = await _world(db_session, make_authenticated_client)
    before = await _balances(db_session, item)
    r = await mgr.post(f"{IMS}/stock/opening-balances", json={
        "as_of": _today().isoformat(),
        "lines": [{"warehouse_id": wh["310"], "item_id": item, "quantity": 5}]})
    assert r.status_code == 422 and "deactivated" in r.json()["error"]["message"]
    assert await _balances(db_session, item) == before


async def test_transfer_moves_existing_stock_and_keeps_the_total(db_session, make_authenticated_client):
    mgr, wh, item = await _world(db_session, make_authenticated_client)
    r = await mgr.post(f"{IMS}/transfers", json={
        "idempotency_key": uuid.uuid4().hex, "source_warehouse_id": wh["251"],
        "destination_warehouse_id": wh["310"], "lines": [{"item_id": item, "quantity": 8}]})
    assert r.status_code == 201, r.text
    reference = r.json()["data"]["reference_no"]
    assert await _balances(db_session, item) == {wh["251"]: 12, wh["310"]: 8}
    ledger = (await mgr.get(f"{IMS}/ledger", params={"reference_no": reference})).json()["data"]
    assert sorted(x["movement_type"] for x in ledger["items"]) == ["transfer_in", "transfer_out"]
    too_much = await mgr.post(f"{IMS}/transfers", json={
        "idempotency_key": uuid.uuid4().hex, "source_warehouse_id": wh["251"],
        "destination_warehouse_id": wh["310"], "lines": [{"item_id": item, "quantity": 99}]})
    assert too_much.status_code == 409  # stock validation still applies
    assert await _balances(db_session, item) == {wh["251"]: 12, wh["310"]: 8}
    assert await db_session.scalar(
        select(func.count()).select_from(AuditLog).where(AuditLog.action == "ims.stock_transferred")) == 1
    assert await _still_inactive(db_session)


async def test_physical_return_is_recorded(db_session, make_authenticated_client):
    mgr, wh, item = await _world(db_session, make_authenticated_client)
    party = (await mgr.post(f"{IMS}/parties", json={"name": "Retail partner"})).json()["data"]
    r = await mgr.post(f"{IMS}/returns", json={
        "idempotency_key": uuid.uuid4().hex, "warehouse_id": wh["402"], "party_id": party["id"],
        "return_date": _today().isoformat(), "lines": [{"item_id": item, "quantity": 3}],
        "notes": "Came back"})
    assert r.status_code == 201, r.text
    reference = r.json()["data"]["reference_no"]
    assert await _balances(db_session, item) == {wh["251"]: 20, wh["402"]: 3}
    ledger = (await mgr.get(f"{IMS}/ledger", params={"reference_no": reference})).json()["data"]
    assert [(x["movement_type"], x["quantity_delta"]) for x in ledger["items"]] == [("return_in", 3)]
    assert await db_session.scalar(
        select(func.count()).select_from(AuditLog).where(AuditLog.action == "ims.stock_returned")) == 1
    assert await _still_inactive(db_session)


async def test_picker_offers_inactive_skus_only_when_asked(db_session, make_authenticated_client):
    mgr, _, _ = await _world(db_session, make_authenticated_client)
    ims_catalog.clear_cache()
    plain = (await mgr.get(f"{IMS}/catalog/variants")).json()["data"]["items"]
    asked = (await mgr.get(f"{IMS}/catalog/variants", params={"include_inactive": True})
             ).json()["data"]["items"]
    assert "TONIC-1" not in {i["sku"] for i in plain}
    assert "TONIC-1" in {i["sku"] for i in asked}
