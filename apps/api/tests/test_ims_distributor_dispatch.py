"""Direct Distributor Dispatch: a dispatch deducts stock from the source warehouse."""

from __future__ import annotations

import json
import uuid
from io import BytesIO

import pytest
from app.models.ims import ImsAdjustment, ImsBalance, ImsItem, ImsLedger, ImsTransfer
from app.models.ims_dispatch import (
    ImsDistributorDispatch,
    ImsDistributorDispatchInvoice,
    ImsDistributorDispatchLine,
)
from app.models.ims_shipment_stock import ImsShipmentMovement
from app.models.inventory import InventoryMovement
from app.models.shipment import Shipment
from app.services import ims_catalog
from openpyxl import load_workbook
from sqlalchemy import func, select

from tests.test_ims import _product, _qty, _seed_catalog, _seed_stock, _setup, key

pytestmark = pytest.mark.asyncio

BASE = "/api/v1/ims/distributor-dispatches"
PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
STOCK = 1000


@pytest.fixture(autouse=True)
def _fresh_catalog():
    ims_catalog.clear_cache()
    yield
    ims_catalog.clear_cache()


async def _world(db, make_authenticated_client):
    """Warehouses 251/310/402 and three finished products picked like Stock Overview does."""
    await _seed_catalog(
        db,
        [
            _product("1001", "Arjuna Plus", "Tablets", [("v1", "ARJ-PLS-30")]),
            _product("1002", "Sleep Gummies", "Gummies", [("v2", "AW-SG-GM-30")]),
            _product("1003", "Triphala Churna", "Powders", [("v3", "TRI-100")]),
        ],
    )
    ims_catalog.clear_cache()
    mgr, wh = await _setup(db, make_authenticated_client)
    items = {}
    for pid, vid, sku in (("1001", "v1", "ARJ"), ("1002", "v2", "SG"), ("1003", "v3", "TRI")):
        r = await mgr.post(
            "/api/v1/ims/items/finished", json={"product_id": pid, "variant_id": vid}
        )
        assert r.status_code == 200, r.text
        items[sku] = r.json()["data"]["id"]
    # Dispatches deduct stock, so every warehouse starts with plenty of each product.
    for code in ("251", "310", "402"):
        for item_id in items.values():
            await _seed_stock(mgr, wh[code], item_id, STOCK)
    return mgr, wh, items


def _body(wh_id: str, items: dict, **over):
    body = {
        "idempotency_key": key(),
        "dispatched_at": "2026-12-05T11:30:00+05:30",
        "source_warehouse_id": wh_id,
        "distributor_name": "Sharma Distributors",
        "document_no": "CH-1001",
        "notes": "Handed over at gate",
        "lines": [
            {"item_id": items["ARJ"], "quantity": 40},
            {"item_id": items["SG"], "quantity": 12},
        ],
    }
    body.update(over)
    return body


async def _post(mgr, body, invoice=None):
    files = {"invoice": invoice} if invoice else None
    return await mgr.post(BASE, data={"payload": json.dumps(body)}, files=files)


async def _create(mgr, body, invoice=None):
    r = await _post(mgr, body, invoice)
    assert r.status_code == 201, r.text
    return r.json()["data"]


async def _counts(db):
    out = {}
    for model in (
        ImsLedger, ImsBalance, ImsTransfer, ImsShipmentMovement, InventoryMovement, Shipment
    ):
        out[model.__name__] = await db.scalar(select(func.count()).select_from(model))
    out["balance_sum"] = await db.scalar(select(func.coalesce(func.sum(ImsBalance.quantity), 0)))
    return out


