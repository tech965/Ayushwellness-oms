"""Tests for `app.tasks.shopify_recovery_tasks` -- the two Celery tasks
driving Historical Order Recovery. Every test calls the internal `_run_scan`/
`_run_execution` coroutines directly (same pattern as `tests/
test_scheduled_sync.py`'s `db_session_cm`) rather than the `@celery_app.task`
wrappers, since those call `asyncio.run(...)` which cannot run inside an
already-running event loop (pytest-asyncio).
"""

from __future__ import annotations

import pytest
from app.integrations.entity_sync import ENTITY_UPSERT_HANDLERS
from app.integrations.shopify.adapter import ShopifyAdapter
from app.integrations.shopify.errors import ShopifyApiError
from app.models.enums import IntegrationStatus, IntegrationType
from app.models.integration import IntegrationCode
from app.models.order import Order
from app.models.shopify_recovery import (
    ShopifyRecoveryExecutionStatus,
    ShopifyRecoveryScanSource,
    ShopifyRecoveryScanStatus,
)
from app.repositories.integration import IntegrationRepository
from app.repositories.order import OrderRepository
from app.repositories.shopify_recovery import (
    ShopifyRecoveryExecutionRepository,
    ShopifyRecoveryScanRepository,
)
from app.tasks import shopify_recovery_tasks as tasks
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class db_session_cm:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def __aenter__(self) -> AsyncSession:
        return self._session

    async def __aexit__(self, *exc_info: object) -> None:
        return None


class _StubClient:
    def __init__(self, responses: list) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[str, dict | None]] = []

    async def execute(self, query: str, variables: dict | None = None) -> dict:
        self.calls.append((query, variables))
        return self._responses.pop(0)

    async def aclose(self) -> None:
        pass


class _RaisingClient:
    def __init__(self, exc: Exception) -> None:
        self._exc = exc
        self.calls = 0

    async def execute(self, query: str, variables: dict | None = None) -> dict:
        self.calls += 1
        raise self._exc

    async def aclose(self) -> None:
        pass


def _scopes_response(handles: list[str]) -> dict:
    return {"currentAppInstallation": {"accessScopes": [{"handle": h} for h in handles]}}


