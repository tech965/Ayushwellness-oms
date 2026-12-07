"""Shopify -> Cashfree payment id mapping: query, normalizer, persistence and
the prepaid reconciliation match that consumes it. Synthetic data only."""

from __future__ import annotations

import asyncio
import copy
import json
import os
from decimal import Decimal

import pytest
from app.integrations.registry import register_adapter
from app.integrations.shopify import queries
from app.integrations.shopify.adapter import ShopifyAdapter
from app.integrations.shopify.normalizer import (
    CashfreeTxnOutcome,
    ShopifyOrderNormalizer,
    extract_cashfree_transaction,
    extract_cashfree_transactions,
    extracted_cashfree_payments,
)
from app.models.enums import PaymentStatus, PaymentType, SyncType
from app.models.integration import Integration
from app.models.order import Order
from app.models.payment import Payment, PaymentTransaction
from app.models.remittance_reconciliation import GatewaySettlementLine
from app.repositories.order import OrderRepository
from app.repositories.payment import PaymentRepository
from app.services import shopify_cashfree_transactions as svc
from app.services.shopify_cashfree_transactions import (
    PersistState,
    persist_cashfree_payment,
    persist_cashfree_payments,
)
from app.services.sync_service import SyncService
from sqlalchemy import func, select

from tests.conftest import _TestSessionLocal
from tests.test_prepaid_matching_safety import _add_txn, _line, _match
from tests.test_prepaid_remittance_reconciliation import _order
from tests.test_shopify_sync import (
    _make_shopify_integration,
    _orders_response,
    _reset_adapter_registry,  # noqa: F401  (autouse fixture)
    _StubClient,
)

CF_ID = "9000000001"
MERCHANT_REF = "ShSYNTHETIC0000000001"


def _tx(**over):
    base = {
        "gateway": "Cashfree",
        "kind": "SALE",
        "status": "SUCCESS",
        "authorizationCode": MERCHANT_REF,
        "receiptJson": json.dumps({"payment_id": int(CF_ID)}),
        "amountSet": {"shopMoney": {"amount": "499.00"}},
    }
    base.update(over)
    return base


def _node(order_id: str, txns, *, gateways=("Cashfree",)) -> dict:
    node = copy.deepcopy(_orders_response(order_id)["orders"]["edges"][0]["node"])
    node["paymentGatewayNames"] = list(gateways)
    if txns is not None:
        node["transactions"] = txns
    return node


async def _sync(db, node):
    resp = _orders_response("0")
    resp["orders"]["edges"][0]["node"] = node
    register_adapter(ShopifyAdapter(client=_StubClient([resp])))
    integration = (await db.execute(select(Integration))).scalars().first()
    if integration is None:
        integration = await _make_shopify_integration(db)
    return await SyncService(db).run_sync(
        integration_id=integration.id, sync_type=SyncType.FULL, entity_type="orders"
    )


async def _txn_rows(db, gateway_txn_id=None):
    stmt = select(PaymentTransaction).where(PaymentTransaction.gateway == "cashfree")
    if gateway_txn_id:
        stmt = stmt.where(PaymentTransaction.gateway_transaction_id == gateway_txn_id)
    return list((await db.execute(stmt)).scalars().all())


# ------------------------------------------------------------------ queries


def _transactions_block(query: str) -> str:
    start = query.index("transactions {")
    end = query.index("amountSet", start)
    return query[start : query.index("}", query.index("}", end) + 1) + 1]


def test_orders_query_requests_transactions_and_keeps_existing_fields():
    q = queries.ORDERS_QUERY
    block = _transactions_block(q)
    for field in ("gateway", "kind", "status", "receiptJson", "amountSet"):
        assert field in block
    for existing in (
        "paymentGatewayNames",
        "totalPriceSet",
        "lineItems(first: 100)",
        "fulfillments(first: 10)",
        "displayFinancialStatus",
        "shippingAddress",
    ):
        assert existing in q
    for unwanted in ("email", "phone", "address1", "customer", "paymentId", "authorizationCode"):
        assert unwanted not in block


