"""Every IMS stock display shows the ledger's book balance, per warehouse.

Covers the AW-HM-PN-60 case: a duplicate Shopify SKU that the OMS catalogue
renamed ("AW-HM-PN-60-shopify-<id>"), whose stock the product picker missed.
"""

from __future__ import annotations

import pytest
from app.models.ims import ImsBalance, ImsItem
from app.services import ims_catalog, ims_reconciliation, ims_stock_audit
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from tests.test_ims import ALL, _product, _seed_catalog, _seed_stock, key

pytestmark = pytest.mark.asyncio

IMS = "/api/v1/ims"


@pytest.fixture(autouse=True)
def _fresh_catalog():
    ims_catalog.clear_cache()
    yield
    ims_catalog.clear_cache()


async def _warehouses(mgr) -> dict[str, str]:
    wh = {}
    for code in ("245", "251", "402"):
        r = await mgr.post(f"{IMS}/warehouses", json={"code": code, "name": f"W{code}"})
        assert r.status_code == 201, r.text
        wh[code] = r.json()["data"]["id"]
    return wh


async def _record(db: AsyncSession, sku: str, variant: str, product: str, name: str) -> str:
    item = ImsItem(
        kind="finished", name=name, sku=sku, shopify_product_id=product, shopify_variant_id=variant
    )
    db.add(item)
    await db.commit()
    return str(item.id)


async def _paan(db_session, make_authenticated_client):
    """Production's shape: the active product lists the old 60-pack under a
    renamed SKU; the clean AW-HM-PN-60 is on a draft product."""
    await _seed_catalog(
        db_session,
        [
            _product(
                "800",
                "Aayush Wellness Herbal Masala",
                "Herbal Masala",
                [("801", "AW-HM-PN-60-shopify-801"), ("802", "AW-HM-PN-180")],
            ),
            _product(
                "900",
                "Aayush Wellness Herbal Masala",
                "Herbal Masala",
                [("901", "AW-HM-PN-60")],
                status="draft",
            ),
        ],
    )
    mgr = await make_authenticated_client(db_session, permission_codes=ALL, email="audit@x.com")
    wh = await _warehouses(mgr)
    old = await _record(db_session, "AW-HM-PN-60", "801", "800", "Herbal Masala — Paan / 60")
    big = await _record(db_session, "AW-HM-PN-180", "802", "800", "Herbal Masala — Paan / 180")
    await _record(db_session, "AW-HM-PN-60", "901", "900", "Herbal Masala — Paan / 60")
    await _seed_stock(mgr, wh["245"], big, 4920)
    await _seed_stock(mgr, wh["245"], old, 70)
    await _seed_stock(mgr, wh["251"], big, 4700)
    await _seed_stock(mgr, wh["251"], old, 200)
    return mgr, wh, old, big


async def _picker(mgr, wh_id=None) -> int:
    params = {"q": "paan", **({"warehouse_id": wh_id} if wh_id else {})}
    [hit] = (await mgr.get(f"{IMS}/catalog/variants", params=params)).json()["data"]["items"]
    return hit["total_stock"]


async def _overview(mgr, wh_id=None) -> dict:
    params = {"q": "paan", **({"warehouse_id": wh_id} if wh_id else {})}
    [row] = (await mgr.get(f"{IMS}/stock", params=params)).json()["data"]["items"]
    return row


async def test_picker_counts_stock_on_a_renamed_duplicate_sku_like_the_overview(
    db_session, make_authenticated_client
):
    mgr, wh, _, _ = await _paan(db_session, make_authenticated_client)

    # Warehouse 245: 4,920 on the 180-pack record + 70 on the old 60-pack = 4,990.
    assert await _picker(mgr, wh["245"]) == 4990
    assert (await _overview(mgr))["by_warehouse"][wh["245"]] == 4990
    assert await _picker(mgr, wh["251"]) == 4900
    assert (await _overview(mgr))["by_warehouse"][wh["251"]] == 4900
    # Company total = sum of the warehouses, on both screens.
    assert await _picker(mgr) == 9890 == (await _overview(mgr))["total"]


async def test_add_remove_and_transfer_availability_match_the_overview(
    db_session, make_authenticated_client
):
    mgr, wh, old, big = await _paan(db_session, make_authenticated_client)
    for record in (old, big):
        detail = (await mgr.get(f"{IMS}/items/{record}")).json()["data"]
        assert detail["available_by_warehouse"][wh["245"]] == 4990
    # The 70 really can be removed as Paan stock: the product has one quantity.
    r = await mgr.post(
        f"{IMS}/stock/adjustments",
        json={
            "idempotency_key": key(),
            "warehouse_id": wh["245"],
            "item_id": big,
            "quantity": 4990,
            "adjustment_type": "decrease",
            "reason": "test",
        },
    )
    assert r.status_code == 201, r.text
    assert await _picker(mgr, wh["245"]) == 0 == (await _overview(mgr))["by_warehouse"][wh["245"]]


