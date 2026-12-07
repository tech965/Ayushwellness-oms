"""Uploaded lines that may repeat counted money are held for review, and paid
orders with no identified gateway are shown without being added twice.
Synthetic data only."""

from __future__ import annotations

import io
import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from app.db.session import get_db
from app.main import app
from app.models.audit_log import AuditLog
from app.models.remittance_reconciliation import (
    BankCredit,
    BankCreditLink,
    GatewaySettlementLine,
    SettlementFile,
)
from openpyxl import load_workbook
from sqlalchemy import func, select

from tests.prepaid_dashboard_fixtures import EXPECTED, _order, seed_production_shaped
from tests.telecalling_test_utils import bearer_client
from tests.test_prepaid_remittance_reconciliation import (
    BASE,
    NOW,
    D,
    _dp,
    _records,
    _summary,
    _user,
)

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _clear_override():
    yield
    app.dependency_overrides.clear()


@pytest.fixture
async def api(db_session):
    user = await _user(db_session, "dup@example.com")
    async with bearer_client(app, get_db, db_session, user.id) as client:
        yield client


async def _file(db):
    record = SettlementFile(
        module="prepaid",
        source_name="Cashfree",
        filename=f"{uuid.uuid4()}.csv",
        content_type="text/csv",
        size_bytes=1,
        sha256=uuid.uuid4().hex * 2,
        content=b"x",
    )
    db.add(record)
    await db.flush()
    return record


async def _add(
    db,
    *,
    source,
    net="976.40",
    txn=None,
    ref=None,
    order=None,
    order_ref=None,
    settled=2,
    captured=5,
    file=None,
    gross="1000.00",
):
    line = GatewaySettlementLine(
        gateway="Cashfree",
        source=source,
        event_type="PAYMENT" if source == "api" else None,
        file_id=file.id if file else None,
        cf_settlement_id="S1" if source == "api" else None,
        gateway_transaction_id=txn,
        settlement_reference=ref,
        order_ref=order_ref,
        matched_order_id=order.id if order else None,
        gross_amount=Decimal(gross) if gross else None,
        gateway_charges=Decimal("20.00"),
        gst_amount=Decimal("3.60"),
        net_amount=Decimal(net),
        line_status="success",
        transaction_date=NOW - timedelta(days=captured) if captured is not None else None,
        settlement_date=NOW - timedelta(days=settled) if settled is not None else None,
        dedupe_key=str(uuid.uuid4()),
    )
    db.add(line)
    await db.commit()
    return line


async def _counted(client):
    """(reported settlement, unmatched amount) -- every place a line can count."""
    k = (await _summary(client))["kpis"]
    return D(k["reported_settlement"]["amount"]) + D(k["unmatched"]["amount"])


async def _held(client):
    r = await client.get(f"{BASE}/prepaid/possible-duplicates", params=_dp())
    assert r.status_code == 200, r.text
    return r.json()["data"]


async def _api_line(db):
    order = await _order(db, "#R1", "1000.00", days=5, cf_id="800100")
    await _add(db, source="api", txn="800100", ref="UTR-A", order=order, order_ref="ShAAA")
    return order


@pytest.mark.parametrize(
    "upload, why",
    [
        ({"txn": "800100", "ref": None}, "Same transaction id"),
        ({"txn": "800100", "ref": "OTHER-REF"}, "Same transaction id"),
        ({"txn": None, "ref": "UTR-A"}, "Same settlement reference"),
        ({"txn": "999999", "ref": "UTR-A"}, "Same settlement reference"),
        ({"txn": None, "ref": None, "order_ref": "ShAAA"}, "Same order and amount"),
        ({"txn": None, "ref": None}, "Same amount, settlement date"),
        ({"txn": None, "ref": "OTHER-REF", "captured": None}, "Same amount, settlement date"),
    ],
)
async def test_resembling_upload_is_flagged_and_never_inflates(db_session, api, upload, why):
    await _api_line(db_session)
    before = await _counted(api)
    line = await _add(db_session, source="upload", **upload)
    assert await _counted(api) == before == D("976.40")
    (row,) = await _held(api)
    assert row["id"] == str(line.id) and row["why"].startswith(why)
    assert row["resembles"]["transaction_id"] == "800100"
    k = (await _summary(api))["kpis"]["possible_duplicates"]
    assert (k["count"], D(k["amount"])) == (1, D("976.40"))
    assert await db_session.get(GatewaySettlementLine, line.id) is not None  # kept


