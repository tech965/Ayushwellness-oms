"""READ-ONLY full-history Shopify <-> OMS reconciliation audit.

Written for the follow-up question raised after the 2026-11-27
incident: that incident's 141 missing orders are one KNOWN failure --
this script checks whether there are others, across the entire
Shopify order history, not just that one incident window.

STRICTLY READ-ONLY:
- Shopify: only `orders` and `currentAppInstallation` GraphQL queries
  (no mutations) -- the order pagination reuses the existing
  `ShopifyAdapter._fetch_page` / `ENTITY_QUERIES["orders"]` documents,
  the same ones the normal sync already uses. Never writes to Shopify.
- Database: only `SELECT` statements (via plain SQLAlchemy `select()`
  and `IntegrationRepository.get_by_code`, a read-only lookup) against
  `orders`, `sync_jobs`, `sync_errors`, and `integrations` (reading
  `configuration` and `last_successful_sync_at` only). No
  `Integration.configuration` cursor is ever modified, no `SyncJob` is
  ever created, no `SyncError` is ever marked resolved.
- Never imports `SyncService`, Celery, or any task module -- a normal
  sync, a backfill, and a migration are all structurally unreachable
  from this file.
- Prints aggregate counts, order ids/numbers, granted OAuth *scope
  handles* (e.g. "read_orders" -- never the access token itself), and
  ISO timestamps only -- never customer PII, addresses, payment
  details, or raw payloads.

FAIL-CLOSED PERMISSION CHECK (runs before any order page is fetched):
Shopify's `orders` field silently caps results to the last 60 days for
a token that only has `read_orders` -- it does NOT error on this, so a
"full history" crawl could silently be a 60-day crawl with no warning.
Before paging anything, this script calls Shopify's
`currentAppInstallation { accessScopes { handle } }` query and
confirms both `read_orders` AND `read_all_orders` are present. If that
request fails, returns an unexpected shape, or `read_all_orders` is
missing, the script stops immediately -- no Shopify order page and no
database query is made -- and reports that full historical coverage
cannot be verified. See `_verify_shopify_scopes`.

Limitation of the check itself: `currentAppInstallation` is itself a
live GraphQL query that has not been run against a real store in this
codebase -- if Shopify's schema shapes this differently than assumed
(e.g. a custom/private app without a queryable "app installation" in
this API version), the check will fail closed and report "cannot
verify" rather than silently passing. It is designed to err toward
refusing to run, never toward a false "verified".

COST/RUNTIME NOTE: a full-history crawl of every Shopify order is
inherently expensive against a large store -- unlike every other
script in this directory, this one is NOT bounded to a small, exact
set of ids. By default it makes TWO full passes (see "status:any"
below); pass `--single-pass` to only do the one that matters for the
missing-order count, if the double pass is too slow/costly to run
against this store's actual size. Progress is printed every
PROGRESS_EVERY pages so you can tell it's alive during a long run.

WHY TWO PASSES: `ShopifyAdapter.fetch`/`fetch_incremental` (the real
sync's own entry points) pass `query_filter=None`. This script runs
the SAME pagination once with `query_filter=None` (what production
sync actually requests today) and once with `query_filter="status:any"`
(Shopify's documented mechanism for including orders of every
`order_status` value -- OPEN, CLOSED, and CANCELLED -- not just the
subset a plain, filter-less query returns), and reports the
difference directly from live data rather than assuming one. Note
precisely what this does and does not claim: Shopify's order resource
has no "archived" status distinct from these three -- archiving is a
Shopify concept for draft orders/products, not placed orders -- so
`status:any` is not being described here as recovering some fourth,
separate "archived" bucket. Whether `status:any` behaves exactly as
Shopify's docs describe has NOT been verified against a real store in
this codebase; `--single-pass` skips the `None` pass and only runs
`status:any`, if you only care about the final missing-order list and
not about isolating this specific root cause.

Usage (from apps/api):
    .venv\\Scripts\\python.exe scripts\\shopify_oms_reconciliation_audit.py
    .venv\\Scripts\\python.exe scripts\\shopify_oms_reconciliation_audit.py --single-pass
    .venv\\Scripts\\python.exe scripts\\shopify_oms_reconciliation_audit.py --output-json audit.json
    .venv\\Scripts\\python.exe scripts\\shopify_oms_reconciliation_audit.py --check-scopes-only
        # just the permission check -- no order page fetched, no DB session opened
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.core.logging import get_logger  # noqa: E402
from app.db.session import AsyncSessionLocal, run_with_cleanup  # noqa: E402
from app.integrations.shopify.adapter import ShopifyAdapter  # noqa: E402
from app.integrations.shopify.config import ShopifyConfig  # noqa: E402
from app.models.integration import IntegrationCode, SyncError, SyncJob  # noqa: E402
from app.repositories.integration import IntegrationRepository  # noqa: E402
from app.services.shopify_recovery_service import (  # noqa: E402
    MAX_PAGES,
    PAGE_SIZE,
    REQUIRED_SCOPES,
)
from app.services.shopify_recovery_service import (  # noqa: E402
    build_order_detail as _build_order_detail,
)
from app.services.shopify_recovery_service import (  # noqa: E402
    classify_missing_orders as _classify_missing_orders,
)
from app.services.shopify_recovery_service import (  # noqa: E402
    crawl_all_orders as _crawl_all_orders_impl,
)
from app.services.shopify_recovery_service import (  # noqa: E402
    group_sync_errors_by_external_id as _group_sync_errors_by_external_id,
)
from app.services.shopify_recovery_service import (  # noqa: E402
    load_oms_shopify_orders as _load_oms_shopify_orders,
)
from app.services.shopify_recovery_service import (  # noqa: E402
    load_sync_error_history as _load_sync_error_history,
)
from app.services.shopify_recovery_service import (  # noqa: E402
    month_key as _month_key,
)
from app.services.shopify_recovery_service import (  # noqa: E402
    verify_shopify_scopes as _verify_shopify_scopes,
)
from sqlalchemy import select  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession  # noqa: E402

logger = get_logger(__name__)

# PROGRESS_EVERY stays local to this script (never moved to the shared
# service -- see that module's docstring); MAX_PAGES/PAGE_SIZE are
# re-exported (imported above) from `app.services.shopify_recovery_service`
# so this stays a thin wrapper, but kept as plain module globals here too
# so a test monkeypatching e.g. `audit.MAX_PAGES` still changes this
# script's own behavior (see `_crawl_all_orders` below, which re-reads
# these names at call time and forwards them explicitly).
PROGRESS_EVERY = 10

NOV27_WINDOW_START = datetime.fromisoformat("2026-11-26T18:30:00+00:00")
NOV27_WINDOW_END = datetime.fromisoformat("2026-11-27T18:30:00+00:00")

_RECOVER_SCRIPT_PATH = Path(__file__).resolve().parent / "recover_shopify_orders_nov27_2026.py"


async def _crawl_all_orders(
    adapter: ShopifyAdapter, *, query_filter: str | None, label: str
) -> tuple[list[dict[str, Any]], bool]:
    """Thin wrapper over `shopify_recovery_service.crawl_all_orders` that
    forwards THIS module's own `MAX_PAGES`/`PAGE_SIZE`/`PROGRESS_EVERY`
    (re-read at call time, so a test's `monkeypatch.setattr(audit,
    "MAX_PAGES", ...)` still takes effect) rather than the service
    module's own defaults.
    """
    return await _crawl_all_orders_impl(
        adapter,
        query_filter=query_filter,
        label=label,
        max_pages=MAX_PAGES,
        page_size=PAGE_SIZE,
        progress_every=PROGRESS_EVERY,
    )


async def _load_sync_job_history(session: AsyncSession) -> list[dict[str, Any]]:
    """Every historical `orders` SyncJob for the Shopify integration --
    read-only, never filtered to "recent"."""
    integration = await IntegrationRepository(session).get_by_code(IntegrationCode.SHOPIFY)
    if integration is None:
        return []
    stmt = (
        select(SyncJob)
        .where(SyncJob.integration_id == integration.id, SyncJob.entity_type == "orders")
        .order_by(SyncJob.started_at)
    )
    result = await session.execute(stmt)
    jobs = []
    for job in result.scalars().all():
        jobs.append(
            {
                "id": str(job.id),
                "status": str(job.status),
                "started_at": job.started_at.isoformat() if job.started_at else None,
                "completed_at": job.completed_at.isoformat() if job.completed_at else None,
                "records_received": job.records_received,
                "records_created": job.records_created,
                "records_updated": job.records_updated,
                "records_failed": job.records_failed,
            }
        )
    return jobs


async def _load_shopify_orders_watermark(session: AsyncSession) -> dict[str, Any]:
    """Read-only snapshot of the Shopify integration's persisted
    `orders` watermark/backlog state. Reads exactly the same two
    `Integration.configuration` keys `SyncService` itself reads
    (`sync_cursors["orders"]` and `backlog_complete["orders"]` -- see
    `app.services.sync_service`), plus `last_successful_sync_at`.
    Never writes to `Integration.configuration`.

    Only presence/booleans are reported, never the raw cursor value --
    it's an opaque Shopify pagination token, not meaningful on its own,
    and this script otherwise never prints raw provider values.

    If `Integration.configuration` is missing or not a dict, this is
    reported explicitly as uninterpretable rather than guessed at.
    """
    integration = await IntegrationRepository(session).get_by_code(IntegrationCode.SHOPIFY)
    if integration is None:
        return {"interpretable": False, "reason": "No Shopify integration row found."}

    last_successful_sync_at = (
        integration.last_successful_sync_at.isoformat()
        if integration.last_successful_sync_at
        else None
    )

    configuration = integration.configuration
    if not isinstance(configuration, dict):
        return {
            "interpretable": False,
            "reason": "Integration.configuration is empty or not a dict -- "
            "orders sync_cursors/backlog_complete cannot be inspected.",
            "last_successful_sync_at": last_successful_sync_at,
        }

    sync_cursors = configuration.get("sync_cursors")
    backlog_complete = configuration.get("backlog_complete")
    orders_cursor = sync_cursors.get("orders") if isinstance(sync_cursors, dict) else None
    orders_backlog_complete = (
        backlog_complete.get("orders") if isinstance(backlog_complete, dict) else None
    )

    return {
        "interpretable": True,
        "has_orders_sync_cursor": orders_cursor is not None,
        "orders_backlog_complete": orders_backlog_complete,
        "last_successful_sync_at": last_successful_sync_at,
    }


def _load_recover_nov27_module() -> Any:
    """Loads `recover_shopify_orders_nov27_2026.py` by file path (that
    directory is not a package) under a dedicated `sys.modules` key so
    it never collides with that script's own test file loading it
    separately in the same pytest session. Never modifies that file --
    this only reads its already-reviewed `_select_failed_order_external_ids`
    function so this audit's "141-equivalent" comparison is always the
    REAL selection logic, not a second, potentially-drifting copy of it.
    """
    spec = importlib.util.spec_from_file_location(
        "shopify_oms_reconciliation_audit._recover_nov27_for_comparison", _RECOVER_SCRIPT_PATH
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _load_nov27_recovery_target_ids(session: AsyncSession) -> list[str]:
    """Re-derives, right now, the exact external_id set
    `recover_shopify_orders_nov27_2026.py`'s own dry-run would select --
    by calling that script's real `_select_failed_order_external_ids`
    directly (see `_load_recover_nov27_module`). Read-only: that
    function only runs a `SELECT` joining `sync_errors` to `sync_jobs`.
    """
    recover_module = _load_recover_nov27_module()
    return await recover_module._select_failed_order_external_ids(session)


def _compare_id_sets(
    label_a: str, ids_a: list[str], label_b: str, ids_b: list[str]
) -> dict[str, Any]:
    """Exact set comparison -- intersection and both differences are
    computed directly from set operations, never estimated by
    subtracting counts."""
    set_a, set_b = set(ids_a), set(ids_b)
    return {
        "a_label": label_a,
        "b_label": label_b,
        "a_count": len(set_a),
        "b_count": len(set_b),
        "intersection_count": len(set_a & set_b),
        "only_in_a_count": len(set_a - set_b),
        "only_in_b_count": len(set_b - set_a),
        "intersection_ids": sorted(set_a & set_b),
        "only_in_a_ids": sorted(set_a - set_b),
        "only_in_b_ids": sorted(set_b - set_a),
    }


async def _run(*, single_pass: bool, output_json: Path | None, check_scopes_only: bool = False) -> int:
    config = ShopifyConfig.from_settings()
    if config is None:
        print(
            "Shopify is not configured (SHOPIFY_STORE_DOMAIN and either "
            "SHOPIFY_CLIENT_ID/SHOPIFY_CLIENT_SECRET or SHOPIFY_ACCESS_TOKEN "
            "must be set)."
        )
        return 2

    adapter = ShopifyAdapter()
    try:
        print(f"Verifying Shopify access token scopes ({', '.join(REQUIRED_SCOPES)}) before any crawl...")
        scopes_ok, scopes_reason, granted_scopes = await _verify_shopify_scopes(adapter)

        if check_scopes_only:
            # Report ONLY the scope result and stop -- no order page, no
            # database session, regardless of outcome. Deliberately
            # placed before the `if not scopes_ok` branch below, which
            # otherwise also fetches order pages on success.
            for scope in REQUIRED_SCOPES:
                print(f"{scope}: {'granted' if scope in granted_scopes else 'NOT granted'}")
            if not scopes_ok:
                print(f"\nVERIFICATION FAILED: {scopes_reason}")
                return 4
            print("\nScope check passed.")
            return 0

        if not scopes_ok:
            print(f"\nPERMISSION CHECK FAILED: {scopes_reason}")
            print(
                "Refusing to start the historical crawl: full-history coverage cannot be "
                "verified without confirming the read_all_orders scope is granted "
                "(without it, Shopify silently caps `orders` results to the last 60 days). "
                "No Shopify order page and no database query have been made."
            )
            return 4
        print(f"Scope check passed. Relevant granted scopes: {sorted(granted_scopes & set(REQUIRED_SCOPES))}")

        print(
            "Pass 1/" + ("1" if single_pass else "2") + ": crawling Shopify with "
            "query_filter='status:any' (every order_status value: OPEN, CLOSED, CANCELLED)..."
        )
        all_orders, all_incomplete = await _crawl_all_orders(
            adapter, query_filter="status:any", label="status:any"
        )

        default_filter_orders: list[dict[str, Any]] = []
        default_filter_incomplete = False
        if not single_pass:
            print(
                "Pass 2/2: crawling Shopify with query_filter=None "
                "(exactly what ShopifyAdapter.fetch/fetch_incremental request today)..."
            )
            default_filter_orders, default_filter_incomplete = await _crawl_all_orders(
                adapter, query_filter=None, label="query_filter=None"
            )
    finally:
        await adapter.aclose()

    all_by_external_id = {o["external_id"]: o for o in all_orders}
    shopify_ids = set(all_by_external_id.keys())
    shopify_dates = [o["order_datetime"] for o in all_orders if o["order_datetime"]]

    async with AsyncSessionLocal() as session:
        oms_orders = await _load_oms_shopify_orders(session)
        sync_jobs = await _load_sync_job_history(session)
        sync_errors = await _load_sync_error_history(session)
        watermark = await _load_shopify_orders_watermark(session)
        nov27_recovery_target_ids = await _load_nov27_recovery_target_ids(session)

    oms_ids = set(oms_orders.keys())
    oms_dates = [info["order_datetime"] for info in oms_orders.values() if info["order_datetime"]]

    # `datetime.min` must be tz-aware here -- every real `order_datetime`
    # is tz-aware (UTC), and sorting a mix of aware and naive datetimes
    # raises TypeError. An order with no parseable `createdAt` (rare,
    # but Shopify data isn't assumed perfect) sorts first instead of
    # crashing the whole audit.
    _MIN_AWARE = datetime.min.replace(tzinfo=UTC)
    missing_ids = sorted(
        shopify_ids - oms_ids,
        key=lambda eid: all_by_external_id[eid]["order_datetime"] or _MIN_AWARE,
    )
    missing_by_month: Counter[str] = Counter()
    for eid in missing_ids:
        missing_by_month[_month_key(all_by_external_id[eid]["order_datetime"])] += 1

    nov27_missing = [
        eid
        for eid in missing_ids
        if all_by_external_id[eid]["order_datetime"]
        and NOV27_WINDOW_START <= all_by_external_id[eid]["order_datetime"] < NOV27_WINDOW_END
    ]

    # "Incomplete/incorrect sync": an order present on both sides where
    # Shopify's current updatedAt is newer than what the OMS last
    # recorded -- i.e. the OMS copy of this order is stale.
    stale_in_oms = []
    for eid in shopify_ids & oms_ids:
        shopify_updated = all_by_external_id[eid].get("external_updated_at")
        oms_updated = oms_orders[eid].get("external_updated_at")
        if shopify_updated and oms_updated and shopify_updated > oms_updated:
            stale_in_oms.append(eid)

    orders_with_sync_errors_in_oms = sorted(
        {e["external_id"] for e in sync_errors if e["external_id"] in oms_ids}
    )

    # Item 4: OMS-only ids -- OMS has them, Shopify's status:any crawl did not
    # return them at all (deleted/never-really-Shopify/duplicate-key artifact).
    oms_only_ids = sorted(oms_ids - shopify_ids)

    # Item 1: exact (never estimated) comparisons between the three
    # historically-quoted counts -- the Nov 27 recovery script's OWN
    # live selection ("141"), this run's incident-window missing subset
    # ("180"), and the full missing set ("1,053"). All three numbers
    # are recomputed fresh right now, not reused from any prior report.
    nov27_recovery_vs_incident_window = _compare_id_sets(
        "nov27_recovery_target_ids", nov27_recovery_target_ids,
        "nov27_incident_window_missing_ids", nov27_missing,
    )
    nov27_recovery_vs_total_missing = _compare_id_sets(
        "nov27_recovery_target_ids", nov27_recovery_target_ids,
        "total_missing_ids", missing_ids,
    )
    incident_window_vs_total_missing = _compare_id_sets(
        "nov27_incident_window_missing_ids", nov27_missing,
        "total_missing_ids", missing_ids,
    )

    # Item 5: exact overlap between "stale in OMS" and "has a historical
    # sync_error but is present in OMS", plus error_type classification
    # -- both over the full id lists, not counts.
    stale_and_sync_error_overlap_ids = sorted(
        set(stale_in_oms) & set(orders_with_sync_errors_in_oms)
    )
    sync_error_type_counts_overall = Counter(e["error_type"] for e in sync_errors)
    sync_error_type_counts_in_overlap = Counter(
        e["error_type"] for e in sync_errors if e["external_id"] in stale_and_sync_error_overlap_ids
    )

    # Items 3 & 6: per-order detail + heuristic triage, for every one of
    # the 1,053 (or however many this run actually finds) missing ids.
    sync_errors_by_external_id = _group_sync_errors_by_external_id(sync_errors)
    missing_order_details = [
        _build_order_detail(
            eid, all_by_external_id.get(eid), None, sync_errors_by_external_id.get(eid, [])
        )
        for eid in missing_ids
    ]
    missing_order_classification = _classify_missing_orders(missing_order_details)

    default_filter_missing_from_default = None
    if not single_pass:
        default_filter_ids = {o["external_id"] for o in default_filter_orders}
        default_filter_missing_from_default = sorted(shopify_ids - default_filter_ids)

    report = {
        "shopify_total_orders_scanned": len(all_orders),
        "shopify_scan_incomplete": all_incomplete,
        "shopify_earliest_order_date": min(shopify_dates).isoformat() if shopify_dates else None,
        "shopify_latest_order_date": max(shopify_dates).isoformat() if shopify_dates else None,
        "oms_total_shopify_orders": len(oms_orders),
        "oms_earliest_order_date": min(oms_dates).isoformat() if oms_dates else None,
        "oms_latest_order_date": max(oms_dates).isoformat() if oms_dates else None,
        "total_missing_from_oms": len(missing_ids),
        "missing_by_month": dict(sorted(missing_by_month.items())),
        "nov27_incident_missing_count": len(nov27_missing),
        "stale_in_oms_count": len(stale_in_oms),
        "orders_with_sync_errors_still_in_oms_count": len(orders_with_sync_errors_in_oms),
        "sync_job_count": len(sync_jobs),
        "sync_error_count": len(sync_errors),
        "shopify_orders_watermark": watermark,
        "default_filter_scan_incomplete": default_filter_incomplete if not single_pass else None,
        "ids_excluded_by_default_filter_count": (
            len(default_filter_missing_from_default) if default_filter_missing_from_default is not None else None
        ),
        "missing_order_ids_sample": missing_ids[:50],
        "missing_order_ids_total_count": len(missing_ids),
        "oms_only_ids_count": len(oms_only_ids),
        "nov27_recovery_target_count": len(nov27_recovery_target_ids),
        "nov27_recovery_vs_incident_window_summary": {
            k: v for k, v in nov27_recovery_vs_incident_window.items() if not k.endswith("_ids")
        },
        "nov27_recovery_vs_total_missing_summary": {
            k: v for k, v in nov27_recovery_vs_total_missing.items() if not k.endswith("_ids")
        },
        "incident_window_vs_total_missing_summary": {
            k: v for k, v in incident_window_vs_total_missing.items() if not k.endswith("_ids")
        },
        "stale_and_sync_error_overlap_count": len(stale_and_sync_error_overlap_ids),
        "sync_error_type_counts_overall": dict(sync_error_type_counts_overall),
        "sync_error_type_counts_in_stale_overlap": dict(sync_error_type_counts_in_overlap),
        "missing_order_classification_counts": {
            "confirmed_safe": len(missing_order_classification["confirmed_safe"]),
            "needs_review": len(missing_order_classification["needs_review"]),
            "excluded": len(missing_order_classification["excluded"]),
        },
    }

    print("\n" + "=" * 70)
    print("RECONCILIATION AUDIT RESULT")
    print("=" * 70)
    for key, value in report.items():
        if key in ("missing_order_ids_sample",):
            continue
        print(f"{key}: {value}")
    if missing_ids:
        print(f"\nFirst 50 missing external_ids: {missing_ids[:50]}")
    if sync_jobs:
        failed_jobs = [j for j in sync_jobs if j["records_failed"] > 0]
        print(f"\nSyncJob rows with at least one failed record: {len(failed_jobs)} / {len(sync_jobs)}")
    if not single_pass and default_filter_missing_from_default:
        print(
            f"\nWARNING: {len(default_filter_missing_from_default)} order id(s) exist on Shopify "
            "but are NEVER returned by the query_filter=None path that "
            "ShopifyAdapter.fetch/fetch_incremental actually use in production -- "
            "these are structurally invisible to every normal sync, not just the Nov 27 incident."
        )
    print(
        f"\nNov27 recovery-target ({len(nov27_recovery_target_ids)}) vs incident-window-missing "
        f"({len(nov27_missing)}): intersection={nov27_recovery_vs_incident_window['intersection_count']}, "
        f"only in recovery-target={nov27_recovery_vs_incident_window['only_in_a_count']}, "
        f"only in incident-window-missing={nov27_recovery_vs_incident_window['only_in_b_count']}"
    )
    print(
        f"Nov27 recovery-target ({len(nov27_recovery_target_ids)}) vs total-missing "
        f"({len(missing_ids)}): intersection={nov27_recovery_vs_total_missing['intersection_count']}, "
        f"only in recovery-target={nov27_recovery_vs_total_missing['only_in_a_count']}"
    )
    print(
        f"Missing-order classification: "
        f"confirmed_safe={len(missing_order_classification['confirmed_safe'])}, "
        f"needs_review={len(missing_order_classification['needs_review'])}, "
        f"excluded={len(missing_order_classification['excluded'])}"
    )

    if output_json:
        output_json.write_text(
            json.dumps(
                {
                    **report,
                    "missing_order_ids": missing_ids,
                    "stale_in_oms_ids": stale_in_oms,
                    "oms_only_ids": oms_only_ids,
                    "nov27_recovery_target_ids": nov27_recovery_target_ids,
                    "nov27_incident_window_missing_ids": nov27_missing,
                    "nov27_recovery_vs_incident_window": nov27_recovery_vs_incident_window,
                    "nov27_recovery_vs_total_missing": nov27_recovery_vs_total_missing,
                    "incident_window_vs_total_missing": incident_window_vs_total_missing,
                    "orders_with_sync_errors_in_oms_ids": orders_with_sync_errors_in_oms,
                    "stale_and_sync_error_overlap_ids": stale_and_sync_error_overlap_ids,
                    "missing_order_details": missing_order_details,
                    "missing_order_classification": missing_order_classification,
                },
                indent=2,
                default=str,
            )
        )
        print(f"\nFull report (including every id list and per-order detail) written to: {output_json}")

    limitations = []
    if all_incomplete:
        limitations.append(
            f"Shopify status:any scan hit the {MAX_PAGES}-page cap -- totals are a LOWER BOUND, not final."
        )
    if not single_pass and default_filter_incomplete:
        limitations.append(f"Shopify query_filter=None scan hit the {MAX_PAGES}-page cap.")
    limitations.append(
        "A 'missing' order is one Shopify returned that has no matching (source_system='shopify', "
        "external_id) row in the OMS orders table at all -- this does not detect an order that "
        "synced but was later deleted from the OMS, nor field-level mismatches beyond the "
        "updatedAt-staleness heuristic above."
    )
    limitations.append(
        "'Stale in OMS' uses external_updated_at, which only advances when a sync actually wrote "
        "that field -- an order created via a code path that doesn't set it would show as stale "
        "even if otherwise correct."
    )
    if not watermark.get("interpretable"):
        limitations.append(
            f"Shopify orders watermark/backlog_complete state could not be interpreted: "
            f"{watermark.get('reason')}"
        )
    limitations.append(
        "The scope check confirms read_orders + read_all_orders are granted, but the "
        "currentAppInstallation query it relies on has not itself been run against a real "
        "store in this codebase -- an unexpected schema shape fails the check closed "
        "(audit refuses to run) rather than passing silently."
    )
    limitations.append(
        "'nov27_recovery_target_ids' (the 141-equivalent) is recomputed fresh, right now, by "
        "calling the recovery script's own selection function -- it reflects the CURRENT state "
        "of sync_errors, so it can legitimately differ from a count quoted from an earlier run "
        "if anything in sync_errors changed (e.g. rows marked resolved) between runs."
    )
    limitations.append(
        "Missing-order classification (confirmed_safe/needs_review/excluded) is a heuristic, not "
        "a guarantee. Shopify's 'test' order flag is never fetched by this integration's "
        "ORDERS_QUERY at all, so a test order cannot be detected and will NOT be excluded for "
        "that reason -- it will land in confirmed_safe or needs_review based on its other fields."
    )
    print("\nLimitations:")
    for item in limitations:
        print(f"  - {item}")

    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--single-pass",
        action="store_true",
        help="Skip the query_filter=None comparison pass; only crawl with status:any.",
    )
    parser.add_argument(
        "--output-json",
        type=Path,
        default=None,
        help="Optional path to also write the full report (including every missing id) as JSON.",
    )
    parser.add_argument(
        "--check-scopes-only",
        action="store_true",
        help=(
            "Run only the Shopify access-scope verification and exit -- no order page is "
            "fetched and no database session is opened, regardless of whether the check "
            "passes or fails."
        ),
    )
    args = parser.parse_args()
    exit_code = asyncio.run(
        run_with_cleanup(
            _run(
                single_pass=args.single_pass,
                output_json=args.output_json,
                check_scopes_only=args.check_scopes_only,
            )
        )
    )
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
