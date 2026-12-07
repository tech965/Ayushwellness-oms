"""Historical Shopify -> Cashfree payment id backfill (`run_backfill`).
Synthetic data only; the Shopify client is a fake -- nothing leaves the process."""

from __future__ import annotations

import asyncio
import copy
import importlib.util
import json
import logging
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from app.integrations.shopify.errors import ShopifyApiError
from app.integrations.shopify.normalizer import ShopifyOrderNormalizer
from app.models.payment import PaymentTransaction
from app.services.order_service import OrderService
from sqlalchemy import func, select

from tests.conftest import _TestSessionLocal
from tests.test_shopify_sync import _orders_response

SCRIPT = (
    Path(__file__).resolve().parents[1] / "scripts" / "backfill_shopify_cashfree_transactions.py"
)
_spec = importlib.util.spec_from_file_location("backfill_cf", SCRIPT)
backfill = importlib.util.module_from_spec(_spec)
sys.modules["backfill_cf"] = backfill
_spec.loader.exec_module(backfill)

NOW = datetime(2026, 12, 5, tzinfo=UTC)


def _tx(payment_id=None, **over):
    base = {
        "gateway": "Cashfree",
        "kind": "SALE",
        "status": "SUCCESS",
        "authorizationCode": "ShSYNTHETIC0000000001",
        "receiptJson": json.dumps({"payment_id": payment_id}) if payment_id else None,
        "amountSet": {"shopMoney": {"amount": "499.00"}},
    }
    base.update(over)
    return base


def _node(order_id: str, *, created="2026-12-01T00:00:00Z", gateways=("Cashfree",)) -> dict:
    node = copy.deepcopy(_orders_response(order_id)["orders"]["edges"][0]["node"])
    node["paymentGatewayNames"] = list(gateways)
    node["createdAt"] = created
    return node


async def _seed(db, order_id: str, **kw):
    """An order synced BEFORE the transaction mapping existed (no transactions)."""
    data = ShopifyOrderNormalizer().normalize(_node(order_id, **kw))
    order, _ = await OrderService(db).upsert_synced_order(**data)
    await db.commit()
    return order


class FakeShopify:
    def __init__(self, txns_by_order: dict[str, list], *, fail_batches=()):
        self.txns = txns_by_order
        self.fail_batches = set(fail_batches)
        self.calls: list[list[str]] = []

    async def execute(self, query, variables=None):
        assert "customer" not in query and "email" not in query  # no PII requested
        assert "transactions(" not in query  # never truncated by a `first` argument
        ids = variables["ids"]
        self.calls.append(ids)
        if len(self.calls) in self.fail_batches:
            raise ShopifyApiError("throttled", error_type="rate_limited", status_code=429)
        nodes = []
        for gid in ids:
            ext = gid.rsplit("/", 1)[1]
            if ext in self.txns:
                nodes.append({"id": gid, "transactions": self.txns[ext]})
            else:
                nodes.append(None)
        return {"nodes": nodes}


async def _count(db):
    return (await db.execute(select(func.count()).select_from(PaymentTransaction))).scalar_one()


async def _run(client, **kw):
    kw.setdefault("sleep_seconds", 0)
    kw.setdefault("now", NOW)
    return await backfill.run_backfill(_TestSessionLocal, client, **kw)


async def test_dry_run_writes_nothing_and_reports_eligible(db_session):
    await _seed(db_session, "1001")
    await _seed(db_session, "1002")
    client = FakeShopify({"1001": [_tx("111")], "1002": [_tx("222"), _tx("333")]})
    summary = await _run(client)  # default: dry run
    assert summary.mode == "dry_run"
    assert summary.orders_inspected == 2
    assert summary.cashfree_transactions_found == 3
    assert summary.payment_ids_extracted == 3
    assert summary.eligible_for_insertion == 3 and summary.inserted == 0
    assert await _count(db_session) == 0