@pytest.mark.parametrize(
    "upload",
    [
        {"txn": None, "ref": None, "net": "500.00", "gross": None},  # other amount
        {"txn": "999999", "ref": "OTHER-REF"},  # its own ids, only the amount agrees
        {"txn": None, "ref": None, "settled": 20},  # another settlement date
        {"txn": None, "ref": None, "captured": 25},  # another transaction period
    ],
)
async def test_a_different_record_is_counted_normally(db_session, api, upload):
    await _api_line(db_session)
    line = await _add(db_session, source="upload", **upload)
    assert await _held(api) == []
    assert await _counted(api) == D("976.40") + line.net_amount


async def test_two_known_different_orders_with_equal_amounts_are_two_payments(db_session, api):
    await _api_line(db_session)
    other = await _order(db_session, "#R2", "1000.00", days=5, cf_id="800101")
    await _add(db_session, source="upload", ref="UTR-A", order=other)
    assert await _held(api) == []
    assert await _counted(api) == D("1952.80")


async def test_a_later_file_repeating_an_earlier_upload_is_flagged(db_session, api):
    first, second = await _file(db_session), await _file(db_session)
    await _add(db_session, source="upload", txn="800200", ref="U-1", file=first)
    await _add(db_session, source="upload", txn="800200", ref=None, file=second)
    assert await _counted(api) == D("976.40")
    (row,) = await _held(api)
    assert row["resembles"]["source"] == "upload"


async def test_equal_rows_inside_one_file_are_not_flagged(db_session, api):
    only = await _file(db_session)
    for _ in range(2):
        await _add(db_session, source="upload", file=only)
    assert await _held(api) == []
    assert await _counted(api) == D("1952.80")


@pytest.mark.parametrize(
    "decision, total", [("keep_separate", "1952.80"), ("confirm_duplicate", "976.40")]
)
async def test_review_decision_is_applied_audited_and_final(db_session, api, decision, total):
    await _api_line(db_session)
    line = await _add(db_session, source="upload", ref="UTR-A")
    url = f"{BASE}/prepaid/lines/{line.id}/duplicate-review"
    r = await api.post(url, json={"decision": decision, "reason": "checked the statement"})
    assert r.status_code == 200, r.text
    assert await _held(api) == []
    assert await _counted(api) == D(total)
    actions = (await db_session.execute(select(AuditLog.action))).scalars().all()
    assert "remittance.prepaid.duplicate_review" in actions
    again = await api.post(url, json={"decision": decision, "reason": "again"})
    assert again.status_code == 422


async def test_review_needs_a_reason_and_the_adjust_permission(db_session, api):
    await _api_line(db_session)
    line = await _add(db_session, source="upload", ref="UTR-A")
    url = f"{BASE}/prepaid/lines/{line.id}/duplicate-review"
    assert (
        await api.post(url, json={"decision": "keep_separate", "reason": ""})
    ).status_code == 422
    reader = await _user(db_session, "dup-read@example.com", ["reconciliation.read"])
    async with bearer_client(app, get_db, db_session, reader.id) as client:
        r = await client.post(url, json={"decision": "keep_separate", "reason": "because"})
        assert r.status_code == 403
        assert len(await _held(client)) == 1


async def test_flagged_line_does_not_make_its_order_unsettled_or_bank_confirmed(db_session, api):
    await seed_production_shaped(db_session)
    order = await _order(db_session, "#R9", "1000.00", days=2, cf_id="800300")
    await _add(db_session, source="api", txn="800301", ref="UTR-S2", net="976.40", captured=2)
    await _add(db_session, source="upload", ref="UTR-S2", order=order, captured=2)
    assert len(await _held(api)) == 1
    k = (await _summary(api))["kpis"]
    assert D(k["unsettled"]["amount"]) == D(EXPECTED["unsettled"])
    assert D(k["reported_settlement"]["amount"]) == D(EXPECTED["reported_settlement"])
    assert D(k["bank_settlement"]["amount"]) == D(EXPECTED["bank_settlement"])


# --- gateway not identified ---------------------------------------------------


async def _unidentified(db):
    await _order(db, "#N1", "450.00", days=3)  # Shopify payment, no Cashfree id
    await _order(db, "#N2", "550.00", days=4)


