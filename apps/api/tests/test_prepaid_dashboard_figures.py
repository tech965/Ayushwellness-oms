"""Prepaid dashboard figures: unsettled, upcoming, awaiting bank, bank
confirmed, COD advances, duplicates and date ranges. Synthetic data only."""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from app.db.session import get_db
from app.main import app
from app.models.cashfree_settlement import CashfreeSettlement
from app.models.enums import PaymentStatus, PaymentType
from app.models.payment import Payment, PaymentTransaction
from app.models.remittance_reconciliation import GatewaySettlementLine
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from tests.telecalling_test_utils import bearer_client
from tests.test_prepaid_remittance_reconciliation import (
    BANK,
    BASE,
    NOW,
    D,
    _csv,
    _dp,
    _order,
    _records,
    _settlement_csv,
    _summary,
    _upload,
    _user,
)

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _clear_override():
    yield
    app.dependency_overrides.clear()


@pytest.fixture
async def api(db_session):
    user = await _user(db_session, "dashboard@example.com")
    async with bearer_client(app, get_db, db_session, user.id) as client:
        yield client


async def _cf_order(db, number, cf_id, *, amount="1000.00", paid=None, days_ago=5, **kw):
    """A Shopify-paid order carrying its Cashfree id, as the sync records it."""
    order = await _order(
        db,
        number,
        txn="shopify-" + number,
        provider="shopify",
        amount=amount,
        days_ago=days_ago,
        **kw,
    )
    payment = (await db.execute(select(Payment).where(Payment.order_id == order.id))).scalar_one()
    db.add(
        PaymentTransaction(
            payment_id=payment.id,
            gateway="cashfree",
            gateway_transaction_id=cf_id,
            status=PaymentStatus.PAID,
            amount=Decimal(paid or amount),
        )
    )
    await db.commit()
    return order


async def _line(
    db,
    cf_id,
    *,
    net="976.40",
    gross="1000.00",
    fee="20.00",
    gst="3.60",
    utr="U1",
    status="success",
    order=None,
    days_ago=10,
    source="api",
    lot="L1",
    event="PAYMENT",
    key=None,
):
    line = GatewaySettlementLine(
        gateway="Cashfree",
        source=source,
        event_type=event,
        gateway_transaction_id=cf_id,
        settlement_reference=utr,
        cf_settlement_id=lot,
        gross_amount=Decimal(gross),
        gateway_charges=Decimal(fee),
        gst_amount=Decimal(gst),
        net_amount=Decimal(net),
        line_status=status,
        transaction_date=NOW - timedelta(days=days_ago),
        settlement_date=NOW - timedelta(days=2),
        matched_order_id=order.id if order else None,
        dedupe_key=key or str(uuid.uuid4()),
    )
    db.add(line)
    await db.commit()
    return line


async def _history(db):
    """Synced settlement history starting 10 days ago."""
    order = await _cf_order(db, "H1", "900")
    await _line(db, "900", order=order, days_ago=10)
    return order


def _kpi(summary, key, field="amount"):
    return D(summary["kpis"][key][field])


async def _drill_total(client, kpi):
    r = await client.get(f"{BASE}/prepaid/records", params={**_dp(), "kpi": kpi, "page_size": 200})
    assert r.status_code == 200, r.text
    rows = r.json()["data"]
    return sum((D(row["contribution"]) for row in rows), D("0")), len(rows)


# --- unsettled ---------------------------------------------------------------


async def test_unsettled_is_cashfree_money_in_no_completed_settlement(db_session, api):
    await _history(db_session)
    await _cf_order(db_session, "U-OPEN", "901")
    await _cf_order(db_session, "U-REFUND", "902", refund="400.00")
    await _cf_order(db_session, "U-FULLREF", "903", refund="1000.00")
    pending = await _cf_order(db_session, "U-PENDING", "904")
    await _line(db_session, "904", order=pending, status="pending", utr=None)
    await _cf_order(db_session, "U-STRAY", "905")
    await _line(db_session, "905")  # settled but not yet matched: not "unsettled"
    await _order(db_session, "U-OTHER", txn="R1", provider="razorpay")  # not Cashfree
    summary = await _summary(api)
    # 1000 + (1000-400) + 1000 pending line
    assert _kpi(summary, "unsettled") == D("2600.00")
    assert summary["kpis"]["unsettled"]["count"] == 3
    assert summary["kpis"]["unsettled"]["available"] is True
    assert await _drill_total(api, "unsettled") == (D("2600.00"), 3)


async def test_captures_before_synced_history_are_unknown_not_unsettled(db_session, api):
    await _history(db_session)
    await _cf_order(db_session, "OLD", "906", days_ago=40)
    await _cf_order(db_session, "NEW", "907", days_ago=3)
    unsettled = (await _summary(api))["kpis"]["unsettled"]
    assert D(unsettled["amount"]) == D("1000.00")
    assert (D(unsettled["unknown_amount"]), unsettled["unknown_count"]) == (D("1000.00"), 1)


