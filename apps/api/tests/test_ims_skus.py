"""IMS SKU Management: registry, fetch, status, and what it controls in stock."""

from __future__ import annotations

import uuid

import pytest
from app.models.ims import ImsLedger
from app.models.ims_sku import ImsSku
from app.services import ims_catalog
from sqlalchemy import func, select, update

from tests.test_ims import _product, _seed_catalog, _setup

pytestmark = pytest.mark.asyncio

BASE = "/api/v1/ims/skus"


@pytest.fixture(autouse=True)
def _fresh_catalog():
    ims_catalog.clear_cache()
    yield
    ims_catalog.clear_cache()


async def _catalogue(db):
    await _seed_catalog(
        db,
        [
            _product(
                "1001", "Arjuna Plus", "Tablets", [("v1", "ARJ-PLS-30"), ("v2", "ARJ-PLS-60")]
            ),
            _product("1002", "Sleep Gummies", "Gummies", [("v3", "AW-SG-GM-30")]),
            _product("1003", "Old Draft", "Misc", [("v4", "DRAFT-1")], status="draft"),
        ],
    )
    ims_catalog.clear_cache()


async def _skus(mgr, **params):
    r = await mgr.get(BASE, params=params)
    assert r.status_code == 200, r.text
    return r.json()["data"]


async def _by_code(mgr, code):
    return next(r for r in (await _skus(mgr, q=code, page_size=200))["items"] if r["sku"] == code)


async def _item(mgr, product_id, variant_id):
    r = await mgr.post(
        "/api/v1/ims/items/finished", json={"product_id": product_id, "variant_id": variant_id}
    )
    assert r.status_code == 200, r.text
    return r.json()["data"]["id"]


async def test_fetch_adds_active_catalogue_skus_and_is_repeatable(
    db_session, make_authenticated_client
):
    await _catalogue(db_session)
    mgr, _ = await _setup(db_session, make_authenticated_client)
    first = (await mgr.post(f"{BASE}/sync")).json()["data"]
    assert first["created"] == 3 and first["catalogue_skus"] == 3  # the draft product is skipped
    data = await _skus(mgr, page_size=200)
    assert {r["sku"] for r in data["items"]} == {"ARJ-PLS-30", "ARJ-PLS-60", "AW-SG-GM-30"}
    assert all(
        r["source"] == "synced" and r["is_active"] and r["in_catalogue"] for r in data["items"]
    )
    again = (await mgr.post(f"{BASE}/sync")).json()["data"]
    assert (again["created"], again["updated"], again["unchanged"]) == (0, 0, 3)
    assert (await _skus(mgr))["summary"]["active"] == 3


async def test_fetch_never_changes_status_and_refreshes_only_fetched_labels(
    db_session, make_authenticated_client
):
    await _catalogue(db_session)
    mgr, _ = await _setup(db_session, make_authenticated_client)
    await mgr.post(f"{BASE}/sync")
    row = await _by_code(mgr, "AW-SG-GM-30")
    assert (
        await mgr.patch(
            f"{BASE}/{row['id']}/status", json={"is_active": False, "reason": "discontinued"}
        )
    ).status_code == 200
    from app.models.product import Product

    await db_session.execute(
        update(Product)
        .where(Product.shopify_product_id == "1002")
        .values(title="Dreamy Sleep Gummies")
    )
    await db_session.commit()
    ims_catalog.clear_cache()
    result = (await mgr.post(f"{BASE}/sync")).json()["data"]
    assert result["updated"] == 1
    after = await _by_code(mgr, "AW-SG-GM-30")
    assert after["name"] == "Dreamy Sleep Gummies"
    assert (
        after["is_active"] is False and after["status_reason"] == "discontinued"
    )  # status untouched


async def test_manual_sku_rules(db_session, make_authenticated_client):
    await _catalogue(db_session)
    mgr, _ = await _setup(db_session, make_authenticated_client)
    ok = await mgr.post(BASE, json={"sku": "NEW-SKU-1", "name": "Trial pack", "category": "Misc"})
    assert ok.status_code == 201 and ok.json()["data"]["source"] == "manual"
    for bad in ("has space", "-leading", "semi;colon", "x" * 121):
        assert (await mgr.post(BASE, json={"sku": bad, "name": "n"})).status_code in (422, 400), bad
    assert (await mgr.post(BASE, json={"sku": "NEW-SKU-1", "name": "again"})).status_code == 409
    assert (await mgr.post(BASE, json={"sku": "new-sku-1", "name": "case"})).status_code == 409
    # Already a catalogue SKU: registered as the catalogue's own, not a manual copy.
    hit = await mgr.post(BASE, json={"sku": "arj-pls-30", "name": "my own name"})
    assert hit.status_code == 201
    body = hit.json()["data"]
    assert (
        body["source"] == "synced"
        and body["matched_catalogue"] is True
        and body["sku"] == "ARJ-PLS-30"
    )


