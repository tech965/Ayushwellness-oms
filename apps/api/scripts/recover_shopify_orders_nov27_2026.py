"""One-time, exact-order-ID recovery for Shopify orders that failed to
sync because `order_inventory_reservations` was missing in production
(see commit d07b1bf's fix, and the read-only investigation that
preceded it).

SCOPE -- the recovery target is derived from the historical failure
records themselves, not from a date window:

- The set of Shopify order ids to recover is the DISTINCT
  `sync_errors.external_id` values for rows where `entity_type ==
  "orders"`, the owning `sync_jobs.integration_id` is the Shopify
  integration, and `error_message` contains the literal string
  "order_inventory_reservations" -- the exact signature a bare
  (pre-fix) `DBAPIError` for this missing table leaves in its
  stringified SQL/driver message when it falls into `SyncService`'s
  generic `except Exception` handler and gets recorded with
  `error_type="validation_error"` (see `sync_service.py`'s per-record
  loop). This identifies the real failures directly, rather than
  assuming every order *created* on 2026-11-27 is one of them.
- A record's reference timestamp -- its owning `SyncJob.started_at`
  (falling back to the `SyncError` row's own `created_at` only if a
  job somehow has no `started_at`) -- must additionally fall inside
  the known incident window below. This is deliberately NOT the
  order's own `created_at`: an order can be created outside the
  window a broken sync job happened to run in (e.g. an older backlog
  order picked up during that run), and a `SyncError` row timestamp is
  when the failure was recorded, not when the order was placed. Per
  the approved plan, order `created_at` is never used as a selection
  criterion anywhere in this file.
    window start (inclusive): 2026-11-26T18:30:00Z
    window end   (exclusive): 2026-11-27T18:30:00Z

SAFE BY DESIGN:
- Selection is a plain, read-only `SELECT` joining `sync_errors` to
  `sync_jobs` -- no row in either table, nor in `integrations`
  (cursors/`backlog_complete`/configuration), is ever written to by
  this script.
- Shopify is queried for those EXACT order ids only, via the GraphQL
  Admin API's own `id:<n> OR id:<n> ...` search syntax passed through
  the existing `orders(query:)` argument -- the same mechanism
  `build_orders_search` uses for date-bounded search, just with an
  id-based filter instead. No date range or "all orders" page is ever
  requested. Every node Shopify returns is still independently
  re-checked against the target id set (`_fetch_exact_orders`) before
  being treated as eligible -- Shopify's own filter is used, but never
  solely relied on, matching this script's pre-existing pattern.
- Reuses the adapter's existing pagination/retry/backoff
  (`ShopifyAdapter._fetch_page` -> `ShopifyClient.execute`) -- no new
  HTTP or retry logic is introduced here.
- Execution is scoped to exactly the orders classified as missing from
  the OMS (`_classify_existing`'s `missing_in_oms` list) -- an order
  that already exists is never passed to the upsert handler at all, so
  it is never re-fetched for write, never recommitted, and its
  Shopify-owned fields are never overwritten by this script. This is
  narrower than a normal sync (which always re-upserts both new and
  existing records); it is intentional here because this script's only
  job is filling the specific gap, not a general resync.
- For the orders that ARE missing, reuses the exact production upsert
  path (`app.integrations.entity_sync.ENTITY_UPSERT_HANDLERS["orders"]`
  -> `OrderService.upsert_synced_order`), so duplicate-safety and
  transaction handling is identical to a normal sync -- keyed by
  (source_system, external_id).
- Fetches and upserts ONLY entity_type="orders" -- no customers,
  products, Cashfree, or Shiprocket calls anywhere in this file.
- Never modifies `Integration.configuration` (`sync_cursors` /
  `backlog_complete`) or `SyncError`/`SyncJob` rows (not even to mark
  them resolved), and never imports `SyncService` or any Celery task --
  this script is a standalone path that does not use the normal sync
  bookkeeping at all.
- Defaults to dry-run: reports selected / fetched-from-Shopify /
  missing-from-Shopify / already-existing-in-OMS / missing-in-OMS
  counts and exits -- no writes. Writing requires BOTH `--execute` on
  the command line AND the `CONFIRM_SHOPIFY_RECOVERY=yes` environment
  variable -- a single flag is never enough on its own to write to
  production.
- Idempotent and resumable: safe to run again at any time (e.g. after
  an interruption) -- an already-recovered order is updated in place,
  never duplicated, via the same external-ID upsert every normal sync
  uses; `OrderService.upsert_synced_order` additionally skips a no-op
  update when nothing actually changed.
- Logs aggregate counts and Shopify order ids/numbers only -- never
  customer PII, addresses, payment details, or the raw order payload.

Usage (from apps/api):
    .venv\\Scripts\\python.exe scripts\\recover_shopify_orders_nov27_2026.py
        # dry-run (default) -- reports counts only, no writes

    .venv\\Scripts\\python.exe scripts\\recover_shopify_orders_nov27_2026.py --execute
        # also requires: $env:CONFIRM_SHOPIFY_RECOVERY = "yes"
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# Run as `python scripts/recover_shopify_orders_nov27_2026.py`, this
# script's own directory (`apps/api/scripts`) is all Python puts on
# `sys.path` -- insert the repo root (`apps/api`) before importing
# `app`, matching every other script in this directory
# (see `reset_shopify_orders_backlog.py`).
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.core.logging import get_logger  # noqa: E402
from app.db.session import AsyncSessionLocal, run_with_cleanup  # noqa: E402
from app.integrations.entity_sync import ENTITY_UPSERT_HANDLERS  # noqa: E402
from app.integrations.shopify.adapter import ShopifyAdapter  # noqa: E402
from app.integrations.shopify.config import ShopifyConfig  # noqa: E402
from app.models.integration import IntegrationCode, SyncError, SyncJob  # noqa: E402
from app.repositories.integration import IntegrationRepository  # noqa: E402
from app.repositories.order import OrderRepository  # noqa: E402
from app.services.shopify_recovery_service import (  # noqa: E402
    process_orders as _process_orders,
)
from sqlalchemy import select  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession  # noqa: E402

logger = get_logger(__name__)

# --- Incident window (hardcoded; never widened automatically) ------------
# Bounds the SELECTION query (job started_at / error created_at), NOT the
# Shopify fetch and NOT order created_at. See module docstring.
WINDOW_START = datetime(2026, 11, 26, 18, 30, 0, tzinfo=UTC)  # inclusive
WINDOW_END = datetime(2026, 11, 27, 18, 30, 0, tzinfo=UTC)  # exclusive

# The literal substring a pre-fix `DBAPIError` for this missing table
# leaves in its stringified SQL/driver message (confirmed against the
# table's own `__tablename__` in `app.models.order_reservation`).
ERROR_SIGNATURE = "order_inventory_reservations"

MAX_PAGES = 50  # safety valve -- an exact-id search is at most a few pages
PAGE_SIZE = 50
IDS_PER_SHOPIFY_QUERY = 25  # keeps each generated search string well short of Shopify's limit

CONFIRM_ENV_VAR = "CONFIRM_SHOPIFY_RECOVERY"


def _in_window(moment: datetime | None) -> bool:
    """Inclusive start, exclusive end."""
    if moment is None:
        return False
    return WINDOW_START <= moment < WINDOW_END


async def _select_failed_order_external_ids(session: AsyncSession) -> list[str]:
    """Distinct Shopify order external_ids from historical `SyncError`
    rows that match the missing-reservations-table signature, scoped to
    the Shopify integration and bounded to the incident window via the
    owning job's `started_at` (falling back to the error's own
    `created_at`). Read-only -- no row is written or marked resolved.
    """
    integration = await IntegrationRepository(session).get_by_code(IntegrationCode.SHOPIFY)
    if integration is None:
        return []

    stmt = (
        select(SyncError.external_id, SyncJob.started_at, SyncError.created_at)
        .join(SyncJob, SyncError.sync_job_id == SyncJob.id)
        .where(
            SyncJob.integration_id == integration.id,
            SyncError.entity_type == "orders",
            SyncError.external_id.is_not(None),
            SyncError.error_message.ilike(f"%{ERROR_SIGNATURE}%"),
        )
    )
    result = await session.execute(stmt)

    external_ids: set[str] = set()
    for external_id, job_started_at, error_created_at in result.all():
        reference_time = job_started_at or error_created_at
        if not _in_window(reference_time):
            continue
        external_ids.add(external_id)
    return sorted(external_ids)


def _chunk(items: list[str], size: int) -> list[list[str]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def _build_exact_id_filter(external_ids: list[str]) -> str:
    """Shopify search-syntax filter matching exactly these order ids --
    never a date range. Only digit-string ids are embedded (external_ids
    here are our own DB's `sync_errors.external_id` values, but each is
    still validated before being placed in a search string).
    """
    numeric_ids = [eid for eid in external_ids if eid.isdigit()]
    return " OR ".join(f"id:{eid}" for eid in numeric_ids)


async def _fetch_exact_orders(
    adapter: ShopifyAdapter, target_external_ids: list[str]
) -> tuple[list[dict[str, Any]], list[str]]:
    """Fetches only the given exact Shopify order ids (chunked, never a
    date-windowed "all orders" page). Returns (normalized_orders,
    missing_from_shopify_external_ids) -- the latter is every requested
    id Shopify did not return at all (e.g. deleted/unavailable), logged
    and reported, never silently dropped.
    """
    if not target_external_ids:
        return [], []

    target_set = set(target_external_ids)
    fetched: dict[str, dict[str, Any]] = {}

    for id_batch in _chunk(target_external_ids, IDS_PER_SHOPIFY_QUERY):
        query_filter = _build_exact_id_filter(id_batch)
        cursor: str | None = None
        for _ in range(MAX_PAGES):
            page = await adapter._fetch_page(  # noqa: SLF001 - same pattern as app.integrations.shopify.live
                "orders", cursor=cursor, limit=PAGE_SIZE, query_filter=query_filter
            )
            for raw in page.nodes:
                normalized = adapter.normalize("orders", raw)
                external_id = normalized.get("external_id")
                # Defense-in-depth: only keep it if it's actually one of
                # our targets, regardless of what Shopify's search matched.
                if external_id in target_set:
                    fetched[external_id] = normalized
            if not page.has_more or page.next_cursor is None:
                break
            cursor = page.next_cursor
        else:
            logger.warning("shopify_recovery_page_cap_reached", max_pages=MAX_PAGES)

    missing_from_shopify = sorted(target_set - fetched.keys())
    return list(fetched.values()), missing_from_shopify


async def _classify_existing(
    session: AsyncSession, orders: list[dict[str, Any]]
) -> tuple[list[str], list[str]]:
    """Returns (already_existing_external_ids, missing_external_ids) --
    read-only, no writes."""
    existing: list[str] = []
    missing: list[str] = []
    repo = OrderRepository(session)
    for normalized in orders:
        external_id = normalized["external_id"]
        found = await repo.get_by_source_external_id(
            source_system="shopify", external_id=external_id
        )
        (existing if found is not None else missing).append(external_id)
    return existing, missing


async def _run(*, execute: bool) -> int:
    config = ShopifyConfig.from_settings()
    if config is None:
        print(
            "Shopify is not configured (SHOPIFY_STORE_DOMAIN and either "
            "SHOPIFY_CLIENT_ID/SHOPIFY_CLIENT_SECRET or SHOPIFY_ACCESS_TOKEN "
            "must be set)."
        )
        return 2

    print(f"Incident window (UTC, for selecting failure records): "
          f"[{WINDOW_START.isoformat()}, {WINDOW_END.isoformat()})")
    print(f"Error signature: '{ERROR_SIGNATURE}'. Entity type: orders only.\n")

    async with AsyncSessionLocal() as session:
        target_external_ids = await _select_failed_order_external_ids(session)
        print(f"Historical failed orders selected from sync_errors: {len(target_external_ids)}")
        if not target_external_ids:
            print("Nothing to recover.")
            return 0

        adapter = ShopifyAdapter()
        try:
            fetched_orders, missing_from_shopify = await _fetch_exact_orders(
                adapter, target_external_ids
            )
        finally:
            await adapter.aclose()

        print(f"Fetched from Shopify by exact id:              {len(fetched_orders)}")
        print(f"Missing from Shopify (not returned at all):     {len(missing_from_shopify)}")
        if missing_from_shopify:
            print(f"  external_ids not found on Shopify: {missing_from_shopify}")

        existing, missing_in_oms = await _classify_existing(session, fetched_orders)
        print(f"Already existing in the OMS:                    {len(existing)}")
        print(f"Missing in the OMS (not yet recovered):          {len(missing_in_oms)}")

        if not execute:
            print("\nDRY RUN: no writes performed. Re-run with --execute to recover.")
            return 0

        if os.environ.get(CONFIRM_ENV_VAR) != "yes":
            print(
                f"\nRefusing to write: --execute was passed but the "
                f"{CONFIRM_ENV_VAR} environment variable is not set to 'yes'. "
                "No changes were made."
            )
            return 3

        # Execution is scoped to exactly the orders `_classify_existing` just
        # reported as missing -- an order already present in the OMS is never
        # re-upserted (never re-handled, never recommitted) by this script.
        # `missing_in_oms` is a list of external_ids; look the matching
        # normalized order back up rather than re-deriving it.
        missing_in_oms_set = set(missing_in_oms)
        orders_to_process = [
            normalized
            for normalized in fetched_orders
            if normalized["external_id"] in missing_in_oms_set
        ]

        print(
            f"\nEXECUTING recovery -- writing {len(orders_to_process)} missing order(s) now "
            f"({len(existing)} already-existing order(s) will be left untouched)."
        )
        result = await _process_orders(session, orders_to_process)

        print(f"\nCreated: {result['created']}")
        print(f"Updated: {result['updated']}")
        print(f"Failed:  {result['failed']}")
        if result["failures"]:
            print("Failures (external_id, error -- no payload/PII):")
            for external_id, message in result["failures"]:
                print(f"  {external_id}: {message}")
        return 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--execute",
        action="store_true",
        help=(
            f"Actually write recovered orders. Also requires the "
            f"{CONFIRM_ENV_VAR}=yes environment variable. Without this flag, "
            "the script only reports counts (dry-run, the default)."
        ),
    )
    args = parser.parse_args()
    exit_code = asyncio.run(run_with_cleanup(_run(execute=args.execute)))
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