async def test_orders_without_a_mapping_are_shown_but_not_added_again(db_session, api):
    await seed_production_shaped(db_session)
    before = await _summary(api)
    await _unidentified(db_session)
    after = await _summary(api)
    shown = after["kpis"]["gateway_unidentified"]
    assert (shown["count"], D(shown["amount"])) == (2, D("1000.00"))
    # The Razorpay order has no mapping either, but its gateway is known.
    assert (shown["other_unmapped_count"], D(shown["other_unmapped_amount"])) == (1, D("300.00"))
    delta = lambda key: D(after["kpis"][key]["amount"]) - D(before["kpis"][key]["amount"])  # noqa: E731
    # Counted once, inside the existing totals...
    assert delta("gross_collection") == delta("pending") == D("1000.00")
    # ...and never as Cashfree money.
    for key in ("unsettled", "unsettled_unknown", "awaiting_bank", "bank_settlement"):
        assert delta(key) == D("0"), key
    assert D(after["denominators"]["expected_net"]) - D(
        before["denominators"]["expected_net"]
    ) == D("1000.00")


async def test_unidentified_drilldown_matches_and_never_overlaps_unsettled(db_session, api):
    await seed_production_shaped(db_session)
    await _unidentified(db_session)
    unidentified, count = await _records(api, kpi="gateway_unidentified")
    assert count == 2 and sum(D(r["contribution"]) for r in unidentified) == D("1000.00")
    numbers = {r["order_number"] for r in unidentified}
    for kpi in ("unsettled", "unsettled_unknown"):
        rows, _ = await _records(api, kpi=kpi)
        assert not numbers & {r["order_number"] for r in rows}
    cashfree = (await _summary(api, gateway="Cashfree"))["kpis"]["gateway_unidentified"]
    assert (cashfree["count"], D(cashfree["amount"])) == (0, D("0"))


async def test_flagged_lines_appear_in_the_export(db_session, api):
    await _api_line(db_session)
    await _add(db_session, source="upload", ref="UTR-A", order_ref="=HYPERLINK(1)")
    r = await api.get(f"{BASE}/prepaid/export", params=_dp())
    assert r.status_code == 200
    sheet = load_workbook(io.BytesIO(r.content))["Possible duplicates"]
    rows = list(sheet.iter_rows(min_row=2))
    assert len(rows) == 1 and rows[0][4].value == 976.4
    assert rows[0][2].data_type == "s"  # never written as a formula


# --- reopening a decision ------------------------------------------------------


async def _totals(client):
    summary = await _summary(client)
    k = summary["kpis"]
    keys = (
        "gross_collection",
        "reported_settlement",
        "unmatched",
        "gateway_charges",
        "gst",
        "refunds",
        "pending",
        "bank_settlement",
        "awaiting_bank",
        "unsettled",
        "unsettled_unknown",
        "upcoming_settlement",
    )
    out = {key: k[key]["amount"] for key in keys}
    out["expected_net"] = summary["denominators"]["expected_net"]
    return out


async def _decide(client, line, decision, reason="checked the statement"):
    r = await client.post(
        f"{BASE}/prepaid/lines/{line.id}/duplicate-review",
        json={"decision": decision, "reason": reason},
    )
    assert r.status_code == 200, r.text


async def _reopen(client, line, reason="decided by mistake"):
    return await client.post(
        f"{BASE}/prepaid/lines/{line.id}/duplicate-reopen", json={"reason": reason}
    )


async def _decisions(client):
    r = await client.get(f"{BASE}/prepaid/duplicate-decisions", params=_dp())
    assert r.status_code == 200, r.text
    return r.json()["data"]


async def _flagged_line(db):
    """An API line with its bank credit, and an upload that resembles it."""
    order = await _api_line(db)
    credit = BankCredit(
        amount=Decimal("1952.80"),
        reference="UTR-A",
        credit_date=NOW - timedelta(days=1),
        dedupe_key=str(uuid.uuid4()),
    )
    db.add(credit)
    await db.commit()
    return await _add(db, source="upload", ref="UTR-A", order=order, txn="999999")


