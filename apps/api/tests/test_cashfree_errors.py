"""`app.integrations.cashfree.errors.classify_http_error` -- focused unit
tests for structured diagnostic fields on authentication failures (401/403),
with and without Cashfree's documented `{"code", "type", "message"}` error
body. No network call, no real credentials.
"""

from __future__ import annotations

import httpx
import pytest
from app.integrations.cashfree.errors import CashfreeApiError, classify_http_error

_REQUEST = httpx.Request("POST", "https://api.cashfree.com/pg/recon")


def _error(status_code: int, json_body: object | None) -> httpx.HTTPStatusError:
    response = httpx.Response(status_code, json=json_body, request=_REQUEST)
    return httpx.HTTPStatusError("boom", request=_REQUEST, response=response)


@pytest.mark.parametrize("status_code", [401, 403])
def test_structured_auth_error_preserves_cashfree_fields(status_code: int) -> None:
    exc = classify_http_error(
        _error(
            status_code,
            {
                "code": "authentication_failed",
                "type": "authentication_error",
                "message": "invalid credentials",
            },
        )
    )
    # Behavior preserved: still classified as authentication_error, still a
    # CashfreeApiError, still the same human-readable message shape.
    assert isinstance(exc, CashfreeApiError)
    assert exc.error_type == "authentication_error"
    assert exc.message == "Cashfree rejected the credentials (invalid credentials)."
    # New structured fields.
    assert exc.status_code == status_code
    assert exc.cashfree_code == "authentication_failed"
    assert exc.cashfree_error_type == "authentication_error"
    assert exc.cashfree_message == "invalid credentials"
    assert exc.details == {
        "status_code": status_code,
        "cashfree_code": "authentication_failed",
        "cashfree_error_type": "authentication_error",
        "cashfree_message": "invalid credentials",
    }


@pytest.mark.parametrize("status_code", [401, 403])
def test_auth_error_without_structured_fields_still_classifies_correctly(
    status_code: int,
) -> None:
    """A non-JSON or JSON-but-fieldless body must never crash
    classification, and the HTTP status is still recorded even when
    Cashfree gave no further detail -- `details` never silently omits
    `status_code`, the one field that's always known.
    """
    exc = classify_http_error(_error(status_code, None))

    assert exc.error_type == "authentication_error"
    assert exc.message == "Cashfree rejected the credentials."
    assert exc.status_code == status_code
    assert exc.cashfree_code is None
    assert exc.cashfree_error_type is None
    assert exc.cashfree_message is None
    assert exc.details == {"status_code": status_code}


def test_auth_error_with_json_body_missing_fields_omits_them_individually() -> None:
    """A structured body that only has SOME of the three fields keeps
    exactly those -- never invents the missing ones as empty strings.
    """
    exc = classify_http_error(_error(401, {"message": "token expired"}))

    assert exc.cashfree_code is None
    assert exc.cashfree_error_type is None
    assert exc.cashfree_message == "token expired"
    assert exc.details == {"status_code": 401, "cashfree_message": "token expired"}


def test_auth_error_never_carries_credential_or_header_data() -> None:
    """Nothing in `CashfreeApiError`'s message or structured details ever
    reflects request headers or credential values -- the classifier only
    ever reads the RESPONSE body, never the request.
    """
    exc = classify_http_error(
        _error(
            403,
            {
                "code": "authentication_failed",
                "type": "authentication_error",
                "message": "invalid credentials",
            },
        )
    )
    rendered = f"{exc.message} {exc.details}"
    assert "x-client-id" not in rendered.lower()
    assert "x-client-secret" not in rendered.lower()
    assert "authorization" not in rendered.lower()
