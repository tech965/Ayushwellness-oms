"""One-command Shopify historical reconciliation + recovery.

Finds every Shopify order missing from the OMS across the COMPLETE
available store history (not a date window) and recovers only the
ones a heuristic classification can call safe, through the exact same
production order-upsert path every normal sync already uses.

This file does not duplicate the diagnostic/classification logic that
already exists and is already tested -- it loads and calls the real
functions from the two scripts this was built on top of:
  - `shopify_oms_reconciliation_audit.py` for the fail-closed scope
    check, the full-history crawl, the OMS comparison, and the
    confirmed_safe/needs_review/excluded triage.
  - `recover_shopify_orders_nov27_2026.py` for the exact per-record
    upsert-and-isolate-failures loop (`_process_orders`).
Neither of those two files is modified by this one.

REQUIREMENTS THIS SCRIPT SATISFIES (see the review that approved it):
1. Uses only SHOPIFY_STORE_DOMAIN + SHOPIFY_ACCESS_TOKEN (or the
   existing SHOPIFY_CLIENT_ID/SHOPIFY_CLIENT_SECRET path, unchanged)
   and DATABASE_URL -- via the same `ShopifyConfig.from_settings()` /
   `AsyncSessionLocal` every other script here already uses. No new
   credential type is introduced.
2-3. Fail-closed scope verification (`read_orders` + `read_all_orders`)
   runs before a single order page is fetched -- see
   `shopify_oms_reconciliation_audit._verify_shopify_scopes`. Shopify
   silently caps `orders` results to 60 days without `read_all_orders`
   and never errors on it, so this is the only way to know "full
   history" actually means full history; if the check fails, this
   script stops immediately (exit code 4) with no order page and no
   database query made.
4. Reports (console + optional --output-json): total Shopify orders
   scanned, total OMS Shopify orders, every missing-from-OMS id
   (grouped by month), OMS-only ids, duplicate order_number
   candidates, and per-order sync_error history/failure reasons.
5. Recovery writes go through `ENTITY_UPSERT_HANDLERS["orders"]` ->
   `OrderService.upsert_synced_order` -- the identical path a normal
   Shopify sync uses. No separate/raw INSERT is implemented here.
6. Safety:
   - Only ids in `missing_ids` (not in the OMS at all, verified right
     before every write -- see the re-check in `_run`) are ever
     passed to the upsert handler -- an order already in the OMS is
     never re-fetched for write, so it can never be overwritten by
     this script.
   - Duplicate-safety is the same (source_system, external_id) upsert
     keying every sync already relies on.
   - Payment/COD-vs-prepaid, fulfillment, cancellation, customer, and
     line-item handling are entirely `ShopifyOrderNormalizer`'s and
     `OrderService.upsert_synced_order`'s existing, already-tested
     logic -- unchanged and unbypassed here.
   - Inventory reservations go through the existing
     `LegacyOrderReservationService.reserve()` call inside
     `upsert_synced_order`, including the `DBAPIError` ->
     `IntegrationError` reclassification fix from commit d07b1bf.
   - Idempotent: re-running after an interruption only re-targets
     whatever is still actually missing (re-derived fresh each run,
     never an id list from the last run); `upsert_synced_order` also
     no-ops an update when nothing changed.
   - A failed record is caught, rolled back, and logged with
     `type(exc).__name__: message` -- it never blocks the rest of the
     batch (`recover_shopify_orders_nov27_2026._process_orders`).
7. `--execute` plus the environment variable
   `CONFIRM_SHOPIFY_HISTORICAL_RECOVERY=yes` (BOTH required) triggers
   writes; omitting `--execute` (or passing the purely-documentary
   `--dry-run`) performs the complete comparison/classification and
   prints the recovery plan with zero writes.
8. See `tests/test_shopify_historical_reconciliation_recovery.py`.
9. After `--execute`, every attempted id is re-queried against the OMS
   and reported as "recovered" or "still_missing" -- never assumed.

Only recovers orders the heuristic classifies `confirmed_safe` (not
cancelled, not failed-payment, and either no sync_error history or
only the already-fixed `order_inventory_reservations` bug signature).
`needs_review` and `excluded` orders are reported but never written --
see `shopify_oms_reconciliation_audit._classify_missing_orders` for
exactly why, including its "cannot detect a Shopify test order"
limitation (that flag is never fetched by `ENTITY_QUERIES["orders"]`).

Usage (from apps/api):
    .venv\\Scripts\\python.exe scripts\\shopify_historical_reconciliation_recovery.py
        # dry-run (default) -- full comparison + recovery plan, zero writes

    .venv\\Scripts\\python.exe scripts\\shopify_historical_reconciliation_recovery.py --execute
        # also requires: $env:CONFIRM_SHOPIFY_HISTORICAL_RECOVERY = "yes"
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.core.logging import get_logger  # noqa: E402
from app.db.session import AsyncSessionLocal, run_with_cleanup  # noqa: E402
from app.integrations.shopify.adapter import ShopifyAdapter  # noqa: E402
from app.integrations.shopify.config import ShopifyConfig  # noqa: E402
from app.services.shopify_recovery_service import REQUIRED_SCOPES  # noqa: E402
from app.services.shopify_recovery_service import (  # noqa: E402
    ShopifyScopeError,
)
from app.services.shopify_recovery_service import (  # noqa: E402
    classify_against_oms as _classify_against_oms,
)
from app.services.shopify_recovery_service import (  # noqa: E402
    detect_duplicate_order_number_candidates as _detect_duplicate_order_number_candidates,
)
from app.services.shopify_recovery_service import (  # noqa: E402
    run_discovery_scan as _run_discovery_scan,
)
from app.services.shopify_recovery_service import (  # noqa: E402
    run_recovery_execution as _run_recovery_execution,
)

logger = get_logger(__name__)

CONFIRM_ENV_VAR = "CONFIRM_SHOPIFY_HISTORICAL_RECOVERY"


async def _run(*, execute: bool, output_json: Path | None) -> int:
    config = ShopifyConfig.from_settings()
    if config is None:
        print(
            "Shopify is not configured (SHOPIFY_STORE_DOMAIN and either "
            "SHOPIFY_ACCESS_TOKEN or SHOPIFY_CLIENT_ID/SHOPIFY_CLIENT_SECRET "
            "must be set)."
        )
        return 2

    adapter = ShopifyAdapter()
    try:
        print(
            f"Verifying Shopify access token scopes ({', '.join(REQUIRED_SCOPES)}) "
            "before any crawl..."
        )
        try:
            discovery = await _run_discovery_scan(adapter, query_filter="status:any")
        except ShopifyScopeError as exc:
            print(f"\nPERMISSION CHECK FAILED: {exc.message}")
            print(
                "Refusing to start the historical crawl/recovery: full-history coverage "
                "cannot be guaranteed without read_all_orders (without it, Shopify silently "
                "caps `orders` results to the last 60 days). No Shopify order page and no "
                "database query have been made."
            )
            return 4
        print(
            f"Scope check passed. Granted: {sorted(discovery.granted_scopes & set(REQUIRED_SCOPES))}"
        )
        print(
            "Crawling the COMPLETE Shopify order history "
            "(query_filter='status:any' -- every order_status value)..."
        )
    finally:
        await adapter.aclose()

    async with AsyncSessionLocal() as session:
        scan = await _classify_against_oms(session, discovery)
        recovery_candidate_ids = scan.confirmed_safe_ids

        print("\n" + "=" * 70)
        print("HISTORICAL RECONCILIATION RESULT")
        print("=" * 70)
        print(f"Shopify total orders scanned:        {scan.shopify_total_orders_scanned}")
        print(f"Shopify scan incomplete:             {scan.scan_incomplete}")
        print(f"OMS total Shopify orders:            {scan.oms_total_shopify_orders}")
        print(f"Missing from OMS:                    {len(scan.missing_ids)}")
        print(f"OMS-only (not returned by Shopify):  {len(scan.oms_only_ids)}")
        print(f"Duplicate order_number candidates:   {len(scan.duplicate_order_number_candidates)}")
        print(f"Missing by month: {scan.missing_by_month}")
        print(
            f"Classification: confirmed_safe={len(scan.classification['confirmed_safe'])}, "
            f"needs_review={len(scan.classification['needs_review'])}, "
            f"excluded={len(scan.classification['excluded'])}"
        )

        verification: dict[str, list[str]] = {"recovered": [], "still_missing": []}
        already_present_now: list[str] = []
        process_result: dict[str, Any] | None = None

        if not execute:
            print(
                f"\nDRY RUN: would attempt recovery for {len(recovery_candidate_ids)} "
                f"confirmed-safe order(s). {len(scan.classification['needs_review'])} need manual "
                f"review and will NOT be auto-recovered; {len(scan.classification['excluded'])} "
                "are excluded (cancelled/failed-payment)."
            )
            print(
                f"No writes performed. Re-run with --execute (and "
                f"{CONFIRM_ENV_VAR}=yes) to recover."
            )
            exit_code = 0
        elif os.environ.get(CONFIRM_ENV_VAR) != "yes":
            print(
                f"\nRefusing to write: --execute was passed but the {CONFIRM_ENV_VAR} "
                "environment variable is not set to 'yes'. No changes were made."
            )
            exit_code = 3
        else:
            print(
                f"\nEXECUTING recovery -- considering {len(recovery_candidate_ids)} "
                "confirmed-safe order(s) (defensive re-check immediately before writing)."
            )
            recovery = await _run_recovery_execution(
                session,
                recovery_candidate_ids=recovery_candidate_ids,
                all_orders_by_external_id=scan.all_orders_by_external_id,
            )
            already_present_now = recovery.already_present_ids
            process_result = recovery.process_result
            verification = {
                "recovered": recovery.recovered_ids,
                "still_missing": recovery.still_missing_ids,
            }
            if already_present_now:
                print(
                    f"\n{len(already_present_now)} order(s) already appeared in the OMS between "
                    f"the crawl and now -- skipped, never re-upserted: {already_present_now}"
                )
            print(
                f"Created: {process_result['created']}, Updated: {process_result['updated']}, "
                f"Failed: {process_result['failed']}"
            )
            if process_result["failures"]:
                print("Failures (external_id, error -- no payload/PII):")
                for external_id, message in process_result["failures"]:
                    print(f"  {external_id}: {message}")
            print(
                f"\nVerification: {len(verification['recovered'])} confirmed now visible in "
                f"the OMS, {len(verification['still_missing'])} still missing after the attempt."
            )
            exit_code = 0

        if output_json:
            output_json.write_text(
                json.dumps(
                    {
                        "shopify_total_orders_scanned": scan.shopify_total_orders_scanned,
                        "shopify_scan_incomplete": scan.scan_incomplete,
                        "oms_total_shopify_orders": scan.oms_total_shopify_orders,
                        "missing_order_ids": scan.missing_ids,
                        "missing_by_month": scan.missing_by_month,
                        "oms_only_ids": scan.oms_only_ids,
                        "duplicate_order_number_candidates": scan.duplicate_order_number_candidates,
                        "missing_order_details": scan.missing_order_details,
                        "missing_order_classification": scan.classification,
                        "recovery_candidate_ids": recovery_candidate_ids,
                        "executed": execute,
                        "already_present_at_execution_time": already_present_now,
                        "process_result": process_result,
                        "post_execution_verification": verification,
                    },
                    indent=2,
                    default=str,
                )
            )
            print(f"\nFull report written to: {output_json}")

    return exit_code


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Purely documentary -- this is already the default when --execute is omitted.",
    )
    mode.add_argument(
        "--execute",
        action="store_true",
        help=(
            f"Actually write recovered orders. Also requires the {CONFIRM_ENV_VAR}=yes "
            "environment variable. Without this flag, the script only reports the "
            "comparison and recovery plan (dry-run, the default)."
        ),
    )
    parser.add_argument(
        "--output-json",
        type=Path,
        default=None,
        help="Optional path to also write the full report (every id list and per-order detail) as JSON.",
    )
    args = parser.parse_args()
    exit_code = asyncio.run(
        run_with_cleanup(_run(execute=args.execute, output_json=args.output_json))
    )
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
