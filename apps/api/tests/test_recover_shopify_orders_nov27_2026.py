"""Focused tests for scripts/recover_shopify_orders_nov27_2026.py --
the approved, not-yet-executed one-time recovery for Shopify orders
that failed because `order_inventory_reservations` was missing in
production. The script targets the EXACT historical `sync_errors`
rows, not a date window of order creation times.

Loaded by file path (the `scripts/` directory is not a package, and no
other test imports from it) rather than exercising the real
`ShopifyAdapter(client=None)` network path -- every test below injects
a stubbed client, same pattern as `test_shopify_sync.py`.
"""

from __future__ import annotations

import importlib.util
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from app.integrations.shopify.adapter import ShopifyAdapter
from app.models.enums import IntegrationStatus, IntegrationType, SyncJobStatus, SyncType
from app.models.integration import Integration, IntegrationCode
from app.models.order import Order
from app.repositories.integration import IntegrationRepository
from app.repositories.order import OrderRepository
from app.repositories.sync_error import SyncErrorRepository
from app.repositories.sync_job import SyncJobRepository
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "recover_shopify_orders_nov27_2026.py"
_spec = importlib.util.spec_from_file_location("recover_shopify_orders_nov27_2026", _SCRIPT_PATH)
recover = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = recover
_spec.loader.exec_module(recover)

_IN_WINDOW_STARTED_AT = recover.WINDOW_START + timedelta(hours=2)
_OUT_OF_WINDOW_STARTED_AT = recover.WINDOW_END + timedelta(hours=2)
_REAL_MISSING_TABLE_MESSAGE = (
    '(sqlalchemy.dialects.postgresql.asyncpg.Error) <class '
    "'asyncpg.exceptions.UndefinedTableError'>: relation "
    '"order_inventory_reservations" does not exist\n'
    "[SQL: INSERT INTO order_inventory_reservations ...]"
)