@pytest.mark.parametrize("decision", ["keep_separate", "confirm_duplicate"])
async def test_reopening_restores_review_and_the_original_totals(db_session, api, decision):
    line = await _flagged_line(db_session)
    await api.post(f"{BASE}/prepaid/rematch")
    flagged = await _totals(api)
    assert D(flagged["reported_settlement"]) == D("976.40")

    await _decide(api, line, decision)
    await api.post(f"{BASE}/prepaid/rematch")
    decided = await _totals(api)
    expected = "1952.80" if decision == "keep_separate" else "976.40"
    assert D(decided["reported_settlement"]) == D(expected)
    assert D(decided["bank_settlement"]) <= D(decided["reported_settlement"])
    (row,) = await _decisions(api)
    assert (row["decision"], row["reason"]) == (decision, "checked the statement")
    assert row["decided_by"] and row["decided_at"]

    r = await _reopen(api, line)
    assert r.status_code == 200, r.text
    # Back to exactly the figures shown while it was first under review.
    assert await _totals(api) == flagged
    (queued,) = await _held(api)
    assert queued["id"] == str(line.id) and queued["reopened"] is True
    assert await _decisions(api) == []
    await api.post(f"{BASE}/prepaid/rematch")
    assert await _totals(api) == flagged  # re-matching adds nothing either


async def test_decide_reopen_decide_never_double_counts(db_session, api):
    line = await _flagged_line(db_session)
    for _ in range(3):
        await _decide(api, line, "keep_separate")
        assert D((await _totals(api))["reported_settlement"]) == D("1952.80")
        assert (await _reopen(api, line)).status_code == 200
        assert D((await _totals(api))["reported_settlement"]) == D("976.40")
    await _decide(api, line, "confirm_duplicate")
    assert D((await _totals(api))["reported_settlement"]) == D("976.40")
    count = await db_session.execute(select(func.count()).select_from(GatewaySettlementLine))
    assert count.scalar_one() == 2  # nothing added or deleted


async def test_audit_history_records_both_states_user_and_time(db_session, api):
    line = await _flagged_line(db_session)
    await _decide(api, line, "confirm_duplicate", "looked identical")
    assert (await _reopen(api, line, "it was a second payment")).status_code == 200
    rows = (
        (
            await db_session.execute(
                select(AuditLog)
                .where(AuditLog.entity_id == str(line.id))
                .order_by(AuditLog.created_at, AuditLog.action.desc())
            )
        )
        .scalars()
        .all()
    )
    by_action = {r.action: r for r in rows}
    decided = by_action["remittance.prepaid.duplicate_review"]
    reopened = by_action["remittance.prepaid.duplicate_reopen"]
    assert decided.previous_value == {"state": "pending_review"}
    assert decided.new_value["state"] == "confirm_duplicate"
    assert reopened.previous_value["state"] == "confirm_duplicate"
    assert reopened.previous_value["reason"] == "looked identical"
    assert reopened.previous_value["decided_by"] and reopened.previous_value["decided_at"]
    assert reopened.new_value["state"] == "pending_review"
    assert reopened.new_value["reason"] == "it was a second payment"
    assert reopened.new_value["reopened_at"]
    assert reopened.user_id == decided.user_id is not None
    assert reopened.created_at is not None


@pytest.mark.parametrize("reason", ["", "  ", "ab", "     x"])
async def test_reopen_needs_a_real_reason(db_session, api, reason):
    line = await _flagged_line(db_session)
    await _decide(api, line, "keep_separate")
    assert (await _reopen(api, line, reason)).status_code == 422
    assert len(await _decisions(api)) == 1


@pytest.mark.parametrize("permissions", [["reconciliation.read"], ["reconciliation.upload"], []])
async def test_unauthorized_users_cannot_reopen(db_session, api, permissions):
    line = await _flagged_line(db_session)
    await _decide(api, line, "keep_separate")
    before = await _totals(api)
    user = await _user(db_session, "no-reopen@example.com", ["reconciliation.read", *permissions])
    async with bearer_client(app, get_db, db_session, user.id) as client:
        assert (await _reopen(client, line)).status_code == 403
    admin = await _user(db_session, "dup-again@example.com")
    async with bearer_client(app, get_db, db_session, admin.id) as client:
        assert await _totals(client) == before
        assert len(await _decisions(client)) == 1
    actions = (await db_session.execute(select(AuditLog.action))).scalars().all()
    assert "remittance.prepaid.duplicate_reopen" not in actions