def test_transactions_are_never_truncated_by_a_first_argument():
    # `Order.transactions` is a plain list in 2026-01 (verified against the live
    # schema): `first` only truncates it, so it must not be passed anywhere.
    for q in (queries.ORDERS_QUERY, queries.ORDER_TRANSACTIONS_BY_IDS_QUERY):
        assert "transactions(" not in q
        # deprecated in 2026-01 and unused: not selected (a comment may mention it)
        assert "authorizationCode" not in _transactions_block(q)
    assert (
        _transactions_block(queries.ORDERS_QUERY).split()
        == _transactions_block(queries.ORDER_TRANSACTIONS_BY_IDS_QUERY).split()
    )


def test_backfill_query_requests_transactions_only():
    q = queries.ORDER_TRANSACTIONS_BY_IDS_QUERY
    assert "nodes(ids: $ids)" in q and "receiptJson" in q
    for personal in ("email", "phone", "address", "customer", "lineItems", "shippingAddress"):
        assert personal not in q


# --------------------------------------------------------------- normalizer


@pytest.mark.parametrize("payment_id,expected", [(int(CF_ID), CF_ID), (CF_ID, CF_ID)])
def test_successful_cashfree_sale_extracts_payment_id(payment_id, expected):
    res = extract_cashfree_transaction(_tx(receiptJson=json.dumps({"payment_id": payment_id})))
    assert res.outcome is CashfreeTxnOutcome.EXTRACTED
    assert res.payment_id == expected
    assert res.amount == Decimal("499.00")


@pytest.mark.parametrize("status", ["FAILURE", "PENDING", "ERROR", "", None])
def test_non_success_status_is_invalid_status(status):
    res = extract_cashfree_transaction(_tx(status=status))
    assert res.outcome is CashfreeTxnOutcome.INVALID_STATUS
    assert res.payment_id is None


@pytest.mark.parametrize("gateway", ["Razorpay", "manual", "", None, "Cashfree Payments"])
def test_non_cashfree_gateway_is_unsupported(gateway):
    assert extract_cashfree_transaction(_tx(gateway=gateway)).outcome is (
        CashfreeTxnOutcome.UNSUPPORTED
    )


@pytest.mark.parametrize("gateway", ["Cashfree", "CASHFREE", "cashfree", "  Cashfree  "])
def test_gateway_name_case_variations_are_accepted(gateway):
    assert extract_cashfree_transaction(_tx(gateway=gateway)).outcome is (
        CashfreeTxnOutcome.EXTRACTED
    )


@pytest.mark.parametrize("kind", ["AUTHORIZATION", "REFUND", "VOID", "CHANGE", "", None])
def test_unsupported_transaction_kinds(kind):
    assert extract_cashfree_transaction(_tx(kind=kind)).outcome is CashfreeTxnOutcome.UNSUPPORTED


def test_capture_kind_is_supported_and_kind_is_case_insensitive():
    assert extract_cashfree_transaction(_tx(kind="capture")).outcome is (
        CashfreeTxnOutcome.EXTRACTED
    )


@pytest.mark.parametrize("receipt", [None, "", "   ", "{}", json.dumps({"other": 1})])
def test_missing_or_empty_receipt_means_missing_payment_id(receipt):
    res = extract_cashfree_transaction(_tx(receiptJson=receipt))
    assert res.outcome is CashfreeTxnOutcome.MISSING_PAYMENT_ID
    assert res.payment_id is None


@pytest.mark.parametrize("receipt", ["{not json", "[1, 2]", '"text"', "123"])
def test_invalid_receipt_json(receipt):
    assert extract_cashfree_transaction(_tx(receiptJson=receipt)).outcome is (
        CashfreeTxnOutcome.INVALID_RECEIPT
    )


@pytest.mark.parametrize("value", [1.5, True, "has space", "a/b", [1], {"x": 1}, -5, 0, "x" * 80])
def test_unusable_payment_id_is_never_coerced(value):
    res = extract_cashfree_transaction(_tx(receiptJson=json.dumps({"payment_id": value})))
    assert res.outcome is CashfreeTxnOutcome.INVALID_PAYMENT_ID
    assert res.payment_id is None


def test_authorization_code_and_shopify_payment_id_are_never_used_as_cashfree_id():
    res = extract_cashfree_transaction(
        _tx(receiptJson=None, paymentId="#SYN1001.1", authorizationCode=MERCHANT_REF)
    )
    assert res.outcome is CashfreeTxnOutcome.MISSING_PAYMENT_ID
    assert res.payment_id is None
    assert not hasattr(res, "authorization_code")