async def test_execute_inserts_and_is_idempotent(db_session):
    await _seed(db_session, "1003")
    client = FakeShopify({"1003": [_tx("444")]})
    first = await _run(client, execute=True)
    assert first.mode == "execute" and first.inserted == 1
    assert await _count(db_session) == 1
    second = await _run(client, execute=True, include_resolved=True)
    assert second.inserted == 0 and second.already_present == 1
    assert await _count(db_session) == 1
    # default run skips resolved orders without calling Shopify at all
    calls_before = len(client.calls)
    third = await _run(client, execute=True)
    assert third.orders_skipped_already_resolved == 1
    assert len(client.calls) == calls_before


async def test_batches_are_respected(db_session):
    for n in range(5):
        await _seed(db_session, f"20{n}")
    client = FakeShopify({f"20{n}": [_tx(f"50{n}")] for n in range(5)})
    summary = await _run(client, batch_size=2)
    assert [len(c) for c in client.calls] == [2, 2, 1]
    assert summary.orders_inspected == 5 and summary.eligible_for_insertion == 5


async def test_sleep_between_batches(db_session, monkeypatch):
    for n in range(3):
        await _seed(db_session, f"30{n}")
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    await _run(FakeShopify({}), batch_size=1, sleep_seconds=0.7)
    assert sleeps == [0.7, 0.7, 0.7]


async def test_rate_limited_batch_is_counted_and_run_continues(db_session):
    for n in range(3):
        await _seed(db_session, f"40{n}")
    client = FakeShopify({f"40{n}": [_tx(f"60{n}")] for n in range(3)}, fail_batches={2})
    summary = await _run(client, batch_size=1, execute=True)
    assert summary.shopify_api_errors == 1
    assert summary.orders_inspected == 2 and summary.inserted == 2
    assert not summary.aborted_after_repeated_api_errors


async def test_repeated_api_failures_abort_safely(db_session):
    for n in range(8):
        await _seed(db_session, f"50{n}")
    client = FakeShopify({}, fail_batches=set(range(1, 20)))
    summary = await _run(client, batch_size=1, execute=True)
    assert summary.aborted_after_repeated_api_errors is True
    assert summary.shopify_api_errors == backfill.MAX_CONSECUTIVE_API_ERRORS
    assert await _count(db_session) == 0


async def test_orders_older_than_window_are_skipped_not_fetched(db_session):
    await _seed(db_session, "1010", created="2026-08-01T00:00:00Z")
    await _seed(db_session, "1011", created="2026-12-01T00:00:00Z")
    client = FakeShopify({"1010": [_tx("710")], "1011": [_tx("711")]})
    summary = await _run(client)
    assert summary.orders_outside_window == 1
    assert summary.orders_inspected == 1
    assert [gid.rsplit("/", 1)[1] for call in client.calls for gid in call] == ["1011"]


async def test_window_never_exceeds_60_days(db_session):
    await _seed(db_session, "1012", created="2026-09-20T00:00:00Z")  # 76 days before NOW
    summary = await _run(FakeShopify({"1012": [_tx("712")]}), window_days=365)
    assert summary.orders_outside_window == 1 and summary.orders_inspected == 0


async def test_summary_classifies_unusable_transactions(db_session):
    await _seed(db_session, "1020")
    txns = [
        _tx(),  # no payment id
        _tx("1", status="FAILURE"),
        _tx("2", gateway="manual"),
        _tx("3", receiptJson="{broken"),
        _tx("4"),
    ]
    summary = await _run(FakeShopify({"1020": txns}))
    assert summary.missing_payment_ids == 1
    assert summary.invalid_status == 1
    assert summary.unsupported_transactions == 1
    assert summary.invalid_receipt_json == 1
    assert summary.payment_ids_extracted == 1
    assert summary.cashfree_transactions_found == 4


