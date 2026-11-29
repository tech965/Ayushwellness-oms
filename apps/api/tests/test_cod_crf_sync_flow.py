"""End-to-end COD CRF sync: Shiprocket auth -> POST /v1/cod/remittance ->
pagination -> parsing -> idempotent persistence -> Payment Initiated / Success.

The HTTP layer is a mocked transport driving the REAL client and adapter.
Fixtures carry ONLY the three record fields the Shiprocket agent documented
(`awb`, `amount`, `status`); the surrounding `{"data": [...]}` wrapper is an
ASSUMPTION the parser tolerates, not a verified contract. Payment Success
always needs a bank credit -- a `processed` status alone never counts.
"""

from __future__ import annotations

import json
from decimal import Decimal

import httpx
import pytest
from app.core.exceptions import IntegrationError, ValidationError
from app.integrations.retry import RetryPolicy
from app.integrations.shiprocket.adapter import ShiprocketAdapter
from app.integrations.shiprocket.client import ShiprocketClient
from app.integrations.shiprocket.config import ShiprocketConfig
from app.main import app
from app.models.cod_remittance import CodRemittance
from app.models.remittance_reconciliation import CodRemittanceLine
from app.services.cod_reconciliation_service import CodReconciliationService
from sqlalchemy import func, select

from tests.telecalling_test_utils import make_role, make_user
from tests.test_crf_line_bank_link import _amt, _credit, _kpis, _line, _link
from tests.test_remittance_drilldowns import _admin, _client
from tests.test_remittance_manual_match_and_uploads import _order

pytestmark = pytest.mark.asyncio
D = Decimal
URL = "https://api.shiprocket.in/v1/cod/remittance"


@pytest.fixture(autouse=True)
def _clear_override():
    yield
    app.dependency_overrides.clear()


def _page_of(request: httpx.Request) -> int:
    params = request.url.params
    if "page" in params:  # settlement report: page + limit
        return int(params["page"])
    return int(params["offset"]) // int(params["limit"]) + 1  # remittances: limit + offset


class _Shiprocket:
    """Mock Shiprocket: login + the COD remittance endpoint, recording calls."""

    def __init__(self, pages=None, *, remittance=None, login_status=200):
        self.pages = pages or []
        self.remittance = remittance  # optional fn(request) -> httpx.Response
        self.login_status = login_status
        self.calls: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if request.url.path.endswith("/auth/login"):
            if self.login_status != 200:
                return httpx.Response(self.login_status, json={"message": "bad"})
            return httpx.Response(200, json={"token": "tok-secret"})
        if self.remittance:
            return self.remittance(request)
        page = _page_of(request)
        rows = self.pages[page - 1] if page <= len(self.pages) else []
        return httpx.Response(200, json={"data": rows})

    @property
    def remittance_calls(self) -> list[httpx.Request]:
        return [c for c in self.calls if not c.url.path.endswith("/auth/login")]


def _adapter(mock: _Shiprocket) -> ShiprocketAdapter:
    config = ShiprocketConfig(
        email="ops@example.com",
        password="pw",
        api_base_url="https://apiv2.shiprocket.in/v1/external",
        pickup_location=None,
        api_key="key-123",
    )
    http = httpx.AsyncClient(transport=httpx.MockTransport(mock))
    no_retry = RetryPolicy(max_retries=0, base_delay_seconds=0, max_delay_seconds=0)
    return ShiprocketAdapter(
        client=ShiprocketClient(config, http_client=http, retry_policy=no_retry)
    )


def _rec(awb: str, amount: int, status: str) -> dict:
    return {"awb": awb, "amount": amount, "status": status}


# ---------------------------------------------------------------- request


async def test_request_is_a_get_with_bearer_token_api_key_and_limit_offset():
    mock = _Shiprocket([[_rec("A1", 100, "pending")]])
    records, has_more = await _adapter(mock).fetch_cod_remittances(page=1, limit=500)

    (call,) = mock.remittance_calls
    assert (call.method, call.url.copy_with(query=None)) == ("GET", httpx.URL(URL))
    assert call.headers["authorization"] == "Bearer tok-secret"
    assert call.headers["x-api-key"] == "key-123"
    assert dict(call.url.params) == {"limit": "500", "offset": "0"}  # clamped to the maximum
    assert records == [_rec("A1", 100, "pending")] and has_more is False


# ------------------------------------------------------------- pagination


