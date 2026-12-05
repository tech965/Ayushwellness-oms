"""Task 4: safe payment matching and refund handling in the prepaid
(Cashfree) reconciliation matcher. Synthetic data only."""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from app.db.session import get_db
from app.main import app
from app.models.enums import PaymentStatus
from app.models.payment import Payment, PaymentTransaction
from app.models.remittance_reconciliation import GatewaySettlementLine
from app.services.prepaid_remittance_recon_service import (
    PrepaidRemittanceReconciliationService,
)
from sqlalchemy import select

from tests.telecalling_test_utils import bearer_client
from tests.test_prepaid_remittance_reconciliation import BASE, D, _order, _records, _user

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _clear_override():
    yield
    app.dependency_overrides.clear()


def _line(
    *,
    txn=None,
    ref=None,
    event_type="PAYMENT",
    gateway="Cashfree",
    source="api",
    net="1000.00",
    refund=None,
):
    return GatewaySettlementLine(
        gateway=gateway,
        source=source,
        order_ref=ref,
        event_type=event_type,
        gateway_transaction_id=txn,
        net_amount=Decimal(net),
        refund_amount=Decimal(refund) if refund else None,
        line_status="success",
        dedupe_key=str(uuid.uuid4()),
    )


async def _match(db, *lines):
    for ln in lines:
        db.add(ln)
    await db.flush()
    svc = PrepaidRemittanceReconciliationService(db)
    return await svc.match_lines(list(lines))


async def _add_txn(db, order, *, gateway, txn_id):
    pay = (await db.execute(select(Payment).where(Payment.order_id == order.id))).scalar_one()
    db.add(
        PaymentTransaction(
            payment_id=pay.id,
            gateway=gateway,
            gateway_transaction_id=txn_id,
            status=PaymentStatus.PAID,
            amount=pay.amount,
        )
    )
    await db.commit()


# ---------------------------------------------------------------- id collision


async def test_cashfree_id_does_not_match_shopify_provider_payment(db_session):
    await _order(db_session, "S1", txn="555", provider="shopify")
    ln = _line(txn="555", ref=None)
    assert await _match(db_session, ln) == 0
    assert ln.matched_order_id is None


async def test_cashfree_payment_external_transaction_id_exact_match(db_session):
    order = await _order(db_session, "C1", txn="CF-100", provider="cashfree")
    ln = _line(txn="CF-100")
    assert await _match(db_session, ln) == 1
    assert ln.matched_order_id == order.id
    assert ln.match_method == "txn_id"


async def test_cashfree_payment_transaction_exact_match(db_session):
    order = await _order(db_session, "C2", txn=None, provider="cashfree")
    await _add_txn(db_session, order, gateway="cashfree", txn_id="CF-200")
    ln = _line(txn="CF-200")
    assert await _match(db_session, ln) == 1
    assert ln.matched_order_id == order.id


async def test_cashfree_line_ignores_non_cashfree_payment_transaction(db_session):
    order = await _order(db_session, "C3", txn=None, provider="cashfree")
    await _add_txn(db_session, order, gateway="shopify", txn_id="CF-300")
    ln = _line(txn="CF-300")
    assert await _match(db_session, ln) == 0


async def test_other_gateway_behaviour_unchanged(db_session):
    order = await _order(db_session, "R1", txn="RZP-1", provider="razorpay")
    ln = _line(txn="RZP-1", gateway="Razorpay", source="upload", event_type=None)
    assert await _match(db_session, ln) == 1
    assert ln.matched_order_id == order.id


async def test_upload_line_without_event_type_keeps_existing_behaviour(db_session):
    order = await _order(db_session, "U1", txn="CF-U1", provider="cashfree")
    by_txn = _line(txn="CF-U1", event_type=None, source="upload")
    by_ref = _line(ref="U1", event_type=None, source="upload")
    assert await _match(db_session, by_txn, by_ref) == 2
    assert by_txn.matched_order_id == order.id
    assert by_ref.match_method == "order_ref"


# --------------------------------------------------------------------- refunds


async def test_refund_never_matches_directly_by_order_number_or_payment_lookup(db_session):
    await _order(db_session, "D1", txn="CF-D1")
    by_ref = _line(ref="D1", event_type="REFUND", net="-100.00", refund="100.00")
    by_txn = _line(txn="CF-D1", event_type="REFUND", net="-100.00", refund="100.00")
    assert await _match(db_session, by_ref, by_txn) == 0
    assert by_ref.matched_order_id is None
    assert by_txn.matched_order_id is None


async def test_refund_matches_through_matched_payment_line(db_session):
    order = await _order(db_session, "E1", txn="CF-E1")
    pay = _line(txn="CF-E1", ref="E1")
    refund = _line(txn="CF-E1", ref="E1", event_type="REFUND", net="-100.00", refund="100.00")
    assert await _match(db_session, pay, refund) == 2
    assert refund.matched_order_id == order.id
    assert refund.match_method == "refund_pay_id"
    assert len(refund.match_method) <= 16


