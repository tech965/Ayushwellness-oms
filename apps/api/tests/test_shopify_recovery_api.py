"""Tests for the Historical Order Recovery API endpoints
(`app/api/v1/endpoints/shopify_recovery.py`). Covers permission gating,
202 + row creation on scan/execution start, server-side re-validation of
`confirmed_safe` ids, confirmation-phrase gating, status gating, report
download headers, and that no Shopify token ever appears in a response.
"""

from __future__ import annotations

import io
from datetime import UTC, datetime

import pytest
from app.api.v1.endpoints import shopify_recovery as endpoint
from app.integrations.entity_sync import ENTITY_UPSERT_HANDLERS
from app.integrations.shopify.adapter import ShopifyAdapter
from app.models.enums import IntegrationStatus, IntegrationType
from app.models.integration import IntegrationCode
from app.models.shopify_recovery import (
    ShopifyRecoveryExecutionStatus,
    ShopifyRecoveryScanSource,
    ShopifyRecoveryScanStatus,
)
from app.repositories.integration import IntegrationRepository
from app.repositories.shopify_recovery import (
    ShopifyRecoveryExecutionRepository,
    ShopifyRecoveryScanRepository,
)
from app.tasks.shopify_recovery_tasks import (
    run_shopify_recovery_execution_task,
    run_shopify_recovery_scan_task,
)
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

BASE = "/api/v1/shopify-recovery"
READ = ["shopify_recovery.read"]
EXECUTE = ["shopify_recovery.execute"]


async def _make_integration(session: AsyncSession):
    integration = await IntegrationRepository(session).create(
        name="Shopify",
        code=IntegrationCode.SHOPIFY,
        type=IntegrationType.ECOMMERCE,
        status=IntegrationStatus.DISCONNECTED,
        enabled=True,
    )
    await session.commit()
    return integration


def _shopify_order_node(order_id: str, created_at: str) -> dict:
    return {
        "id": f"gid://shopify/Order/{order_id}",
        "name": f"#{order_id}",
        "createdAt": created_at,
        "updatedAt": created_at,
        "cancelledAt": None,
        "currencyCode": "INR",
        "displayFinancialStatus": "PAID",
        "displayFulfillmentStatus": "UNFULFILLED",
        "tags": None,
        "note": None,
        "fulfillments": [],
        "subtotalPriceSet": {"shopMoney": {"amount": "500.00"}},
        "totalDiscountsSet": {"shopMoney": {"amount": "0.00"}},
        "totalTaxSet": {"shopMoney": {"amount": "0.00"}},
        "totalPriceSet": {"shopMoney": {"amount": "500.00"}},
        "shippingLine": None,
        "paymentGatewayNames": ["Razorpay"],
        "customer": None,
        "shippingAddress": None,
        "billingAddress": None,
        "lineItems": {"edges": []},
    }


def _stub_apply_async(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, tuple, dict]]:
    calls: list[tuple[str, tuple, dict]] = []

    def _scan_stub(*args, **kwargs):
        calls.append(("scan", args, kwargs))

    def _exec_stub(*args, **kwargs):
        calls.append(("execution", args, kwargs))

    monkeypatch.setattr(run_shopify_recovery_scan_task, "apply_async", _scan_stub)
    monkeypatch.setattr(run_shopify_recovery_execution_task, "apply_async", _exec_stub)
    return calls


async def _completed_scan(
    session: AsyncSession,
    integration_id,
    *,
    confirmed_safe_ids: list[str] | None = None,
    status: ShopifyRecoveryScanStatus = ShopifyRecoveryScanStatus.COMPLETED,
    scopes_verified: bool = True,
    coverage_verified: bool = True,
    source: ShopifyRecoveryScanSource = ShopifyRecoveryScanSource.SHOPIFY_API,
):
    confirmed_safe_ids = confirmed_safe_ids or []
    report = {
        "classification": {
            "confirmed_safe": [{"external_id": eid, "order_number": f"#{eid}"} for eid in confirmed_safe_ids],
            "needs_review": [{"external_id": "needs-1", "order_number": "#needs-1"}],
            "excluded": [],
        },
        "missing_ids": confirmed_safe_ids + ["needs-1"],
    }
    scan = await ShopifyRecoveryScanRepository(session).create(
        integration_id=integration_id,
        status=status,
        source=source,
        scopes_verified=scopes_verified,
        coverage_verified=coverage_verified,
        result_report=report,
        confirmed_safe_count=len(confirmed_safe_ids),
    )
    await session.commit()
    return scan