async def test_manual_sku_later_found_in_catalogue_is_linked_not_duplicated(
    db_session, make_authenticated_client
):
    mgr, _ = await _setup(db_session, make_authenticated_client)
    assert (await mgr.post(BASE, json={"sku": "LATE-1", "name": "Typed first"})).status_code == 201
    await _seed_catalog(db_session, [_product("2001", "Late Product", "Misc", [("lv", "LATE-1")])])
    ims_catalog.clear_cache()
    result = (await mgr.post(f"{BASE}/sync")).json()["data"]
    assert result["linked"] == 1 and result["created"] == 0
    rows = [r for r in (await _skus(mgr, page_size=200))["items"] if r["sku"].lower() == "late-1"]
    assert len(rows) == 1
    assert (
        rows[0]["source"] == "manual"
        and rows[0]["name"] == "Typed first"
        and rows[0]["in_catalogue"] is True
    )


async def test_status_changes_filters_and_permissions(db_session, make_authenticated_client):
    await _catalogue(db_session)
    mgr, _ = await _setup(db_session, make_authenticated_client)
    await mgr.post(f"{BASE}/sync")
    await mgr.post(BASE, json={"sku": "MAN-1", "name": "Manual one"})
    row = await _by_code(mgr, "ARJ-PLS-60")
    off = await mgr.patch(f"{BASE}/{row['id']}/status", json={"is_active": False})
    assert off.json()["data"]["changed"] is True
    assert (await mgr.patch(f"{BASE}/{row['id']}/status", json={"is_active": False})).json()[
        "data"
    ]["changed"] is False
    assert [r["sku"] for r in (await _skus(mgr, status="inactive"))["items"]] == ["ARJ-PLS-60"]
    assert [r["sku"] for r in (await _skus(mgr, source="manual"))["items"]] == ["MAN-1"]
    assert {r["sku"] for r in (await _skus(mgr, q="arj"))["items"]} == {"ARJ-PLS-30", "ARJ-PLS-60"}
    assert (await mgr.patch(f"{BASE}/{row['id']}/status", json={"is_active": True})).json()["data"][
        "is_active"
    ] is True
    assert (await _skus(mgr))["summary"] == {
        **(await _skus(mgr))["summary"],
        "active": 4,
        "inactive": 0,
    }
    assert (await mgr.get(BASE, params={"status": "bogus"})).status_code == 422
    assert (
        await mgr.patch(f"{BASE}/{uuid.uuid4()}/status", json={"is_active": True})
    ).status_code == 404
    viewer = await make_authenticated_client(
        db_session, permission_codes=["ims.read"], email="v@x.com"
    )
    assert (await viewer.get(BASE)).status_code == 200
    assert (await viewer.post(BASE, json={"sku": "X-1", "name": "n"})).status_code == 403
    assert (await viewer.post(f"{BASE}/sync")).status_code == 403
    assert (
        await viewer.patch(f"{BASE}/{row['id']}/status", json={"is_active": False})
    ).status_code == 403
    from app.models.audit_log import AuditLog

    actions = set((await db_session.execute(select(AuditLog.action))).scalars())
    assert {
        "ims.skus_synced",
        "ims.sku_created",
        "ims.sku_deactivated",
        "ims.sku_activated",
    } <= actions


async def test_inactive_sku_cannot_receive_new_stock_but_history_stays(
    db_session, make_authenticated_client
):
    await _catalogue(db_session)
    mgr, wh = await _setup(db_session, make_authenticated_client)
    item = await _item(mgr, "1001", "v1")

    def body(q):
        return {
            "idempotency_key": uuid.uuid4().hex,
            "warehouse_id": wh["251"],
            "item_id": item,
            "quantity": q,
        }

    assert (
        await mgr.post("/api/v1/ims/stock/inward", json=body(10))
    ).status_code == 201  # unregistered: allowed
    await mgr.post(f"{BASE}/sync")
    row = await _by_code(mgr, "ARJ-PLS-30")
    await mgr.patch(f"{BASE}/{row['id']}/status", json={"is_active": False})
    before = await db_session.scalar(select(func.count()).select_from(ImsLedger))
    blocked = await mgr.post("/api/v1/ims/stock/inward", json=body(5))
    assert blocked.status_code == 422 and "deactivated" in blocked.json()["error"]["message"]
    adj = await mgr.post(
        "/api/v1/ims/stock/adjustments", json={**body(2), "adjustment_type": "increase"}
    )
    assert adj.status_code == 422
    assert (
        await db_session.scalar(select(func.count()).select_from(ImsLedger)) == before
    )  # nothing written
    # Reducing existing stock and reading history still work.
    out = await mgr.post(
        "/api/v1/ims/stock/adjustments", json={**body(3), "adjustment_type": "decrease"}
    )
    assert out.status_code == 201
    assert (await mgr.get(f"/api/v1/ims/items/{item}")).status_code == 200
    await mgr.patch(f"{BASE}/{row['id']}/status", json={"is_active": True})
    assert (await mgr.post("/api/v1/ims/stock/inward", json=body(5))).status_code == 201


