"""Tests for scripts/shopify_historical_reconciliation_recovery.py --
the one-command full-history Shopify <-> OMS reconciliation + recovery
tool (not yet run against production). It reuses the already-tested
`shopify_oms_reconciliation_audit.py` (scope check, crawl, comparison,
classification) and `recover_shopify_orders_nov27_2026.py`
(`_process_orders`) rather than re-implementing any of that, so these
tests focus on THIS script's own orchestration: the scope gate, the
missing-only recovery scoping, duplicate-candidate detection, the
dual-gate execute guard, idempotent re-runs, and post-write
verification.

Loaded by file path (the `scripts/` directory is not a package), same
pattern as the other scripts/ test files. Every test injects a
stubbed Shopify client -- none of this ever makes a real network call.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest
from app.integrations.entity_sync import ENTITY_UPSERT_HANDLERS
from app.integrations.shopify.adapter import ShopifyAdapter
from app.integrations.shopify.errors import ShopifyApiError
from app.models.enums import IntegrationStatus, IntegrationType
from app.models.integration import IntegrationCode
from app.models.order import Order
from app.repositories.integration import IntegrationRepository
from app.repositories.order import OrderRepository
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

_SCRIPT_PATH = (
    Path(__file__).resolve().parents[1] / "scripts" / "shopify_historical_reconciliation_recovery.py"
)
_spec = importlib.util.spec_from_file_location("shopify_historical_reconciliation_recovery", _SCRIPT_PATH)
tool = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = tool
_spec.loader.exec_module(tool)


class _NonClosingSessionCM:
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


async def _make_shopify_integration(session: AsyncSession):
    integration = await IntegrationRepository(session).create(
        name="Shopify", code=IntegrationCode.SHOPIFY, type=IntegrationType.ECOMMERCE,
        status=IntegrationStatus.DISCONNECTED, enabled=True,
    )
    await session.commit()
    return integration


def _patch_common(monkeypatch: pytest.MonkeyPatch, db_session: AsyncSession, client) -> None:
    monkeypatch.setattr(tool, "ShopifyAdapter", lambda: ShopifyAdapter(client=client))
    monkeypatch.setattr(
        tool, "ShopifyConfig", type("_Cfg", (), {"from_settings": staticmethod(lambda: object())})
    )
    monkeypatch.setattr(tool, "AsyncSessionLocal", lambda: _NonClosingSessionCM(db_session))


# --- 1. Duplicate order_number detection (pure logic, no I/O) --------------

async def test_detect_duplicate_order_number_candidates_flags_shared_numbers() -> None:
    orders = [
        {"external_id": "1", "order_number": "#1001"},
        {"external_id": "2", "order_number": "#1001"},  # same number, different id
        {"external_id": "3", "order_number": "#1002"},
    ]
    result = tool._detect_duplicate_order_number_candidates(orders)
    assert result == {"#1001": ["1", "2"]}


async def test_detect_duplicate_order_number_candidates_empty_when_all_unique() -> None:
    orders = [{"external_id": "1", "order_number": "#1001"}, {"external_id": "2", "order_number": "#1002"}]
    assert tool._detect_duplicate_order_number_candidates(orders) == {}


# --- 2. Fail-closed scope gate: no crawl, no DB query on failure -----------

async def test_run_refuses_to_crawl_or_touch_db_when_scope_check_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raising_client = _RaisingClient(ShopifyApiError("missing scope", error_type="authorization_error"))
    monkeypatch.setattr(tool, "ShopifyAdapter", lambda: ShopifyAdapter(client=raising_client))
    monkeypatch.setattr(
        tool, "ShopifyConfig", type("_Cfg", (), {"from_settings": staticmethod(lambda: object())})
    )

    def _fail_if_db_touched():
        raise AssertionError("AsyncSessionLocal must never be called when the scope check fails")

    monkeypatch.setattr(tool, "AsyncSessionLocal", _fail_if_db_touched)

    exit_code = await tool._run(execute=False, output_json=None)

    assert exit_code == 4
    assert raising_client.calls == 1  # only the scope check -- no order page requested


# --- 3. Missing-order detection + full-history crawl (pagination reused) ---

async def test_dry_run_detects_missing_order_and_performs_zero_writes(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing_node = _order_node("100", "2024-01-01T00:00:00Z")  # well outside any "recent" window
    client = _StubClient(
        [
            _scopes_response(["read_orders", "read_all_orders"]),
            _orders_page([missing_node], has_next=True, cursor="c1"),
            _orders_page([], has_next=False, cursor=None),
        ]
    )
    _patch_common(monkeypatch, db_session, client)

    exit_code = await tool._run(execute=False, output_json=None)

    assert exit_code == 0
    total = await db_session.execute(select(func.count()).select_from(Order))
    assert total.scalar_one() == 0
    assert client.calls[1][1]["after"] is None
    assert client.calls[2][1]["after"] == "c1"  # pagination actually advanced


# --- 4. Execution guard (dual-gate) ----------------------------------------

async def test_execute_without_confirm_env_var_performs_zero_writes(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing_node = _order_node("101", "2024-01-01T00:00:00Z")
    client = _StubClient(
        [_scopes_response(["read_orders", "read_all_orders"]), _orders_page([missing_node])]
    )
    _patch_common(monkeypatch, db_session, client)
    monkeypatch.delenv(tool.CONFIRM_ENV_VAR, raising=False)

    exit_code = await tool._run(execute=True, output_json=None)

    assert exit_code == 3
    total = await db_session.execute(select(func.count()).select_from(Order))
    assert total.scalar_one() == 0


async def test_execute_with_confirm_env_var_recovers_confirmed_safe_order(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing_node = _order_node("102", "2024-01-01T00:00:00Z")  # paid, not cancelled -> confirmed_safe
    client = _StubClient(
        [_scopes_response(["read_orders", "read_all_orders"]), _orders_page([missing_node])]
    )
    _patch_common(monkeypatch, db_session, client)
    monkeypatch.setenv(tool.CONFIRM_ENV_VAR, "yes")

    exit_code = await tool._run(execute=True, output_json=None)

    assert exit_code == 0
    order = await OrderRepository(db_session).get_by_source_external_id(
        source_system="shopify", external_id="102"
    )
    assert order is not None


# --- 5. Existing OMS orders are never touched / never re-upserted ---------

async def test_execute_never_recovers_an_order_already_in_the_oms(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    # "103" already exists in the OMS.
    adapter = ShopifyAdapter(client=_StubClient([]))
    existing_node = _order_node("103", "2024-01-01T00:00:00Z")
    await ENTITY_UPSERT_HANDLERS["orders"](db_session, adapter.normalize("orders", existing_node))
    await db_session.commit()

    real_handler = ENTITY_UPSERT_HANDLERS["orders"]
    calls: list[str] = []

    async def _spy_handler(session, normalized):
        calls.append(normalized["external_id"])
        return await real_handler(session, normalized)

    monkeypatch.setitem(ENTITY_UPSERT_HANDLERS, "orders", _spy_handler)

    # Shopify's crawl returns "103" again (unchanged) plus "104" (genuinely missing).
    client = _StubClient(
        [
            _scopes_response(["read_orders", "read_all_orders"]),
            _orders_page([existing_node, _order_node("104", "2024-01-02T00:00:00Z")]),
        ]
    )
    _patch_common(monkeypatch, db_session, client)
    monkeypatch.setenv(tool.CONFIRM_ENV_VAR, "yes")

    exit_code = await tool._run(execute=True, output_json=None)

    assert exit_code == 0
    # "103" is already in the OMS, so it's never classified as missing and
    # the handler is never invoked for it again -- only "104" is recovered.
    assert calls == ["104"]

    total = await db_session.execute(
        select(func.count()).select_from(Order).where(Order.source_system == "shopify")
    )
    assert total.scalar_one() == 2  # "103" (pre-existing) + "104" (newly recovered) -- no duplicate


# --- 6. Classification gating: cancelled/needs-review orders are never written

async def test_execute_never_writes_cancelled_or_needs_review_orders(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    cancelled_node = _order_node("105", "2024-01-01T00:00:00Z", cancelled_at="2024-01-02T00:00:00Z")
    ambiguous_node = _order_node("106", "2024-01-01T00:00:00Z", financial_status="PENDING")
    safe_node = _order_node("107", "2024-01-01T00:00:00Z")

    client = _StubClient(
        [
            _scopes_response(["read_orders", "read_all_orders"]),
            _orders_page([cancelled_node, ambiguous_node, safe_node]),
        ]
    )
    _patch_common(monkeypatch, db_session, client)
    monkeypatch.setenv(tool.CONFIRM_ENV_VAR, "yes")

    exit_code = await tool._run(execute=True, output_json=None)

    assert exit_code == 0
    for excluded_id in ("105", "106"):
        order = await OrderRepository(db_session).get_by_source_external_id(
            source_system="shopify", external_id=excluded_id
        )
        assert order is None
    recovered = await OrderRepository(db_session).get_by_source_external_id(
        source_system="shopify", external_id="107"
    )
    assert recovered is not None


# --- 7. Per-order failure isolation -----------------------------------------

async def test_one_bad_order_does_not_block_the_rest_of_the_batch(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    good_node = _order_node("108", "2024-01-01T00:00:00Z")
    bad_node = _order_node("109", "2024-01-02T00:00:00Z")

    real_handler = ENTITY_UPSERT_HANDLERS["orders"]

    async def _flaky_handler(session, normalized):
        if normalized["external_id"] == "109":
            raise RuntimeError("simulated per-record failure")
        return await real_handler(session, normalized)

    monkeypatch.setitem(ENTITY_UPSERT_HANDLERS, "orders", _flaky_handler)

    client = _StubClient(
        [_scopes_response(["read_orders", "read_all_orders"]), _orders_page([good_node, bad_node])]
    )
    _patch_common(monkeypatch, db_session, client)
    monkeypatch.setenv(tool.CONFIRM_ENV_VAR, "yes")

    output_path = db_session  # placeholder not used; real path below
    exit_code = await tool._run(execute=True, output_json=None)

    assert exit_code == 0
    good_order = await OrderRepository(db_session).get_by_source_external_id(
        source_system="shopify", external_id="108"
    )
    assert good_order is not None
    bad_order = await OrderRepository(db_session).get_by_source_external_id(
        source_system="shopify", external_id="109"
    )
    assert bad_order is None


# --- 8. Idempotent re-run: second run recovers nothing new, no duplicates --

async def test_rerunning_after_recovery_is_idempotent(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    node = _order_node("110", "2024-01-01T00:00:00Z")

    client1 = _StubClient([_scopes_response(["read_orders", "read_all_orders"]), _orders_page([node])])
    _patch_common(monkeypatch, db_session, client1)
    monkeypatch.setenv(tool.CONFIRM_ENV_VAR, "yes")
    exit_code_1 = await tool._run(execute=True, output_json=None)
    assert exit_code_1 == 0

    # Second run: Shopify still reports the same order, but it's now in the
    # OMS -- it must be classified away from "missing" and never re-upserted.
    client2 = _StubClient([_scopes_response(["read_orders", "read_all_orders"]), _orders_page([node])])
    _patch_common(monkeypatch, db_session, client2)
    exit_code_2 = await tool._run(execute=True, output_json=None)
    assert exit_code_2 == 0

    total = await db_session.execute(
        select(func.count()).select_from(Order).where(Order.source_system == "shopify", Order.external_id == "110")
    )
    assert total.scalar_one() == 1  # never duplicated


# --- 9. Full-history coverage / pagination + report contents via --output-json

async def test_output_json_contains_full_report_including_duplicate_candidates(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Two different Shopify ids sharing the same order_number -- a duplicate candidate.
    dup_a = _order_node("200", "2024-02-01T00:00:00Z", order_number="#DUP")
    dup_b = _order_node("201", "2024-02-01T00:00:00Z", order_number="#DUP")

    client = _StubClient(
        [_scopes_response(["read_orders", "read_all_orders"]), _orders_page([dup_a, dup_b])]
    )
    _patch_common(monkeypatch, db_session, client)

    output_path = tmp_path / "report.json"
    exit_code = await tool._run(execute=False, output_json=output_path)
    assert exit_code == 0

    data = json.loads(output_path.read_text())
    assert data["shopify_total_orders_scanned"] == 2
    assert sorted(data["missing_order_ids"]) == ["200", "201"]
    assert data["duplicate_order_number_candidates"] == {"#DUP": ["200", "201"]}
    assert data["executed"] is False
    assert data["process_result"] is None


# --- 10. Refactor lock: this script is a thin wrapper, not a reimplementation --


async def test_orchestration_functions_are_the_shared_recovery_service_ones() -> None:
    """`tool._run_discovery_scan`/`_classify_against_oms`/
    `_run_recovery_execution`/`_detect_duplicate_order_number_candidates`
    must be the exact same function objects
    `app.services.shopify_recovery_service` exposes (imported under a
    dropped-underscore alias), not a second, potentially-drifting
    reimplementation -- see this script's module docstring on moving
    logic into `shopify_recovery_service`.
    """
    from app.services import shopify_recovery_service

    assert tool._run_discovery_scan is shopify_recovery_service.run_discovery_scan
    assert tool._classify_against_oms is shopify_recovery_service.classify_against_oms
    assert tool._run_recovery_execution is shopify_recovery_service.run_recovery_execution
    assert (
        tool._detect_duplicate_order_number_candidates
        is shopify_recovery_service.detect_duplicate_order_number_candidates
    )
