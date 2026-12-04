"""Historical Order Recovery — shared service logic.

Extracted from three already-tested CLI scripts (`scripts/
shopify_oms_reconciliation_audit.py`, `scripts/recover_shopify_orders_
nov27_2026.py`, `scripts/shopify_historical_reconciliation_recovery.py`)
so the exact same, already-reviewed logic can be driven from real API
endpoints + Celery tasks (`app/api/v1/endpoints/shopify_recovery.py`,
`app/tasks/shopify_recovery_tasks.py`) instead of only from a terminal.
Every one of those three scripts is now a thin wrapper that imports
from this module — see each script's own module docstring.

SAFETY (unchanged from the scripts this was extracted from):
- `run_discovery_scan` is READ-ONLY: a fail-closed Shopify OAuth-scope
  check (`verify_shopify_scopes`) followed by a full-history order crawl
  (`crawl_all_orders`). It raises `ShopifyScopeError` — never returns a
  silently-partial result — the moment the scope check fails, before a
  single order page or database query. Shopify's `orders` field caps
  results to the last 60 days for a token with only `read_orders` and
  does not error on this, so skipping this check could silently report
  a 60-day scan as "complete".
- `classify_against_oms` is READ-ONLY: diffs the crawl against the OMS,
  classifies every missing order into `confirmed_safe`/`needs_review`/
  `excluded`, and detects duplicate `order_number` candidates. Never
  writes anything.
- `run_recovery_execution` is the only function in this module that
  writes to the OMS, and only ever through the exact same production
  upsert path (`ENTITY_UPSERT_HANDLERS["orders"]` ->
  `OrderService.upsert_synced_order`) every normal sync uses — no
  parallel insertion mechanism. It re-checks each candidate's existence
  in the OMS immediately before writing (an order that appeared between
  the scan and now is left untouched), isolates per-order failures
  (`process_orders`), and re-verifies every attempted id against the OMS
  afterward rather than assuming the write succeeded.
- Never logs or returns a Shopify access token, DB credential, or raw
  order payload — only aggregate counts and order ids/numbers, matching
  every script this was extracted from.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import OMSError
from app.core.logging import get_logger
from app.integrations.entity_sync import ENTITY_UPSERT_HANDLERS
from app.integrations.shopify.adapter import ShopifyAdapter
from app.models.integration import IntegrationCode, SyncError, SyncJob
from app.repositories.integration import IntegrationRepository
from app.repositories.order import OrderRepository

logger = get_logger(__name__)


class ShopifyScopeError(Exception):
    """Raised by `run_discovery_scan` when the fail-closed OAuth-scope
    check does not pass — either the introspection request itself
    failed, returned an unexpected shape, or a required scope is
    genuinely missing. `granted_scopes` carries whatever scope handles
    (e.g. "read_orders") WERE confirmed granted, if any — never the
    access token itself. Callers must treat this as "zero Shopify order
    pages and zero database queries were made", never a partial result.
    """

    def __init__(self, message: str, *, granted_scopes: set[str] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.granted_scopes = granted_scopes or set()


# --- Constants (moved from shopify_oms_reconciliation_audit.py; the
# scripts re-export these same names so a monkeypatch on the script's own
# module still takes effect — see each script's thin-wrapper functions). ---
MAX_PAGES = 3000  # safety valve -- a store with more orders than this needs a resumable
PAGE_SIZE = 100  # redesign (not attempted here); reported as `incomplete` if hit.
PROGRESS_EVERY = 10

# Scope-introspection -- read-only, lists granted OAuth scope *handles*
# only (e.g. "read_orders"); never returns or logs the access token.
ACCESS_SCOPES_QUERY = """
query CurrentAppAccessScopes {
  currentAppInstallation {
    accessScopes {
      handle
    }
  }
}
"""
REQUIRED_SCOPES = ("read_orders", "read_all_orders")

# The literal substring a pre-fix `DBAPIError` for the missing
# `order_inventory_reservations` table leaves in its stringified
# SQL/driver message (see `recover_shopify_orders_nov27_2026.py`'s own
# `ERROR_SIGNATURE`) -- reused here only to decide "known, already-fixed
# cause" in `classify_missing_orders`'s heuristic triage.
_KNOWN_FIXED_BUG_SIGNATURE = "order_inventory_reservations"


# --- Low-level helpers (moved, unrenamed signatures, from the audit script) --


async def verify_shopify_scopes(adapter: ShopifyAdapter) -> tuple[bool, str, set[str]]:
    """Fail-closed permission check. Returns (verified, reason,
    granted_scope_handles). `verified` is True only when the
    introspection request itself succeeded AND every scope in
    `REQUIRED_SCOPES` is present -- any failure (request error,
    unexpected response shape, or a genuinely missing scope) returns
    False, never an optimistic default.
    """
    try:
        client = adapter._get_client()  # noqa: SLF001 - same pattern as the scripts this was extracted from
        data = await client.execute(ACCESS_SCOPES_QUERY)
    except Exception as exc:  # noqa: BLE001 - ANY failure here must fail CLOSED
        return False, f"Scope-introspection request failed ({type(exc).__name__}): {exc}", set()

    installation = data.get("currentAppInstallation") if isinstance(data, dict) else None
    if not isinstance(installation, dict):
        return False, "Scope-introspection response did not include currentAppInstallation.", set()

    scope_entries = installation.get("accessScopes")
    if not isinstance(scope_entries, list):
        return False, "Scope-introspection response did not include accessScopes.", set()

    granted = {
        entry.get("handle")
        for entry in scope_entries
        if isinstance(entry, dict) and entry.get("handle")
    }
    missing = [scope for scope in REQUIRED_SCOPES if scope not in granted]
    if missing:
        return False, f"Missing required scope(s): {', '.join(missing)}.", granted
    return True, "ok", granted


async def crawl_all_orders(
    adapter: ShopifyAdapter,
    *,
    query_filter: str | None,
    label: str,
    max_pages: int | None = None,
    page_size: int | None = None,
    progress_every: int | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Pages through every order matching `query_filter`. Returns
    (normalized_orders, incomplete) -- `incomplete=True` means
    `max_pages` (defaulting to this module's `MAX_PAGES`) was hit before
    Shopify ran out of pages, so the result is a lower bound, not the
    true total. `max_pages`/`page_size`/`progress_every` default to this
    module's own constants; callers that need a caller-local override
    (e.g. a script whose own module-level constant was monkeypatched in
    a test) pass it explicitly.
    """
    max_pages = max_pages if max_pages is not None else MAX_PAGES
    page_size = page_size if page_size is not None else PAGE_SIZE
    progress_every = progress_every if progress_every is not None else PROGRESS_EVERY

    orders: list[dict[str, Any]] = []
    cursor: str | None = None
    incomplete = False
    for page_num in range(1, max_pages + 1):
        page = await adapter._fetch_page(  # noqa: SLF001 - same pattern as app.integrations.shopify.live
            "orders", cursor=cursor, limit=page_size, query_filter=query_filter
        )
        for raw in page.nodes:
            orders.append(adapter.normalize("orders", raw))
        if page_num % progress_every == 0:
            print(f"  [{label}] ...page {page_num}, {len(orders)} order(s) so far")
        if not page.has_more or page.next_cursor is None:
            break
        cursor = page.next_cursor
    else:
        incomplete = True
        logger.warning("shopify_recovery_page_cap_reached", label=label, max_pages=max_pages)
    return orders, incomplete