class _NonClosingSessionCM:
    """`recover._run` does `async with AsyncSessionLocal() as session:` --
    wrapping the test's own `db_session` fixture in a real `AsyncSession`
    would have that `__aexit__` close it, breaking the fixture's later
    teardown and any assertions this test still wants to make against
    the same session afterward. This CM hands back the same session
    without ever closing it.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def __aenter__(self) -> AsyncSession:
        return self._session

    async def __aexit__(self, *exc_info: object) -> bool:
        return False


class _StubClient:
    def __init__(self, responses: list) -> None:
        self._responses = list(responses)
        self.calls: list[dict | None] = []

    async def execute(self, query: str, variables: dict | None = None) -> dict:
        self.calls.append(variables)
        return self._responses.pop(0)

    async def aclose(self) -> None:
        pass


def _order_node(order_id: str, created_at: str, *, sku: str = "ASH-60") -> dict:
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
        "lineItems": {
            "edges": [
                {
                    "node": {
                        "id": "gid://shopify/LineItem/1",
                        "sku": sku,
                        "title": "Ashwagandha",
                        "quantity": 1,
                        "originalUnitPriceSet": {"shopMoney": {"amount": "500.00"}},
                        "discountedTotalSet": {"shopMoney": {"amount": "500.00"}},
                        "variant": None,
                    }
                }
            ]
        },
    }


def _orders_page(nodes: list[dict], *, has_next: bool = False, cursor: str | None = None) -> dict:
    return {
        "orders": {
            "pageInfo": {"hasNextPage": has_next, "endCursor": cursor},
            "edges": [{"node": n} for n in nodes],
        }
    }


async def _make_shopify_integration(session: AsyncSession) -> Integration:
    integration = await IntegrationRepository(session).create(
        name="Shopify",
        code=IntegrationCode.SHOPIFY,
        type=IntegrationType.ECOMMERCE,
        status=IntegrationStatus.DISCONNECTED,
        enabled=True,
    )
    await session.commit()
    return integration


async def _make_other_integration(session: AsyncSession) -> Integration:
    integration = await IntegrationRepository(session).create(
        name="Shiprocket",
        code=IntegrationCode.SHIPROCKET,
        type=IntegrationType.COURIER,
        status=IntegrationStatus.DISCONNECTED,
        enabled=True,
    )
    await session.commit()
    return integration


async def _make_sync_error(
    session: AsyncSession,
    *,
    integration_id,
    external_id: str | None,
    entity_type: str = "orders",
    error_message: str = _REAL_MISSING_TABLE_MESSAGE,
    error_type: str = "validation_error",
    started_at: datetime | None = _IN_WINDOW_STARTED_AT,
) -> None:
    job = await SyncJobRepository(session).create(
        integration_id=integration_id,
        sync_type=SyncType.INCREMENTAL,
        entity_type=entity_type,
        status=SyncJobStatus.PARTIAL,
        started_at=started_at,
    )
    await SyncErrorRepository(session).create(
        sync_job_id=job.id,
        integration_id=integration_id,
        entity_type=entity_type,
        external_id=external_id,
        error_type=error_type,
        error_message=error_message,
    )
    await session.commit()


# 1. Exact ID selection
async def test_selects_only_matching_shopify_order_failures(db_session: AsyncSession) -> None:
    integration = await _make_shopify_integration(db_session)
    await _make_sync_error(db_session, integration_id=integration.id, external_id="101")
    await _make_sync_error(db_session, integration_id=integration.id, external_id="102")

    selected = await recover._select_failed_order_external_ids(db_session)

    assert selected == ["101", "102"]


# 2. Exclusion of unrelated IDs: wrong entity_type, wrong error signature,
#    wrong integration, and outside the incident window are all excluded.
async def test_excludes_unrelated_sync_errors(db_session: AsyncSession) -> None:
    shopify = await _make_shopify_integration(db_session)
    other = await _make_other_integration(db_session)

    # In window, orders, right signature -- the one that SHOULD be selected.
    await _make_sync_error(db_session, integration_id=shopify.id, external_id="201")
    # Wrong entity_type.
    await _make_sync_error(
        db_session, integration_id=shopify.id, external_id="202", entity_type="customers"
    )
    # Unrelated error message (no missing-table signature).
    await _make_sync_error(
        db_session,
        integration_id=shopify.id,
        external_id="203",
        error_message="ValidationError: phone number is invalid",
    )
    # Wrong integration (e.g. a Shiprocket failure that happens to share an id).
    await _make_sync_error(db_session, integration_id=other.id, external_id="204")
    # Right everything, but the owning job ran outside the incident window.
    await _make_sync_error(
        db_session,
        integration_id=shopify.id,
        external_id="205",
        started_at=_OUT_OF_WINDOW_STARTED_AT,
    )

    selected = await recover._select_failed_order_external_ids(db_session)

    assert selected == ["201"]


# 3. Missing Shopify IDs: selected from sync_errors but Shopify never returns them.
async def test_fetch_exact_orders_reports_ids_missing_from_shopify() -> None:
    present = _order_node("301", "2026-11-27T05:00:00Z")
    client = _StubClient([_orders_page([present])])
    adapter = ShopifyAdapter(client=client)

    fetched, missing = await recover._fetch_exact_orders(adapter, ["301", "302"])

    assert [o["external_id"] for o in fetched] == ["301"]
    assert missing == ["302"]


async def test_fetch_exact_orders_ignores_unrequested_nodes_shopify_returns() -> None:
    requested = _order_node("303", "2026-11-27T05:00:00Z")
    unrequested = _order_node("999", "2026-11-27T05:00:00Z")  # not one of our targets
    client = _StubClient([_orders_page([requested, unrequested])])
    adapter = ShopifyAdapter(client=client)

    fetched, missing = await recover._fetch_exact_orders(adapter, ["303"])

    assert [o["external_id"] for o in fetched] == ["303"]
    assert missing == []


# 4. Duplicate-safe upserts
async def test_processing_the_same_order_twice_does_not_duplicate(db_session: AsyncSession) -> None:
    node = _order_node("5", "2026-11-27T06:00:00Z")
    adapter = ShopifyAdapter(client=_StubClient([]))
    normalized = adapter.normalize("orders", node)

    result1 = await recover._process_orders(db_session, [normalized])
    result2 = await recover._process_orders(db_session, [normalized])

    assert result1["created"] == 1
    assert result1["failed"] == 0
    assert result2["created"] == 0  # second pass updates, never duplicates
    assert result2["failed"] == 0

    total = await db_session.execute(
        select(func.count())
        .select_from(Order)
        .where(Order.source_system == "shopify", Order.external_id == "5")
    )
    assert total.scalar_one() == 1


# 5. Dry-run performs zero writes
async def test_dry_run_performs_zero_writes(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    integration = await _make_shopify_integration(db_session)
    await _make_sync_error(db_session, integration_id=integration.id, external_id="6")
    node = _order_node("6", "2026-11-27T08:00:00Z")
    client = _StubClient([_orders_page([node])])

    monkeypatch.setattr(recover, "ShopifyAdapter", lambda: ShopifyAdapter(client=client))
    monkeypatch.setattr(
        recover, "ShopifyConfig", type("_Cfg", (), {"from_settings": staticmethod(lambda: object())})
    )
    monkeypatch.setattr(recover, "AsyncSessionLocal", lambda: _NonClosingSessionCM(db_session))

    exit_code = await recover._run(execute=False)

    assert exit_code == 0
    total = await db_session.execute(select(func.count()).select_from(Order))
    assert total.scalar_one() == 0


# 6. Execution guard
async def test_execute_without_confirm_env_var_performs_zero_writes(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    integration = await _make_shopify_integration(db_session)
    await _make_sync_error(db_session, integration_id=integration.id, external_id="7")
    node = _order_node("7", "2026-11-27T09:00:00Z")
    client = _StubClient([_orders_page([node])])

    monkeypatch.setattr(recover, "ShopifyAdapter", lambda: ShopifyAdapter(client=client))
    monkeypatch.setattr(
        recover, "ShopifyConfig", type("_Cfg", (), {"from_settings": staticmethod(lambda: object())})
    )
    monkeypatch.setattr(recover, "AsyncSessionLocal", lambda: _NonClosingSessionCM(db_session))
    monkeypatch.delenv(recover.CONFIRM_ENV_VAR, raising=False)

    exit_code = await recover._run(execute=True)

    assert exit_code == 3
    total = await db_session.execute(select(func.count()).select_from(Order))
    assert total.scalar_one() == 0


async def test_execute_with_confirm_env_var_set_writes_only_the_selected_order(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    integration = await _make_shopify_integration(db_session)
    await _make_sync_error(db_session, integration_id=integration.id, external_id="8")
    target = _order_node("8", "2026-11-27T11:00:00Z")
    unrelated = _order_node("888", "2026-11-27T11:00:00Z")  # not selected, must stay untouched
    client = _StubClient([_orders_page([target, unrelated])])

    monkeypatch.setattr(recover, "ShopifyAdapter", lambda: ShopifyAdapter(client=client))
    monkeypatch.setattr(
        recover, "ShopifyConfig", type("_Cfg", (), {"from_settings": staticmethod(lambda: object())})
    )
    monkeypatch.setattr(recover, "AsyncSessionLocal", lambda: _NonClosingSessionCM(db_session))
    monkeypatch.setenv(recover.CONFIRM_ENV_VAR, "yes")

    exit_code = await recover._run(execute=True)

    assert exit_code == 0
    order = await OrderRepository(db_session).get_by_source_external_id(
        source_system="shopify", external_id="8"
    )
    assert order is not None
    untouched = await OrderRepository(db_session).get_by_source_external_id(
        source_system="shopify", external_id="888"
    )
    assert untouched is None


# Execution must never re-upsert an order that already exists in the OMS:
# zero handler calls, zero writes/commits for it.
async def test_execution_skips_already_existing_orders_entirely(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    integration = await _make_shopify_integration(db_session)
    await _make_sync_error(db_session, integration_id=integration.id, external_id="20")
    await _make_sync_error(db_session, integration_id=integration.id, external_id="21")

    # "20" already exists in the OMS (e.g. recovered by an earlier run,
    # or it never actually failed to sync originally).
    already_existing_node = _order_node("20", "2026-11-27T07:00:00Z")
    pre_seed_adapter = ShopifyAdapter(client=_StubClient([]))
    await recover._process_orders(
        db_session, [pre_seed_adapter.normalize("orders", already_existing_node)]
    )

    missing_node = _order_node("21", "2026-11-27T07:30:00Z")
    client = _StubClient([_orders_page([already_existing_node, missing_node])])

    real_handler = recover.ENTITY_UPSERT_HANDLERS["orders"]
    calls: list[str] = []

    async def _spy_handler(session, normalized):
        calls.append(normalized["external_id"])
        return await real_handler(session, normalized)

    monkeypatch.setitem(recover.ENTITY_UPSERT_HANDLERS, "orders", _spy_handler)
    monkeypatch.setattr(recover, "ShopifyAdapter", lambda: ShopifyAdapter(client=client))
    monkeypatch.setattr(
        recover, "ShopifyConfig", type("_Cfg", (), {"from_settings": staticmethod(lambda: object())})
    )
    monkeypatch.setattr(recover, "AsyncSessionLocal", lambda: _NonClosingSessionCM(db_session))
    monkeypatch.setenv(recover.CONFIRM_ENV_VAR, "yes")

    exit_code = await recover._run(execute=True)

    assert exit_code == 0
    # The handler (and therefore any write/commit) was invoked ONLY for
    # the missing order -- never for the one already in the OMS.
    assert calls == ["21"]

    recovered = await OrderRepository(db_session).get_by_source_external_id(
        source_system="shopify", external_id="21"
    )
    assert recovered is not None


# 7. Per-order failure handling
async def test_one_bad_order_does_not_block_the_rest_of_the_batch(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    good = _order_node("9", "2026-11-27T13:00:00Z")
    bad = _order_node("10", "2026-11-27T14:00:00Z")
    adapter = ShopifyAdapter(client=_StubClient([]))
    normalized_good = adapter.normalize("orders", good)
    normalized_bad = adapter.normalize("orders", bad)

    real_handler = recover.ENTITY_UPSERT_HANDLERS["orders"]

    async def _flaky_handler(session, normalized):
        if normalized["external_id"] == "10":
            raise RuntimeError("simulated per-record failure")
        return await real_handler(session, normalized)

    monkeypatch.setitem(recover.ENTITY_UPSERT_HANDLERS, "orders", _flaky_handler)

    result = await recover._process_orders(db_session, [normalized_good, normalized_bad])

    assert result["created"] == 1
    assert result["failed"] == 1
    assert result["failures"] == [("10", "RuntimeError: simulated per-record failure")]

    order = await OrderRepository(db_session).get_by_source_external_id(
        source_system="shopify", external_id="9"
    )
    assert order is not None
    missing = await OrderRepository(db_session).get_by_source_external_id(
        source_system="shopify", external_id="10"
    )
    assert missing is None


# 8. Refactor lock: this script is a thin wrapper, not a reimplementation.
async def test_process_orders_wrapper_is_the_shared_recovery_service_function() -> None:
    """`recover._process_orders` must be the exact same function object
    `app.services.shopify_recovery_service.process_orders` exposes
    (imported under a dropped-underscore alias) -- see this script's
    module docstring on moving logic into `shopify_recovery_service`.
    """
    from app.services import shopify_recovery_service

    assert recover._process_orders is shopify_recovery_service.process_orders