# --- Permission gating (403) -------------------------------------------------


async def test_endpoints_are_permission_gated(
    db_session: AsyncSession, make_authenticated_client
) -> None:
    integration = await _make_integration(db_session)
    scan = await _completed_scan(db_session, integration.id, confirmed_safe_ids=["1"])

    async with await make_authenticated_client(db_session, permission_codes=[]) as client:
        assert (await client.post(f"{BASE}/{integration.id}/scans", json={})).status_code == 403
        assert (await client.get(f"{BASE}/scans")).status_code == 403
        assert (await client.get(f"{BASE}/scans/{scan.id}")).status_code == 403
        assert (
            await client.post(
                f"{BASE}/scans/{scan.id}/executions",
                json={"external_ids": ["1"], "confirm": True, "confirmation_phrase": "x"},
            )
        ).status_code == 403
        assert (await client.get(f"{BASE}/scans/{scan.id}/report")).status_code == 403


async def test_read_permission_cannot_start_a_scan(
    db_session: AsyncSession, make_authenticated_client
) -> None:
    integration = await _make_integration(db_session)
    async with await make_authenticated_client(db_session, permission_codes=READ) as client:
        response = await client.post(f"{BASE}/{integration.id}/scans", json={})
        assert response.status_code == 403


# --- 202 + row creation on scan start ----------------------------------------