async def test_multi_product_dispatch_is_saved_with_snapshots(
    db_session, make_authenticated_client
):
    mgr, wh, items = await _world(db_session, make_authenticated_client)
    d = await _create(mgr, _body(wh["251"], items))
    assert d["reference_no"].startswith("DDH-")
    assert d["source_warehouse"]["code"] == "251"
    assert d["distributor_name"] == "Sharma Distributors"
    assert d["document_no"] == "CH-1001" and d["notes"] == "Handed over at gate"
    assert d["dispatched_at"].startswith("2026-12-05T06:00:00")  # 11:30 IST stored as UTC
    assert d["product_count"] == 2 and d["total_quantity"] == 52
    assert d["created_by"] is not None and d["invoice"] is None
    # Name and SKU come from the picked IMS product, not from typing.
    assert [(x["item_id"], x["sku"], x["quantity"], x["unit"]) for x in d["lines"]] == [
        (items["ARJ"], "ARJ-PLS-30", 40, "Units"),  # the form asks for quantity only
        (items["SG"], "AW-SG-GM-30", 12, "Units"),
    ]
    assert "Arjuna Plus" in d["lines"][0]["product_name"]
    assert (await mgr.get(f"{BASE}/{d['id']}")).json()["data"] == d
    row = await db_session.get(ImsDistributorDispatch, uuid.UUID(d["id"]))
    assert str(row.source_warehouse_id) == wh["251"]
    assert row.distributor_key == "sharma distributors"


async def test_snapshot_survives_a_later_product_rename(db_session, make_authenticated_client):
    mgr, wh, items = await _world(db_session, make_authenticated_client)
    d = await _create(mgr, _body(wh["310"], items))
    before = d["lines"][0]["product_name"]
    item = await db_session.get(ImsItem, uuid.UUID(items["ARJ"]))
    item.name, item.sku = "Renamed later", "NEW-SKU"
    await db_session.commit()
    after = (await mgr.get(f"{BASE}/{d['id']}")).json()["data"]["lines"][0]
    assert (after["product_name"], after["sku"]) == (before, "ARJ-PLS-30")


async def test_invoice_upload_view_and_attach_later(db_session, make_authenticated_client):
    mgr, wh, items = await _world(db_session, make_authenticated_client)
    upload = ("C:\\fake\\Challan #12.pdf", PDF, "text/plain")
    d = await _create(mgr, _body(wh["251"], items), upload)
    assert d["invoice"]["content_type"] == "application/pdf"  # sniffed, not the browser's claim
    assert d["invoice"]["filename"] == "Challan _12.pdf"  # no path, no odd characters
    assert d["invoice"]["size_bytes"] == len(PDF)
    listed = (await mgr.get(BASE)).json()["data"]["items"][0]
    assert listed["invoice"]["filename"] == "Challan _12.pdf"
    view = await mgr.get(f"{BASE}/{d['id']}/invoice")
    assert view.status_code == 200 and view.content == PDF
    assert view.headers["content-type"] == "application/pdf"
    assert view.headers["x-content-type-options"] == "nosniff"
    assert view.headers["content-disposition"].startswith("inline")
    # An invoice on file is never replaced.
    again = await mgr.post(f"{BASE}/{d['id']}/invoice", files={"invoice": ("x.png", PNG)})
    assert again.status_code == 409
    # A dispatch saved without one can have it added afterwards.
    e = await _create(mgr, _body(wh["251"], items))
    assert (await mgr.get(f"{BASE}/{e['id']}/invoice")).status_code == 404
    added = await mgr.post(f"{BASE}/{e['id']}/invoice", files={"invoice": ("scan.png", PNG)})
    assert added.status_code == 200
    assert added.json()["data"]["invoice"]["content_type"] == "image/png"


async def test_bad_invoice_files_save_nothing(db_session, make_authenticated_client):
    mgr, wh, items = await _world(db_session, make_authenticated_client)
    for upload in (
        ("evil.pdf", b"<html><script>alert(1)</script>", "application/pdf"),
        ("empty.pdf", b"", "application/pdf"),
        ("big.pdf", b"%PDF-" + b"0" * (10 * 1024 * 1024), "application/pdf"),
    ):
        r = await _post(mgr, _body(wh["251"], items), upload)
        assert r.status_code in (400, 422), (upload[0], r.text)
    assert await db_session.scalar(select(func.count()).select_from(ImsDistributorDispatch)) == 0
    assert (
        await db_session.scalar(select(func.count()).select_from(ImsDistributorDispatchInvoice))
        == 0
    )