async def test_unsettled_is_unavailable_without_any_synced_settlement(db_session, api):
    await _cf_order(db_session, "NOSYNC", "908")
    unsettled = (await _summary(api))["kpis"]["unsettled"]
    assert unsettled["available"] is False and unsettled["coverage_from"] is None
    assert D(unsettled["amount"]) == D("0")
    assert D(unsettled["unknown_amount"]) == D("1000.00")


async def test_cashfree_payment_and_its_transaction_count_once(db_session, api):
    await _history(db_session)
    order = await _order(db_session, "ONCE", txn="909")  # provider cashfree
    payment = (
        await db_session.execute(select(Payment).where(Payment.order_id == order.id))
    ).scalar_one()
    db_session.add(
        PaymentTransaction(
            payment_id=payment.id,
            gateway="cashfree",
            gateway_transaction_id="909",
            status=PaymentStatus.PAID,
            amount=Decimal("1000.00"),
        )
    )
    await db_session.commit()
    assert _kpi(await _summary(api), "unsettled") == D("1000.00")


# --- upcoming ----------------------------------------------------------------


async def test_upcoming_is_unavailable_when_no_pending_settlement(db_session, api):
    db_session.add(
        CashfreeSettlement(
            cf_settlement_id="DONE", status="SUCCESS", amount_settled=Decimal("500.00")
        )
    )
    await db_session.commit()
    upcoming = (await _summary(api))["kpis"]["upcoming_settlement"]
    assert upcoming["available"] is False and upcoming["amount"] is None
    assert upcoming["expected_at"] is None and upcoming["count"] == 0


async def test_upcoming_uses_the_earliest_pending_lot_and_never_estimates(db_session, api):
    db_session.add_all(
        [
            CashfreeSettlement(
                cf_settlement_id="LATER",
                status="PENDING",
                amount_settled=Decimal("50.00"),
                settlement_initiated_on=NOW - timedelta(hours=1),
            ),
            CashfreeSettlement(
                cf_settlement_id="NEXT",
                status="PENDING_WITH_BANK",
                amount_settled=Decimal("700.00"),
                settlement_initiated_on=NOW - timedelta(days=1),
            ),
        ]
    )
    await db_session.commit()
    upcoming = (await _summary(api))["kpis"]["upcoming_settlement"]
    assert (upcoming["settlement_id"], D(upcoming["amount"])) == ("NEXT", D("700.00"))
    assert upcoming["expected_at"] is None  # no source for it
    other = (await _summary(api, gateway="Razorpay"))["kpis"]["upcoming_settlement"]
    assert other["available"] is False


async def test_upcoming_without_a_net_figure_is_not_available(db_session, api):
    db_session.add(
        CashfreeSettlement(
            cf_settlement_id="GROSSONLY", status="PENDING", payment_amount=Decimal("999.00")
        )
    )
    await db_session.commit()
    upcoming = (await _summary(api))["kpis"]["upcoming_settlement"]
    assert upcoming["available"] is False and upcoming["amount"] is None


# --- awaiting bank / bank confirmed, charges, refunds --------------------------


async def _uploaded(db_session, api, *, bank=True):
    await _order(db_session, "P1", txn="T1")
    await _order(db_session, "P2", txn="T2")
    await _order(db_session, "P8", txn="T8", refund="400.00")
    csv = _settlement_csv(
        "T1,,1000,20,3.60,0,976.40,U1,22-11-2026,SUCCESS",
        "T2,,1000,20,3.60,0,976.40,U2,22-11-2026,SUCCESS",
        "T8,,1000,20,3.60,400,576.40,U5,23-11-2026,SUCCESS",
    )
    r = await _upload(api, "prepaid/uploads", "s.csv", csv, gateway="Cashfree")
    assert r.status_code == 201, r.text
    if bank:
        r = await _upload(api, "bank-statements", "b.csv", BANK, source_name="HDFC")
        assert r.status_code == 201, r.text
    return csv


async def test_gateway_success_is_not_bank_confirmation(db_session, api):
    await _uploaded(db_session, api, bank=False)
    summary = await _summary(api)
    assert _kpi(summary, "bank_settlement") == D("0")
    assert _kpi(summary, "awaiting_bank") == _kpi(summary, "reported_settlement") == D("2529.20")


async def test_awaiting_and_confirmed_split_the_reported_settlement(db_session, api):
    await _uploaded(db_session, api)
    summary = await _summary(api)
    assert _kpi(summary, "bank_settlement") == D("976.40")
    assert _kpi(summary, "awaiting_bank") == D("1552.80")
    assert _kpi(summary, "bank_settlement") + _kpi(summary, "awaiting_bank") == _kpi(
        summary, "reported_settlement"
    )
    assert await _drill_total(api, "awaiting_bank") == (D("1552.80"), 2)