async def load_oms_shopify_orders(session: AsyncSession) -> dict[str, dict[str, Any]]:
    """Bulk, read-only snapshot of every OMS order sourced from Shopify,
    keyed by external_id."""
    from app.models.order import Order

    stmt = select(
        Order.external_id,
        Order.order_datetime,
        Order.external_updated_at,
        Order.status,
        Order.payment_status,
        Order.cancellation_status,
    ).where(Order.source_system == "shopify")
    result = await session.execute(stmt)
    by_external_id: dict[str, dict[str, Any]] = {}
    for external_id, order_datetime, external_updated_at, status, payment_status, cancellation_status in result.all():
        by_external_id[external_id] = {
            "order_datetime": order_datetime,
            "external_updated_at": external_updated_at,
            "status": str(status),
            "payment_status": str(payment_status),
            "cancellation_status": str(cancellation_status),
        }
    return by_external_id


async def load_oms_earliest_shopify_order_date(session: AsyncSession) -> datetime | None:
    """Read-only: `min(Order.order_datetime)` among OMS orders sourced
    from Shopify -- used by the CSV-import coverage check
    (`app.services.shopify_historical_csv_import.validate_coverage`) to
    confirm an uploaded export reaches back at least as far as the OMS's
    own already-known Shopify order history. `None` if the OMS has no
    Shopify orders at all (that comparison is then skipped, not treated
    as a gap)."""
    from app.models.order import Order

    stmt = select(func.min(Order.order_datetime)).where(Order.source_system == "shopify")
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