async def _total(mgr, item_id) -> int:
    return (await mgr.get(f"/api/v1/ims/items/{item_id}")).json()["data"]["total"]


async def test_dispatch_deducts_from_source_warehouse_and_overall_stock(
    db_session, make_authenticated_client
):
    mgr, wh, items = await _world(db_session, make_authenticated_client)
    before = await _counts(db_session)
    adjustments = select(func.count()).select_from(ImsAdjustment)
    adjustments_before = await db_session.scalar(adjustments)
    total_before = await _total(mgr, items["ARJ"])
    d = await _create(mgr, _body(wh["251"], items), ("inv.pdf", PDF))  # ARJ 40, SG 12
    assert d["stock_deducted"] is True
    # Only the source warehouse goes down; the others are untouched.
    assert await _qty(mgr, wh["251"], items["ARJ"]) == STOCK - 40
    assert await _qty(mgr, wh["251"], items["SG"]) == STOCK - 12
    assert await _qty(mgr, wh["251"], items["TRI"]) == STOCK
    assert await _qty(mgr, wh["310"], items["ARJ"]) == STOCK
    assert await _qty(mgr, wh["402"], items["ARJ"]) == STOCK
    # ...and so does the overall total Stock Overview shows.
    assert await _total(mgr, items["ARJ"]) == total_before - 40
    # One outward ledger movement per product, tagged with the dispatch reference.
    ledger = select(ImsLedger).where(ImsLedger.reference_no == d["reference_no"])
    moves = (await db_session.execute(ledger)).scalars().all()
    assert {m.movement_type for m in moves} == {"outward"}
    assert sorted(m.quantity_delta for m in moves) == [-40, -12]
    assert all(str(m.warehouse_id) == wh["251"] and m.actor_user_id for m in moves)
    assert all("Sharma Distributors" in m.notes and "CH-1001" in m.notes for m in moves)
    after = await _counts(db_session)
    assert after["ImsLedger"] == before["ImsLedger"] + 2
    assert after["balance_sum"] == before["balance_sum"] - 52
    # Not a transfer, a shipment or a courier movement, and no adjustment record.
    for model in ("ImsTransfer", "ImsShipmentMovement", "InventoryMovement", "Shipment"):
        assert after[model] == before[model], model
    assert await db_session.scalar(adjustments) == adjustments_before


async def test_not_enough_stock_saves_nothing(db_session, make_authenticated_client):
    mgr, wh, items = await _world(db_session, make_authenticated_client)
    before = await _counts(db_session)
    body = _body(wh["251"], items, lines=[
        {"item_id": items["ARJ"], "quantity": 10},  # fine on its own...
        {"item_id": items["SG"], "quantity": STOCK + 1},  # ...but this one is short
    ])
    r = await _post(mgr, body, ("inv.pdf", PDF))
    assert r.status_code == 409, r.text
    assert "Insufficient stock" in r.json()["error"]["message"]
    assert await _counts(db_session) == before  # nothing moved, not even the first row
    assert await _qty(mgr, wh["251"], items["ARJ"]) == STOCK
    for model in (
        ImsDistributorDispatch, ImsDistributorDispatchLine, ImsDistributorDispatchInvoice
    ):
        assert await db_session.scalar(select(func.count()).select_from(model)) == 0
    # The whole remaining stock can be dispatched, but never more.
    ok = await _create(mgr, _body(wh["251"], items, lines=[
        {"item_id": items["TRI"], "quantity": STOCK}]))
    assert ok["total_quantity"] == STOCK and await _qty(mgr, wh["251"], items["TRI"]) == 0
    again = await _post(mgr, _body(wh["251"], items, lines=[
        {"item_id": items["TRI"], "quantity": 1}]))
    assert again.status_code == 409


async def test_retry_with_same_key_deducts_only_once(db_session, make_authenticated_client):
    mgr, wh, items = await _world(db_session, make_authenticated_client)
    body = _body(wh["251"], items)
    first, again = await _create(mgr, body), await _create(mgr, body)
    assert first["id"] == again["id"]
    assert await _qty(mgr, wh["251"], items["ARJ"]) == STOCK - 40


