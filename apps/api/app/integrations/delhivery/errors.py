"""Classifies a Delhivery API failure into the `error_type` vocabulary
`app.integrations.retry` understands (same shape as NimbusPost's).

Response bodies are never copied into messages: they can echo request
values, and nothing here ever includes a header or the API token.
"""

from __future__ import annotations

import httpx


class DelhiveryApiError(Exception):
    def __init__(
        self,
        message: str,
        *,
        error_type: str,
        status_code: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.error_type = error_type
        self.status_code = status_code
        self.retry_after = retry_after


def _retry_after(response: httpx.Response) -> float | None:
    try:
        return max(float(response.headers["retry-after"]), 0.0)
    except (KeyError, ValueError):
        return None


def classify_http_error(exc: httpx.HTTPStatusError) -> DelhiveryApiError:
    status = exc.response.status_code
    if status == 401:
        return DelhiveryApiError(
            "Delhivery rejected the API token (authentication failed).",
            error_type="authentication_error",
            status_code=status,
        )
    if status == 403:
        return DelhiveryApiError(
            "Delhivery account lacks permission for this operation.",
            error_type="authorization_error",
            status_code=status,
        )
    if status in (400, 422):
        return DelhiveryApiError(
            f"Delhivery rejected the request ({status}).",
            error_type="validation_error",
            status_code=status,
        )
    if status == 404:
        return DelhiveryApiError(
            "Delhivery has no such record (404).", error_type="not_found", status_code=status
        )
    if status == 429:
        return DelhiveryApiError(
            "Delhivery rate limit exceeded (429).",
            error_type="http_429",
            status_code=status,
            retry_after=_retry_after(exc.response),
        )
    if 500 <= status < 600:
        return DelhiveryApiError(
            f"Delhivery API returned a server error ({status}).",
            error_type=f"http_{status}" if status in (500, 502, 503, 504) else "http_500",
            status_code=status,
        )
    return DelhiveryApiError(
        f"Delhivery API returned an unexpected status ({status}).",
        error_type="permanent_error",
        status_code=status,
    )


def classify_transport_error(exc: httpx.TransportError) -> DelhiveryApiError:
    if isinstance(exc, httpx.TimeoutException):
        return DelhiveryApiError("Timed out contacting Delhivery.", error_type="timeout")
    # Exception text is deliberately not included: some transports embed the URL,
    # which can carry request values.
    return DelhiveryApiError("Network error contacting Delhivery.", error_type="network_error")
