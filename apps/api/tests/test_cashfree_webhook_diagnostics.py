"""TEMPORARY diagnostic (app.services.cashfree_webhook_diagnostics) --
tests that it reports only an explicit allowlist of field NAMES, never
values, persists nothing, and does not change the live webhook's own
signature verification / deduplication / acknowledgement behavior.

Dispatch is a direct call inside `app.api.v1.webhooks.cashfree` (not the
`SHOPIFY_LIVE_MODE`-gated `process_live_webhook` dispatch) -- production
evidence showed the live-mode-gated version never ran because that
deployment's payment webhook took the non-live-mode path. These tests
cover both modes, plus the invalid-signature case.
"""

from __future__ import annotations

import logging

import pytest
from app.core.config import settings
from app.models.integration import WebhookEvent
from app.models.payment import Payment, PaymentTransaction
from app.services.cashfree_webhook_diagnostics import log_cashfree_payload_shape
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests.test_cashfree_webhooks import (
    _SECRET,
    _make_cashfree_integration,
    _post,
    _webhook_payload,
)
from tests.test_shopify_live_mode import _count

pytestmark = pytest.mark.asyncio

_DIAGNOSTIC_EVENT = "cashfree_live_webhook_correlation_field_presence"


async def test_logs_only_allowlisted_field_names_never_values(
    db_session: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    payload = {
        "type": "PAYMENT_SUCCESS_WEBHOOK",
        "data": {
            "order": {"order_id": "Shkpsocw1795199900494", "order_tags": "vip,wholesale"},
            "payment": {
                "cf_payment_id": 7052368629,
                "bank_reference": "HDFCH01425987953",
                "auth_id": "AUTH998877",
            },
            "payment_gateway_details": {
                "gateway_name": "FASTRR",
                "gateway_order_id": "abc123",
                "gateway_settlement": "CASHFREE",
            },
            "customer_details": {"customer_phone": "9876543210", "customer_email": "x@y.com"},
        },
    }
    with caplog.at_level(logging.INFO):
        await log_cashfree_payload_shape(db_session, "PAYMENT_SUCCESS_WEBHOOK", payload)

    text = caplog.text
    # Values must never appear.
    for secret_value in (
        "Shkpsocw1795199900494",
        "7052368629",
        "HDFCH01425987953",
        "AUTH998877",
        "abc123",
        "9876543210",
        "x@y.com",
        "vip,wholesale",
    ):
        assert secret_value not in text
    # Only the allowlisted field NAMES, as presence booleans, are reported.
    for field_name in (
        "order_id",
        "order_tags",
        "cf_payment_id",
        "bank_reference",
        "auth_id",
        "gateway_name",
        "gateway_order_id",
        "gateway_settlement",
    ):
        assert field_name in text
    # Removed fields must never appear, in any form.
    assert "order_note" not in text
    assert "gateway_reference_name" not in text
    # customer_details is never inspected at all -- not even its field names.
    assert "customer_phone" not in text and "customer_email" not in text


async def test_missing_sections_report_all_absent_without_raising(
    db_session: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO):
        await log_cashfree_payload_shape(
            db_session, "PAYMENT_FAILED_WEBHOOK", {"type": "PAYMENT_FAILED_WEBHOOK"}
        )
    assert _DIAGNOSTIC_EVENT in caplog.text


async def test_diagnostic_runs_in_live_mode(
    db_session: AsyncSession, client: AsyncClient, caplog: pytest.LogCaptureFixture, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "SHOPIFY_LIVE_MODE", True)
    monkeypatch.setattr(settings, "CASHFREE_CLIENT_SECRET", _SECRET)
    payload = _webhook_payload(
        event_type="PAYMENT_SUCCESS_WEBHOOK",
        order_id="1001",
        cf_payment_id="pay_1",
        payment_status="SUCCESS",
    )
    with caplog.at_level(logging.INFO):
        response = await _post(client, payload)
    assert response.status_code == 200
    assert _DIAGNOSTIC_EVENT in caplog.text
    # Live mode's own no-persistence guarantee is unaffected by this change.
    assert await _count(db_session, WebhookEvent) == 0
    assert await _count(db_session, Payment) == 0
    assert await _count(db_session, PaymentTransaction) == 0


async def test_diagnostic_runs_in_non_live_mode_on_the_exact_production_scenario(
    db_session: AsyncSession, client: AsyncClient, caplog: pytest.LogCaptureFixture, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "SHOPIFY_LIVE_MODE", False)
    monkeypatch.setattr(settings, "CASHFREE_CLIENT_SECRET", _SECRET)
    await _make_cashfree_integration(db_session)
    # The exact production scenario: an order_id Cashfree reports that
    # this OMS cannot resolve (unknown_cashfree_order). The diagnostic
    # must still run -- that's precisely the delivery it was missing.
    payload = _webhook_payload(
        event_type="PAYMENT_SUCCESS_WEBHOOK",
        order_id="Shkpsocw1795199900494",
        cf_payment_id="pay_1",
        payment_status="SUCCESS",
    )
    with caplog.at_level(logging.INFO):
        response = await _post(client, payload)
    assert response.status_code == 200
    assert _DIAGNOSTIC_EVENT in caplog.text


async def test_invalid_signature_does_not_invoke_the_diagnostic(
    db_session: AsyncSession, client: AsyncClient, caplog: pytest.LogCaptureFixture, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "CASHFREE_CLIENT_SECRET", _SECRET)
    payload = _webhook_payload(
        event_type="PAYMENT_SUCCESS_WEBHOOK",
        order_id="1001",
        cf_payment_id="pay_1",
        payment_status="SUCCESS",
    )
    with caplog.at_level(logging.INFO):
        response = await _post(client, payload, signature="not-a-valid-signature")
    assert response.status_code == 401
    assert _DIAGNOSTIC_EVENT not in caplog.text
