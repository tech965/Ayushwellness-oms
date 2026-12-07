"""Exact numerical reconciliation on production-shaped data, and the counting
rules behind it. Synthetic data only."""

from __future__ import annotations

from decimal import Decimal

import pytest
from app.db.session import get_db
from app.main import app
from app.models.enums import PaymentStatus
from app.models.payment import Payment, PaymentTransaction
from app.models.refund import Refund
from sqlalchemy import select

from tests.prepaid_dashboard_fixtures import (
    EXPECTED,
    EXPECTED_CASHFREE,
    _line,
    _order,
    seed_production_shaped,
)
from tests.telecalling_test_utils import bearer_client
from tests.test_prepaid_remittance_reconciliation import BASE, D, _dp, _records, _summary, _user

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _clear_override():
    yield
    app.dependency_overrides.clear()


@pytest.fixture
async def api(db_session):
    user = await _user(db_session, "shapes@example.com")
    async with bearer_client(app, get_db, db_session, user.id) as client:
        yield client


def _figures(summary):
    k = summary["kpis"]
    out = {key: D(k[key]["amount"]) for key in EXPECTED if key in k}
    out["expected_net"] = D(summary["denominators"]["expected_net"])
    out["unsettled_unknown"] = D(k["unsettled"]["unknown_amount"])
    out["upcoming"] = D(k["upcoming_settlement"]["amount"])
    return out


def _want(expected):
    return {key: D(value) for key, value in expected.items()}


async def _drill(client, kpi, **extra):
    r = await client.get(
        f"{BASE}/prepaid/records", params={**_dp(), "kpi": kpi, "page_size": 200, **extra}
    )
    assert r.status_code == 200, r.text
    return sum((D(row["contribution"]) for row in r.json()["data"]), D("0"))


async def test_exact_figures_for_all_gateways(db_session, api):
    await seed_production_shaped(db_session)
    assert _figures(await _summary(api)) == _want(EXPECTED)


async def test_cashfree_filter_includes_shopify_payments_with_cashfree_ids(db_session, api):
    await seed_production_shaped(db_session)
    summary = await _summary(api, gateway="Cashfree")
    assert _figures(summary) == _want(EXPECTED_CASHFREE)
    rows, total = await _records(api, gateway="Cashfree")
    assert total == 7 and {r["gateway"] for r in rows} == {"Cashfree"}
    assert all(r["cashfree_payment_id"] for r in rows)
    assert {g["gateway"] for g in (await _summary(api))["gateways"]} == {"Cashfree", "Razorpay"}


async def test_every_card_equals_the_sum_of_its_records(db_session, api):
    await seed_production_shaped(db_session)
    summary = await _summary(api)
    for drill, expected in (
        ("gross", "gross_collection"),
        ("reported_settlement", "reported_settlement"),
        ("pending", "pending"),
        ("charges", "gateway_charges"),
        ("gst", "gst"),
        ("refunds", "refunds"),
        ("expected_net", "expected_net"),
        ("bank_settlement", "bank_settlement"),
        ("awaiting_bank", "awaiting_bank"),
        ("unsettled", "unsettled"),
        ("unsettled_unknown", "unsettled_unknown"),
    ):
        assert await _drill(api, drill) == D(EXPECTED[expected]), drill
    # Identities between the figures.
    k = summary["kpis"]
    assert D(k["bank_settlement"]["amount"]) + D(k["awaiting_bank"]["amount"]) == D(
        k["reported_settlement"]["amount"]
    )
    formula = summary["denominators"]["formula"]
    assert D(formula["gross"]) - D(formula["charges"]) - D(formula["gst"]) - D(
        formula["refunds"]
    ) == D(summary["denominators"]["expected_net"])


async def test_settlement_table_follows_the_gateway_filter(db_session, api):
    await seed_production_shaped(db_session)
    get = lambda gw: api.get(  # noqa: E731
        f"{BASE}/prepaid/settlement-lots", params={**_dp(), "gateway": gw}
    )
    lots = (await get("Cashfree")).json()["data"]
    assert {r["settlement_id"] for r in lots} == {"S1", "S2", "S3"}
    assert (await get("Razorpay")).json()["data"] == []