async def test_transfers_move_stock_without_changing_the_company_total(
    db_session, make_authenticated_client
):
    mgr, wh, _, big = await _paan(db_session, make_authenticated_client)
    before = await _picker(mgr)
    r = await mgr.post(
        f"{IMS}/transfers",
        json={
            "idempotency_key": key(),
            "source_warehouse_id": wh["251"],
            "destination_warehouse_id": wh["402"],
            "lines": [{"item_id": big, "quantity": 300}],
        },
    )
    assert r.status_code == 201, r.text
    assert await _picker(mgr) == before == (await _overview(mgr))["total"]
    assert await _picker(mgr, wh["251"]) == 4600
    assert await _picker(mgr, wh["402"]) == 300 == (await _overview(mgr))["by_warehouse"][wh["402"]]


async def test_a_repeated_request_and_a_reversal_are_counted_once(
    db_session, make_authenticated_client
):
    mgr, wh, _, big = await _paan(db_session, make_authenticated_client)
    body = {
        "idempotency_key": key(),
        "warehouse_id": wh["402"],
        "item_id": big,
        "quantity": 50,
        "reason": "receipt",
    }
    for _ in range(2):  # the same request twice (a retry) adds stock once
        assert (await mgr.post(f"{IMS}/stock/inward", json=body)).status_code in (200, 201)
    assert await _picker(mgr, wh["402"]) == 50
    r = await mgr.post(
        f"{IMS}/stock/adjustments",
        json={
            "idempotency_key": key(),
            "warehouse_id": wh["402"],
            "item_id": big,
            "quantity": 50,
            "adjustment_type": "decrease",
            "reason": "reversal",
        },
    )
    assert r.status_code == 201, r.text
    assert await _picker(mgr, wh["402"]) == 0 == (await _overview(mgr))["by_warehouse"][wh["402"]]


async def test_overview_pages_add_up_to_the_totals_and_reports_bundle_stock(
    db_session, make_authenticated_client
):
    await _seed_catalog(
        db_session,
        [
            _product(
                str(n), f"Product {n}", "Gummies", [(f"{n}1", f"P{n}-30"), (f"{n}2", f"P{n}-60")]
            )
            for n in range(1, 8)
        ]
        + [_product("50", "Gut & Detox Bundle", "Bundle", [("501", "GTDT-BDL1")])],
    )
    mgr = await make_authenticated_client(db_session, permission_codes=ALL, email="pg@x.com")
    wh = await _warehouses(mgr)
    expected = 0
    for n in range(1, 8):
        for v, q in ((f"{n}1", n), (f"{n}2", 10 * n)):  # two pack records per product
            r = await mgr.post(
                f"{IMS}/items/finished", json={"product_id": str(n), "variant_id": v}
            )
            await _seed_stock(mgr, wh["251"], r.json()["data"]["id"], q)
            expected += q
    bundle = await _record(db_session, "GTDT-BDL1", "501", "50", "Gut & Detox Bundle")
    await _seed_stock(mgr, wh["251"], bundle, 45)

    seen, page = [], 1
    while True:
        d = (await mgr.get(f"{IMS}/stock", params={"page": page, "page_size": 3})).json()["data"]
        seen += d["items"]
        if page * 3 >= d["total_items"]:
            break
        page += 1
    rows = [r for r in seen if r["total"]]
    assert len(rows) == 7  # one row per product: pack records are not multiplied
    assert sum(r["total"] for r in rows) == expected == d["totals"]["by_warehouse"][wh["251"]]
    assert d["excluded_bundle_stock"]["by_warehouse"] == {wh["251"]: 45}
    picker = (await mgr.get(f"{IMS}/catalog/variants")).json()["data"]["items"]
    assert sum(p["total_stock"] for p in picker) == expected  # bundles are not offered


async def test_the_audit_reconciles_every_warehouse_and_finds_a_broken_balance(
    db_session, make_authenticated_client
):
    _, wh, old, big = await _paan(db_session, make_authenticated_client)
    async with ims_reconciliation.read_only(db_session):
        report = await ims_stock_audit.audit(db_session)
    assert report["ok"], report
    assert report["display_mismatch"] == []
    assert report["book_by_warehouse"] == {"245": 4990, "251": 4900, "402": 0}
    assert [d["sku"] for d in report["duplicate_skus"]] == ["AW-HM-PN-60"]
    assert [r["catalogue_sku"] for r in report["renamed_catalogue_skus"]] == [
        "AW-HM-PN-60-shopify-801"
    ]

    # A balance that no longer equals its ledger is reported, never repaired.
    await db_session.execute(
        update(ImsBalance).where(ImsBalance.item_id == big).values(quantity=4921)
    )
    await db_session.commit()
    async with ims_reconciliation.read_only(db_session):
        report = await ims_stock_audit.audit(db_session)
    assert not report["ok"]
    assert report["ledger_issues"] >= 1
    assert any(w["warehouse"] in ("245", "251") and not w["ok"] for w in report["ledger"])
