"""TEMPORARY diagnostic (app.services.cashfree_webhook_diagnostics) --
tests that it reports only an explicit allowlist of field NAMES, never
values, persists nothing, and does not change the live webhook's own
signature verification / deduplication / acknowledgement behavior.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging

import pytest
from app.core.config import settings
from app.integrations.cashfree.normalizer import RECOGNIZED_WEBHOOK_TYPES
from app.integrations.shopify.live_webhooks import _HANDLERS
from app.models.integration import WebhookEvent
from app.models.payment import Payment, PaymentTransaction
from app.services.cashfree_webhook_diagnostics import (
    log_cashfree_payload_shape,
    register_cashfree_diagnostic_handlers,
)
from sqlalchemy.ext.asyncio import AsyncSession

from tests.test_shopify_live_mode import _count

pytestmark = pytest.mark.asyncio

_SECRET = "cashfree-diagnostic-secret"


@pytest.fixture(autouse=True)
def _live(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "SHOPIFY_LIVE_MODE", True)
    monkeypatch.setattr(settings, "CASHFREE_CLIENT_SECRET", _SECRET)


def _signed(body: bytes, timestamp: str = "1700000000000") -> dict:
    digest = hmac.new(_SECRET.encode(), timestamp.encode() + body, hashlib.sha256).digest()
    return {
        "x-webhook-signature": base64.b64encode(digest).decode(),
        "x-webhook-timestamp": timestamp,
        "Content-Type": "application/json",
    }


def test_handler_is_registered_for_every_recognized_event_type() -> None:
    register_cashfree_diagnostic_handlers()
    for topic in RECOGNIZED_WEBHOOK_TYPES:
        assert _HANDLERS[topic] is log_cashfree_payload_shape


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
        await log_cashfree_payload_shape(db_session, "PAYMENT_FAILED_WEBHOOK", {"type": "PAYMENT_FAILED_WEBHOOK"})
    assert "cashfree_live_webhook_correlation_field_presence" in caplog.text


@pytest.mark.parametrize("event_type", sorted(RECOGNIZED_WEBHOOK_TYPES))
async def test_endpoint_still_acks_200_and_stores_nothing_for_every_recognized_type(
    db_session: AsyncSession, client, caplog: pytest.LogCaptureFixture, event_type: str
) -> None:
    payload = {
        "type": event_type,
        "data": {
            "order": {"order_id": "1001"},
            "payment": {"cf_payment_id": 42, "payment_amount": 599},
        },
    }
    body = json.dumps(payload).encode()
    with caplog.at_level(logging.INFO):
        response = await client.post(
            "/api/v1/webhooks/cashfree/payment", content=body, headers=_signed(body)
        )
    assert response.status_code == 200
    assert await _count(db_session, WebhookEvent) == 0
    assert await _count(db_session, Payment) == 0
    assert await _count(db_session, PaymentTransaction) == 0
    assert "cashfree_live_webhook_correlation_field_presence" in caplog.text