async def test_uploaded_copy_is_not_counted_in_the_order_detail(db_session, api):
    seeded = await seed_production_shaped(db_session)
    r = await api.get(f"{BASE}/prepaid/orders/{seeded['p7'].id}/detail")
    assert r.status_code == 200, r.text
    lines = r.json()["data"]["lines"]
    assert sorted((x["source"], x["counted"]) for x in lines) == [
        ("api", True),
        ("upload", False),
    ]


# --- duplicate counting ------------------------------------------------------


async def test_a_cashfree_payment_row_for_a_mapped_id_is_not_collected_twice(db_session, api):
    order = await _order(db_session, "#D1", "1000.00", days=3, cf_id="800001")
    db_session.add(
        Payment(
            order_id=order.id,
            payment_type=order.payment_type,
            status=PaymentStatus.PAID,
            amount=Decimal("1000.00"),
            provider="cashfree",
            source_system="cashfree",
            external_id="D1",
            external_transaction_id="800001",
        )
    )
    await db_session.commit()
    summary = await _summary(api)
    assert D(summary["kpis"]["gross_collection"]["amount"]) == D("1000.00")


@pytest.mark.parametrize("upload_txn", ["800002", None])
async def test_upload_restating_an_api_line_differently_counts_once(db_session, api, upload_txn):
    order = await _order(db_session, "#D2", "1000.00", days=3, cf_id="800002", refund="100.00")
    api_line = {"lot": "S9", "utr": "UTR-9", "days": 3, "order": order}
    _line(db_session, "800002", gross="1000.00", fee="20.00", gst="3.60", net="976.40", **api_line)
    _line(
        db_session,
        "800002",
        gross=None,
        fee="0",
        gst="0",
        net="-100.00",
        refund="100.00",
        event="REFUND",
        **api_line,
    )
    # The uploaded report nets the refund into one row.
    _line(
        db_session,
        upload_txn,
        gross="1000.00",
        fee="20.00",
        gst="3.60",
        net="876.40",
        source="upload",
        lot=None,
        utr="UTR-9",
        days=3,
        order=order,
        refund="100.00",
    )
    await db_session.commit()
    k = (await _summary(api))["kpis"]
    assert D(k["reported_settlement"]["amount"]) == D("876.40")
    assert D(k["gateway_charges"]["amount"]) == D("20.00")
    assert D(k["gst"]["amount"]) == D("3.60")


async def test_one_unsettled_payment_on_a_partly_settled_order_is_not_lost(db_session, api):
    order = await _order(db_session, "#D3", "1000.00", days=3, cf_id="800003", cf_amount="600.00")
    payment = (
        await db_session.execute(select(Payment).where(Payment.order_id == order.id))
    ).scalar_one()
    db_session.add(
        PaymentTransaction(
            payment_id=payment.id,
            gateway="cashfree",
            gateway_transaction_id="800004",
            status=PaymentStatus.PAID,
            amount=Decimal("400.00"),
        )
    )
    _line(
        db_session,
        "800003",
        gross="600.00",
        fee="0",
        gst="0",
        net="600.00",
        days=3,
        lot="S9",
        utr="U9",
        order=order,
    )
    await db_session.commit()
    assert D((await _summary(api))["kpis"]["unsettled"]["amount"]) == D("400.00")


async def test_an_old_uploaded_report_does_not_extend_the_synced_history(db_session, api):
    await seed_production_shaped(db_session)
    _line(
        db_session,
        "800005",
        gross="10.00",
        fee="0",
        gst="0",
        net="10.00",
        days=55,
        source="upload",
        lot=None,
        utr="OLD",
    )
    await db_session.commit()
    unsettled = (await _summary(api))["kpis"]["unsettled"]
    assert D(unsettled["unknown_amount"]) == D("700.00")
    assert D(unsettled["amount"]) == D("2000.00")


async def test_formula_holds_with_a_refund_on_an_unpaid_order(db_session, api):
    order = await _order(db_session, "#D4", "1000.00", days=3)
    payment = (
        await db_session.execute(select(Payment).where(Payment.order_id == order.id))
    ).scalar_one()
    payment.status = PaymentStatus.PENDING
    db_session.add(
        Refund(
            order_id=order.id, amount=Decimal("50.00"), status="completed", source_system="shopify"
        )
    )
    await db_session.commit()
    d = (await _summary(api))["denominators"]
    f = d["formula"]
    assert D(f["gross"]) - D(f["charges"]) - D(f["gst"]) - D(f["refunds"]) == D(d["expected_net"])