def test_missing_amount_is_not_invented():
    res = extract_cashfree_transaction(_tx(amountSet=None))
    assert res.outcome is CashfreeTxnOutcome.INVALID_AMOUNT


def test_multiple_transactions_and_duplicate_ids():
    txns = [
        _tx(receiptJson=json.dumps({"payment_id": 111})),
        _tx(status="FAILURE", receiptJson=json.dumps({"payment_id": 222})),
        _tx(gateway="manual"),
        _tx(receiptJson=json.dumps({"payment_id": 333})),
        _tx(receiptJson=json.dumps({"payment_id": 111})),  # repeated
    ]
    results = extract_cashfree_transactions(txns)
    assert [r.outcome for r in results] == [
        CashfreeTxnOutcome.EXTRACTED,
        CashfreeTxnOutcome.INVALID_STATUS,
        CashfreeTxnOutcome.UNSUPPORTED,
        CashfreeTxnOutcome.EXTRACTED,
        CashfreeTxnOutcome.EXTRACTED,
    ]
    assert [pid for pid, _ in extracted_cashfree_payments(results)] == ["111", "333"]


@pytest.mark.parametrize("bad", [None, "x", 5, {"a": 1}])
def test_malformed_transaction_lists_yield_nothing(bad):
    assert extract_cashfree_transactions(bad) == []


def test_order_normalizer_extracts_id_and_never_stores_receipt():
    out = ShopifyOrderNormalizer().normalize(_node("700", [_tx()]))
    assert out["cashfree_payments"] == [(CF_ID, Decimal("499.00"))]
    payload = out["raw_external_payload"]
    assert "transactions" not in payload
    assert "receiptJson" not in json.dumps(payload) and "payment_id" not in json.dumps(payload)
    assert out["payment_type"] == PaymentType.PREPAID


def test_order_normalizer_without_transactions_key_is_unchanged():
    out = ShopifyOrderNormalizer().normalize(_node("701", None))
    assert out["cashfree_payments"] == []


# -------------------------------------------------------------- persistence


async def test_sync_persists_cashfree_transaction_and_leaves_shopify_payment_untouched(
    db_session,
):
    job = await _sync(db_session, _node("800", [_tx()]))
    assert job.status == "completed"
    order = await OrderRepository(db_session).get_by_source_external_id(
        source_system="shopify", external_id="800"
    )
    payments = await PaymentRepository(db_session).list_for_order(order.id)
    assert len(payments) == 1
    pay = payments[0]
    assert pay.provider == "shopify"
    assert pay.external_id == "800" and pay.external_transaction_id == "800"
    assert pay.amount == Decimal("500.00") and pay.status == PaymentStatus.PAID
    rows = await _txn_rows(db_session)
    assert len(rows) == 1
    assert rows[0].payment_id == pay.id
    assert rows[0].gateway_transaction_id == CF_ID
    assert rows[0].amount == Decimal("499.00")  # the transaction's own amount
    assert rows[0].raw_payload is None  # no receipt / payload stored
    assert "transactions" not in (order.raw_external_payload or {})


async def test_repeated_sync_does_not_duplicate(db_session):
    node = _node("801", [_tx()])
    await _sync(db_session, node)
    await _sync(db_session, node)
    assert len(await _txn_rows(db_session)) == 1
    count = (await db_session.execute(select(func.count()).select_from(Payment))).scalar_one()
    assert count == 1


async def test_multiple_cashfree_transactions_on_one_order(db_session):
    node = _node(
        "802",
        [
            _tx(receiptJson=json.dumps({"payment_id": 111})),
            _tx(receiptJson=json.dumps({"payment_id": 222})),
        ],
    )
    await _sync(db_session, node)
    assert sorted(r.gateway_transaction_id for r in await _txn_rows(db_session)) == ["111", "222"]
    # a later sync adding a third does not overwrite the first two
    node = _node(
        "802",
        [
            _tx(receiptJson=json.dumps({"payment_id": 111})),
            _tx(receiptJson=json.dumps({"payment_id": 222})),
            _tx(receiptJson=json.dumps({"payment_id": 333})),
        ],
    )
    node["updatedAt"] = "2026-01-03T00:00:00Z"
    await _sync(db_session, node)
    assert sorted(r.gateway_transaction_id for r in await _txn_rows(db_session)) == [
        "111",
        "222",
        "333",
    ]