async def test_bulk_stock_names_the_inactive_row_and_saves_nothing(
    db_session, make_authenticated_client
):
    await _catalogue(db_session)
    mgr, wh = await _setup(db_session, make_authenticated_client)
    good, bad = await _item(mgr, "1002", "v3"), await _item(mgr, "1001", "v1")
    await mgr.post(f"{BASE}/sync")
    row = await _by_code(mgr, "ARJ-PLS-30")
    await mgr.patch(f"{BASE}/{row['id']}/status", json={"is_active": False})
    before = await db_session.scalar(select(func.count()).select_from(ImsLedger))
    r = await mgr.post(
        "/api/v1/ims/stock/inward/bulk",
        json={
            "idempotency_key": uuid.uuid4().hex,
            "lines": [
                {"warehouse_id": wh["251"], "item_id": good, "quantity": 4},
                {"warehouse_id": wh["251"], "item_id": bad, "quantity": 9},
            ],
        },
    )
    assert r.status_code == 422
    rows = r.json()["error"]["details"]["rows"]
    assert [p["row"] for p in rows] == [2] and "deactivated" in rows[0]["message"]
    assert await db_session.scalar(select(func.count()).select_from(ImsLedger)) == before


async def test_stock_list_and_picker_hide_inactive_skus(db_session, make_authenticated_client):
    await _catalogue(db_session)
    mgr, wh = await _setup(db_session, make_authenticated_client)
    item = await _item(mgr, "1002", "v3")
    await mgr.post(
        "/api/v1/ims/stock/inward",
        json={
            "idempotency_key": uuid.uuid4().hex,
            "warehouse_id": wh["251"],
            "item_id": item,
            "quantity": 8,
        },
    )
    await mgr.post(f"{BASE}/sync")
    names = lambda r: {i["sku"] for i in r.json()["data"]["items"]}  # noqa: E731
    assert "AW-SG-GM-30" in names(await mgr.get("/api/v1/ims/stock", params={"page_size": 100}))
    row = await _by_code(mgr, "AW-SG-GM-30")
    await mgr.patch(f"{BASE}/{row['id']}/status", json={"is_active": False})
    assert "AW-SG-GM-30" not in names(await mgr.get("/api/v1/ims/stock", params={"page_size": 100}))
    shown = await mgr.get("/api/v1/ims/stock", params={"page_size": 100, "include_inactive": True})
    assert "AW-SG-GM-30" in names(shown)
    picker = await mgr.get("/api/v1/ims/catalog/variants", params={"limit": 50})
    assert "AW-SG-GM-30" not in {i["sku"] for i in picker.json()["data"]["items"]}
    # The ledger entry is still there.
    assert await db_session.scalar(select(func.count()).select_from(ImsLedger)) == 1
    assert await db_session.scalar(select(func.count()).select_from(ImsSku)) == 3


async def test_before_the_migration_stock_and_reports_work_and_sku_pages_say_so(
    db_session, make_authenticated_client
):
    from app.services.ims_sku_service import inactive_keys, registry
    from sqlalchemy import text

    await _catalogue(db_session)
    mgr, wh = await _setup(db_session, make_authenticated_client)
    item = await _item(mgr, "1002", "v3")
    await db_session.execute(text("DROP TABLE ims_skus"))
    await db_session.commit()
    assert await inactive_keys(db_session) == frozenset() and await registry(db_session) == {}
    ok = await mgr.post(
        "/api/v1/ims/stock/inward",
        json={
            "idempotency_key": uuid.uuid4().hex,
            "warehouse_id": wh["251"],
            "item_id": item,
            "quantity": 3,
        },
    )
    assert ok.status_code == 201
    assert (await mgr.get("/api/v1/ims/stock", params={"page_size": 100})).status_code == 200
    page = await mgr.get(BASE)
    assert page.status_code == 503 and "migrations" in page.json()["error"]["message"]
