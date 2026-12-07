"""A product added by hand (SKU codes the OMS catalogue does not have) is one
product that can be picked, stocked and seen in the Stock Overview."""

from __future__ import annotations

import pytest
from app.services import ims_catalog

from tests.test_ims import _seed_stock, _setup

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _fresh_catalog():
    ims_catalog.clear_cache()
    yield
    ims_catalog.clear_cache()


async def test_an_added_product_can_be_stocked(db_session, make_authenticated_client):
    mgr, wh = await _setup(db_session, make_authenticated_client)
    # Fill the cache first: a new product must still show at once.
    await mgr.get("/api/v1/ims/catalog/variants")
    for sku in ("NEW-OIL-100", "NEW-OIL-200"):
        r = await mgr.post("/api/v1/ims/skus", json={"sku": sku, "name": "Hair Oil"})
        assert r.status_code in (200, 201), r.text

    picker = (await mgr.get("/api/v1/ims/catalog/variants?q=NEW-OIL-200")).json()["data"]
    assert [c["label"] for c in picker["items"]] == ["Hair Oil"]
    choice = picker["items"][0]
    r = await mgr.post(
        "/api/v1/ims/items/finished",
        json={"product_id": choice["product_id"], "variant_id": choice["variant_id"]},
    )
    assert r.status_code in (200, 201), r.text
    await _seed_stock(mgr, wh["251"], r.json()["data"]["id"], 40)

    rows = (await mgr.get("/api/v1/ims/stock?page_size=200")).json()["data"]["items"]
    assert [(x["name"], x["total"]) for x in rows if x["name"] == "Hair Oil"] == [("Hair Oil", 40)]

    # Fetching the catalogue leaves the added product as it is.
    await mgr.post("/api/v1/ims/skus/sync")
    after = (await mgr.get("/api/v1/ims/catalog/variants?q=Hair")).json()["data"]["items"]
    assert [(c["label"], c["total_stock"]) for c in after] == [("Hair Oil", 40)]


async def test_a_name_that_would_be_hidden_is_refused(db_session, make_authenticated_client):
    mgr, _ = await _setup(db_session, make_authenticated_client)
    r = await mgr.post("/api/v1/ims/skus", json={"sku": "X-1", "name": "Winter Combo"})
    assert r.status_code in (400, 422), r.text