async def test_missing_payment_id_creates_no_record(db_session):
    await _sync(db_session, _node("803", [_tx(receiptJson=json.dumps({"x": 1}))]))
    assert await _txn_rows(db_session) == []
    order = await OrderRepository(db_session).get_by_source_external_id(
        source_system="shopify", external_id="803"
    )
    assert order is not None  # the order itself still syncs


async def test_non_cashfree_and_failed_transactions_create_no_record(db_session):
    await _sync(
        db_session,
        _node("804", [_tx(gateway="manual"), _tx(status="FAILURE"), _tx(kind="REFUND")]),
    )
    assert await _txn_rows(db_session) == []


async def _shopify_payment(db):
    await _sync(db, _node("805", None))
    return (await db.execute(select(Payment))).scalars().one()


async def test_id_recorded_against_another_payment_is_a_conflict_not_moved(db_session):
    payment = await _shopify_payment(db_session)
    other = await _order(db_session, "OTHER1", txn=None, provider="cashfree")
    await _add_txn(db_session, other, gateway="cashfree", txn_id="777")
    other_payment_id = (
        await db_session.execute(select(Payment.id).where(Payment.order_id == other.id))
    ).scalar_one()
    summary = await persist_cashfree_payments(db_session, payment, [("777", Decimal("10"))])
    assert summary.conflicts == 1 and summary.inserted == 0
    rows = await _txn_rows(db_session, "777")
    assert len(rows) == 1 and rows[0].payment_id == other_payment_id


async def test_lost_race_is_resolved_by_the_unique_constraint(db_session, monkeypatch):
    payment = await _shopify_payment(db_session)
    first = await persist_cashfree_payment(db_session, payment, CF_ID, Decimal("499"))
    assert first is PersistState.INSERTED
    real = svc._existing
    calls = {"n": 0}

    async def blind_first_lookup(session, txn_id):
        calls["n"] += 1
        return None if calls["n"] == 1 else await real(session, txn_id)

    monkeypatch.setattr(svc, "_existing", blind_first_lookup)
    second = await persist_cashfree_payment(db_session, payment, CF_ID, Decimal("499"))
    assert second is PersistState.ALREADY_PRESENT  # IntegrityError handled, no crash
    assert len(await _txn_rows(db_session, CF_ID)) == 1
    # the surrounding transaction (the synced order) survived the failed insert
    assert (await db_session.execute(select(func.count()).select_from(Order))).scalar_one() == 1


@pytest.mark.skipif(
    not os.environ.get("OMS_TEST_DATABASE_URL"),
    reason="true concurrency needs a disposable PostgreSQL (OMS_TEST_DATABASE_URL)",
)
async def test_concurrent_persistence_never_duplicates(db_session):
    payment = await _shopify_payment(db_session)
    await db_session.commit()

    async def worker():
        async with _TestSessionLocal() as s:
            pay = await s.get(Payment, payment.id)
            state = await persist_cashfree_payment(s, pay, CF_ID, Decimal("499"))
            await s.commit()
            return state

    states = await asyncio.gather(*[worker() for _ in range(6)])
    assert states.count(PersistState.INSERTED) == 1
    assert len(await _txn_rows(db_session, CF_ID)) == 1


# ----------------------------------------------------------------- matching


async def _shopify_order_with_cf_txn(db, number, cf_id=CF_ID, *, payment_type=PaymentType.PREPAID):
    order = await _order(
        db, number, txn="shopify-" + number, provider="shopify", payment_type=payment_type
    )
    await _add_txn(db, order, gateway="cashfree", txn_id=cf_id)
    return order


async def test_exact_cashfree_id_matches_shopify_paid_prepaid_order(db_session):
    order = await _shopify_order_with_cf_txn(db_session, "M1")
    ln = _line(txn=CF_ID, ref=MERCHANT_REF)
    assert await _match(db_session, ln) == 1
    assert ln.matched_order_id == order.id and ln.match_method == "txn_id"


async def test_wrong_gateway_transaction_does_not_match(db_session):
    order = await _order(db_session, "M2", txn="shopify-M2", provider="shopify")
    await _add_txn(db_session, order, gateway="shopify", txn_id=CF_ID)
    ln = _line(txn=CF_ID)
    assert await _match(db_session, ln) == 0