async def test_inactive_warehouse_cannot_dispatch(db_session, make_authenticated_client):
    mgr, wh, items = await _world(db_session, make_authenticated_client)
    off = await mgr.patch(f"/api/v1/ims/warehouses/{wh['310']}", json={"is_active": False})
    assert off.status_code == 200, off.text
    r = await _post(mgr, _body(wh["310"], items))
    assert r.status_code in (400, 422) and "not active" in r.json()["error"]["message"]
    assert await _qty(mgr, wh["310"], items["ARJ"]) == STOCK


async def test_transfers_and_stock_workflows_still_work_after_dispatches(
    db_session, make_authenticated_client
):
    mgr, wh, items = await _world(db_session, make_authenticated_client)
    await _create(mgr, _body(wh["251"], items))
    r = await mgr.post(
        "/api/v1/ims/transfers",
        json={
            "idempotency_key": key(),
            "source_warehouse_id": wh["251"],
            "destination_warehouse_id": wh["402"],
            "lines": [{"item_id": items["ARJ"], "quantity": 10}],
        },
    )
    assert r.status_code == 201, r.text
    assert await _qty(mgr, wh["251"], items["ARJ"]) == STOCK - 40 - 10
    assert await _qty(mgr, wh["402"], items["ARJ"]) == STOCK + 10

async def test_search_filters_and_pagination(db_session, make_authenticated_client):
    mgr, wh, items = await _world(db_session, make_authenticated_client)
    a = await _create(mgr, _body(wh["251"], items, dispatched_at="2026-12-01T10:00:00+05:30"))
    b = await _create(
        mgr,
        _body(
            wh["310"],
            items,
            dispatched_at="2026-12-03T23:30:00+05:30",  # still 3 Dec in IST
            distributor_name="Gupta Traders",
            document_no="INV-77",
            lines=[{"item_id": items["TRI"], "quantity": 7}],
        ),
    )
    c = await _create(
        mgr,
        _body(wh["310"], items, dispatched_at="2026-12-06T09:00:00+05:30",
              distributor_name="  sharma   DISTRIBUTORS "),
    )

    async def ids(**params):
        r = await mgr.get(BASE, params=params)
        assert r.status_code == 200, r.text
        return [x["id"] for x in r.json()["data"]["items"]]

    assert await ids() == [c["id"], b["id"], a["id"]]  # newest dispatch first
    assert await ids(q="gupta") == [b["id"]]  # distributor
    assert await ids(q="triphala") == [b["id"]]  # product
    assert await ids(q="tri-100") == [b["id"]]  # SKU
    assert await ids(q="INV-77") == [b["id"]]  # invoice / challan
    assert await ids(q=a["reference_no"]) == [a["id"]]  # dispatch reference
    assert await ids(warehouse_id=wh["310"]) == [c["id"], b["id"]]
    # Case- and space-insensitive.
    assert await ids(distributor="Sharma Distributors") == [c["id"], a["id"]]
    assert await ids(date_from="2026-12-03", date_to="2026-12-03") == [b["id"]]
    assert await ids(date_from="2026-12-02") == [c["id"], b["id"]]
    assert await ids(date_to="2026-12-01") == [a["id"]]
    page = (await mgr.get(BASE, params={"page": 2, "page_size": 2})).json()["data"]
    assert page["total_items"] == 3 and [x["id"] for x in page["items"]] == [a["id"]]
    backwards = await mgr.get(BASE, params={"date_from": "2026-12-05", "date_to": "2026-12-01"})
    assert backwards.status_code == 422
    names = (await mgr.get(f"{BASE}/distributors")).json()["data"]["items"]
    # One entry per distributor (latest spelling, whitespace tidied).
    assert [n["name"] for n in names] == ["Gupta Traders", "sharma DISTRIBUTORS"]


