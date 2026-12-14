"""Bundles and kits are not IMS products: they are left out of the stock
overview, the add-stock picker, the dashboard and Inventory History, and what
remains agrees: overview totals = history closing = what was added minus reduced.

Bundle rows are created straight in the database, as they already exist in real
data (the catalogue itself no longer lists bundles, so they cannot be created
through it)."""

from __future__ import annotations

import json
import uuid

import pytest
from app.models.ims import ImsItem
from app.services import ims_catalog

from tests.test_ims import _product, _seed_catalog, _seed_stock, _setup, key

pytestmark = pytest.mark.asyncio

NORMAL = ("AW-SG-GM-30", "Sleep Gummies")
BUNDLES = [
    ("GTDT-BDL1", "Gut & Detox Bundle", "Kits & Combos"),
    ("SHJT-VJR-1", "Mardshakti Kit", "Kits & Combos"),
    ("AW-HM-PN-21", "Aayush Wellness Herbal Masala Bulk Order", "Herbal Masala"),
    (None, "Mind & Lifestyle Balance Bundle", "Nutraceutical Products"),
]


@pytest.fixture(autouse=True)
def _fresh_catalog():
    ims_catalog.clear_cache()
    yield
    ims_catalog.clear_cache()


def test_the_bundle_rule():
    for name, sku, category in [
        ("Gut & Detox Bundle", "GTDT-BDL1", None),
        ("Mardshakti Kit", "SHJT-VJR-1", None),
        ("Mind & Lifestyle Balance Bundle", None, None),
        ("Anything", None, "Kits & Combos"),
        ("Wellness Combo Pack", "X", None),
        ("Renamed", "gtdt-bdl1", None),
        ("Aayush Wellness Herbal Masala Bulk Order", "AW-HM-PN-21", None),
        ("Aayush Wellness Herbal Masala", None, None),
    ]:
        assert ims_catalog.is_bundle(name, sku, category), name
    for name, sku in [
        ("Sleep Gummies", "AW-SG-GM-30"),
        ("Aayush Wellness Herbal Masala - Paan Flavour", "AW-HM-PN-60"),
    ]:
        assert not ims_catalog.is_bundle(name, sku), name


async def test_bundles_are_hidden_everywhere_and_numbers_agree(
    db_session, make_authenticated_client
):
    await _seed_catalog(db_session, [_product("1", NORMAL[1], "Gummies", [("11", NORMAL[0])])])
    mgr, wh = await _setup(db_session, make_authenticated_client)

    r = await mgr.post("/api/v1/ims/items/finished", json={"product_id": "1", "variant_id": "11"})
    assert r.status_code in (200, 201), r.text
    normal_id = r.json()["data"]["id"]

    bundle_ids = []
    for n, (sku, name, category) in enumerate(BUNDLES):
        item = ImsItem(
            id=uuid.uuid4(),
            kind="finished",
            name=name,
            sku=sku,
            category=category,
            shopify_product_id=f"b{n}",
            shopify_variant_id=f"bv{n}",
            is_active=True,
        )
        db_session.add(item)
        bundle_ids.append(str(item.id))
    await db_session.commit()

    for item_id in [normal_id, *bundle_ids]:
        await _seed_stock(mgr, wh["251"], item_id, 50)
    r = await mgr.post(
        "/api/v1/ims/stock/adjustments",
        json={
            "idempotency_key": key(),
            "warehouse_id": wh["251"],
            "item_id": normal_id,
            "quantity": 20,
            "adjustment_type": "decrease",
            "reason": "count",
        },
    )
    assert r.status_code == 201, r.text

    def mentions_bundle(text: str) -> bool:
        low = text.lower()
        return "bundle" in low or "mardshakti" in low or "bulk order" in low

    overview = (await mgr.get("/api/v1/ims/stock?page_size=200")).json()["data"]
    totals = {row["name"]: row["total"] for row in overview["items"]}
    assert totals["Sleep Gummies (30)"] == 30
    assert not [n for n in totals if mentions_bundle(n)], totals

    picker = (await mgr.get("/api/v1/ims/catalog/variants")).json()["data"]["items"]
    assert not [c for c in picker if mentions_bundle(c["label"])]

    history = (await mgr.get("/api/v1/ims/ledger?page_size=100")).json()["data"]["items"]
    assert {h["item"]["name"] for h in history} == {"Sleep Gummies (30)"}
    assert sorted((h["movement_type"], h["quantity_delta"]) for h in history) == [
        ("adjustment_out", -20),
        ("inward", 50),
    ]

    summary = (await mgr.get("/api/v1/ims/ledger/item-summary")).json()["data"]["items"]
    assert [(r["item"]["name"], r["inward"], r["outward"], r["closing"]) for r in summary] == [
        ("Sleep Gummies (30)", 50, 20, 30)
    ]
    assert not mentions_bundle(json.dumps((await mgr.get("/api/v1/ims/ledger/summary")).json()))

    dashboard = (await mgr.get("/api/v1/ims/dashboard")).json()["data"]
    for k, v in dashboard.items():
        assert not mentions_bundle(json.dumps(v)), (k, json.dumps(v)[:300])