async def test_shopify_payment_id_is_not_matched_as_a_cashfree_id(db_session):
    await _order(db_session, "M3", txn="123456789", provider="shopify")
    ln = _line(txn="123456789")
    assert await _match(db_session, ln) == 0


async def test_ambiguous_cashfree_id_is_rejected(db_session):
    await _order(db_session, "M4A", txn=CF_ID, provider="cashfree")
    await _shopify_order_with_cf_txn(db_session, "M4B")
    ln = _line(txn=CF_ID)
    assert await _match(db_session, ln) == 0
    assert ln.matched_order_id is None


async def test_prepaid_validation_still_enforced(db_session):
    await _shopify_order_with_cf_txn(db_session, "M5", payment_type=PaymentType.COD)
    ln = _line(txn=CF_ID)
    assert await _match(db_session, ln) == 0


async def test_shopify_order_id_collision_protection_intact(db_session):
    await _order(db_session, "M6", txn="555", provider="shopify")
    assert await _match(db_session, _line(txn="555")) == 0


async def test_refund_resolves_through_parent_matched_via_cashfree_transaction(db_session):
    order = await _shopify_order_with_cf_txn(db_session, "R1")
    pay = _line(txn=CF_ID, ref=MERCHANT_REF)
    refund = _line(txn=CF_ID, ref=MERCHANT_REF, event_type="REFUND", net="-100.00", refund="100.00")
    assert await _match(db_session, pay, refund) == 2
    assert refund.matched_order_id == order.id
    assert refund.match_method == "refund_pay_id"


async def test_refund_with_unmatched_parent_stays_unmatched(db_session):
    await _shopify_order_with_cf_txn(db_session, "R2", cf_id="9000000002")
    refund = _line(txn=CF_ID, event_type="REFUND", net="-100.00", refund="100.00")
    assert await _match(db_session, refund) == 0
    assert refund.matched_order_id is None


async def test_refund_with_conflicting_reference_is_rejected(db_session):
    await _shopify_order_with_cf_txn(db_session, "R3")
    pay = _line(txn=CF_ID, ref=MERCHANT_REF)
    refund = _line(txn=CF_ID, ref="ShDIFFERENT000000001", event_type="REFUND", net="-1.00")
    assert await _match(db_session, pay, refund) == 1
    assert refund.matched_order_id is None


async def test_refund_alone_does_not_settle_the_order(db_session):
    from app.db.session import get_db
    from app.main import app

    from tests.telecalling_test_utils import bearer_client
    from tests.test_prepaid_remittance_reconciliation import D, _records, _user

    user = await _user(db_session, "cf-refund@example.com")
    order = await _shopify_order_with_cf_txn(db_session, "R4")
    refund = _line(txn=CF_ID, event_type="REFUND", net="-100.00", refund="100.00")
    db_session.add(refund)
    await db_session.flush()
    refund.matched_order_id = order.id
    await db_session.commit()
    async with bearer_client(app, get_db, db_session, user.id) as client:
        rows, _ = await _records(client, q="R4")
    app.dependency_overrides.clear()
    assert D(rows[0]["actual_settlement"]) == D("0")
    assert rows[0]["status"] not in ("matched", "excess")
    assert (await db_session.get(GatewaySettlementLine, refund.id)).matched_order_id == order.id


# ------------------------------------------- large lists, pagination, errors


def _receipt(pid) -> str:
    return json.dumps({"payment_id": pid})


async def _sync_pages(db, pages):
    """Run one full orders sync over several stubbed pages. `pages` items are
    `(nodes, next_cursor)` tuples or an exception to raise for that request."""
    responses = []
    for page in pages:
        if isinstance(page, Exception):
            responses.append(page)
            continue
        nodes, next_cursor = page
        resp = _orders_response("0")
        resp["orders"]["edges"] = [{"node": n} for n in nodes]
        resp["orders"]["pageInfo"] = {
            "hasNextPage": next_cursor is not None,
            "endCursor": next_cursor,
        }
        responses.append(resp)
    stub = _StubClient(responses)
    register_adapter(ShopifyAdapter(client=stub))
    integration = (await db.execute(select(Integration))).scalars().first()
    if integration is None:
        integration = await _make_shopify_integration(db)
    job = await SyncService(db).run_sync(
        integration_id=integration.id, sync_type=SyncType.FULL, entity_type="orders"
    )
    return job, stub