async def test_export_matches_filters(db_session, make_authenticated_client):
    mgr, wh, items = await _world(db_session, make_authenticated_client)
    await _create(mgr, _body(wh["251"], items))
    await _create(mgr, _body(wh["310"], items, distributor_name="Gupta Traders"), ("i.pdf", PDF))
    r = await mgr.get(f"{BASE}/export", params={"warehouse_id": wh["310"]})
    assert r.status_code == 200
    wb = load_workbook(BytesIO(r.content))
    history = list(wb["Distributor history"].iter_rows(min_row=5, values_only=True))
    assert len(history) == 1 and history[0][1] == "Gupta Traders" and history[0][5] == "i.pdf"
    assert "stock deducted" in wb["Distributor history"]["A2"].value
    products = list(wb["Products"].iter_rows(min_row=5, values_only=True))
    assert [p[3] for p in products] == ["ARJ-PLS-30", "AW-SG-GM-30"]


async def test_validation(db_session, make_authenticated_client):
    mgr, wh, items = await _world(db_session, make_authenticated_client)
    line = {"item_id": items["ARJ"], "quantity": 1}
    bad = [
        _body(wh["251"], items, lines=[]),
        _body(wh["251"], items, lines=[{**line, "quantity": 0}]),
        _body(wh["251"], items, lines=[{**line, "quantity": -3}]),
        _body(wh["251"], items, lines=[{**line, "item_id": str(uuid.uuid4())}]),
        _body(wh["251"], items, lines=[{"quantity": 1}]),  # no product picked
        _body(wh["251"], items, lines=[{**line, "quantity": "ten"}]),
        _body(wh["251"], items, distributor_name="   "),
        _body(str(uuid.uuid4()), items),
        _body(wh["251"], items, dispatched_at="2099-01-01T10:00:00+05:30"),
        {k: v for k, v in _body(wh["251"], items).items() if k != "dispatched_at"},
    ]
    for body in bad:
        r = await _post(mgr, body)
        assert r.status_code in (400, 422), (body, r.text)
    assert (await mgr.post(BASE, data={"payload": "not json"})).status_code in (400, 422)
    assert await db_session.scalar(select(func.count()).select_from(ImsDistributorDispatch)) == 0
    # The same idempotency key replays the record instead of saving it twice.
    body = _body(wh["251"], items)
    first, again = await _create(mgr, body), await _create(mgr, body)
    assert first["id"] == again["id"]
    assert await db_session.scalar(select(func.count()).select_from(ImsDistributorDispatch)) == 1
    lines = await db_session.scalar(select(func.count()).select_from(ImsDistributorDispatchLine))
    assert lines == 2
    assert (await mgr.get(f"{BASE}/{uuid.uuid4()}")).status_code == 404


async def test_permissions(db_session, make_authenticated_client, client):
    mgr, wh, items = await _world(db_session, make_authenticated_client)
    d = await _create(mgr, _body(wh["251"], items), ("inv.pdf", PDF))
    viewer = await make_authenticated_client(
        db_session, permission_codes=["ims.read"], email="v@x.com"
    )
    assert (await viewer.get(BASE)).status_code == 200
    assert (await viewer.get(f"{BASE}/{d['id']}")).status_code == 200
    assert (await viewer.get(f"{BASE}/{d['id']}/invoice")).status_code == 200
    assert (await _post(viewer, _body(wh["251"], items))).status_code == 403
    outsider = await make_authenticated_client(
        db_session, permission_codes=["orders.read"], email="o@x.com"
    )
    for path in (BASE, f"{BASE}/{d['id']}", f"{BASE}/{d['id']}/invoice", f"{BASE}/export",
                 f"{BASE}/distributors"):
        assert (await outsider.get(path)).status_code == 403, path
    assert (await _post(outsider, _body(wh["251"], items))).status_code == 403
    client.headers.pop("Authorization", None)
    assert (await client.get(BASE)).status_code == 401
    assert (await client.get(f"{BASE}/{d['id']}/invoice")).status_code == 401
    assert (await _post(client, _body(wh["251"], items))).status_code == 401
    assert await db_session.scalar(select(func.count()).select_from(ImsDistributorDispatch)) == 1
