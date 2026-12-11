"""The warehouse 402 DEMO: expected movements, and that it stays a demo."""

from __future__ import annotations

import pytest
from app.core.config import settings
from app.models.ims import ImsLedger
from scripts.demo_warehouse402 import DEMO_SETTINGS, run
from sqlalchemy import func, select

pytestmark = pytest.mark.asyncio


async def test_demo_movements_reconcile_and_stay_isolated(db_session):
    before = {name: getattr(settings, name) for name in DEMO_SETTINGS}
    result = await run()

    stock = [(s["masala"], s["gummy"]) for s in result["steps"]]
    assert stock[0] == stock[1] == (100, 50)  # confirming contents moves nothing
    assert stock[2] == (98, 47)  # one 120-pack = 2 Outer; 3 Jar
    assert stock[3:8] == [(96, 47)] * 5  # second order, duplicates, sweep, delivered, RTO scans
    # RTO Delivered credits the deducted units back, once, with no staff step.
    assert stock[8:13] == [(98, 50)] * 5  # refused again and the held cases
    # E: one Shopify fulfilment lists two AWBs, so the order's contents are not
    # this parcel's: held, nothing deducted (never the whole order against one AWB).
    assert stock[13] == (98, 50)
    assert stock[14] == (98, 50)  # deactivated SKU held
    assert stock[15] == (98, 49)  # reactivated: deducted once
    assert stock[16:18] == [(98, 46), (98, 44)]  # split order: each parcel its own quantity
    assert stock[18] == (96, 44)  # partial fulfilment: 2 of 6
    # I: its own order has the one AWB, so it deducts 1 Jar. J: no fulfilment
    # lists its AWB, so its contents are unconfirmed and it is held.
    assert stock[19:21] == [(96, 43), (96, 43)]
    assert stock[21] == (96, 46)  # G first parcel RTO Delivered: its own 3 Jar come back
    assert stock[22] == (96, 46)  # a staff receipt after that is refused

    by_step = {s["step"].split(":")[0]: s for s in result["steps"]}
    assert by_step["Scheduled sweep run twice"]["failures"] == 0
    assert by_step["E"]["held"] == "shared_fulfilment"
    assert by_step["F"]["state"] == "sku_deactivated"
    assert by_step["D has a SKU with no approved conversion"]["state"] == "sku_not_approved"
    assert by_step["I"]["held"] == "awb_on_several_orders"
    assert by_step["J"]["held"] == "awb_not_in_shopify"

    moves = [(r["order"], r["sku"], r["change"]) for r in result["ledger"] if r["order"]]
    assert sorted(moves) == sorted(
        [
            ("#DEMO-A", "DEMO-GUMMY-30", -3),
            ("#DEMO-A", "DEMO-MASALA-60", -2),
            ("#DEMO-B", "DEMO-MASALA-60", -2),
            ("#DEMO-A", "DEMO-GUMMY-30", 3),
            ("#DEMO-A", "DEMO-MASALA-60", 2),
            ("#DEMO-G", "DEMO-GUMMY-30", 3),
            ("#DEMO-F", "DEMO-GUMMY-30", -1),
            ("#DEMO-G", "DEMO-GUMMY-30", -3),
            ("#DEMO-G", "DEMO-GUMMY-30", -2),
            ("#DEMO-H", "DEMO-MASALA-60", -2),
            ("#DEMO-I", "DEMO-GUMMY-30", -1),
        ]
    )
    # Every courier movement carries warehouse, order, AWB, event and its time.
    for r in result["ledger"]:
        if r["order"]:
            assert r["warehouse"] == "402" and r["awb"].startswith("DEMO-AWB-")
            assert r["event"] and r["courier_event_at"] and r["occurred_at"] and r["reference"]
    assert all(r["sku"].startswith("DEMO-") and "[DEMO]" in r["product"] for r in result["ledger"])
    assert all(total == balance for total, balance in result["reconciled"].values())

    # Isolation: nothing reached the application's database, and settings are restored.
    assert await db_session.scalar(select(func.count()).select_from(ImsLedger)) == 0
    assert {name: getattr(settings, name) for name in DEMO_SETTINGS} == before
    assert settings.IMS_SHIPMENT_STOCK_ENABLED is False
