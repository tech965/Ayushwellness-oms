"""Classifies a Cashfree Payments API failure into the `error_type`
vocabulary `app.integrations.retry` already knows how to schedule
retries for — the same role `app.integrations.shiprocket.errors` plays
for Shiprocket.
"""

from __future__ import annotations

from typing import Any

import httpx


class CashfreeApiError(Exception):
    """`cashfree_code`/`cashfree_error_type`/`cashfree_message` are the
    `code`/`type`/`message` fields from Cashfree's own documented error
    body (e.g. `{"code": "authentication_failed", "type": "authentication_error",
    "message": "..."}`), kept individually -- never the raw response body
    (which could carry fields beyond this known-safe set) and never any
    request/auth header or credential value.
    """

    def __init__(
        self,
        message: str,
        *,
        error_type: str,
        status_code: int | None = None,
        cashfree_code: str | None = None,
        cashfree_error_type: str | None = None,
        cashfree_message: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.error_type = error_type
        self.status_code = status_code
        self.cashfree_code = cashfree_code
        self.cashfree_error_type = cashfree_error_type
        self.cashfree_message = cashfree_message

    @property
    def details(self) -> dict[str, Any]:
        """Structured, credential-free diagnostic fields for logging/
        reporting -- `status_code` always present; the Cashfree-native
        fields only when Cashfree's response body actually had them, so a
        malformed-URL 404 is never confused with a genuine credential
        rejection just because both once collapsed to the same generic text.
        """
        out: dict[str, Any] = {"status_code": self.status_code}
        if self.cashfree_code is not None:
            out["cashfree_code"] = self.cashfree_code
        if self.cashfree_error_type is not None:
            out["cashfree_error_type"] = self.cashfree_error_type
        if self.cashfree_message is not None:
            out["cashfree_message"] = self.cashfree_message
        return out


def _structured_fields(exc: httpx.HTTPStatusError) -> tuple[str | None, str | None, str | None]:
    """Extracts only `code`/`type`/`message` from Cashfree's documented
    error body -- `(code, type, message)`, each `None` when absent. The
    full body is intentionally discarded right after this: never stored,
    never logged, so an unexpected field (or one that happened to echo
    part of the request) can never leak through `CashfreeApiError`.
    """
    try:
        body = exc.response.json()
    except ValueError:
        return None, None, None
    if not isinstance(body, dict):
        return None, None, None
    code = body.get("code")
    error_type = body.get("type")
    message = body.get("message")
    return (
        str(code) if code is not None else None,
        str(error_type) if error_type is not None else None,
        str(message) if message is not None else None,
    )


def classify_http_error(exc: httpx.HTTPStatusError) -> CashfreeApiError:
    status = exc.response.status_code
    # Cashfree returns a JSON error body (`{"code", "message", "type"}` —
    # documented, e.g. `{"message": "order_id already exists", ...}`) on
    # every 4xx; best-effort only, since a truly malformed response body
    # must never crash error classification itself.
    cf_code, cf_type, cf_message = _structured_fields(exc)
    suffix = f" ({cf_message})" if cf_message else ""

    if status in (401, 403):
        return CashfreeApiError(
            f"Cashfree rejected the credentials{suffix}.",
            error_type="authentication_error",
            status_code=status,
            cashfree_code=cf_code,
            cashfree_error_type=cf_type,
            cashfree_message=cf_message,
        )
    if status == 404:
        return CashfreeApiError(
            f"Cashfree order/payment not found{suffix}.",
            error_type="not_found",
            status_code=status,
            cashfree_code=cf_code,
            cashfree_error_type=cf_type,
            cashfree_message=cf_message,
        )
    if status == 409:
        return CashfreeApiError(
            f"Cashfree order_id conflict{suffix}.",
            error_type="conflict",
            status_code=status,
            cashfree_code=cf_code,
            cashfree_error_type=cf_type,
            cashfree_message=cf_message,
        )
    if status == 422 or status == 400:
        return CashfreeApiError(
            f"Cashfree rejected the request payload{suffix}.",
            error_type="validation_error",
            status_code=status,
            cashfree_code=cf_code,
            cashfree_error_type=cf_type,
            cashfree_message=cf_message,
        )
    if status == 429:
        return CashfreeApiError(
            "Cashfree rate limit exceeded (429).",
            error_type="http_429",
            status_code=status,
            cashfree_code=cf_code,
            cashfree_error_type=cf_type,
            cashfree_message=cf_message,
        )
    if 500 <= status < 600:
        return CashfreeApiError(
            f"Cashfree API returned a server error ({status}).",
            error_type=f"http_{status}" if status in (500, 502, 503, 504) else "http_500",
            status_code=status,
            cashfree_code=cf_code,
            cashfree_error_type=cf_type,
            cashfree_message=cf_message,
        )
    return CashfreeApiError(
        f"Cashfree API returned an unexpected status ({status}){suffix}.",
        error_type="permanent_error",
        status_code=status,
        cashfree_code=cf_code,
        cashfree_error_type=cf_type,
        cashfree_message=cf_message,
    )


def classify_transport_error(exc: httpx.TransportError) -> CashfreeApiError:
    if isinstance(exc, httpx.TimeoutException):
        return CashfreeApiError("Timed out contacting Cashfree.", error_type="timeout")
    return CashfreeApiError(f"Network error contacting Cashfree: {exc}", error_type="network_error")