async def test_order_with_more_than_ten_transactions_loses_none(db_session):
    noise = [_tx(status="FAILURE", receiptJson=None) for _ in range(9)]
    noise += [_tx(gateway="manual", receiptJson=None) for _ in range(4)]
    successes = [_tx(receiptJson=_receipt(1000 + i)) for i in range(12)]
    txns = noise + successes  # 25 transactions, the 12 real ones all after the 10th
    job, _ = await _sync_pages(db_session, [([_node("900", txns)], None)])
    assert job.status == "completed"
    ids = sorted(r.gateway_transaction_id for r in await _txn_rows(db_session))
    assert ids == sorted(str(1000 + i) for i in range(12))


async def test_orders_pagination_persists_every_pages_transactions(db_session):
    page1 = [_node("910", [_tx(receiptJson=_receipt(5101))])]
    page2 = [_node("911", [_tx(receiptJson=_receipt(5102))])]
    job, stub = await _sync_pages(db_session, [(page1, "cursor-1"), (page2, None)])
    assert job.status == "completed"
    assert [c["after"] for c in stub.calls] == [None, "cursor-1"]  # cursor carried forward
    assert sorted(r.gateway_transaction_id for r in await _txn_rows(db_session)) == [
        "5101",
        "5102",
    ]


async def test_order_repeated_across_pages_creates_one_record(db_session):
    node = _node("920", [_tx(receiptJson=_receipt(5201))])
    job, _ = await _sync_pages(
        db_session, [([node], "cursor-1"), ([copy.deepcopy(node)], "cursor-2"), ([node], None)]
    )
    assert job.status == "completed"
    assert len(await _txn_rows(db_session)) == 1


async def test_api_error_during_pagination_keeps_earlier_pages_and_resumes_cleanly(db_session):
    from app.integrations.shopify.errors import ShopifyApiError

    node1 = _node("930", [_tx(receiptJson=_receipt(5301))])
    node2 = _node("931", [_tx(receiptJson=_receipt(5302))])
    failed, _ = await _sync_pages(
        db_session,
        [([node1], "cursor-1"), ShopifyApiError("boom", error_type="rate_limited")],
    )
    assert failed.status != "completed"
    after_failure = sorted(r.gateway_transaction_id for r in await _txn_rows(db_session))
    assert after_failure in ([], ["5301"])  # never a partial or corrupt row for page 2
    assert "5302" not in after_failure
    # a later full sync completes and ends with exactly one row per id
    ok, _ = await _sync_pages(db_session, [([node1], "cursor-1"), ([node2], None)])
    assert ok.status == "completed"
    assert sorted(r.gateway_transaction_id for r in await _txn_rows(db_session)) == [
        "5301",
        "5302",
    ]


@pytest.mark.parametrize("transactions", [None, [], "missing"])
async def test_missing_transaction_data_still_syncs_the_order(db_session, transactions):
    node = _node("940", None)
    if transactions != "missing":
        node["transactions"] = transactions
    job, _ = await _sync_pages(db_session, [([node], None)])
    assert job.status == "completed"
    assert await _txn_rows(db_session) == []
    order = await OrderRepository(db_session).get_by_source_external_id(
        source_system="shopify", external_id="940"
    )
    assert order is not None
    assert len(await PaymentRepository(db_session).list_for_order(order.id)) == 1


async def test_synced_large_order_reconciles_end_to_end(db_session):
    txns = [_tx(status="FAILURE", receiptJson=None) for _ in range(11)]
    txns.append(_tx(receiptJson=_receipt(5401)))  # the 12th transaction
    await _sync_pages(db_session, [([_node("950", txns)], None)])
    order = await OrderRepository(db_session).get_by_source_external_id(
        source_system="shopify", external_id="950"
    )
    pay = _line(txn="5401", ref=MERCHANT_REF)
    refund = _line(txn="5401", ref=MERCHANT_REF, event_type="REFUND", net="-50.00", refund="50.00")
    assert await _match(db_session, pay, refund) == 2
    assert pay.matched_order_id == order.id and pay.match_method == "txn_id"
    assert refund.matched_order_id == order.id and refund.match_method == "refund_pay_id"
