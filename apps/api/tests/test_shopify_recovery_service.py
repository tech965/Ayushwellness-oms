"""Tests for `app.services.shopify_recovery_service` -- the shared
logic extracted from the three Shopify recovery/audit scripts (see that
module's own docstring). Covers pagination/incomplete-scan, classification
edge cases, duplicate detection, month grouping, and the three higher-level
orchestration functions (`run_discovery_scan`, `classify_against_oms`,
`run_recovery_execution`) the new Celery tasks drive.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from app.integrations.entity_sync import ENTITY_UPSERT_HANDLERS
from app.integrations.shopify.adapter import ShopifyAdapter
from app.integrations.shopify.errors import ShopifyApiError
from app.repositories.order import OrderRepository
from app.services import shopify_recovery_service as svc
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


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


def _order_node(
    order_id: str,
    created_at: str | None,
    *,
    order_number: str | None = None,
    financial_status: str = "PAID",
    cancelled_at: str | None = None,
) -> dict:
    return {
        "id": f"gid://shopify/Order/{order_id}",
        "name": order_number or f"#{order_id}",
        "createdAt": created_at,
        "updatedAt": created_at,
        "cancelledAt": cancelled_at,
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


# --- crawl_all_orders / pagination -----------------------------------------


async def test_crawl_all_orders_pages_through_multiple_pages() -> None:
    page1 = _order_node("10", "2026-01-01T00:00:00Z")
    page2 = _order_node("11", "2026-01-02T00:00:00Z")
    client = _StubClient(
        [
            _orders_page([page1], has_next=True, cursor="cursor-1"),
            _orders_page([page2], has_next=False, cursor=None),
        ]
    )
    adapter = ShopifyAdapter(client=client)

    orders, incomplete = await svc.crawl_all_orders(adapter, query_filter="status:any", label="t")

    assert {o["external_id"] for o in orders} == {"10", "11"}
    assert incomplete is False


async def test_crawl_all_orders_reports_incomplete_when_page_cap_hit() -> None:
    node = _order_node("20", "2026-01-01T00:00:00Z")
    client = _StubClient(
        [
            _orders_page([node], has_next=True, cursor="c1"),
            _orders_page([node], has_next=True, cursor="c2"),
        ]
    )
    adapter = ShopifyAdapter(client=client)

    orders, incomplete = await svc.crawl_all_orders(
        adapter, query_filter=None, label="t", max_pages=2
    )

    assert incomplete is True
    assert len(orders) == 2


# --- verify_shopify_scopes ---------------------------------------------------


async def test_verify_scopes_fails_closed_on_request_error() -> None:
    adapter = ShopifyAdapter(client=_RaisingClient(ShopifyApiError("boom", error_type="authorization_error")))

    ok, reason, granted = await svc.verify_shopify_scopes(adapter)

    assert ok is False
    assert granted == set()
    assert "failed" in reason.lower()


# --- run_discovery_scan ------------------------------------------------------


async def test_run_discovery_scan_raises_scope_error_and_makes_no_order_call() -> None:
    raising_client = _RaisingClient(ShopifyApiError("missing scope", error_type="authorization_error"))
    adapter = ShopifyAdapter(client=raising_client)

    with pytest.raises(svc.ShopifyScopeError):
        await svc.run_discovery_scan(adapter, query_filter="status:any")

    assert raising_client.calls == 1  # only the scope check -- no order page requested


async def test_run_discovery_scan_returns_crawled_orders_when_scopes_pass() -> None:
    node = _order_node("1", "2026-01-01T00:00:00Z")
    client = _StubClient(
        [_scopes_response(["read_orders", "read_all_orders"]), _orders_page([node])]
    )
    adapter = ShopifyAdapter(client=client)

    discovery = await svc.run_discovery_scan(adapter, query_filter="status:any")

    assert discovery.incomplete is False
    assert {o["external_id"] for o in discovery.orders} == {"1"}
    assert {"read_orders", "read_all_orders"} <= discovery.granted_scopes


# --- classify_against_oms ----------------------------------------------------


async def test_classify_against_oms_diffs_against_existing_oms_orders(
    db_session: AsyncSession,
) -> None:
    adapter = ShopifyAdapter(client=_StubClient([]))
    existing_node = _order_node("100", "2024-01-01T00:00:00Z")
    await ENTITY_UPSERT_HANDLERS["orders"](db_session, adapter.normalize("orders", existing_node))
    await db_session.commit()

    missing_node = _order_node("101", "2024-01-02T00:00:00Z")
    discovery = svc.DiscoveryResult(
        orders=[
            adapter.normalize("orders", existing_node),
            adapter.normalize("orders", missing_node),
        ],
        incomplete=False,
        granted_scopes={"read_orders", "read_all_orders"},
    )

    scan = await svc.classify_against_oms(db_session, discovery)

    assert scan.shopify_total_orders_scanned == 2
    assert scan.oms_total_shopify_orders == 1
    assert scan.missing_ids == ["101"]
    assert scan.classification["confirmed_safe"] == [
        d for d in scan.missing_order_details if d["external_id"] == "101"
    ]
    assert scan.missing_by_month == {"2024-01": 1}


# --- classify_missing_orders / build_order_detail / month_key ---------------


def _detail(external_id, *, is_cancelled=False, financial_status="paid", sync_error_count=0, prefixes=None):
    return {
        "external_id": external_id,
        "order_number": f"#{external_id}",
        "in_shopify": True,
        "in_oms": False,
        "shopify_created_at": None,
        "shopify_updated_at": None,
        "financial_status": financial_status,
        "fulfillment_status": "unfulfilled",
        "is_cancelled": is_cancelled,
        "oms_status": None,
        "oms_updated_at": None,
        "sync_error_count": sync_error_count,
        "sync_error_types": [],
        "sync_error_message_prefixes": prefixes or [],
        "failure_reason": None,
    }


def test_classify_missing_orders_excludes_cancelled_and_failed() -> None:
    result = svc.classify_missing_orders(
        [_detail("1", is_cancelled=True), _detail("2", financial_status="failed")]
    )
    assert {d["external_id"] for d in result["excluded"]} == {"1", "2"}


def test_classify_missing_orders_safe_when_only_known_fixed_bug_signature() -> None:
    result = svc.classify_missing_orders(
        [_detail("5", sync_error_count=1, prefixes=['relation "order_inventory_reservations" does not exist'])]
    )
    assert [d["external_id"] for d in result["confirmed_safe"]] == ["5"]


def test_classify_missing_orders_needs_review_for_unexplained_sync_error() -> None:
    result = svc.classify_missing_orders(
        [_detail("6", sync_error_count=1, prefixes=["ValidationError: phone number is invalid"])]
    )
    assert [d["external_id"] for d in result["needs_review"]] == ["6"]


def test_month_key_handles_none() -> None:
    assert svc.month_key(None) == "unknown"
    assert svc.month_key(datetime(2026, 3, 15, tzinfo=UTC)) == "2026-03"


# --- detect_duplicate_order_number_candidates --------------------------------


def test_detect_duplicate_order_number_candidates_flags_shared_numbers() -> None:
    orders = [
        {"external_id": "1", "order_number": "#1001"},
        {"external_id": "2", "order_number": "#1001"},
        {"external_id": "3", "order_number": "#1002"},
    ]
    assert svc.detect_duplicate_order_number_candidates(orders) == {"#1001": ["1", "2"]}


def test_detect_duplicate_order_number_candidates_empty_when_all_unique() -> None:
    orders = [{"external_id": "1", "order_number": "#1001"}, {"external_id": "2", "order_number": "#1002"}]
    assert svc.detect_duplicate_order_number_candidates(orders) == {}


# --- process_orders / run_recovery_execution ---------------------------------


async def test_run_recovery_execution_defensive_recheck_and_verification(
    db_session: AsyncSession,
) -> None:
    adapter = ShopifyAdapter(client=_StubClient([]))
    # "200" already present in the OMS by the time execution runs.
    already_present_node = _order_node("200", "2024-01-01T00:00:00Z")
    await ENTITY_UPSERT_HANDLERS["orders"](
        db_session, adapter.normalize("orders", already_present_node)
    )
    await db_session.commit()

    missing_node = _order_node("201", "2024-01-02T00:00:00Z")
    all_orders_by_external_id = {
        "200": adapter.normalize("orders", already_present_node),
        "201": adapter.normalize("orders", missing_node),
    }

    result = await svc.run_recovery_execution(
        db_session,
        recovery_candidate_ids=["200", "201"],
        all_orders_by_external_id=all_orders_by_external_id,
    )

    assert result.already_present_ids == ["200"]
    assert result.process_result["created"] == 1
    assert result.recovered_ids == ["201"]
    assert result.still_missing_ids == []

    recovered = await OrderRepository(db_session).get_by_source_external_id(
        source_system="shopify", external_id="201"
    )
    assert recovered is not None


async def test_run_recovery_execution_isolates_per_order_failure(db_session: AsyncSession) -> None:
    adapter = ShopifyAdapter(client=_StubClient([]))
    good_node = _order_node("301", "2024-01-01T00:00:00Z")
    bad_node = _order_node("302", "2024-01-02T00:00:00Z")

    real_handler = ENTITY_UPSERT_HANDLERS["orders"]

    async def _flaky(session, normalized):
        if normalized["external_id"] == "302":
            raise RuntimeError("simulated failure")
        return await real_handler(session, normalized)

    original = ENTITY_UPSERT_HANDLERS["orders"]
    ENTITY_UPSERT_HANDLERS["orders"] = _flaky
    try:
        result = await svc.run_recovery_execution(
            db_session,
            recovery_candidate_ids=["301", "302"],
            all_orders_by_external_id={
                "301": adapter.normalize("orders", good_node),
                "302": adapter.normalize("orders", bad_node),
            },
        )
    finally:
        ENTITY_UPSERT_HANDLERS["orders"] = original

    assert result.process_result["created"] == 1
    assert result.process_result["failed"] == 1
    assert result.recovered_ids == ["301"]
    assert result.still_missing_ids == ["302"]