def _order_node(order_id: str, created_at: str, *, financial_status: str = "PAID") -> dict:
    return {
        "id": f"gid://shopify/Order/{order_id}",
        "name": f"#{order_id}",
        "createdAt": created_at,
        "updatedAt": created_at,
        "cancelledAt": None,
        "currencyCode": "INR",
        "displayFinancialStatus": financial_status,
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


def _orders_page(nodes: list[dict], *, has_next: bool = False, cursor: str | None = None) -> dict:
    return {
        "orders": {
            "pageInfo": {"hasNextPage": has_next, "endCursor": cursor},
            "edges": [{"node": n} for n in nodes],
        }
    }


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


def _patch_common(monkeypatch: pytest.MonkeyPatch, db_session: AsyncSession, client) -> None:
    monkeypatch.setattr(tasks, "ShopifyAdapter", lambda: ShopifyAdapter(client=client))
    monkeypatch.setattr(
        tasks, "ShopifyConfig", type("_Cfg", (), {"from_settings": staticmethod(lambda: object())})
    )
    monkeypatch.setattr(tasks, "AsyncSessionLocal", lambda: db_session_cm(db_session))


# --- Scan task ----------------------------------------------------------------


async def test_run_scan_fails_closed_on_scope_denial_without_crawling(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    integration = await _make_integration(db_session)
    scan = await ShopifyRecoveryScanRepository(db_session).create(integration_id=integration.id)
    await db_session.commit()

    raising_client = _RaisingClient(ShopifyApiError("no scope", error_type="authorization_error"))
    _patch_common(monkeypatch, db_session, raising_client)

    await tasks._run_scan(str(scan.id))

    refreshed = await ShopifyRecoveryScanRepository(db_session).get_by_id(scan.id)
    assert refreshed.status == ShopifyRecoveryScanStatus.SCOPE_DENIED
    assert refreshed.scopes_verified is False
    assert refreshed.coverage_verified is False
    assert raising_client.calls == 1  # only the scope check -- no order page requested
    assert refreshed.shopify_total_orders_scanned == 0


async def test_run_scan_status_transitions_queued_running_completed(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    integration = await _make_integration(db_session)
    scan = await ShopifyRecoveryScanRepository(db_session).create(integration_id=integration.id)
    await db_session.commit()
    assert scan.status == ShopifyRecoveryScanStatus.QUEUED

    missing_node = _order_node("500", "2024-01-01T00:00:00Z")
    client = _StubClient(
        [_scopes_response(["read_orders", "read_all_orders"]), _orders_page([missing_node])]
    )
    _patch_common(monkeypatch, db_session, client)

    await tasks._run_scan(str(scan.id))

    refreshed = await ShopifyRecoveryScanRepository(db_session).get_by_id(scan.id)
    assert refreshed.status == ShopifyRecoveryScanStatus.COMPLETED
    assert refreshed.started_at is not None
    assert refreshed.completed_at is not None
    assert refreshed.scopes_verified is True
    assert refreshed.coverage_verified is True
    assert refreshed.coverage_note is not None
    assert refreshed.shopify_total_orders_scanned == 1
    assert refreshed.missing_count == 1
    assert refreshed.confirmed_safe_count == 1
    assert refreshed.result_report is not None
    assert refreshed.result_report["missing_ids"] == ["500"]


async def test_run_scan_coverage_verified_false_when_crawl_hits_page_cap(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scopes can be fully confirmed and the scan can still `complete`,
    but if the crawl only got through MAX_PAGES before Shopify ran out
    of pages, the result is a lower bound -- `coverage_verified` must be
    False even though `scopes_verified` is True."""
    from app.services import shopify_recovery_service as svc

    integration = await _make_integration(db_session)
    scan = await ShopifyRecoveryScanRepository(db_session).create(integration_id=integration.id)
    await db_session.commit()

    node = _order_node("510", "2024-01-01T00:00:00Z")
    client = _StubClient(
        [
            _scopes_response(["read_orders", "read_all_orders"]),
            _orders_page([node], has_next=True, cursor="c1"),
        ]
    )
    _patch_common(monkeypatch, db_session, client)
    monkeypatch.setattr(svc, "MAX_PAGES", 1)

    await tasks._run_scan(str(scan.id))

    refreshed = await ShopifyRecoveryScanRepository(db_session).get_by_id(scan.id)
    assert refreshed.status == ShopifyRecoveryScanStatus.COMPLETED
    assert refreshed.scopes_verified is True
    assert refreshed.scan_incomplete is True
    assert refreshed.coverage_verified is False
    assert "page cap" in (refreshed.coverage_note or "").lower()


async def test_run_scan_existing_order_protection_and_duplicate_detection(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    integration = await _make_integration(db_session)
    scan = await ShopifyRecoveryScanRepository(db_session).create(integration_id=integration.id)
    await db_session.commit()

    adapter = ShopifyAdapter(client=_StubClient([]))
    existing_node = _order_node("600", "2024-01-01T00:00:00Z")
    await ENTITY_UPSERT_HANDLERS["orders"](db_session, adapter.normalize("orders", existing_node))
    await db_session.commit()

    # "601"/"602" share an order_number -- a duplicate candidate; "600" is
    # already in the OMS and must never be reported as missing.
    dup_a = _order_node("601", "2024-02-01T00:00:00Z")
    dup_a["name"] = "#DUP"
    dup_b = _order_node("602", "2024-02-01T00:00:00Z")
    dup_b["name"] = "#DUP"
    client = _StubClient(
        [
            _scopes_response(["read_orders", "read_all_orders"]),
            _orders_page([existing_node, dup_a, dup_b]),
        ]
    )
    _patch_common(monkeypatch, db_session, client)

    await tasks._run_scan(str(scan.id))

    refreshed = await ShopifyRecoveryScanRepository(db_session).get_by_id(scan.id)
    assert refreshed.status == ShopifyRecoveryScanStatus.COMPLETED
    assert sorted(refreshed.result_report["missing_ids"]) == ["601", "602"]
    assert refreshed.duplicate_order_number_candidates == {"#DUP": ["601", "602"]}


async def test_run_scan_marks_failed_on_unexpected_error(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    integration = await _make_integration(db_session)
    scan = await ShopifyRecoveryScanRepository(db_session).create(integration_id=integration.id)
    await db_session.commit()

    client = _StubClient(
        [_scopes_response(["read_orders", "read_all_orders"]), _orders_page([])]
    )
    _patch_common(monkeypatch, db_session, client)

    async def _boom(session, discovery):
        raise RuntimeError("simulated classify failure")

    monkeypatch.setattr(tasks, "classify_against_oms", _boom)

    await tasks._run_scan(str(scan.id))

    refreshed = await ShopifyRecoveryScanRepository(db_session).get_by_id(scan.id)
    assert refreshed.status == ShopifyRecoveryScanStatus.FAILED
    assert "simulated classify failure" in refreshed.error_message


# --- Execution task -----------------------------------------------------------


async def _completed_scan_with_report(db_session: AsyncSession, integration_id, *, missing_node):
    adapter = ShopifyAdapter(client=_StubClient([]))
    normalized = adapter.normalize("orders", missing_node)
    from app.services.shopify_recovery_service import DiscoveryResult, classify_against_oms

    discovery = DiscoveryResult(orders=[normalized], incomplete=False, granted_scopes={"read_orders", "read_all_orders"})
    scan_result = await classify_against_oms(db_session, discovery)
    scan_repo = ShopifyRecoveryScanRepository(db_session)
    scan = await scan_repo.create(
        integration_id=integration_id,
        status=ShopifyRecoveryScanStatus.COMPLETED,
        source=ShopifyRecoveryScanSource.SHOPIFY_API,
        scopes_verified=True,
        result_report=tasks._scan_result_to_report(scan_result),
        confirmed_safe_count=len(scan_result.classification["confirmed_safe"]),
    )
    await db_session.commit()
    return scan


async def test_run_execution_recovers_confirmed_safe_order_idempotently(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    integration = await _make_integration(db_session)
    missing_node = _order_node("700", "2024-01-01T00:00:00Z")
    scan = await _completed_scan_with_report(db_session, integration.id, missing_node=missing_node)

    exec_repo = ShopifyRecoveryExecutionRepository(db_session)
    execution = await exec_repo.create(
        scan_id=scan.id,
        integration_id=integration.id,
        requested_external_ids=["700"],
        confirmation_phrase_matched=True,
    )
    await db_session.commit()

    monkeypatch.setattr(tasks, "AsyncSessionLocal", lambda: db_session_cm(db_session))

    await tasks._run_execution(str(execution.id))

    refreshed = await exec_repo.get_by_id(execution.id)
    assert refreshed.status == ShopifyRecoveryExecutionStatus.COMPLETED
    assert refreshed.created_count == 1
    assert refreshed.recovered_ids == ["700"]
    order = await OrderRepository(db_session).get_by_source_external_id(
        source_system="shopify", external_id="700"
    )
    assert order is not None

    # Idempotent re-run: a second execution against the same ids never
    # duplicates and recognizes the order as already present.
    execution2 = await exec_repo.create(
        scan_id=scan.id,
        integration_id=integration.id,
        requested_external_ids=["700"],
        confirmation_phrase_matched=True,
    )
    await db_session.commit()
    await tasks._run_execution(str(execution2.id))
    refreshed2 = await exec_repo.get_by_id(execution2.id)
    assert refreshed2.status == ShopifyRecoveryExecutionStatus.COMPLETED
    assert refreshed2.created_count == 0
    assert refreshed2.skipped_already_present_count == 1
    assert refreshed2.already_present_ids == ["700"]


async def test_run_execution_never_recrawls_shopify(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The execution task must re-derive order payloads from the scan's
    stored `result_report` only -- never touch the Shopify adapter."""
    integration = await _make_integration(db_session)
    missing_node = _order_node("701", "2024-01-01T00:00:00Z")
    scan = await _completed_scan_with_report(db_session, integration.id, missing_node=missing_node)

    exec_repo = ShopifyRecoveryExecutionRepository(db_session)
    execution = await exec_repo.create(
        scan_id=scan.id,
        integration_id=integration.id,
        requested_external_ids=["701"],
        confirmation_phrase_matched=True,
    )
    await db_session.commit()

    def _fail_if_adapter_constructed():
        raise AssertionError("ShopifyAdapter must never be constructed by the execution task")

    monkeypatch.setattr(tasks, "ShopifyAdapter", _fail_if_adapter_constructed)
    monkeypatch.setattr(tasks, "AsyncSessionLocal", lambda: db_session_cm(db_session))

    await tasks._run_execution(str(execution.id))

    refreshed = await exec_repo.get_by_id(execution.id)
    assert refreshed.status == ShopifyRecoveryExecutionStatus.COMPLETED
    assert refreshed.created_count == 1


async def test_run_execution_isolates_per_order_failure(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    integration = await _make_integration(db_session)
    good_node = _order_node("702", "2024-01-01T00:00:00Z")
    bad_node = _order_node("703", "2024-01-02T00:00:00Z")

    adapter = ShopifyAdapter(client=_StubClient([]))
    from app.services.shopify_recovery_service import DiscoveryResult, classify_against_oms

    discovery = DiscoveryResult(
        orders=[adapter.normalize("orders", good_node), adapter.normalize("orders", bad_node)],
        incomplete=False,
        granted_scopes={"read_orders", "read_all_orders"},
    )
    scan_result = await classify_against_oms(db_session, discovery)
    scan = await ShopifyRecoveryScanRepository(db_session).create(
        integration_id=integration.id,
        status=ShopifyRecoveryScanStatus.COMPLETED,
        scopes_verified=True,
        result_report=tasks._scan_result_to_report(scan_result),
    )
    await db_session.commit()

    exec_repo = ShopifyRecoveryExecutionRepository(db_session)
    execution = await exec_repo.create(
        scan_id=scan.id,
        integration_id=integration.id,
        requested_external_ids=["702", "703"],
        confirmation_phrase_matched=True,
    )
    await db_session.commit()

    real_handler = ENTITY_UPSERT_HANDLERS["orders"]

    async def _flaky(session, normalized):
        if normalized["external_id"] == "703":
            raise RuntimeError("simulated failure")
        return await real_handler(session, normalized)

    monkeypatch.setitem(ENTITY_UPSERT_HANDLERS, "orders", _flaky)
    monkeypatch.setattr(tasks, "AsyncSessionLocal", lambda: db_session_cm(db_session))

    await tasks._run_execution(str(execution.id))

    refreshed = await exec_repo.get_by_id(execution.id)
    assert refreshed.status == ShopifyRecoveryExecutionStatus.COMPLETED
    assert refreshed.created_count == 1
    assert refreshed.failed_count == 1
    assert refreshed.recovered_ids == ["702"]
    assert refreshed.still_missing_ids == ["703"]


async def test_run_execution_combined_batch_success_failure_already_present(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One execution batch containing all three outcomes at once: an
    order that recovers successfully, an order whose upsert fails, and
    an order already present in the OMS before the batch even starts.
    Confirms the three outcomes land in their correct result buckets,
    the already-present order is never touched/reprocessed, one
    failure doesn't roll back the successful sibling, and a retry of
    the same batch never duplicates the already-recovered order."""
    integration = await _make_integration(db_session)

    good_node = _order_node("710", "2024-01-01T00:00:00Z")
    bad_node = _order_node("711", "2024-01-02T00:00:00Z")
    existing_node = _order_node("712", "2024-01-03T00:00:00Z")

    # "712" is already in the OMS *before* the scan ever ran.
    adapter = ShopifyAdapter(client=_StubClient([]))
    await ENTITY_UPSERT_HANDLERS["orders"](db_session, adapter.normalize("orders", existing_node))
    await db_session.commit()
    pre_existing_updated_at = (
        await db_session.execute(
            select(Order.updated_at).where(Order.source_system == "shopify", Order.external_id == "712")
        )
    ).scalar_one()

    from app.services.shopify_recovery_service import DiscoveryResult, classify_against_oms

    discovery = DiscoveryResult(
        orders=[
            adapter.normalize("orders", good_node),
            adapter.normalize("orders", bad_node),
            adapter.normalize("orders", existing_node),
        ],
        incomplete=False,
        granted_scopes={"read_orders", "read_all_orders"},
    )
    scan_result = await classify_against_oms(db_session, discovery)
    # "712" is already in OMS, so it's correctly excluded from "missing".
    assert sorted(scan_result.missing_ids) == ["710", "711"]

    scan = await ShopifyRecoveryScanRepository(db_session).create(
        integration_id=integration.id,
        status=ShopifyRecoveryScanStatus.COMPLETED,
        scopes_verified=True,
        coverage_verified=True,
        result_report=tasks._scan_result_to_report(scan_result),
    )
    await db_session.commit()
    scan_id = scan.id
    integration_id = integration.id

    exec_repo = ShopifyRecoveryExecutionRepository(db_session)
    execution = await exec_repo.create(
        scan_id=scan_id,
        integration_id=integration_id,
        requested_external_ids=["710", "711", "712"],
        confirmation_phrase_matched=True,
    )
    await db_session.commit()
    execution_id = execution.id

    real_handler = ENTITY_UPSERT_HANDLERS["orders"]
    handler_calls: list[str] = []

    async def _flaky(session, normalized):
        handler_calls.append(normalized["external_id"])
        if normalized["external_id"] == "711":
            raise RuntimeError("simulated failure")
        return await real_handler(session, normalized)

    monkeypatch.setitem(ENTITY_UPSERT_HANDLERS, "orders", _flaky)
    monkeypatch.setattr(tasks, "AsyncSessionLocal", lambda: db_session_cm(db_session))

    await tasks._run_execution(str(execution_id))

    refreshed = await exec_repo.get_by_id(execution_id)
    assert refreshed.status == ShopifyRecoveryExecutionStatus.COMPLETED
    assert refreshed.created_count == 1
    assert refreshed.failed_count == 1
    assert refreshed.skipped_already_present_count == 1
    assert refreshed.recovered_ids == ["710"]
    assert refreshed.still_missing_ids == ["711"]
    assert refreshed.already_present_ids == ["712"]
    # The already-present order was never even passed to the handler --
    # one failure elsewhere in the batch cannot roll it back, because it
    # was never part of the write batch at all.
    assert "712" not in handler_calls

    order_710 = await OrderRepository(db_session).get_by_source_external_id(
        source_system="shopify", external_id="710"
    )
    assert order_710 is not None
    order_711 = await OrderRepository(db_session).get_by_source_external_id(
        source_system="shopify", external_id="711"
    )
    assert order_711 is None
    order_712 = await OrderRepository(db_session).get_by_source_external_id(
        source_system="shopify", external_id="712"
    )
    assert order_712 is not None
    # Never overwritten or reprocessed -- same row, untouched.
    post_updated_at = (
        await db_session.execute(
            select(Order.updated_at).where(Order.source_system == "shopify", Order.external_id == "712")
        )
    ).scalar_one()
    assert post_updated_at == pre_existing_updated_at

    # Retry the identical batch: the successful "710" must never be
    # duplicated/re-upserted, and "712" remains correctly already-present.
    execution2 = await exec_repo.create(
        scan_id=scan_id,
        integration_id=integration_id,
        requested_external_ids=["710", "711", "712"],
        confirmation_phrase_matched=True,
    )
    await db_session.commit()
    execution2_id = execution2.id
    handler_calls.clear()

    await tasks._run_execution(str(execution2_id))

    refreshed2 = await exec_repo.get_by_id(execution2_id)
    assert refreshed2.status == ShopifyRecoveryExecutionStatus.COMPLETED
    assert refreshed2.created_count == 0
    assert refreshed2.failed_count == 1  # "711" still genuinely fails every retry
    assert refreshed2.skipped_already_present_count == 2  # "710" and "712" both now already-present
    assert refreshed2.already_present_ids == ["710", "712"]
    assert "710" not in handler_calls  # never re-upserted/duplicated on retry

    all_710 = (
        await db_session.execute(
            select(func.count())
            .select_from(Order)
            .where(Order.source_system == "shopify", Order.external_id == "710")
        )
    ).scalar_one()
    assert all_710 == 1  # exactly one row -- no duplicate from the retry


async def test_run_execution_marks_failed_and_rolls_back_on_missing_report(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    integration = await _make_integration(db_session)
    scan = await ShopifyRecoveryScanRepository(db_session).create(
        integration_id=integration.id,
        status=ShopifyRecoveryScanStatus.COMPLETED,
        scopes_verified=True,
        result_report=None,
    )
    await db_session.commit()

    exec_repo = ShopifyRecoveryExecutionRepository(db_session)
    execution = await exec_repo.create(
        scan_id=scan.id,
        integration_id=integration.id,
        requested_external_ids=["999"],
        confirmation_phrase_matched=True,
    )
    await db_session.commit()

    monkeypatch.setattr(tasks, "AsyncSessionLocal", lambda: db_session_cm(db_session))

    await tasks._run_execution(str(execution.id))

    refreshed = await exec_repo.get_by_id(execution.id)
    assert refreshed.status == ShopifyRecoveryExecutionStatus.FAILED
    assert refreshed.error_message is not None
