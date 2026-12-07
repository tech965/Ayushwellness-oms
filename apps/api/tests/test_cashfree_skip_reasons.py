"""`sync_transactions` must say WHY rows were skipped, without changing which
rows are skipped. Synthetic rows only."""

from __future__ import annotations

from decimal import Decimal

import pytest
from app.integrations.cashfree.client import CashfreeClient
from app.services.cashfree_sync_service import (
    CashfreeSyncService,
    skip_reason_key,
)

from tests.test_cashfree_sync import (  # noqa: F401 - autouse fixture: fake credentials
    _FROM,
    _TO,
    _configure_cashfree,
    _make_order,
    _paginated_stub,
    _recon_row,
)


async def _run(db, monkeypatch, rows):
    fake, _ = _paginated_stub([rows])
    monkeypatch.setattr(CashfreeClient, "get_reconciliation", fake)
    return await CashfreeSyncService(db).sync_transactions(_FROM, _TO)


@pytest.mark.asyncio
async def test_every_skip_condition_gets_its_own_reason(db_session, monkeypatch):
    await _make_order(db_session, order_number="#SKIP1", total_amount=Decimal("500.00"))
    no_amount = _recon_row(order_id="SKIP1", cf_payment_id="P-NOAMT")
    del no_amount["payment_amount"]
    wrong_currency = _recon_row(order_id="SKIP1", cf_payment_id="P-CUR")
    wrong_currency["payment_currency"] = "USD"
    rows = [
        _recon_row(order_id="SKIP1", cf_payment_id="P-REF", event_type="REFUND"),
        _recon_row(order_id="", cf_payment_id="P-NOORDER"),
        _recon_row(order_id="DOES-NOT-EXIST", cf_payment_id="P-UNK"),
        _recon_row(order_id="SKIP1", cf_payment_id="P-STAT", status="SOMETHING_NEW"),
        no_amount,
        _recon_row(order_id="SKIP1", cf_payment_id="P-AMT", amount="1.00"),
        wrong_currency,
    ]
    result = await _run(db_session, monkeypatch, rows)
    assert result.applied == 0 and result.failures == 0
    assert result.skip_reasons == {
        "non_payment_event": 1,
        "missing_order_id": 1,
        "unknown_cashfree_order": 1,
        "unrecognized_payment_status": 1,
        "amount_missing_in_row": 1,
        "amount_mismatch": 1,
        "currency_mismatch": 1,
    }
    assert result.skipped == sum(result.skip_reasons.values()) == 7


@pytest.mark.asyncio
async def test_already_paid_is_a_reason_and_applied_rows_are_not_counted(db_session, monkeypatch):
    await _make_order(db_session, order_number="#SKIP2", total_amount=Decimal("500.00"))
    first = await _run(
        db_session, monkeypatch, [_recon_row(order_id="SKIP2", cf_payment_id="P-OK")]
    )
    assert first.applied == 1 and first.skipped == 0 and first.skip_reasons == {}

    later_failure = _recon_row(order_id="SKIP2", cf_payment_id="P-LATE", status="FAILED")
    second = await _run(db_session, monkeypatch, [later_failure])
    assert second.skip_reasons == {"payment_already_paid": 1}
    assert second.skipped == 1


@pytest.mark.asyncio
async def test_reasons_travel_into_the_stored_step_summary(db_session, monkeypatch):
    result = await _run(db_session, monkeypatch, [_recon_row(order_id="NOPE", cf_payment_id="P-X")])
    dumped = result.model_dump()
    assert dumped["skip_reasons"] == {"unknown_cashfree_order": 1}
    # labels only: no ids or amounts in what gets stored
    assert "NOPE" not in str(dumped["skip_reasons"]) and "P-X" not in str(dumped["skip_reasons"])


@pytest.mark.parametrize(
    ("reason", "key"),
    [
        ("unknown_cashfree_order", "unknown_cashfree_order"),
        ("unrecognized_payment_status:WEIRD", "unrecognized_payment_status"),
        ("unrecognized_payment_status:None", "unrecognized_payment_status"),
        ("amount_mismatch:expected=500.00:received=None", "amount_missing_in_row"),
        ("amount_mismatch:expected=500.00:received=1.00", "amount_mismatch"),
        ("currency_mismatch:expected=INR:received=USD", "currency_mismatch"),
        ("payment_already_paid", "payment_already_paid"),
        ("brand_new_reason", "other"),
        (None, "other"),
    ],
)
def test_skip_reason_key_mapping(reason, key):
    assert skip_reason_key(reason) == key