async def test_charges_gst_and_refunds_are_deducted_exactly_once(db_session, api):
    await _uploaded(db_session, api)
    summary = await _summary(api)
    gross = _kpi(summary, "gross_collection")
    charges, gst = _kpi(summary, "gateway_charges"), _kpi(summary, "gst")
    refunds = _kpi(summary, "refunds")
    assert (gross, charges, gst, refunds) == (D("3000.00"), D("60.00"), D("10.80"), D("400.00"))
    assert _kpi(summary, "expected_net") == gross - charges - gst - refunds
    # The reported amount is already net: nothing is deducted from it again.
    assert _kpi(summary, "reported_settlement") == D("2529.20") == _kpi(summary, "expected_net")
    rows, _ = await _records(api)
    for key, kpi in (
        ("gateway_charges", "gateway_charges"),
        ("gst_amount", "gst"),
        ("refund_amount", "refunds"),
        ("actual_settlement", "reported_settlement"),
    ):
        assert sum((D(r[key]) for r in rows), D("0")) == _kpi(summary, kpi)


# --- duplicates ----------------------------------------------------------------


async def test_reuploading_a_report_does_not_double_count(db_session, api):
    csv = await _uploaded(db_session, api, bank=False)
    r = await _upload(api, "prepaid/uploads", "again.csv", csv + b"\n", gateway="Cashfree")
    assert r.status_code in (200, 201), r.text
    assert _kpi(await _summary(api), "reported_settlement") == D("2529.20")


async def test_uploaded_copy_of_an_api_line_counts_once(db_session, api):
    order = await _cf_order(db_session, "DUP", "910")
    await _line(db_session, "910", order=order, utr="UTR-D")
    copy = await _line(
        db_session, "910", order=order, utr=" utr-d ", source="upload", event=None, lot=None
    )
    await _upload(
        api,
        "bank-statements",
        "b.csv",
        _csv("Credit Date,Narration,Credit Amount,Reference", "24-11-2026,CF,976.40,UTR-D"),
        source_name="HDFC",
    )
    await api.post(f"{BASE}/prepaid/rematch")
    summary = await _summary(api)
    assert _kpi(summary, "reported_settlement") == D("976.40")
    assert _kpi(summary, "gateway_charges") == D("20.00")
    assert _kpi(summary, "bank_settlement") == D("976.40")  # one credit covers it fully
    assert _kpi(summary, "awaiting_bank") == D("0")
    assert await db_session.get(GatewaySettlementLine, copy.id) is not None  # kept


async def test_same_api_event_cannot_be_stored_twice(db_session):
    await _line(db_session, "911", key="event-1")
    with pytest.raises(IntegrityError):
        await _line(db_session, "911", key="event-1")
    await db_session.rollback()


# --- part-paid COD orders ------------------------------------------------------


async def test_cod_advance_stays_out_of_prepaid_figures(db_session, api):
    await _history(db_session)
    before = await _summary(api)
    await _cf_order(
        db_session, "COD-ADV", "912", amount="649.00", paid="119.80", payment_type=PaymentType.COD
    )
    await _line(db_session, "912", net="119.45", gross="119.80", fee="0.30", gst="0.05")
    after = await _summary(api)
    for key in (
        "gross_collection",
        "reported_settlement",
        "gateway_charges",
        "gst",
        "unsettled",
        "awaiting_bank",
        "bank_settlement",
        "expected_net",
    ):
        assert after["kpis"][key]["amount"] == before["kpis"][key]["amount"], key
    assert (_kpi(after, "cod_advances"), after["kpis"]["cod_advances"]["count"]) == (
        D("119.45"),
        1,
    )
    assert after["kpis"]["unmatched"]["count"] == before["kpis"]["unmatched"]["count"] + 1


# --- date range ---------------------------------------------------------------


async def test_every_order_figure_uses_the_same_date_range(db_session, api):
    await _history(db_session)
    await _cf_order(db_session, "IN", "913", days_ago=4)
    base = await _summary(api)
    outside = await _cf_order(db_session, "OUT", "914", days_ago=90, refund="100.00")
    await _line(db_session, "914", order=outside, days_ago=9)
    after = await _summary(api)
    for key in (
        "gross_collection",
        "reported_settlement",
        "pending",
        "gateway_charges",
        "gst",
        "refunds",
        "expected_net",
        "unsettled",
        "awaiting_bank",
        "bank_settlement",
    ):
        assert after["kpis"][key]["amount"] == base["kpis"][key]["amount"], key


# --- settlement table -----------------------------------------------------------


async def test_settlement_table_has_dates_period_and_bank_state(db_session, api):
    db_session.add(
        CashfreeSettlement(
            cf_settlement_id="L1",
            status="SUCCESS",
            settlement_utr="U1",
            amount_settled=Decimal("976.40"),
            settlement_initiated_on=NOW - timedelta(days=3),
            settlement_processed_on=NOW - timedelta(days=2),
        )
    )
    await db_session.commit()
    await _line(db_session, "915", days_ago=8)
    await _line(db_session, "916", days_ago=6)
    r = await api.get(f"{BASE}/prepaid/settlement-lots", params=_dp())
    assert r.status_code == 200, r.text
    (row,) = r.json()["data"]
    assert row["initiated_on"] and row["period_from"] < row["period_to"]
    assert (row["payment_lines"], row["utr"], row["bank_state"]) == (2, "U1", "unlinked")