async def test_order_missing_in_shopify_is_counted(db_session):
    await _seed(db_session, "1030")
    summary = await _run(FakeShopify({}))
    assert summary.orders_not_returned_by_shopify == 1 and summary.orders_inspected == 0


async def test_id_already_attached_to_another_payment_is_a_conflict(db_session):
    await _seed(db_session, "1040")
    await _seed(db_session, "1041")
    client = FakeShopify({"1040": [_tx("900")], "1041": [_tx("900")]})
    summary = await _run(client, execute=True)
    assert summary.inserted == 1 and summary.conflicts == 1
    assert await _count(db_session) == 1


async def test_non_prepaid_orders_are_not_considered(db_session):
    await _seed(db_session, "1050", gateways=("Cash on Delivery (COD)",))
    summary = await _run(FakeShopify({"1050": [_tx("910")]}))
    assert summary.orders_inspected == 0


async def test_no_personal_data_or_receipts_are_logged_or_printed(db_session, caplog, capsys):
    await _seed(db_session, "1060")
    caplog.set_level(logging.DEBUG)
    summary = await _run(FakeShopify({"1060": [_tx("123456789")]}), execute=True)
    print(backfill._render(summary))
    # Application output only: DB-driver debug logging echoes bound INSERT
    # parameters by design and is not something this code emits.
    app_logs = " ".join(
        r.getMessage() + str(r.__dict__.get("extra", ""))
        for r in caplog.records
        if not r.name.startswith(("aiosqlite", "sqlalchemy"))
    )
    out = capsys.readouterr().out + app_logs
    for secret in ("123456789", "receiptJson", '"payment_id"', "ShSYNTHETIC0000000001"):
        assert secret not in out


async def test_backfill_retrieves_all_transactions_of_a_large_order(db_session):
    await _seed(db_session, "1070")
    txns = [_tx(status="FAILURE") for _ in range(11)]  # 11 non-sales first
    txns += [_tx(str(8000 + i)) for i in range(12)]  # 12 real Cashfree sales after them
    summary = await _run(FakeShopify({"1070": txns}), execute=True)
    assert summary.payment_ids_extracted == 12 and summary.inserted == 12
    assert await _count(db_session) == 12


async def test_batch_size_is_capped_at_the_supported_maximum(db_session, monkeypatch):
    monkeypatch.setattr(backfill, "MAX_BATCH_SIZE", 3)
    for n in range(7):
        await _seed(db_session, f"71{n}")
    client = FakeShopify({f"71{n}": [_tx(f"81{n}")] for n in range(7)})
    summary = await _run(client, batch_size=500)
    assert [len(c) for c in client.calls] == [3, 3, 1]
    assert summary.orders_inspected == 7


@pytest.mark.parametrize("transactions", [None, [], "missing"])
async def test_missing_transaction_data_is_handled(db_session, transactions):
    await _seed(db_session, "1080")

    class Client:
        async def execute(self, query, variables=None):
            node = {"id": variables["ids"][0]}
            if transactions != "missing":
                node["transactions"] = transactions
            return {"nodes": [node]}

    summary = await _run(Client(), execute=True)
    assert summary.orders_inspected == 1
    assert summary.cashfree_transactions_found == 0 and summary.inserted == 0
    assert await _count(db_session) == 0


async def test_error_on_a_later_batch_keeps_earlier_batches_and_rerun_resumes(db_session):
    for n in range(4):
        await _seed(db_session, f"72{n}")
    txns = {f"72{n}": [_tx(f"82{n}")] for n in range(4)}
    first = await _run(FakeShopify(txns, fail_batches={2}), batch_size=2, execute=True)
    assert first.inserted == 2 and first.shopify_api_errors == 1
    assert await _count(db_session) == 2
    second = await _run(FakeShopify(txns), batch_size=2, execute=True)
    assert second.inserted == 2  # only the batch that failed is picked up
    assert second.orders_skipped_already_resolved == 2
    assert await _count(db_session) == 4