async def test_sync_walks_pages_until_a_short_page_and_is_idempotent(db_session):
    full = [_rec(f"A{i}", 10, "pending") for i in range(500)]
    mock = _Shiprocket([full, [_rec("ZZ100", 10, "pending")]])
    svc = CodReconciliationService(db_session)

    first = await svc.sync_remittances(_adapter(mock))
    assert first["created"] == 501
    assert [_page_of(c) for c in mock.remittance_calls] == [1, 2]

    again = await svc.sync_remittances(
        _adapter(_Shiprocket([full, [_rec("ZZ100", 10, "pending")]]))
    )
    assert (again["created"], again["updated"]) == (0, 501)
    assert (await db_session.execute(select(func.count(CodRemittance.id)))).scalar_one() == 501


async def test_an_api_that_ignores_the_paging_parameters_is_an_incomplete_sync(db_session):
    full = [_rec(f"A{i}", 10, "pending") for i in range(500)]

    def always_page_one(_request):
        return httpx.Response(200, json={"data": full})

    mock = _Shiprocket(remittance=always_page_one)
    with pytest.raises(ValidationError, match="incomplete"):
        await CodReconciliationService(db_session).sync_remittances(_adapter(mock))

    assert len(mock.remittance_calls) == 2  # page 1, then the identical page 2 -> stop
    # what was read stays stored, but the run is not reported as a complete sync
    assert (await db_session.execute(select(func.count(CodRemittance.id)))).scalar_one() == 500


async def test_a_failure_on_a_later_page_keeps_the_pages_already_read(db_session):
    def second_page_is_html(request):
        if _page_of(request) == 1:
            return httpx.Response(
                200, json={"data": [_rec(f"B{i}", 5, "pending") for i in range(500)]}
            )
        return httpx.Response(200, text="<html>gateway</html>")

    with pytest.raises(IntegrationError) as exc:
        await CodReconciliationService(db_session).sync_remittances(
            _adapter(_Shiprocket(remittance=second_page_is_html))
        )
    assert exc.value.details["error_type"] == "invalid_response"
    assert (await db_session.execute(select(func.count(CodRemittance.id)))).scalar_one() == 500


# ------------------------------------------------- auth / malformed errors


async def test_rejected_login_is_a_classified_error_and_writes_nothing(db_session):
    with pytest.raises(IntegrationError) as exc:
        await CodReconciliationService(db_session).sync_remittances(
            _adapter(_Shiprocket([[_rec("A1", 1, "pending")]], login_status=401))
        )
    assert exc.value.details["error_type"] == "authentication_error"
    assert (await db_session.execute(select(func.count(CodRemittance.id)))).scalar_one() == 0


async def test_remittance_401_reauthenticates_once_then_fails_cleanly(db_session):
    mock = _Shiprocket(remittance=lambda _r: httpx.Response(401, json={"message": "expired"}))
    with pytest.raises(IntegrationError) as exc:
        await _adapter(mock).fetch_cod_remittances()
    assert exc.value.details["error_type"] == "authentication_error"
    logins = [c for c in mock.calls if c.url.path.endswith("/auth/login")]
    assert len(logins) == 2 and len(mock.remittance_calls) == 2  # one forced refresh, no loop


@pytest.mark.parametrize(
    ("response", "error_type"),
    [
        (lambda _r: httpx.Response(200, text="<html>oops</html>"), "invalid_response"),
        (
            lambda _r: httpx.Response(200, json={"message": "Unauthorized"}),
            "unexpected_response_shape",
        ),
        (lambda _r: httpx.Response(200, json={"data": None}), "unexpected_response_shape"),
        (
            lambda _r: httpx.Response(200, json={"data": ["AWB1", "AWB2"]}),
            "unexpected_response_shape",
        ),
        (lambda _r: httpx.Response(200, json="ok"), "unexpected_response_shape"),
        (lambda _r: httpx.Response(403, json={"message": "no"}), "authorization_error"),
    ],
)
async def test_malformed_or_error_responses_are_classified_not_swallowed(response, error_type):
    with pytest.raises(IntegrationError) as exc:
        await _adapter(_Shiprocket(remittance=response)).fetch_cod_remittances()
    assert exc.value.details["error_type"] == error_type


async def test_unexpected_shape_reports_key_names_never_values():
    mock = _Shiprocket(
        remittance=lambda _r: httpx.Response(200, json={"message": "secret-value-123"})
    )
    with pytest.raises(IntegrationError) as exc:
        await _adapter(mock).fetch_cod_remittances()
    assert exc.value.details["response_shape"] == {"message": "str"}
    assert "secret-value-123" not in json.dumps(exc.value.details)


async def test_null_meta_does_not_crash_pagination():
    mock = _Shiprocket(
        remittance=lambda _r: httpx.Response(
            200, json={"data": [_rec("A", 1, "pending")], "meta": None}
        )
    )
    records, has_more = await _adapter(mock).fetch_cod_remittances()
    assert len(records) == 1 and has_more is False


# ---------------------------------------------------- persistence / privacy


