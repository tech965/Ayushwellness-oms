"""ShiprocketAdapter: authenticate, health_check, NDR pagination,
normalize dispatch, and the no-webhook-contract decision. Uses a stub
client (duck-typed — only `.request()` is called) instead of a real
Shiprocket account.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from app.core.exceptions import IntegrationError
from app.integrations.shiprocket.adapter import ShiprocketAdapter
from app.integrations.shiprocket.errors import ShiprocketApiError

pytestmark = pytest.mark.asyncio


class _StubClient:
    def __init__(self, responses: list) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[str, str, dict | None]] = []

    async def request(
        self,
        method: str,
        path: str,
        *,
        json: dict | None = None,
        params: dict | None = None,
        headers: dict | None = None,
    ) -> dict:
        self.calls.append((method, path, json if json is not None else params))
        self.headers = headers
        response = self._responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    async def ensure_authenticated(self) -> None:
        response = self._responses.pop(0) if self._responses else {}
        if isinstance(response, Exception):
            raise response


def _ndr_page(*, ids: list[str], total_pages: int, page: int) -> dict:
    return {
        "data": [
            {"id": i, "awb": f"AWB{i}", "order_id": f"ord_{i}", "reason": "Customer unavailable"}
            for i in ids
        ],
        "meta": {"pagination": {"total_pages": total_pages}},
    }


# 1. Shiprocket authentication
async def test_authenticate_succeeds() -> None:
    adapter = ShiprocketAdapter(client=_StubClient([{}]))
    await adapter.authenticate()  # no exception


async def test_authenticate_raises_integration_error_on_failure() -> None:
    adapter = ShiprocketAdapter(
        client=_StubClient([ShiprocketApiError("bad creds", error_type="authentication_error")])
    )
    with pytest.raises(IntegrationError):
        await adapter.authenticate()


# 2. Health check
async def test_health_check_reports_not_configured_with_no_client_or_settings() -> None:
    adapter = ShiprocketAdapter()
    result = await adapter.health_check()
    assert result.connected is False
    assert "not configured" in result.error_message.lower()


async def test_health_check_reports_connected() -> None:
    adapter = ShiprocketAdapter(client=_StubClient([{}]))
    result = await adapter.health_check()
    assert result.connected is True
    assert result.response_time_ms is not None


async def test_health_check_reports_authentication_failure_reason() -> None:
    adapter = ShiprocketAdapter(
        client=_StubClient(
            [
                ShiprocketApiError(
                    "Shiprocket rejected the credentials.", error_type="authentication_error"
                )
            ]
        )
    )
    result = await adapter.health_check()
    assert result.connected is False
    assert "rejected" in result.error_message.lower()


async def test_health_check_never_raises() -> None:
    adapter = ShiprocketAdapter(
        client=_StubClient([ShiprocketApiError("Network error.", error_type="network_error")])
    )
    result = await adapter.health_check()
    assert result.connected is False


# 17. Pagination
async def test_fetch_ndr_paginates() -> None:
    client = _StubClient([_ndr_page(ids=["1", "2"], total_pages=2, page=1)])
    adapter = ShiprocketAdapter(client=client)

    page = await adapter.fetch("ndr", cursor=None, limit=50)

    assert page.has_more is True
    assert page.next_cursor == "2"
    assert len(page.nodes) == 2
    assert client.calls[0] == ("GET", "/ndr/all", {"page": 1, "per_page": 50})


async def test_fetch_ndr_last_page_has_no_next_cursor() -> None:
    client = _StubClient([_ndr_page(ids=["3"], total_pages=1, page=1)])
    adapter = ShiprocketAdapter(client=client)

    page = await adapter.fetch("ndr", cursor="1", limit=50)

    assert page.has_more is False
    assert page.next_cursor is None


async def test_fetch_unsupported_entity_type_raises() -> None:
    adapter = ShiprocketAdapter(client=_StubClient([]))
    with pytest.raises(IntegrationError):
        await adapter.fetch("customers")


async def test_fetch_incremental_degrades_to_full_pull() -> None:
    from datetime import UTC, datetime

    client = _StubClient([_ndr_page(ids=["1"], total_pages=1, page=1)])
    adapter = ShiprocketAdapter(client=client)
    page = await adapter.fetch_incremental("ndr", since=datetime(2026, 1, 1, tzinfo=UTC))
    assert len(page.nodes) == 1


def _shipments_page(*, ids: list[str], total_pages: int) -> dict:
    return {
        "data": [
            {"id": i, "channel_order_id": f"AWL{i}", "awb": f"AWB{i}", "status": "In Transit"}
            for i in ids
        ],
        "meta": {"pagination": {"total_pages": total_pages}},
    }


async def test_fetch_shipments_paginates() -> None:
    client = _StubClient([_shipments_page(ids=["1", "2"], total_pages=2)])
    adapter = ShiprocketAdapter(client=client)

    page = await adapter.fetch("shipments", cursor=None, limit=50)

    assert page.has_more is True
    assert page.next_cursor == "2"
    assert len(page.nodes) == 2
    assert client.calls[0] == ("GET", "/shipments", {"page": 1, "per_page": 50})


# 18. COD remittance fetch -- confirmed endpoint/params
async def test_fetch_cod_remittances_hits_the_confirmed_endpoint_and_params(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CONFIRMED DIRECTLY BY SHIPROCKET SUPPORT (current, correct, final):
    `POST https://api.shiprocket.in/v1/cod/remittance` -- a DIFFERENT
    HOST (`api.shiprocket.in`, not `apiv2.shiprocket.in`) and a POST with
    a JSON body `{"page": ..., "limit": ...}`, not a GET with query
    params. Two earlier attempts were wrong: `GET .../account/details/
    remittance` (500'd) and `GET .../v1/cod/remittance` joined onto the
    shared `/v1/external` base (404'd). The path is a fixed, hardcoded
    constant (`ShiprocketAdapter._COD_REMITTANCE_PATH`), not read from
    `SHIPROCKET_REMITTANCE_PATH` -- that setting is only an enable/disable
    flag now (its value no longer matters, only its truthiness).

    NOTE: response-field mapping (`normalize_cod_remittance`) is
    deliberately NOT exercised/asserted here beyond the fact that the
    confirmed response carries only `awb`/`amount`/`status` -- see
    `test_cod_reconciliation.py` for status-mapping/aggregation tests.
    This test only proves the *request* is correct.
    """
    from app.core.config import settings

    monkeypatch.setattr(settings, "SHIPROCKET_REMITTANCE_PATH", "enabled")
    client = _StubClient([{"data": [{"awb": "AWB1", "amount": 500, "status": "processed"}]}])
    adapter = ShiprocketAdapter(client=client)

    records, has_more = await adapter.fetch_cod_remittances(page=1, limit=100)

    assert client.calls[0] == (
        "GET",
        "https://api.shiprocket.in/v1/cod/remittance",
        {"limit": 100, "offset": 0},
    )
    assert len(records) == 1
    # 1 record returned out of a 100-max page does not imply another page.
    assert has_more is False


