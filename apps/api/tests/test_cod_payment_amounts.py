"""Payment Initiated / Success / Pending amounts on the COD dashboard.

    Initiated = processed Shiprocket CRF remittance NOT yet bank-confirmed
    Success   = bank-confirmed money allocated to CRF lines
    Pending   = expected - Initiated - Success (never below zero)

Shared scenario, seven delivered COD orders of 1,000 each:

    A1  one partial processed payout of 400, no bank
    A2  two processed payouts (400 + 600) on one AWB, no bank
    A3  processed 1,000, bank credit 1,000 linked in full
    A4  processed 1,000, bank credit of 300 linked (partial)
    A5  Shiprocket reported the payout FAILED
    A6  Shiprocket reported it PENDING
    A7  nothing reported
    plus a processed 555 for an AWB no order has (unmatched) and a 600 manual
    adjustment on A1. A processed status alone is never Success.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from app.main import app

from tests.test_crf_line_bank_link import _amt, _credit, _kpis, _line, _link, _sync
from tests.test_remittance_drilldowns import BASE, _admin, _client, _walk
from tests.test_remittance_manual_match_and_uploads import _dp, _order

pytestmark = pytest.mark.asyncio
D = Decimal


@pytest.fixture(autouse=True)
def _clear_override():
    yield
    app.dependency_overrides.clear()


async def _seed(db):
    orders = {}
    for n in range(1, 8):
        orders[n] = await _order(db, f"PA{n}", "1000", awb=f"AWB-PA{n}")
    await _sync(
        db,
        ("AWB-PA1", 400, "processed"),
        ("AWB-PA2", 400, "processed"),
        ("AWB-PA2", 600, "processed"),
        ("AWB-PA3", 1000, "processed"),
        ("AWB-PA4", 1000, "processed"),
        ("AWB-PA5", 700, "failed"),
        ("AWB-PA6", 700, "pending"),
        ("AWB-GHOST", 555, "processed"),  # no order has this AWB
    )
    return orders


async def _bank_link_a3_a4(db, client):
    c3 = await _credit(db, "1000", "NEFT AWB-PA3", "pa3")
    c4 = await _credit(db, "300", "NEFT AWB-PA4", "pa4")
    assert (await _link(client, await _line(db, "AWB-PA3", "1000"), c3, "1000")).status_code == 201
    assert (
        await _link(client, await _line(db, "AWB-PA4", "1000"), c4, "300", confirm=True)
    ).status_code == 201


async def test_processed_without_bank_is_initiated_never_success(db_session):
    await _seed(db_session)
    async with _client(db_session, await _admin(db_session)) as client:
        k = await _kpis(client)
        assert _amt(k, "payment_success") == D("0")
        # A1 400 + A2 1000 + A3 1000 + A4 1000 = every processed order line, no bank yet.
        assert _amt(k, "payment_initiated") == D("3400")
        assert k["payment_initiated"]["count"] == 4


async def test_partial_and_full_bank_allocation_split_the_money_exactly(db_session):
    await _seed(db_session)
    async with _client(db_session, await _admin(db_session)) as client:
        await _bank_link_a3_a4(db_session, client)
        k = await _kpis(client)
        # Success is the money actually received: 1,000 (A3) + 300 (A4) -- never A4's 1,000.
        assert _amt(k, "payment_success") == D("1300")
        # Initiated: A1 400 + A2 1000 (both lines, not merged) + A4's unconfirmed 700.
        assert _amt(k, "payment_initiated") == D("2100")
        # Pending: A1 unpaid 600 + A5 FAILED 1000 (never reached the bank) + A6 1000 + A7 1000.
        assert _amt(k, "payment_pending") == D("3600")
        # Failed is informational: the part of Pending on failed payouts, NOT added again.
        assert _amt(k, "payment_failed") == D("1000")
        assert k["payment_failed"]["count"] == 1
        # No double counting: Success + Initiated + Pending is exactly the expected COD.
        assert (
            _amt(k, "payment_success") + _amt(k, "payment_initiated") + _amt(k, "payment_pending")
            == D("7000")
            == _amt(k, "expected_collection")
        )


async def test_multiple_payouts_for_one_awb_are_not_merged(db_session):
    await _seed(db_session)
    async with _client(db_session, await _admin(db_session)) as client:
        rows, _totals, _n = await _walk(client, "cod", "payment_initiated", _dp(), page_size=50)
    a2 = [r for r in rows if r["order_number"] == "PA2"]
    assert len(a2) == 1 and D(str(a2[0]["remittance_amount"])) == D("1000")
    assert a2[0]["line_count"] == 2  # two distinct CRF lines, 400 and 600


async def test_failed_pending_and_unmatched_are_explicit_and_not_initiated(db_session):
    await _seed(db_session)
    async with _client(db_session, await _admin(db_session)) as client:
        k = await _kpis(client)
        # A pending or failed entry carries no processed money.
        failed_rows, failed_totals, _ = await _walk(client, "cod", "payment_failed", _dp())
        assert [r["order_number"] for r in failed_rows] == ["PA5"]
        assert D(failed_totals["amount"]) == D("1000")
        initiated_rows, _t, _n = await _walk(client, "cod", "payment_initiated", _dp())
        assert {r["order_number"] for r in initiated_rows} == {"PA1", "PA2", "PA3", "PA4"}
        # The unmatched AWB is visible on its own card and in NO order-level amount.
        assert _amt(k, "unmatched") == D("555")
        assert _amt(k, "payment_initiated") == D("3400")


async def test_adjustment_changes_none_of_the_three_amounts(db_session):
    orders = await _seed(db_session)
    async with _client(db_session, await _admin(db_session)) as client:
        before = await _kpis(client)
        res = await client.post(
            f"{BASE}/cod/adjustments",
            json={"order_id": str(orders[1].id), "amount": "600", "reason": "agreed write-off"},
        )
        assert res.status_code == 201, res.text
        after = await _kpis(client)
    for key in ("payment_success", "payment_initiated", "payment_pending"):
        assert _amt(after, key) == _amt(before, key), key  # an adjustment is not money
    assert _amt(after, "payment_success") == D("0")  # and never bank evidence


async def test_cards_equal_their_drilldowns_and_respect_the_date_filter(db_session):
    await _seed(db_session)
    async with _client(db_session, await _admin(db_session)) as client:
        await _bank_link_a3_a4(db_session, client)
        for params in (
            _dp(),
            {"date_from": "2090-01-01T00:00:00Z", "date_to": "2091-01-01T00:00:00Z"},
        ):
            summary = (await client.get(f"{BASE}/cod/summary", params=params)).json()["data"][
                "kpis"
            ]
            for kpi in ("payment_success", "payment_initiated", "payment_pending"):
                rows, totals, total_items = await _walk(client, "cod", kpi, params)
                assert total_items == len(rows) == summary[kpi]["count"], (kpi, params)
                assert D(totals["amount"]) == D(summary[kpi]["amount"]), (kpi, params)
        # The far-future range really excludes everything.
        assert D(summary["payment_initiated"]["amount"]) == D("0")


async def test_exact_arithmetic_with_paise_across_two_payouts_and_a_partial_receipt(db_session):
    """expected 1234.50 = success 300.10 + initiated 500.25 + pending 434.15, to the paisa."""
    await _order(db_session, "EX1", "1234.50", awb="AWB-EX1")
    await _sync(db_session, ("AWB-EX1", 500.25, "processed"), ("AWB-EX1", 300.10, "processed"))
    credit = await _credit(db_session, "300.10", "NEFT AWB-EX1", "ex1")
    line = await _line(db_session, "AWB-EX1", "300.10")
    async with _client(db_session, await _admin(db_session)) as client:
        assert (await _link(client, line, credit, "300.10")).status_code == 201
        k = await _kpis(client)
    assert _amt(k, "payment_success") == D("300.10")
    assert _amt(k, "payment_initiated") == D("500.25")
    assert _amt(k, "payment_pending") == D("434.15")
    assert D("300.10") + D("500.25") + D("434.15") == D("1234.50") == _amt(k, "expected_collection")


async def test_payout_reference_without_an_amount_stays_pending(db_session):
    from app.models.cod_remittance import CodRemittance

    await _order(db_session, "UT1", "1000", awb="AWB-UT1")
    db_session.add(CodRemittance(awb="AWB-UT1", remittance_reference="UTR-9"))
    await db_session.commit()
    async with _client(db_session, await _admin(db_session)) as client:
        k = await _kpis(client)
        rows, totals, _ = await _walk(client, "cod", "payment_pending", _dp())
    assert (_amt(k, "payment_success"), _amt(k, "payment_initiated")) == (D("0"), D("0"))
    assert _amt(k, "payment_pending") == D("1000") == D(totals["amount"])
    assert [r["order_number"] for r in rows] == ["UT1"]


async def test_failed_entry_is_not_hidden_by_processed_lines_on_the_same_awb(db_session):
    await _order(db_session, "MX1", "1000", awb="AWB-MX1")
    await _sync(db_session, ("AWB-MX1", 600, "processed"), ("AWB-MX1", 400, "failed"))
    async with _client(db_session, await _admin(db_session)) as client:
        k = await _kpis(client)
        failed_rows, failed_totals, _ = await _walk(client, "cod", "payment_failed", _dp())
    assert _amt(k, "payment_success") == D("0")
    assert _amt(k, "payment_initiated") == D("600")  # the processed money still counts
    assert _amt(k, "payment_pending") == D("400")  # the failed 400 is still outstanding
    assert k["payment_failed"]["count"] == 1 and _amt(k, "payment_failed") == D("400")
    assert [r["order_number"] for r in failed_rows] == ["MX1"]
    assert D(failed_totals["amount"]) == D("400")