async def test_only_documented_fields_are_persisted_not_the_external_payload(db_session):
    await _order(db_session, "PV1", "500", awb="AWB-PV1")
    noisy = {**_rec("AWB-PV1", 500, "processed"), "customer_phone": "9999999999", "token": "t"}
    pending = {**_rec("AWB-PV2", 70, "pending"), "customer_phone": "8888888888"}
    await CodReconciliationService(db_session).sync_remittances(
        _adapter(_Shiprocket([[noisy, pending]]))
    )

    line = (await db_session.execute(select(CodRemittanceLine))).scalar_one()
    summary = (await db_session.execute(select(CodRemittance))).scalar_one()
    stored = json.dumps([line.raw_row, summary.raw_external_payload])
    assert "9999999999" not in stored and "8888888888" not in stored and '"token"' not in stored
    assert line.raw_row == _rec("AWB-PV1", 500, "processed")
    assert summary.raw_external_payload == _rec("AWB-PV2", 70, "pending")


async def test_duplicate_entries_are_stored_once(db_session):
    await _order(db_session, "DU1", "500", awb="AWB-DU")
    entry = _rec("AWB-DU", 500, "processed")
    svc = CodReconciliationService(db_session)
    await svc.sync_remittances(_adapter(_Shiprocket([[entry, entry]])))
    await svc.sync_remittances(_adapter(_Shiprocket([[entry]])))
    assert (await db_session.execute(select(func.count(CodRemittanceLine.id)))).scalar_one() == 1


# --------------------------------------------- reconciliation totals / bank


async def test_processed_is_initiated_never_success_without_bank_confirmation(db_session):
    await _order(db_session, "T1", "1000", awb="AWB-T1")  # processed, no bank
    await _order(db_session, "T2", "600", awb="AWB-T2")  # pending
    await _order(db_session, "T3", "400", awb="AWB-T3")  # failed
    await _order(db_session, "T4", "300", awb="AWB-T4")  # not reported at all
    await CodReconciliationService(db_session).sync_remittances(
        _adapter(
            _Shiprocket(
                [
                    [
                        _rec("AWB-T1", 1000, "processed"),
                        _rec("AWB-T2", 600, "pending"),
                        _rec("AWB-T3", 400, "failed"),
                    ]
                ]
            )
        )
    )
    async with _client(db_session, await _admin(db_session)) as client:
        before = await _kpis(client)
        assert _amt(before, "payment_initiated") == D("1000")
        assert _amt(before, "payment_success") == D("0")  # processed alone is NOT success
        # Failed money never reached the bank, so it is still Pending; the Failed card is
        # the informational subset of Pending on failed payouts (not added again).
        assert _amt(before, "payment_failed") == D("400")
        assert _amt(before, "payment_pending") == D("1300")  # pending 600 + failed 400 + none 300

        credit = await _credit(db_session, "1000", "NEFT AWB-T1", "t1")
        line = await _line(db_session, "AWB-T1", "1000")
        assert (await _link(client, line, credit, "1000")).status_code == 201
        after = await _kpis(client)
        assert _amt(after, "payment_success") == D("1000")
        assert _amt(after, "payment_initiated") == D("0")
        assert _amt(after, "payment_pending") == D("1300")


# ---------------------------------- scheduled task and manual sync are one path


async def test_scheduled_task_and_manual_endpoint_run_the_same_implementation(
    db_session, monkeypatch
):
    from app.api.v1.endpoints import revenue_reconciliation as endpoint
    from app.tasks import cod_remittance_sync as task

    adapter = _adapter(_Shiprocket([[_rec("AWB-S1", 50, "pending")]]))
    seen: list[object] = []

    async def spy(self, got_adapter):
        seen.append(got_adapter)
        return {"created": 1, "updated": 0, "skipped": 0, "lines_created": 0,
                "lines_updated": 0, "lines_matched": 0, "lines_unmatched": 0}  # fmt: skip

    monkeypatch.setattr(CodReconciliationService, "sync_remittances", spy)
    monkeypatch.setattr(endpoint, "get_adapter", lambda _code: adapter)
    monkeypatch.setattr(task, "get_adapter", lambda _code: adapter)

    class _Ctx:
        async def __aenter__(self):
            return db_session

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(task, "AsyncSessionLocal", lambda: _Ctx())
    role = await make_role(db_session, name="R-sync", permission_codes=["reconciliation.manage"])
    user = await make_user(db_session, email="sync@example.com", role=role)

    async with _client(db_session, user) as client:
        res = await client.post("/api/v1/revenue-reconciliation/sync")
    assert res.status_code == 200, res.text
    await task._run()

    assert seen == [adapter, adapter]  # same service method, same adapter type