async def test_refund_matches_payment_line_matched_in_earlier_run(db_session):
    order = await _order(db_session, "E2", txn="CF-E2")
    pay = _line(txn="CF-E2")
    assert await _match(db_session, pay) == 1
    refund = _line(txn="CF-E2", event_type="REFUND", net="-50.00", refund="50.00")
    assert await _match(db_session, refund) == 1
    assert refund.matched_order_id == order.id


async def test_refund_without_matched_payment_stays_unmatched(db_session):
    await _order(db_session, "E3", txn="CF-E3")
    refund = _line(txn="CF-E3", event_type="REFUND", net="-50.00", refund="50.00")
    assert await _match(db_session, refund) == 0
    assert refund.matched_order_id is None


async def test_refund_with_ambiguous_payment_candidates_stays_unmatched(db_session):
    o1 = await _order(db_session, "E4A", txn=None)
    o2 = await _order(db_session, "E4B", txn=None)
    p1 = _line(txn="CF-E4", ref="E4A")
    p2 = _line(txn="CF-E4", ref="E4B")
    p1.matched_order_id, p2.matched_order_id = o1.id, o2.id
    db_session.add_all([p1, p2])
    await db_session.flush()
    refund = _line(txn="CF-E4", event_type="REFUND", net="-10.00", refund="10.00")
    assert await _match(db_session, refund) == 0
    assert refund.matched_order_id is None


async def test_refund_with_conflicting_order_reference_stays_unmatched(db_session):
    await _order(db_session, "E5", txn="CF-E5")
    pay = _line(txn="CF-E5", ref="E5")
    refund = _line(txn="CF-E5", ref="OTHER", event_type="REFUND", net="-10.00", refund="10.00")
    assert await _match(db_session, pay, refund) == 1
    assert pay.matched_order_id is not None
    assert refund.matched_order_id is None


async def test_refund_requires_same_gateway(db_session):
    await _order(db_session, "E6", txn="CF-E6")
    pay = _line(txn="CF-E6")
    assert await _match(db_session, pay) == 1
    refund = _line(txn="CF-E6", gateway="Razorpay", event_type="REFUND", net="-10.00")
    assert await _match(db_session, refund) == 0


async def test_refund_agrees_when_only_one_side_has_order_ref(db_session):
    order = await _order(db_session, "E7", txn="CF-E7")
    pay = _line(txn="CF-E7", ref=None)
    refund = _line(txn="CF-E7", ref="E7", event_type="REFUND", net="-10.00", refund="10.00")
    assert await _match(db_session, pay, refund) == 2
    assert refund.matched_order_id == order.id


# ------------------------------------------------------------ settlement proof


async def test_refund_only_order_is_not_settled(db_session):
    user = await _user(db_session, "t4@example.com")
    order = await _order(db_session, "F1", txn="CF-F1")
    refund = _line(txn="CF-F1", event_type="REFUND", net="-100.00", refund="100.00")
    db_session.add(refund)
    # Even if a refund-only line were somehow attached to the order, it must
    # never count as settlement evidence.
    await db_session.flush()
    refund.matched_order_id = order.id
    await db_session.commit()
    async with bearer_client(app, get_db, db_session, user.id) as client:
        rows, _ = await _records(client, q="F1")
    row = rows[0]
    assert D(row["actual_settlement"]) == D("0")
    assert row["status"] not in ("matched", "excess")


async def test_refund_only_line_visible_in_detail_but_not_counted(db_session):
    user = await _user(db_session, "t4d@example.com")
    order = await _order(db_session, "F2", txn="CF-F2")
    refund = _line(txn="CF-F2", event_type="REFUND", net="-100.00", refund="100.00")
    db_session.add(refund)
    await db_session.flush()
    refund.matched_order_id = order.id
    await db_session.commit()
    async with bearer_client(app, get_db, db_session, user.id) as client:
        resp = await client.get(f"{BASE}/prepaid/orders/{order.id}/detail")
    assert resp.status_code == 200
    lines = resp.json()["data"]["lines"]
    assert [ln["event_type"] for ln in lines] == ["REFUND"]
    assert lines[0]["counted"] is False


async def test_refund_line_with_payment_is_visible_and_counted_as_deduction(db_session):
    user = await _user(db_session, "t4e@example.com")
    order = await _order(db_session, "F3", txn="CF-F3")
    pay = _line(txn="CF-F3")
    refund = _line(txn="CF-F3", event_type="REFUND", net="-100.00", refund="100.00")
    assert await _match(db_session, pay, refund) == 2
    await db_session.commit()
    async with bearer_client(app, get_db, db_session, user.id) as client:
        resp = await client.get(f"{BASE}/prepaid/orders/{order.id}/detail")
    lines = {ln["event_type"]: ln for ln in resp.json()["data"]["lines"]}
    assert lines["PAYMENT"]["counted"] is True
    assert lines["REFUND"]["match_method"] == "refund_pay_id"