async def test_start_scan_creates_queued_row_and_enqueues(
    db_session: AsyncSession, make_authenticated_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    integration = await _make_integration(db_session)
    calls = _stub_apply_async(monkeypatch)

    async with await make_authenticated_client(db_session, permission_codes=EXECUTE) as client:
        response = await client.post(f"{BASE}/{integration.id}/scans", json={})

    assert response.status_code == 202
    body = response.json()
    assert body["data"]["status"] == "queued"
    assert body["data"]["integration_id"] == str(integration.id)
    assert len(calls) == 1 and calls[0][0] == "scan"

    scan = await ShopifyRecoveryScanRepository(db_session).get_by_id(body["data"]["id"])
    assert scan is not None
    assert scan.status == ShopifyRecoveryScanStatus.QUEUED


async def test_start_scan_enqueue_failure_still_returns_the_created_row(
    db_session: AsyncSession, make_authenticated_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    integration = await _make_integration(db_session)

    def _broken(*args, **kwargs):
        raise ConnectionError("broker unreachable")

    monkeypatch.setattr(run_shopify_recovery_scan_task, "apply_async", _broken)

    async with await make_authenticated_client(db_session, permission_codes=EXECUTE) as client:
        response = await client.post(f"{BASE}/{integration.id}/scans", json={})

    assert response.status_code == 202
    assert "could not be queued" in response.json()["message"]


# --- Listing / detail ---------------------------------------------------------


async def test_list_and_get_scan(db_session: AsyncSession, make_authenticated_client) -> None:
    integration = await _make_integration(db_session)
    scan = await _completed_scan(db_session, integration.id, confirmed_safe_ids=["1"])

    async with await make_authenticated_client(db_session, permission_codes=READ) as client:
        list_response = await client.get(f"{BASE}/scans")
        assert list_response.status_code == 200
        assert any(row["id"] == str(scan.id) for row in list_response.json()["data"])

        detail_response = await client.get(f"{BASE}/scans/{scan.id}")
        assert detail_response.status_code == 200
        assert detail_response.json()["data"]["result_report"]["missing_ids"] == ["1", "needs-1"]


# --- Execution: server-side re-validation of confirmed_safe ids -------------


async def test_execution_rejects_ids_outside_confirmed_safe_set(
    db_session: AsyncSession, make_authenticated_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    integration = await _make_integration(db_session)
    scan = await _completed_scan(db_session, integration.id, confirmed_safe_ids=["1"])
    _stub_apply_async(monkeypatch)

    async with await make_authenticated_client(db_session, permission_codes=EXECUTE) as client:
        response = await client.post(
            f"{BASE}/scans/{scan.id}/executions",
            json={
                "external_ids": ["needs-1"],  # classified needs_review, not confirmed_safe
                "confirm": True,
                "confirmation_phrase": endpoint.CONFIRMATION_PHRASE,
            },
        )

    assert response.status_code == 422 or response.status_code == 400


async def test_execution_rejects_bad_confirmation_phrase(
    db_session: AsyncSession, make_authenticated_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    integration = await _make_integration(db_session)
    scan = await _completed_scan(db_session, integration.id, confirmed_safe_ids=["1"])
    _stub_apply_async(monkeypatch)

    async with await make_authenticated_client(db_session, permission_codes=EXECUTE) as client:
        response = await client.post(
            f"{BASE}/scans/{scan.id}/executions",
            json={"external_ids": ["1"], "confirm": True, "confirmation_phrase": "wrong phrase"},
        )

    assert response.status_code in (400, 422)


async def test_execution_rejects_missing_confirm_flag(
    db_session: AsyncSession, make_authenticated_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    integration = await _make_integration(db_session)
    scan = await _completed_scan(db_session, integration.id, confirmed_safe_ids=["1"])
    _stub_apply_async(monkeypatch)

    async with await make_authenticated_client(db_session, permission_codes=EXECUTE) as client:
        response = await client.post(
            f"{BASE}/scans/{scan.id}/executions",
            json={
                "external_ids": ["1"],
                "confirm": False,
                "confirmation_phrase": endpoint.CONFIRMATION_PHRASE,
            },
        )

    assert response.status_code in (400, 422)


async def test_execution_rejects_non_completed_scan(
    db_session: AsyncSession, make_authenticated_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    integration = await _make_integration(db_session)
    scan = await _completed_scan(
        db_session,
        integration.id,
        confirmed_safe_ids=["1"],
        status=ShopifyRecoveryScanStatus.QUEUED,
    )
    _stub_apply_async(monkeypatch)

    async with await make_authenticated_client(db_session, permission_codes=EXECUTE) as client:
        response = await client.post(
            f"{BASE}/scans/{scan.id}/executions",
            json={
                "external_ids": ["1"],
                "confirm": True,
                "confirmation_phrase": endpoint.CONFIRMATION_PHRASE,
            },
        )

    assert response.status_code in (400, 422)


async def test_execution_rejects_scope_denied_scan(
    db_session: AsyncSession, make_authenticated_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    integration = await _make_integration(db_session)
    scan = await _completed_scan(
        db_session,
        integration.id,
        confirmed_safe_ids=["1"],
        status=ShopifyRecoveryScanStatus.SCOPE_DENIED,
        scopes_verified=False,
        coverage_verified=False,
    )
    _stub_apply_async(monkeypatch)

    async with await make_authenticated_client(db_session, permission_codes=EXECUTE) as client:
        response = await client.post(
            f"{BASE}/scans/{scan.id}/executions",
            json={
                "external_ids": ["1"],
                "confirm": True,
                "confirmation_phrase": endpoint.CONFIRMATION_PHRASE,
            },
        )

    assert response.status_code in (400, 422)


async def test_execution_rejects_coverage_not_verified_even_if_completed(
    db_session: AsyncSession, make_authenticated_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `completed` scan with `coverage_verified=False` (e.g. a CSV
    import whose date range didn't cover the declared range, or a
    shopify_api scan whose crawl hit the page cap) must be rejected --
    this is the field the endpoint gates on, not `scopes_verified`."""
    integration = await _make_integration(db_session)
    scan = await _completed_scan(
        db_session,
        integration.id,
        confirmed_safe_ids=["1"],
        scopes_verified=True,
        coverage_verified=False,
    )
    _stub_apply_async(monkeypatch)

    async with await make_authenticated_client(db_session, permission_codes=EXECUTE) as client:
        response = await client.post(
            f"{BASE}/scans/{scan.id}/executions",
            json={
                "external_ids": ["1"],
                "confirm": True,
                "confirmation_phrase": endpoint.CONFIRMATION_PHRASE,
            },
        )

    assert response.status_code in (400, 422)


async def test_execution_allowed_for_csv_scan_with_coverage_verified_and_scopes_false(
    db_session: AsyncSession, make_authenticated_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A CSV-import scan NEVER has `scopes_verified=True` (no Shopify
    OAuth call was ever made) -- execution must still be allowed once
    `coverage_verified=True` was independently established."""
    integration = await _make_integration(db_session)
    scan = await _completed_scan(
        db_session,
        integration.id,
        confirmed_safe_ids=["1"],
        source=ShopifyRecoveryScanSource.CSV_IMPORT,
        scopes_verified=False,
        coverage_verified=True,
    )
    calls = _stub_apply_async(monkeypatch)

    async with await make_authenticated_client(db_session, permission_codes=EXECUTE) as client:
        response = await client.post(
            f"{BASE}/scans/{scan.id}/executions",
            json={
                "external_ids": ["1"],
                "confirm": True,
                "confirmation_phrase": endpoint.CONFIRMATION_PHRASE,
            },
        )

    assert response.status_code == 202
    assert len(calls) == 1 and calls[0][0] == "execution"


async def test_execution_starts_and_enqueues_when_everything_checks_out(
    db_session: AsyncSession, make_authenticated_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    integration = await _make_integration(db_session)
    scan = await _completed_scan(db_session, integration.id, confirmed_safe_ids=["1", "2"])
    calls = _stub_apply_async(monkeypatch)

    async with await make_authenticated_client(db_session, permission_codes=EXECUTE) as client:
        response = await client.post(
            f"{BASE}/scans/{scan.id}/executions",
            json={
                "external_ids": ["1", "2"],
                "confirm": True,
                "confirmation_phrase": endpoint.CONFIRMATION_PHRASE,
            },
        )

    assert response.status_code == 202
    body = response.json()["data"]
    assert body["status"] == "queued"
    assert sorted(body["requested_external_ids"]) == ["1", "2"]
    assert len(calls) == 1 and calls[0][0] == "execution"

    execution = await ShopifyRecoveryExecutionRepository(db_session).get_by_id(body["id"])
    assert execution is not None
    assert execution.status == ShopifyRecoveryExecutionStatus.QUEUED
    assert execution.confirmation_phrase_matched is True


async def test_get_execution(db_session: AsyncSession, make_authenticated_client) -> None:
    integration = await _make_integration(db_session)
    scan = await _completed_scan(db_session, integration.id, confirmed_safe_ids=["1"])
    execution = await ShopifyRecoveryExecutionRepository(db_session).create(
        scan_id=scan.id, integration_id=integration.id, requested_external_ids=["1"]
    )
    await db_session.commit()

    async with await make_authenticated_client(db_session, permission_codes=READ) as client:
        response = await client.get(f"{BASE}/executions/{execution.id}")

    assert response.status_code == 200
    assert response.json()["data"]["id"] == str(execution.id)


# --- CSV import: scopes_verified always False, coverage_verified wiring -----


async def test_csv_import_never_sets_scopes_verified_true_and_verifies_full_coverage(
    db_session: AsyncSession, make_authenticated_client
) -> None:
    integration = await _make_integration(db_session)

    adapter = ShopifyAdapter()
    existing_node = _shopify_order_node("900", "2024-01-01T00:00:00Z")
    await ENTITY_UPSERT_HANDLERS["orders"](db_session, adapter.normalize("orders", existing_node))
    await IntegrationRepository(db_session).update(
        integration, last_successful_sync_at=datetime(2024, 2, 1, tzinfo=UTC)
    )
    await db_session.commit()

    now = datetime.now(UTC)
    csv_text = (
        "Shopify Order ID,Order Number,Order Date,Financial Status,Cancelled\n"
        "5001,#5001,2024-01-01,paid,false\n"
        f"5002,#5002,{now.strftime('%Y-%m-%d')},paid,false\n"
    )

    async with await make_authenticated_client(db_session, permission_codes=EXECUTE) as client:
        response = await client.post(
            f"{BASE}/{integration.id}/scans/csv-import",
            data={
                "expected_start_date": "2024-01-01",
                "expected_end_date": now.strftime("%Y-%m-%d"),
            },
            files={"file": ("orders.csv", io.BytesIO(csv_text.encode()), "text/csv")},
        )

    assert response.status_code == 200
    body = response.json()["data"]
    assert body["source"] == "csv_import"
    assert body["scopes_verified"] is False
    assert body["coverage_verified"] is True
    assert body["coverage_note"]

    scan = await ShopifyRecoveryScanRepository(db_session).get_by_id(body["id"])
    assert scan.scopes_verified is False
    assert scan.coverage_verified is True


async def test_csv_import_coverage_false_without_declared_dates(
    db_session: AsyncSession, make_authenticated_client
) -> None:
    integration = await _make_integration(db_session)
    csv_text = (
        "Shopify Order ID,Order Number,Order Date,Financial Status,Cancelled\n"
        "5101,#5101,2024-01-01,paid,false\n"
    )

    async with await make_authenticated_client(db_session, permission_codes=EXECUTE) as client:
        response = await client.post(
            f"{BASE}/{integration.id}/scans/csv-import",
            files={"file": ("orders.csv", io.BytesIO(csv_text.encode()), "text/csv")},
        )

    assert response.status_code == 200
    body = response.json()["data"]
    assert body["scopes_verified"] is False
    assert body["coverage_verified"] is False
    assert "expected_start_date" in body["coverage_note"] or "expected_end_date" in body["coverage_note"]


async def test_csv_import_coverage_false_for_partial_date_range(
    db_session: AsyncSession, make_authenticated_client
) -> None:
    integration = await _make_integration(db_session)
    now = datetime.now(UTC)
    csv_text = (
        "Shopify Order ID,Order Number,Order Date,Financial Status,Cancelled\n"
        "5201,#5201,2024-01-01,paid,false\n"
        "5202,#5202,2024-03-01,paid,false\n"
    )

    async with await make_authenticated_client(db_session, permission_codes=EXECUTE) as client:
        response = await client.post(
            f"{BASE}/{integration.id}/scans/csv-import",
            data={
                "expected_start_date": "2024-01-01",
                "expected_end_date": now.strftime("%Y-%m-%d"),
            },
            files={"file": ("orders.csv", io.BytesIO(csv_text.encode()), "text/csv")},
        )

    assert response.status_code == 200
    body = response.json()["data"]
    assert body["coverage_verified"] is False
    assert "declared end" in body["coverage_note"]


async def test_csv_import_execution_blocked_when_coverage_not_verified(
    db_session: AsyncSession, make_authenticated_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    integration = await _make_integration(db_session)
    csv_text = (
        "Shopify Order ID,Order Number,Order Date,Financial Status,Cancelled\n"
        "5301,#5301,2024-01-01,paid,false\n"
    )
    _stub_apply_async(monkeypatch)

    async with await make_authenticated_client(db_session, permission_codes=EXECUTE) as client:
        import_response = await client.post(
            f"{BASE}/{integration.id}/scans/csv-import",
            files={"file": ("orders.csv", io.BytesIO(csv_text.encode()), "text/csv")},
        )
        scan_id = import_response.json()["data"]["id"]

        response = await client.post(
            f"{BASE}/scans/{scan_id}/executions",
            json={
                "external_ids": ["5301"],
                "confirm": True,
                "confirmation_phrase": endpoint.CONFIRMATION_PHRASE,
            },
        )

    assert response.status_code in (400, 422)


# --- Report download ---------------------------------------------------------


async def test_download_report_json(db_session: AsyncSession, make_authenticated_client) -> None:
    integration = await _make_integration(db_session)
    scan = await _completed_scan(db_session, integration.id, confirmed_safe_ids=["1"])

    async with await make_authenticated_client(db_session, permission_codes=READ) as client:
        response = await client.get(f"{BASE}/scans/{scan.id}/report?format=json")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    assert "attachment" in response.headers["content-disposition"]


async def test_download_report_csv(db_session: AsyncSession, make_authenticated_client) -> None:
    integration = await _make_integration(db_session)
    scan = await _completed_scan(db_session, integration.id, confirmed_safe_ids=["1"])

    async with await make_authenticated_client(db_session, permission_codes=READ) as client:
        response = await client.get(f"{BASE}/scans/{scan.id}/report?format=csv")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert "1" in response.text


# --- Credential protection ----------------------------------------------------


async def test_no_shopify_token_ever_appears_in_a_response(
    db_session: AsyncSession, make_authenticated_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.config import settings

    monkeypatch.setattr(settings, "SHOPIFY_ACCESS_TOKEN", "shpat_super_secret_value")
    monkeypatch.setattr(settings, "SHOPIFY_STORE_DOMAIN", "test-shop.myshopify.com")

    integration = await _make_integration(db_session)
    scan = await _completed_scan(db_session, integration.id, confirmed_safe_ids=["1"])

    async with await make_authenticated_client(db_session, permission_codes=READ) as client:
        detail = await client.get(f"{BASE}/scans/{scan.id}")
        report_json = await client.get(f"{BASE}/scans/{scan.id}/report?format=json")
        report_csv = await client.get(f"{BASE}/scans/{scan.id}/report?format=csv")

    for response in (detail, report_json, report_csv):
        assert "shpat_super_secret_value" not in response.text
