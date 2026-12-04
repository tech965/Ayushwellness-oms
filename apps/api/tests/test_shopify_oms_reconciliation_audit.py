"""Tests for scripts/shopify_oms_reconciliation_audit.py -- a read-only,
full-history Shopify <-> OMS reconciliation audit (not yet run against
production). Covers the fail-closed permission check, the datetime
sort fix, and the watermark reporting added after code review.

Loaded by file path (the `scripts/` directory is not a package),
same pattern as the other scripts/ test files in this directory.
Every test injects a stubbed Shopify client -- none of this ever
makes a real network call.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from app.integrations.entity_sync import ENTITY_UPSERT_HANDLERS
from app.integrations.shopify.adapter import ShopifyAdapter
from app.integrations.shopify.errors import ShopifyApiError
from app.models.enums import IntegrationStatus, IntegrationType, SyncJobStatus, SyncType
from app.models.integration import IntegrationCode
from app.repositories.integration import IntegrationRepository
from app.repositories.sync_error import SyncErrorRepository
from app.repositories.sync_job import SyncJobRepository
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "shopify_oms_reconciliation_audit.py"
_spec = importlib.util.spec_from_file_location("shopify_oms_reconciliation_audit", _SCRIPT_PATH)
audit = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = audit
_spec.loader.exec_module(audit)


class _NonClosingSessionCM:
    """Same pattern as the recovery script's tests -- hands back the
    test's own session without letting `async with` close it."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def __aenter__(self) -> AsyncSession:
        return self._session

    async def __aexit__(self, *exc_info: object) -> bool:
        return False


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
    sku: str = "ASH-60",
    updated_at: str | None = None,
    financial_status: str = "PAID",
    cancelled_at: str | None = None,
) -> dict:
    return {
        "id": f"gid://shopify/Order/{order_id}",
        "name": f"#{order_id}",
        "createdAt": created_at,
        "updatedAt": updated_at or created_at,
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


async def _make_shopify_integration(session: AsyncSession):
    integration = await IntegrationRepository(session).create(
        name="Shopify", code=IntegrationCode.SHOPIFY, type=IntegrationType.ECOMMERCE,
        status=IntegrationStatus.DISCONNECTED, enabled=True,
    )
    await session.commit()
    return integration


# --- 1. Scope verification -------------------------------------------------

async def test_verify_scopes_passes_when_both_required_scopes_granted() -> None:
    client = _StubClient([_scopes_response(["read_orders", "read_all_orders", "write_orders"])])
    adapter = ShopifyAdapter(client=client)

    ok, reason, granted = await audit._verify_shopify_scopes(adapter)

    assert ok is True
    assert "read_all_orders" in granted
    assert "read_orders" in granted


async def test_verify_scopes_fails_when_read_all_orders_missing() -> None:
    client = _StubClient([_scopes_response(["read_orders"])])
    adapter = ShopifyAdapter(client=client)

    ok, reason, granted = await audit._verify_shopify_scopes(adapter)

    assert ok is False
    assert "read_all_orders" in reason


async def test_verify_scopes_fails_closed_on_request_error() -> None:
    adapter = ShopifyAdapter(client=_RaisingClient(ShopifyApiError("boom", error_type="authorization_error")))

    ok, reason, granted = await audit._verify_shopify_scopes(adapter)

    assert ok is False
    assert granted == set()
    assert "failed" in reason.lower()


async def test_verify_scopes_fails_closed_on_unexpected_response_shape() -> None:
    client = _StubClient([{"currentAppInstallation": None}])
    adapter = ShopifyAdapter(client=client)

    ok, reason, granted = await audit._verify_shopify_scopes(adapter)

    assert ok is False
    assert granted == set()


# --- 2. No historical crawl starts when permission verification fails -----

async def test_run_refuses_to_crawl_or_touch_db_when_scope_check_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raising_client = _RaisingClient(ShopifyApiError("missing scope", error_type="authorization_error"))
    monkeypatch.setattr(audit, "ShopifyAdapter", lambda: ShopifyAdapter(client=raising_client))
    monkeypatch.setattr(
        audit, "ShopifyConfig", type("_Cfg", (), {"from_settings": staticmethod(lambda: object())})
    )

    def _fail_if_db_touched():
        raise AssertionError("AsyncSessionLocal must never be called when the scope check fails")

    monkeypatch.setattr(audit, "AsyncSessionLocal", _fail_if_db_touched)

    exit_code = await audit._run(single_pass=True, output_json=None)

    assert exit_code == 4
    # Only the one scope-check call was made -- no orders page was ever requested.
    assert raising_client.calls == 1


# --- 2b. --check-scopes-only: zero order fetches, zero DB calls, either outcome -----

async def test_check_scopes_only_passes_without_fetching_orders_or_touching_db(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _StubClient([_scopes_response(["read_orders", "read_all_orders"])])
    monkeypatch.setattr(audit, "ShopifyAdapter", lambda: ShopifyAdapter(client=client))
    monkeypatch.setattr(
        audit, "ShopifyConfig", type("_Cfg", (), {"from_settings": staticmethod(lambda: object())})
    )

    def _fail_if_db_touched():
        raise AssertionError("AsyncSessionLocal must never be called in --check-scopes-only mode")

    monkeypatch.setattr(audit, "AsyncSessionLocal", _fail_if_db_touched)

    exit_code = await audit._run(single_pass=False, output_json=None, check_scopes_only=True)

    assert exit_code == 0
    # Exactly one call: the scope check itself. No orders(query:) call was made.
    assert len(client.calls) == 1
    assert "currentAppInstallation" in client.calls[0][0]


async def test_check_scopes_only_fails_without_fetching_orders_or_touching_db(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _StubClient([_scopes_response(["read_orders"])])  # read_all_orders missing
    monkeypatch.setattr(audit, "ShopifyAdapter", lambda: ShopifyAdapter(client=client))
    monkeypatch.setattr(
        audit, "ShopifyConfig", type("_Cfg", (), {"from_settings": staticmethod(lambda: object())})
    )

    def _fail_if_db_touched():
        raise AssertionError("AsyncSessionLocal must never be called in --check-scopes-only mode")

    monkeypatch.setattr(audit, "AsyncSessionLocal", _fail_if_db_touched)

    exit_code = await audit._run(single_pass=False, output_json=None, check_scopes_only=True)

    assert exit_code == 4
    assert len(client.calls) == 1  # still just the scope check -- no retry, no order fetch


async def test_check_scopes_only_makes_no_calls_beyond_the_scope_check_on_request_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raising_client = _RaisingClient(ShopifyApiError("boom", error_type="authorization_error"))
    monkeypatch.setattr(audit, "ShopifyAdapter", lambda: ShopifyAdapter(client=raising_client))
    monkeypatch.setattr(
        audit, "ShopifyConfig", type("_Cfg", (), {"from_settings": staticmethod(lambda: object())})
    )
    monkeypatch.setattr(
        audit, "AsyncSessionLocal", lambda: (_ for _ in ()).throw(AssertionError("must not touch DB"))
    )

    exit_code = await audit._run(single_pass=False, output_json=None, check_scopes_only=True)

    assert exit_code == 4
    assert raising_client.calls == 1


# --- 3. Missing order_datetime does not crash sorting ----------------------

async def test_missing_order_datetime_does_not_crash_sorting(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    dated_node = _order_node("1", "2026-11-27T05:00:00Z")
    undated_node = _order_node("2", None)  # no createdAt -> order_datetime is None
    responses = [
        _scopes_response(["read_orders", "read_all_orders"]),
        _orders_page([dated_node, undated_node]),
    ]
    client = _StubClient(responses)

    monkeypatch.setattr(audit, "ShopifyAdapter", lambda: ShopifyAdapter(client=client))
    monkeypatch.setattr(
        audit, "ShopifyConfig", type("_Cfg", (), {"from_settings": staticmethod(lambda: object())})
    )
    monkeypatch.setattr(audit, "AsyncSessionLocal", lambda: _NonClosingSessionCM(db_session))

    # Neither order exists in the OMS, so both are "missing" -- this is exactly
    # the path that previously mixed a naive `datetime.min` with aware datetimes.
    exit_code = await audit._run(single_pass=True, output_json=None)

    assert exit_code == 0


# --- 4. Watermark reporting --------------------------------------------------

async def test_watermark_reports_cursor_and_backlog_complete_when_present(
    db_session: AsyncSession,
) -> None:
    integration = await _make_shopify_integration(db_session)
    integration.configuration = {
        "sync_cursors": {"orders": "opaque-cursor-value"},
        "backlog_complete": {"orders": True},
    }
    integration.last_successful_sync_at = datetime(2026, 11, 20, 0, tzinfo=UTC)
    await db_session.commit()

    watermark = await audit._load_shopify_orders_watermark(db_session)

    assert watermark["interpretable"] is True
    assert watermark["has_orders_sync_cursor"] is True
    assert watermark["orders_backlog_complete"] is True
    assert watermark["last_successful_sync_at"] is not None
    # The raw cursor value itself is never surfaced -- only its presence.
    assert "opaque-cursor-value" not in str(watermark)


async def test_watermark_reports_uninterpretable_when_configuration_missing(
    db_session: AsyncSession,
) -> None:
    integration = await _make_shopify_integration(db_session)
    integration.configuration = None
    await db_session.commit()

    watermark = await audit._load_shopify_orders_watermark(db_session)

    assert watermark["interpretable"] is False
    assert "reason" in watermark


async def test_watermark_handles_no_shopify_integration_row(db_session: AsyncSession) -> None:
    watermark = await audit._load_shopify_orders_watermark(db_session)

    assert watermark["interpretable"] is False


# --- 5. Pagination / page-cap regression (still correct after the review) -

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

    orders, incomplete = await audit._crawl_all_orders(adapter, query_filter="status:any", label="test")

    assert {o["external_id"] for o in orders} == {"10", "11"}
    assert incomplete is False
    assert client.calls[1][1]["after"] == "cursor-1"


async def test_crawl_all_orders_reports_incomplete_when_page_cap_hit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(audit, "MAX_PAGES", 2)
    node = _order_node("20", "2026-01-01T00:00:00Z")
    client = _StubClient(
        [
            _orders_page([node], has_next=True, cursor="c1"),
            _orders_page([node], has_next=True, cursor="c2"),
        ]
    )
    adapter = ShopifyAdapter(client=client)

    orders, incomplete = await audit._crawl_all_orders(adapter, query_filter=None, label="test")

    assert incomplete is True
    assert len(orders) == 2  # one per page, cap hit before has_more could resolve to False


async def test_crawl_all_orders_not_incomplete_when_it_finishes_before_the_cap() -> None:
    node = _order_node("30", "2026-01-01T00:00:00Z")
    client = _StubClient([_orders_page([node], has_next=False, cursor=None)])
    adapter = ShopifyAdapter(client=client)

    orders, incomplete = await audit._crawl_all_orders(adapter, query_filter=None, label="test")

    assert incomplete is False
    assert len(orders) == 1


# --- 6. Exact (never-estimated) set comparisons -----------------------------

async def test_compare_id_sets_computes_exact_intersection_and_both_differences() -> None:
    result = audit._compare_id_sets("a", ["1", "2", "3"], "b", ["2", "3", "4"])

    assert result["a_count"] == 3
    assert result["b_count"] == 3
    assert result["intersection_count"] == 2
    assert result["intersection_ids"] == ["2", "3"]
    assert result["only_in_a_count"] == 1
    assert result["only_in_a_ids"] == ["1"]
    assert result["only_in_b_count"] == 1
    assert result["only_in_b_ids"] == ["4"]


async def test_compare_id_sets_handles_disjoint_and_identical_sets() -> None:
    disjoint = audit._compare_id_sets("a", ["1"], "b", ["2"])
    assert disjoint["intersection_count"] == 0
    assert disjoint["only_in_a_ids"] == ["1"]
    assert disjoint["only_in_b_ids"] == ["2"]

    identical = audit._compare_id_sets("a", ["1", "2"], "b", ["2", "1"])
    assert identical["intersection_count"] == 2
    assert identical["only_in_a_ids"] == []
    assert identical["only_in_b_ids"] == []


# --- 7. Per-order detail record ----------------------------------------------

async def test_build_order_detail_captures_full_shopify_and_oms_fields() -> None:
    adapter = ShopifyAdapter(client=_StubClient([]))
    shopify_order = adapter.normalize(
        "orders", _order_node("1", "2026-11-27T05:00:00Z", updated_at="2026-11-28T00:00:00Z")
    )
    oms_order = {
        "order_datetime": datetime(2026, 11, 27, 5, 0, tzinfo=UTC),
        "external_updated_at": datetime(2026, 11, 27, 6, 0, tzinfo=UTC),
        "status": "pending",
        "payment_status": "paid",
        "cancellation_status": "none",
    }
    errors = [
        {"external_id": "1", "error_type": "validation_error", "error_message_prefix": "boom", "created_at": "x", "resolved": False},
    ]

    detail = audit._build_order_detail("1", shopify_order, oms_order, errors)

    assert detail["external_id"] == "1"
    assert detail["order_number"] == "#1"
    assert detail["in_shopify"] is True
    assert detail["in_oms"] is True
    assert detail["financial_status"] == "paid"
    assert detail["fulfillment_status"] == "unfulfilled"
    assert detail["is_cancelled"] is False
    assert detail["oms_status"] == "pending"
    assert detail["sync_error_count"] == 1
    assert detail["sync_error_types"] == ["validation_error"]
    assert detail["failure_reason"] == "validation_error"


async def test_build_order_detail_handles_oms_only_id_with_no_shopify_data() -> None:
    # "Missing and incomplete data handling": the id exists in the OMS but
    # Shopify never returned it -- shopify_order is None.
    oms_order = {
        "order_datetime": datetime(2026, 1, 1, tzinfo=UTC),
        "external_updated_at": datetime(2026, 1, 2, tzinfo=UTC),
        "status": "confirmed",
        "payment_status": "paid",
        "cancellation_status": "none",
    }

    detail = audit._build_order_detail("99", None, oms_order, [])

    assert detail["in_shopify"] is False
    assert detail["in_oms"] is True
    assert detail["order_number"] is None
    assert detail["financial_status"] is None
    assert detail["is_cancelled"] is None
    assert detail["oms_status"] == "confirmed"
    assert detail["failure_reason"] is None  # no sync_error AND not missing -- nothing to explain


async def test_build_order_detail_handles_missing_order_with_no_sync_error_history() -> None:
    adapter = ShopifyAdapter(client=_StubClient([]))
    shopify_order = adapter.normalize("orders", _order_node("50", "2026-11-27T05:00:00Z"))

    detail = audit._build_order_detail("50", shopify_order, None, [])

    assert detail["in_shopify"] is True
    assert detail["in_oms"] is False
    assert detail["sync_error_count"] == 0
    assert detail["failure_reason"] == "no_sync_error_on_record"


# --- 8. Classification buckets ----------------------------------------------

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


async def test_classify_missing_orders_excludes_cancelled() -> None:
    result = audit._classify_missing_orders([_detail("1", is_cancelled=True)])
    assert [d["external_id"] for d in result["excluded"]] == ["1"]
    assert result["confirmed_safe"] == []
    assert result["needs_review"] == []


async def test_classify_missing_orders_excludes_failed_payment() -> None:
    result = audit._classify_missing_orders([_detail("2", financial_status="failed")])
    assert [d["external_id"] for d in result["excluded"]] == ["2"]


async def test_classify_missing_orders_needs_review_for_ambiguous_financial_status() -> None:
    result = audit._classify_missing_orders([_detail("3", financial_status="pending")])
    assert [d["external_id"] for d in result["needs_review"]] == ["3"]


async def test_classify_missing_orders_safe_when_no_sync_error_history() -> None:
    result = audit._classify_missing_orders([_detail("4", sync_error_count=0)])
    assert [d["external_id"] for d in result["confirmed_safe"]] == ["4"]


async def test_classify_missing_orders_safe_when_only_known_fixed_bug() -> None:
    result = audit._classify_missing_orders(
        [_detail("5", sync_error_count=1, prefixes=['relation "order_inventory_reservations" does not exist'])]
    )
    assert [d["external_id"] for d in result["confirmed_safe"]] == ["5"]


async def test_classify_missing_orders_needs_review_for_unexplained_sync_error() -> None:
    result = audit._classify_missing_orders(
        [_detail("6", sync_error_count=1, prefixes=["ValidationError: phone number is invalid"])]
    )
    assert [d["external_id"] for d in result["needs_review"]] == ["6"]


# --- 9. Nov27 recovery-target re-derivation (the "141-equivalent") ---------

async def test_load_nov27_recovery_target_ids_matches_recover_script_selection(
    db_session: AsyncSession,
) -> None:
    integration = await _make_shopify_integration(db_session)
    job = await SyncJobRepository(db_session).create(
        integration_id=integration.id, sync_type=SyncType.INCREMENTAL, entity_type="orders",
        status=SyncJobStatus.PARTIAL,
        started_at=audit.NOV27_WINDOW_START,
    )
    await SyncErrorRepository(db_session).create(
        sync_job_id=job.id, integration_id=integration.id, entity_type="orders",
        external_id="700", error_type="validation_error",
        error_message='relation "order_inventory_reservations" does not exist',
    )
    # An unrelated error that must NOT be selected.
    await SyncErrorRepository(db_session).create(
        sync_job_id=job.id, integration_id=integration.id, entity_type="orders",
        external_id="701", error_type="validation_error",
        error_message="ValidationError: unrelated failure",
    )
    await db_session.commit()

    target_ids = await audit._load_nov27_recovery_target_ids(db_session)

    assert target_ids == ["700"]


async def test_load_nov27_recovery_target_ids_empty_when_no_shopify_integration(
    db_session: AsyncSession,
) -> None:
    target_ids = await audit._load_nov27_recovery_target_ids(db_session)
    assert target_ids == []


# --- 10. End-to-end: new reconciliation data reaches the JSON output -------

async def test_run_output_json_contains_oms_only_ids_and_overlap_and_comparisons(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    integration = await _make_shopify_integration(db_session)

    # "1" exists on both sides but Shopify's updatedAt is newer -> stale.
    # It also has a historical sync_error -> stale/sync-error overlap.
    adapter = ShopifyAdapter(client=_StubClient([]))
    order_1_old = adapter.normalize("orders", _order_node("1", "2026-01-01T00:00:00Z"))
    await ENTITY_UPSERT_HANDLERS["orders"](db_session, order_1_old)
    await db_session.commit()

    job = await SyncJobRepository(db_session).create(
        integration_id=integration.id, sync_type=SyncType.INCREMENTAL, entity_type="orders",
        status=SyncJobStatus.PARTIAL, started_at=audit.NOV27_WINDOW_START,
    )
    await SyncErrorRepository(db_session).create(
        sync_job_id=job.id, integration_id=integration.id, entity_type="orders",
        external_id="1", error_type="validation_error",
        error_message='relation "order_inventory_reservations" does not exist',
    )
    # "2" exists ONLY in the OMS -- Shopify's crawl will never return it.
    order_2 = adapter.normalize("orders", _order_node("2", "2026-01-01T00:00:00Z"))
    await ENTITY_UPSERT_HANDLERS["orders"](db_session, order_2)
    await db_session.commit()

    # Shopify-side crawl: "1" again (now updated, making the OMS copy stale)
    # and "3" (missing from OMS entirely). Note: "2" is NOT returned.
    order_1_new_node = _order_node("1", "2026-01-01T00:00:00Z", updated_at="2026-06-01T00:00:00Z")
    order_3_node = _order_node("3", "2026-11-27T05:00:00Z")
    client = _StubClient(
        [
            _scopes_response(["read_orders", "read_all_orders"]),
            _orders_page([order_1_new_node, order_3_node]),
        ]
    )
    monkeypatch.setattr(audit, "ShopifyAdapter", lambda: ShopifyAdapter(client=client))
    monkeypatch.setattr(
        audit, "ShopifyConfig", type("_Cfg", (), {"from_settings": staticmethod(lambda: object())})
    )
    monkeypatch.setattr(audit, "AsyncSessionLocal", lambda: _NonClosingSessionCM(db_session))

    output_path = tmp_path / "audit.json"
    exit_code = await audit._run(single_pass=True, output_json=output_path)
    assert exit_code == 0

    data = json.loads(output_path.read_text())

    # Item 4: OMS-only ids.
    assert data["oms_only_ids"] == ["2"]
    assert data["oms_only_ids_count"] == 1

    # Item 1: exact comparisons -- "1" is Shopify's recovery-target-equivalent
    # here (in-window sync_error), but it's NOT in `missing_order_ids` (it's
    # present in OMS, just stale) -- a real, exact divergence.
    assert data["nov27_recovery_target_ids"] == ["1"]
    assert "1" not in data["missing_order_ids"]
    assert data["nov27_recovery_vs_total_missing"]["intersection_count"] == 0
    assert data["nov27_recovery_vs_total_missing"]["only_in_a_ids"] == ["1"]

    # Item 5: stale/sync-error overlap -- "1" is in both.
    assert data["stale_in_oms_ids"] == ["1"]
    assert data["orders_with_sync_errors_in_oms_ids"] == ["1"]
    assert data["stale_and_sync_error_overlap_ids"] == ["1"]

    # Items 3 & 6: per-order detail + classification for the one missing id ("3").
    assert data["missing_order_ids"] == ["3"]
    detail_by_id = {d["external_id"]: d for d in data["missing_order_details"]}
    assert detail_by_id["3"]["in_shopify"] is True
    assert detail_by_id["3"]["in_oms"] is False
    assert detail_by_id["3"]["financial_status"] == "paid"
    assert detail_by_id["3"]["sync_error_count"] == 0
    classified_ids = {
        bucket: [d["external_id"] for d in data["missing_order_classification"][bucket]]
        for bucket in ("confirmed_safe", "needs_review", "excluded")
    }
    assert classified_ids["confirmed_safe"] == ["3"]  # paid, no sync_error history
    assert classified_ids["needs_review"] == []
    assert classified_ids["excluded"] == []


# --- 11. Refactor lock: the script is a thin wrapper, not a reimplementation ---


async def test_classification_functions_are_the_shared_recovery_service_ones() -> None:
    """`audit._classify_missing_orders`/`_build_order_detail`/`_month_key`/
    `_group_sync_errors_by_external_id`/`_verify_shopify_scopes` must be
    the exact same function objects
    `app.services.shopify_recovery_service` exposes (imported under a
    dropped-underscore alias), not a second, potentially-drifting
    reimplementation -- see this script's module docstring on moving
    logic into `shopify_recovery_service`.
    """
    from app.services import shopify_recovery_service

    assert audit._classify_missing_orders is shopify_recovery_service.classify_missing_orders
    assert audit._build_order_detail is shopify_recovery_service.build_order_detail
    assert audit._month_key is shopify_recovery_service.month_key
    assert (
        audit._group_sync_errors_by_external_id
        is shopify_recovery_service.group_sync_errors_by_external_id
    )
    assert audit._verify_shopify_scopes is shopify_recovery_service.verify_shopify_scopes
    assert audit._load_oms_shopify_orders is shopify_recovery_service.load_oms_shopify_orders
    assert audit._load_sync_error_history is shopify_recovery_service.load_sync_error_history


async def test_crawl_wrapper_delegates_to_shared_recovery_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`audit._crawl_all_orders` must call into
    `shopify_recovery_service.crawl_all_orders` (forwarding this
    script's own MAX_PAGES/PAGE_SIZE/PROGRESS_EVERY) rather than
    reimplementing the pagination loop."""
    fake = AsyncMock(return_value=([], False))
    monkeypatch.setattr(audit, "_crawl_all_orders_impl", fake)

    await audit._crawl_all_orders(
        ShopifyAdapter(client=_StubClient([])), query_filter="status:any", label="x"
    )

    fake.assert_awaited_once()
    _, kwargs = fake.call_args
    assert kwargs["max_pages"] == audit.MAX_PAGES
    assert kwargs["page_size"] == audit.PAGE_SIZE
    assert kwargs["progress_every"] == audit.PROGRESS_EVERY