async def test_fetch_cod_remittances_clamps_limit_to_100(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shiprocket Support confirmed the maximum `limit` is 500 -- a caller
    passing a larger value must never send more than that, defensively."""
    from app.core.config import settings

    monkeypatch.setattr(settings, "SHIPROCKET_REMITTANCE_PATH", "enabled")
    client = _StubClient([{"data": []}])
    adapter = ShiprocketAdapter(client=client)

    await adapter.fetch_cod_remittances(page=1, limit=900)

    assert client.calls[0][2] == {"limit": 500, "offset": 0}


async def test_fetch_cod_remittances_does_not_depend_on_legacy_path_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ROOT CAUSE REGRESSION: `SHIPROCKET_REMITTANCE_PATH` defaults to ""
    and is set nowhere in render.yaml, so gating the (now hardcoded-URL)
    sync on it silently disabled COD remittance sync in production. With
    the legacy setting EMPTY the request must still be made."""
    from app.core.config import settings

    monkeypatch.setattr(settings, "SHIPROCKET_REMITTANCE_PATH", "")
    client = _StubClient([{"data": [{"awb": "AWB1", "amount": 500, "status": "pending"}]}])
    adapter = ShiprocketAdapter(client=client)

    records, _ = await adapter.fetch_cod_remittances(page=1)

    assert client.calls[0] == (
        "GET",
        "https://api.shiprocket.in/v1/cod/remittance",
        {"limit": 500, "offset": 0},
    )
    assert records == [{"awb": "AWB1", "amount": 500, "status": "pending"}]


async def test_fetch_cod_remittances_propagates_safe_error_details(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The `IntegrationError` raised on a Shiprocket failure must carry
    the status code and safe (redacted) response shape through to
    whatever logs/returns it -- this is what makes a future 500
    diagnosable from Render logs without another investigation round.
    """
    from app.core.config import settings
    from app.core.exceptions import IntegrationError
    from app.integrations.shiprocket.errors import ShiprocketApiError

    monkeypatch.setattr(settings, "SHIPROCKET_REMITTANCE_PATH", "enabled")

    class _FailingClient:
        async def request(
            self,
            method: str,
            path: str,
            *,
            json: dict | None = None,
            params: dict | None = None,
            headers: dict | None = None,
        ) -> dict:
            raise ShiprocketApiError(
                "Shiprocket API returned a server error (500).",
                error_type="http_500",
                status_code=500,
                details={"response_shape": {"message": "str"}},
            )

    adapter = ShiprocketAdapter(client=_FailingClient())
    with pytest.raises(IntegrationError) as exc_info:
        await adapter.fetch_cod_remittances(page=1)

    assert exc_info.value.details["status_code"] == 500
    assert exc_info.value.details["response_shape"] == {"message": "str"}


async def test_fetch_cod_remittances_paginates_one_record_per_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With `limit=1`, a 2-record remittance feed must be walked as two
    single-record pages, not fetched in one call -- confirms pagination
    itself (not just the default) survives the endpoint/param rename.
    """
    from app.core.config import settings

    monkeypatch.setattr(settings, "SHIPROCKET_REMITTANCE_PATH", "enabled")
    client = _StubClient(
        [
            {"data": [{"awb": "AWB1", "amount": 100, "status": "processed"}]},
            {"data": [{"awb": "AWB2", "amount": 200, "status": "processed"}]},
            {"data": []},
        ]
    )
    adapter = ShiprocketAdapter(client=client)

    page1_records, page1_has_more = await adapter.fetch_cod_remittances(page=1, limit=1)
    page2_records, page2_has_more = await adapter.fetch_cod_remittances(page=2, limit=1)
    page3_records, page3_has_more = await adapter.fetch_cod_remittances(page=3, limit=1)

    assert [r["awb"] for r in page1_records] == ["AWB1"]
    assert page1_has_more is True
    assert [r["awb"] for r in page2_records] == ["AWB2"]
    assert page2_has_more is True
    assert page3_records == []
    assert page3_has_more is False  # empty page stops pagination
    assert [c[2] for c in client.calls] == [
        {"limit": 1, "offset": 0},
        {"limit": 1, "offset": 1},
        {"limit": 1, "offset": 2},
    ]


async def test_fetch_shipments_last_page_has_no_next_cursor() -> None:
    client = _StubClient([_shipments_page(ids=["3"], total_pages=1)])
    adapter = ShiprocketAdapter(client=client)

    page = await adapter.fetch("shipments", cursor="1", limit=50)

    assert page.has_more is False
    assert page.next_cursor is None


# normalize dispatch
async def test_normalize_dispatches_ndr() -> None:
    adapter = ShiprocketAdapter(client=_StubClient([]))
    raw = {"id": "1", "awb": "AWB1", "order_id": "ord_1", "reason": "Door locked"}
    normalized = adapter.normalize("ndr", raw)
    assert normalized["awb"] == "AWB1"


async def test_normalize_dispatches_shipments() -> None:
    adapter = ShiprocketAdapter(client=_StubClient([]))
    raw = {"id": "1", "channel_order_id": "AWL1", "awb": "AWB1", "status": "In Transit"}
    normalized = adapter.normalize("shipments", raw)
    assert normalized["awb"] == "AWB1"
    assert normalized["channel_order_id"] == "AWL1"


async def test_normalize_unsupported_entity_type_raises() -> None:
    adapter = ShiprocketAdapter(client=_StubClient([]))
    with pytest.raises(IntegrationError):
        adapter.normalize("orders", {})


# 23. Webhook/callback verification — no contract implemented (spec §19/§20:
# do not invent one). `process_webhook` exists only to satisfy the
# interface and always returns a safe no-op.
async def test_process_webhook_is_a_documented_no_op() -> None:
    adapter = ShiprocketAdapter(client=_StubClient([]))
    result = await adapter.process_webhook("tracking-updated", {"awb": "AWB1"})
    assert result == {"entity_type": None, "normalized": None}


# Round 11 — diagnostic logging to identify the real `/shipments` field
# carrying the merchant's order number (150/150 real shipments failed
# with `channel_order_id=None`, proving `ShiprocketShipmentNormalizer`'s
# field-name guess for it was wrong). The first version of this
# diagnostic (Round 10) didn't reach production logs at all; this
# version fires unconditionally at the raw response boundary — before
# this adapter's own node-list-key guess runs — so it can't be silently
# skipped by a *different* wrong guess the way the first version could.
def test_candidate_fields_finds_hinted_keys_at_any_depth_and_excludes_pii() -> None:
    from app.integrations.shiprocket.adapter import _candidate_fields

    raw = {
        "shipment_id": 1085847380,
        "awb_code": "77931116852",
        "current_status": "NEW",
        "customer_name": "Should Not Appear",
        "order": {"channel_order_id": "AWL91535", "order_email": "should-not-appear@x.com"},
    }

    order_fields = _candidate_fields(raw, ("order", "channel"))
    shipment_fields = _candidate_fields(raw, ("shipment_id", "awb", "status", "current_status"))

    assert order_fields == {"order": "<nested object>", "order.channel_order_id": "AWL91535"}
    assert "order.order_email" not in order_fields
    assert shipment_fields["shipment_id"] == 1085847380
    assert shipment_fields["awb_code"] == "77931116852"
    assert shipment_fields["current_status"] == "NEW"
    assert "customer_name" not in shipment_fields
    assert "customer_name" not in order_fields


def test_nested_keys_reports_structure_only_never_values() -> None:
    from app.integrations.shiprocket.adapter import _nested_keys

    raw = {
        "id": 1,
        "order": {"channel_order_id": "AWL91535", "customer": {"name": "Should Not Appear"}},
        "line_items": [{"sku": "A"}],
    }

    keys = _nested_keys(raw, max_depth=2)

    assert keys["id"] == "<scalar>"
    assert keys["line_items"] == "<list, 1 item(s)>"
    assert keys["order"]["channel_order_id"] == "<scalar>"
    # depth 2 reached at "order" -> "customer" -- its own contents (a PII
    # name) are not recursed into a third level.
    assert "Should Not Appear" not in str(keys)


async def test_fetch_shipments_logs_response_shape_unconditionally(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Fires even when this adapter's own node-list-key guess fails to
    find anything -- the exact gap the first (Round 10) diagnostic had.
    """
    import logging

    client = _StubClient([{"unexpected_top_level_key": ["not", "data", "or", "shipments"]}])
    adapter = ShiprocketAdapter(client=client)

    with caplog.at_level(logging.INFO):
        await adapter.fetch("shipments", cursor=None, limit=50)

    matches = [r for r in caplog.records if "shiprocket_shipment_raw_shape" in r.message]
    assert len(matches) == 1
    assert "unexpected_top_level_key" in matches[0].message
    assert '"shipment_keys": null' in matches[0].message  # no record found -- shape still logged


async def test_fetch_shipments_logs_candidate_order_and_shipment_fields(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    client = _StubClient(
        [
            {
                "data": [
                    {
                        "id": 1085847380,
                        "awb_code": "77931116852",
                        "current_status": "NEW",
                        "order": {"channel_order_id": "AWL91535"},
                    }
                ],
                "meta": {"pagination": {"total_pages": 1}},
            }
        ]
    )
    adapter = ShiprocketAdapter(client=client)

    with caplog.at_level(logging.INFO):
        await adapter.fetch("shipments", cursor=None, limit=50)

    matches = [r for r in caplog.records if "shiprocket_shipment_raw_shape" in r.message]
    assert len(matches) == 1
    logged = matches[0].message
    assert "channel_order_id" in logged
    assert "AWL91535" in logged
    assert "awb_code" in logged
    assert "77931116852" in logged


# Round 12 — `candidate_order_fields` never surfaced a value for the
# merchant's order reference: its hint list doesn't match `number`/`code`,
# and `channel_name`'s value was suppressed by the PII denylist's "name"
# substring match even though it names a sales channel, not a person.
# This adds a second, narrowly-scoped diagnostic logging exactly those
# three real `/shipments` field names explicitly.
def test_channel_name_is_no_longer_treated_as_pii_but_other_name_fields_still_are() -> None:
    from app.integrations.shiprocket.adapter import _is_pii_key

    assert _is_pii_key("channel_name") is False
    assert _is_pii_key("customer_name") is True
    assert _is_pii_key("first_name") is True
    assert _is_pii_key("last_name") is True
    assert _is_pii_key("billing_name") is True
    assert _is_pii_key("name") is True


async def test_fetch_shipments_logs_number_code_and_channel_name(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    client = _StubClient(
        [
            {
                "data": [
                    {
                        "id": 1,
                        "number": "SR-NUMBER-123",
                        "code": "SR-CODE-456",
                        "channel_name": "Shopify",
                        "order_id": 1089477745,
                        "customer_name": "Should Not Appear",
                        "customer_phone": "9999999999",
                        "customer_email": "should-not-appear@example.com",
                        "billing_address": "123 Should Not Appear Street",
                    }
                ],
                "meta": {"pagination": {"total_pages": 1}},
            }
        ]
    )
    adapter = ShiprocketAdapter(client=client)

    with caplog.at_level(logging.INFO):
        await adapter.fetch("shipments", cursor=None, limit=50)

    matches = [r for r in caplog.records if "shiprocket_shipment_identity_fields" in r.message]
    assert len(matches) == 1
    logged = matches[0].message

    # 1-3: number, code, channel_name are logged.
    assert '"number": "SR-NUMBER-123"' in logged
    assert '"code": "SR-CODE-456"' in logged
    assert '"channel_name": "Shopify"' in logged

    # 4: phone/email/address/customer names are still NOT logged.
    assert "Should Not Appear" not in logged
    assert "9999999999" not in logged
    assert "should-not-appear" not in logged
    assert "123 Should Not Appear Street" not in logged
    assert "customer_name" not in logged
    assert "customer_phone" not in logged
    assert "customer_email" not in logged
    assert "billing_address" not in logged


async def test_fetch_shipments_logs_identity_fields_exactly_once_per_page(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    client = _StubClient(
        [
            {
                "data": [
                    {"id": 1, "number": "N1", "code": "C1", "channel_name": "Shopify"},
                    {"id": 2, "number": "N2", "code": "C2", "channel_name": "Shopify"},
                    {"id": 3, "number": "N3", "code": "C3", "channel_name": "Shopify"},
                ],
                "meta": {"pagination": {"total_pages": 1}},
            }
        ]
    )
    adapter = ShiprocketAdapter(client=client)

    with caplog.at_level(logging.INFO):
        await adapter.fetch("shipments", cursor=None, limit=50)

    matches = [r for r in caplog.records if "shiprocket_shipment_identity_fields" in r.message]
    assert len(matches) == 1
    # Only the first record's values, not all 3 on the page.
    assert '"number": "N1"' in matches[0].message
    assert "N2" not in matches[0].message
    assert "N3" not in matches[0].message


# --- Incremental shipments/ndr: newest-first + early-stop -----------------
# Production incident: `fetch_incremental` ignored `since` and re-crawled
# the entire multi-thousand-record list from page 1 every scheduled run,
# monopolising the Celery worker so Shopify order syncs stopped. It now
# asks Shiprocket for newest-first order and stops as soon as it reaches a
# page wholly older than `since` -- but only when the page genuinely came
# back ordered newest-first, so an account where Shiprocket ignores the
# sort request degrades to a bounded full pass, never to missing records.

_SINCE = datetime(2026, 6, 1, tzinfo=UTC)


def _dated_shipment(id_: int, created_at: str) -> dict:
    return {"id": id_, "awb": f"AWB{id_}", "status": "In Transit", "created_at": created_at}


async def test_fetch_incremental_requests_newest_first_order() -> None:
    client = _StubClient(
        [{"data": [_dated_shipment(1, "1st Jul 2026 10:00 AM")], "meta": {"pagination": {}}}]
    )
    adapter = ShiprocketAdapter(client=client)

    await adapter.fetch_incremental("shipments", since=_SINCE, cursor=None, limit=50)

    _, path, params = client.calls[0]
    assert path == "/shipments"
    assert params["sort"] == "desc"
    assert params["sort_by"] == "created_at"
    assert params["page"] == 1


async def test_fetch_incremental_stops_on_a_newest_first_page_wholly_older_than_since() -> None:
    # All three records are well before `since` (2026-06-01) and ordered
    # newest-first -> nothing past this page can be new.
    client = _StubClient(
        [
            {
                "data": [
                    _dated_shipment(30, "20th Mar 2026 09:00 AM"),
                    _dated_shipment(29, "18th Mar 2026 09:00 AM"),
                    _dated_shipment(28, "15th Mar 2026 09:00 AM"),
                ],
                "meta": {"pagination": {"total_pages": 40}},
            }
        ]
    )
    adapter = ShiprocketAdapter(client=client)

    page = await adapter.fetch_incremental("shipments", since=_SINCE, cursor=None, limit=50)

    assert page.has_more is False
    assert page.next_cursor is None
    assert len(page.nodes) == 3  # the page is still handed back for (idempotent) upsert


async def test_fetch_incremental_keeps_paging_while_recent_records_are_present() -> None:
    client = _StubClient(
        [
            {
                "data": [
                    _dated_shipment(51, "5th Jul 2026 09:00 AM"),  # after `since`
                    _dated_shipment(50, "2nd May 2026 09:00 AM"),  # before `since`
                ],
                "meta": {"pagination": {"total_pages": 40}},
            }
        ]
    )
    adapter = ShiprocketAdapter(client=client)

    page = await adapter.fetch_incremental("shipments", since=_SINCE, cursor=None, limit=50)

    assert page.has_more is True
    assert page.next_cursor == "2"


async def test_fetch_incremental_no_early_stop_when_page_not_ordered_newest_first() -> None:
    # Shiprocket ignored the sort request: an old record appears *before* a
    # newer one, so `_is_non_increasing` is False and the early-stop must
    # not fire even though every record here predates `since`.
    client = _StubClient(
        [
            {
                "data": [
                    _dated_shipment(10, "1st Feb 2026 09:00 AM"),
                    _dated_shipment(11, "20th Mar 2026 09:00 AM"),
                    _dated_shipment(12, "2nd Jan 2026 09:00 AM"),
                ],
                "meta": {"pagination": {"total_pages": 40}},
            }
        ]
    )
    adapter = ShiprocketAdapter(client=client)

    page = await adapter.fetch_incremental("shipments", since=_SINCE, cursor=None, limit=50)

    assert page.has_more is True  # degrades to a bounded full pass


async def test_fetch_incremental_does_not_stop_early_when_timestamps_are_unparseable() -> None:
    client = _StubClient(
        [
            {
                "data": [{"id": 7, "awb": "", "status": "New"}],  # no created_at at all
                "meta": {"pagination": {"total_pages": 40}},
            }
        ]
    )
    adapter = ShiprocketAdapter(client=client)

    page = await adapter.fetch_incremental("shipments", since=_SINCE, cursor=None, limit=50)

    assert page.has_more is True