async def test_only_a_decided_line_can_be_reopened(db_session, api):
    line = await _flagged_line(db_session)
    assert (await _reopen(api, line)).status_code == 422  # still waiting for review
    await _decide(api, line, "keep_separate")
    assert (await _reopen(api, line)).status_code == 200
    assert (await _reopen(api, line)).status_code == 422  # already reopened
    missing = await api.post(
        f"{BASE}/prepaid/lines/{uuid.uuid4()}/duplicate-reopen", json={"reason": "nothing here"}
    )
    assert missing.status_code == 404


async def test_reopened_line_stays_in_review_even_if_no_longer_resembling(db_session, api):
    line = await _flagged_line(db_session)
    await _decide(api, line, "confirm_duplicate")
    api_line = (
        await db_session.execute(
            select(GatewaySettlementLine).where(GatewaySettlementLine.source == "api")
        )
    ).scalar_one()
    api_line.net_amount = Decimal("500.00")  # a later correction by the gateway
    api_line.gross_amount = Decimal("520.00")
    await db_session.commit()
    assert (await _reopen(api, line)).status_code == 200
    (queued,) = await _held(api)
    assert queued["why"] == "Reopened for review"
    assert D((await _totals(api))["reported_settlement"]) == D("500.00")


# --- Excel export with and without notices --------------------------------------


async def _sheets(client):
    r = await client.get(f"{BASE}/prepaid/export", params=_dp())
    assert r.status_code == 200, r.text
    return load_workbook(io.BytesIO(r.content))


async def test_export_works_through_every_review_state(db_session, api):
    await _api_line(db_session)
    clean = (await _sheets(api)).sheetnames
    assert "Possible duplicates" not in clean  # no notices

    line = await _add(db_session, source="upload", ref="UTR-A")
    flagged = await _sheets(api)
    assert [n for n in flagged.sheetnames if n != "Possible duplicates"] == clean
    assert flagged["Possible duplicates"].max_row == 2

    await _decide(api, line, "confirm_duplicate")
    assert (await _sheets(api)).sheetnames == clean  # decided: no notice left
    assert (await _reopen(api, line)).status_code == 200
    assert "Possible duplicates" in (await _sheets(api)).sheetnames
    await _decide(api, line, "keep_separate")
    assert (await _sheets(api)).sheetnames == clean


async def test_export_works_with_no_data_at_all(db_session, api):
    assert "Possible duplicates" not in (await _sheets(api)).sheetnames


async def _unexplained_bank_money(client):
    r = await client.get(f"{BASE}/prepaid/unmatched", params={**_dp(), "kind": "bank_credit"})
    assert r.status_code == 200, r.text
    return sum((D(x["amount"]) for x in r.json()["data"]), D("0"))


async def _links(db):
    rows = (await db.execute(select(BankCreditLink))).scalars().all()
    return sorted((link.method, link.amount) for link in rows)


async def test_reopening_releases_the_bank_money_the_line_had_taken(db_session, api):
    line = await _flagged_line(db_session)  # one credit of 1952.80
    await api.post(f"{BASE}/prepaid/rematch")
    assert await _unexplained_bank_money(api) == D("976.40")
    for _ in range(2):  # repeatable
        await _decide(api, line, "keep_separate")
        await api.post(f"{BASE}/prepaid/rematch")
        assert await _unexplained_bank_money(api) == D("0")
        assert (await _reopen(api, line)).status_code == 200
        assert await _unexplained_bank_money(api) == D("976.40")
        assert await _links(db_session) == [("auto", Decimal("976.40"))]
        assert D((await _totals(api))["bank_settlement"]) == D("976.40")
    log = (
        await db_session.execute(
            select(AuditLog).where(AuditLog.action == "remittance.prepaid.duplicate_reopen")
        )
    ).scalars()
    assert {r.new_value["bank_link_amount_released"] for r in log} == {"976.40"}


async def test_reopening_never_changes_a_manual_bank_link(db_session, api):
    line = await _flagged_line(db_session)
    credit = (await db_session.execute(select(BankCredit))).scalar_one()
    db_session.add(
        BankCreditLink(
            bank_credit_id=credit.id,
            module="prepaid",
            reference="UTR-A",
            amount=Decimal("1952.80"),
            method="manual",
            note="verified on the statement",
        )
    )
    await db_session.commit()
    await _decide(api, line, "keep_separate")
    assert (await _reopen(api, line)).status_code == 200
    assert await _links(db_session) == [("manual", Decimal("1952.80"))]
    assert D((await _totals(api))["bank_settlement"]) == D("976.40")  # never above counted
