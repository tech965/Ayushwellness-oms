"""TEMPORARY diagnostic -- investigates the Fastrr/Cashfree/Shopify order-
matching gap (0 of 539 settlement lines auto-matched in production; see
the read-only investigation this change implements Stage 1 of).

In API-first (live) mode, Cashfree's payment webhook payload is verified
then discarded entirely (`app.integrations.shopify.live_webhooks`'s own
docstring) -- no handler is registered for any Cashfree event type, so
nothing about `data`/`data.order`/`data.payment` is ever inspected. This
registers one, to determine whether a Shopify-traceable correlation
identifier is present on a real Fastrr-routed PAYMENT_SUCCESS_WEBHOOK
delivery -- without ever logging a value, customer/payment detail, or
the raw payload, and without persisting anything to Postgres, Redis, a
file or a task argument. One `logger.info` call per delivery is the only
effect.

Field presence is reported against a fixed, explicit allowlist of
plausible correlation-relevant field names (per Cashfree's documented
webhook schema) -- never the payload's actual key names, which could
include anything.

REMOVAL CONDITION: delete this file and the two lines registering it in
`app.api.v1.webhooks.cashfree` once one real Fastrr-order
PAYMENT_SUCCESS_WEBHOOK delivery has been inspected via this log line.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.integrations.cashfree.normalizer import RECOGNIZED_WEBHOOK_TYPES
from app.integrations.shopify.live_webhooks import register_live_handler

logger = get_logger(__name__)

# Only these field names are ever reported, and only as True/False
# (present or absent) -- never the value behind them. Drawn from
# Cashfree's documented payment-webhook schema (`data.order`, `data.
# payment`, `data.payment_gateway_details`): the fields most likely to
# carry a correlation identifier back to the order that initiated
# checkout, if one survives the Fastrr/Cashfree hop at all.
_ORDER_FIELD_ALLOWLIST = ("order_id", "order_tags")
_PAYMENT_FIELD_ALLOWLIST = ("cf_payment_id", "payment_group", "bank_reference", "auth_id")
_GATEWAY_DETAILS_FIELD_ALLOWLIST = (
    "gateway_name",
    "gateway_order_id",
    "gateway_payment_id",
    "gateway_settlement",
)


def _presence(section: Any, allowlist: tuple[str, ...]) -> dict[str, bool]:
    if not isinstance(section, dict):
        return {name: False for name in allowlist}
    return {name: name in section for name in allowlist}


async def log_cashfree_payload_shape(
    session: AsyncSession, topic: str, payload: dict[str, Any]
) -> None:
    data = payload.get("data") if isinstance(payload, dict) else None
    order = (data or {}).get("order") if isinstance(data, dict) else None
    payment = (data or {}).get("payment") if isinstance(data, dict) else None
    gateway_details = (
        (data or {}).get("payment_gateway_details") if isinstance(data, dict) else None
    )
    logger.info(
        "cashfree_live_webhook_correlation_field_presence",
        topic=topic,
        order_fields=_presence(order, _ORDER_FIELD_ALLOWLIST),
        payment_fields=_presence(payment, _PAYMENT_FIELD_ALLOWLIST),
        gateway_detail_fields=_presence(gateway_details, _GATEWAY_DETAILS_FIELD_ALLOWLIST),
    )


def register_cashfree_diagnostic_handlers() -> None:
    for topic in RECOGNIZED_WEBHOOK_TYPES:
        register_live_handler(topic, log_cashfree_payload_shape)