async def load_sync_error_history(session: AsyncSession) -> list[dict[str, Any]]:
    """Every historical `orders` SyncError for the Shopify integration --
    read-only; `error_message` is reported only as its first 200 chars."""
    integration = await IntegrationRepository(session).get_by_code(IntegrationCode.SHOPIFY)
    if integration is None:
        return []
    stmt = (
        select(SyncError.external_id, SyncError.error_type, SyncError.error_message, SyncError.created_at, SyncError.resolved)
        .join(SyncJob, SyncError.sync_job_id == SyncJob.id)
        .where(SyncJob.integration_id == integration.id, SyncError.entity_type == "orders")
        .order_by(SyncError.created_at)
    )
    result = await session.execute(stmt)
    errors = []
    for external_id, error_type, error_message, created_at, resolved in result.all():
        errors.append(
            {
                "external_id": external_id,
                "error_type": error_type,
                "error_message_prefix": (error_message or "")[:200],
                "created_at": created_at.isoformat() if created_at else None,
                "resolved": resolved,
            }
        )
    return errors


def group_sync_errors_by_external_id(
    sync_errors: list[dict[str, Any]]
) -> dict[str, list[dict[str, Any]]]:
    """Groups the flat `load_sync_error_history` result by `external_id`,
    preserving each group's original `created_at` ascending order."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for error in sync_errors:
        external_id = error.get("external_id")
        if external_id is None:
            continue
        grouped.setdefault(external_id, []).append(error)
    return grouped


def build_order_detail(
    external_id: str,
    shopify_order: dict[str, Any] | None,
    oms_order: dict[str, Any] | None,
    errors_for_id: list[dict[str, Any]],
) -> dict[str, Any]:
    """One row of the per-order reconciliation report."""
    order_datetime = shopify_order.get("order_datetime") if shopify_order else None
    external_updated_at = shopify_order.get("external_updated_at") if shopify_order else None
    oms_updated_at = oms_order.get("external_updated_at") if oms_order else None
    error_types = sorted({e["error_type"] for e in errors_for_id})
    message_prefixes = [e["error_message_prefix"] for e in errors_for_id]

    return {
        "external_id": external_id,
        "order_number": shopify_order.get("order_number") if shopify_order else None,
        "in_shopify": shopify_order is not None,
        "in_oms": oms_order is not None,
        "shopify_created_at": order_datetime.isoformat() if order_datetime else None,
        "shopify_updated_at": external_updated_at.isoformat() if external_updated_at else None,
        "financial_status": (
            str(shopify_order.get("payment_status"))
            if shopify_order and shopify_order.get("payment_status") is not None
            else None
        ),
        "fulfillment_status": (
            str(shopify_order.get("fulfillment_status"))
            if shopify_order and shopify_order.get("fulfillment_status") is not None
            else None
        ),
        "is_cancelled": bool(shopify_order.get("is_cancelled")) if shopify_order else None,
        "oms_status": oms_order.get("status") if oms_order else None,
        "oms_updated_at": oms_updated_at.isoformat() if oms_updated_at else None,
        "sync_error_count": len(errors_for_id),
        "sync_error_types": error_types,
        "sync_error_message_prefixes": message_prefixes,
        "failure_reason": (
            errors_for_id[-1]["error_type"]
            if errors_for_id
            else ("no_sync_error_on_record" if oms_order is None else None)
        ),
    }


def classify_missing_orders(
    details: list[dict[str, Any]]
) -> dict[str, list[dict[str, Any]]]:
    """Heuristic triage of the missing-order detail records into three
    buckets -- NOT a guarantee of correctness. See
    `shopify_oms_reconciliation_audit.py`'s module docstring for the
    full discussion of its limitations (no Shopify "test order" flag,
    etc.) -- unchanged here.
    """
    safe_financial_statuses = {"paid", "authorized", "refunded", "partially_refunded"}

    confirmed_safe: list[dict[str, Any]] = []
    needs_review: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []

    for detail in details:
        if detail["is_cancelled"]:
            excluded.append({**detail, "reason": "Shopify order is cancelled."})
            continue
        if detail["financial_status"] == "failed":
            excluded.append({**detail, "reason": "Shopify financial_status is 'failed'."})
            continue
        if detail["financial_status"] not in safe_financial_statuses:
            needs_review.append(
                {**detail, "reason": f"Unrecognized/ambiguous financial_status: {detail['financial_status']!r}."}
            )
            continue

        only_known_fixed_bug = detail["sync_error_count"] == 0 or all(
            _KNOWN_FIXED_BUG_SIGNATURE in (prefix or "")
            for prefix in detail["sync_error_message_prefixes"]
        )
        if only_known_fixed_bug:
            confirmed_safe.append(detail)
        else:
            needs_review.append(
                {**detail, "reason": "Has sync_error history not matching the known, already-fixed bug signature."}
            )

    return {"confirmed_safe": confirmed_safe, "needs_review": needs_review, "excluded": excluded}


def month_key(moment: datetime | None) -> str:
    return moment.strftime("%Y-%m") if moment else "unknown"


def detect_duplicate_order_number_candidates(
    all_orders: list[dict[str, Any]]
) -> dict[str, list[str]]:
    """Groups Shopify's own `order_number` by value; any value shared by
    more than one distinct `external_id` is flagged as a duplicate
    candidate. Reported only -- never merges or deletes anything."""
    by_number: dict[str, set[str]] = {}
    for order in all_orders:
        number = order.get("order_number")
        external_id = order.get("external_id")
        if not number or not external_id:
            continue
        by_number.setdefault(number, set()).add(external_id)
    return {number: sorted(ids) for number, ids in by_number.items() if len(ids) > 1}


async def process_orders(session: AsyncSession, orders: list[dict[str, Any]]) -> dict[str, Any]:
    """Upserts each eligible order through the exact same handler a
    normal sync uses. One bad record is caught, rolled back, and
    counted -- it never aborts the rest of the batch."""
    handler = ENTITY_UPSERT_HANDLERS["orders"]
    created = updated = failed = 0
    failures: list[tuple[str, str]] = []
    for normalized in orders:
        external_id = normalized["external_id"]
        try:
            _, was_created = await handler(session, normalized)
            if was_created:
                created += 1
            else:
                updated += 1
        except OMSError as exc:
            await session.rollback()
            failed += 1
            failures.append((external_id, f"{type(exc).__name__}: {exc.message}"))
        except Exception as exc:  # noqa: BLE001 - one bad record must not abort the batch
            await session.rollback()
            failed += 1
            failures.append((external_id, f"{type(exc).__name__}: {exc}"))
    return {"created": created, "updated": updated, "failed": failed, "failures": failures}


# --- Higher-level orchestration (new, per the Historical Order Recovery plan) --


@dataclass
class DiscoveryResult:
    """Output of `run_discovery_scan` -- a read-only full-history crawl.
    `orders` is the list of already-normalized Shopify order dicts."""

    orders: list[dict[str, Any]]
    incomplete: bool
    granted_scopes: set[str]
    query_filter: str | None = "status:any"


@dataclass
class ScanResult:
    """Output of `classify_against_oms` -- the OMS diff + classification,
    still entirely read-only. `all_orders_by_external_id` is carried
    through so a later `run_recovery_execution` call never needs to
    re-crawl Shopify."""

    shopify_total_orders_scanned: int
    scan_incomplete: bool
    oms_total_shopify_orders: int
    missing_ids: list[str]
    missing_by_month: dict[str, int]
    missing_order_details: list[dict[str, Any]]
    classification: dict[str, list[dict[str, Any]]]
    duplicate_order_number_candidates: dict[str, list[str]]
    oms_only_ids: list[str] = field(default_factory=list)
    all_orders_by_external_id: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def confirmed_safe_ids(self) -> list[str]:
        return [d["external_id"] for d in self.classification["confirmed_safe"]]


@dataclass
class RecoveryResult:
    """Output of `run_recovery_execution`."""

    already_present_ids: list[str]
    process_result: dict[str, Any]
    recovered_ids: list[str]
    still_missing_ids: list[str]


async def run_discovery_scan(
    adapter: ShopifyAdapter, *, query_filter: str | None = "status:any"
) -> DiscoveryResult:
    """Scope check + full-history crawl only -- no database access at
    all. Raises `ShopifyScopeError` fail-closed the moment the scope
    check fails, before a single order page is requested. The caller
    owns `adapter.aclose()` (see `ShopifyAdapter.aclose`'s docstring on
    the one-event-loop-per-task constraint) -- this function never
    closes the adapter itself, so it composes cleanly inside either a
    script's own `try/finally` or a Celery task's.
    """
    scopes_ok, scopes_reason, granted_scopes = await verify_shopify_scopes(adapter)
    if not scopes_ok:
        raise ShopifyScopeError(scopes_reason, granted_scopes=granted_scopes)

    label = query_filter if query_filter is not None else "query_filter=None"
    orders, incomplete = await crawl_all_orders(adapter, query_filter=query_filter, label=label)
    return DiscoveryResult(
        orders=orders, incomplete=incomplete, granted_scopes=granted_scopes, query_filter=query_filter
    )


async def classify_against_oms(session: AsyncSession, discovery: DiscoveryResult) -> ScanResult:
    """OMS diff + classification + by-month breakdown + duplicate
    detection. Entirely read-only."""
    all_by_external_id = {o["external_id"]: o for o in discovery.orders}
    shopify_ids = set(all_by_external_id.keys())

    oms_orders = await load_oms_shopify_orders(session)
    oms_ids = set(oms_orders.keys())
    sync_errors = await load_sync_error_history(session)
    sync_errors_by_id = group_sync_errors_by_external_id(sync_errors)

    min_aware = datetime.min.replace(tzinfo=UTC)
    missing_ids = sorted(
        shopify_ids - oms_ids,
        key=lambda eid: all_by_external_id[eid]["order_datetime"] or min_aware,
    )
    missing_by_month: Counter[str] = Counter()
    for eid in missing_ids:
        missing_by_month[month_key(all_by_external_id[eid]["order_datetime"])] += 1

    missing_order_details = [
        build_order_detail(eid, all_by_external_id.get(eid), None, sync_errors_by_id.get(eid, []))
        for eid in missing_ids
    ]
    classification = classify_missing_orders(missing_order_details)
    duplicate_candidates = detect_duplicate_order_number_candidates(discovery.orders)
    oms_only_ids = sorted(oms_ids - shopify_ids)

    return ScanResult(
        shopify_total_orders_scanned=len(discovery.orders),
        scan_incomplete=discovery.incomplete,
        oms_total_shopify_orders=len(oms_orders),
        missing_ids=missing_ids,
        missing_by_month=dict(sorted(missing_by_month.items())),
        missing_order_details=missing_order_details,
        classification=classification,
        duplicate_order_number_candidates=duplicate_candidates,
        oms_only_ids=oms_only_ids,
        all_orders_by_external_id=all_by_external_id,
    )


async def run_recovery_execution(
    session: AsyncSession,
    *,
    recovery_candidate_ids: list[str],
    all_orders_by_external_id: dict[str, dict[str, Any]],
) -> RecoveryResult:
    """Defensive re-check-before-write, `process_orders`, then
    post-execution re-verification -- the exact logic of
    `shopify_historical_reconciliation_recovery.py`'s own `elif execute`
    branch. `recovery_candidate_ids` must already be exactly that scan's
    own `confirmed_safe` ids -- this function trusts the caller for
    classification (the API layer / Celery task re-derives that set
    itself; see `app/api/v1/endpoints/shopify_recovery.py`) but still
    independently re-checks existence in the OMS immediately before any
    write, so nothing already-present is ever re-upserted.
    """
    still_missing_normalized: list[dict[str, Any]] = []
    already_present_now: list[str] = []
    repo = OrderRepository(session)
    for eid in recovery_candidate_ids:
        found = await repo.get_by_source_external_id(source_system="shopify", external_id=eid)
        if found is None:
            still_missing_normalized.append(all_orders_by_external_id[eid])
        else:
            already_present_now.append(eid)

    process_result = await process_orders(session, still_missing_normalized)

    recovered_ids: list[str] = []
    still_missing_ids: list[str] = []
    for normalized in still_missing_normalized:
        eid = normalized["external_id"]
        found = await repo.get_by_source_external_id(source_system="shopify", external_id=eid)
        (recovered_ids if found is not None else still_missing_ids).append(eid)

    return RecoveryResult(
        already_present_ids=already_present_now,
        process_result=process_result,
        recovered_ids=recovered_ids,
        still_missing_ids=still_missing_ids,
    )
