"""Import historical Shiprocket tracking: events and missing dates ONLY.

See `app.integrations.shiprocket.history_import`. It never changes stock, RTO
records, statuses or order data, and running it again adds nothing new.

SAFE BY DESIGN
  * DRY RUN by default: counts what would be checked and calls nothing.
  * --apply requires --confirm-database <the exact database name it will write>,
    checked against the server's own answer.
  * Refuses while SHOPIFY_LIVE_MODE is on (live mode stores no tracking).
  * Small batches (--limit, default 100), paced, resumable with --after.

    python scripts/import_shiprocket_tracking_history.py                 # dry run
    python scripts/import_shiprocket_tracking_history.py --apply \\
        --confirm-database <name> --limit 100 [--after <last shipment id>]

Running it against PRODUCTION needs a separate, explicit approval.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.core.config import settings  # noqa: E402
from app.db.session import AsyncSessionLocal, run_with_cleanup  # noqa: E402
from app.integrations.bootstrap import register_all_adapters  # noqa: E402
from app.integrations.registry import get_adapter  # noqa: E402
from app.integrations.shiprocket.adapter import ShiprocketAdapter  # noqa: E402
from app.integrations.shiprocket.history_import import candidates, run_import  # noqa: E402
from app.models.integration import IntegrationCode  # noqa: E402
from sqlalchemy import text  # noqa: E402


async def _main(args: argparse.Namespace) -> int:
    if settings.SHOPIFY_LIVE_MODE:
        print("REFUSED: SHOPIFY_LIVE_MODE is on; live mode stores no tracking.")
        return 1
    after = uuid.UUID(args.after) if args.after else None
    async with AsyncSessionLocal() as session:
        bind = session.get_bind()
        database = (
            (await session.execute(text("select current_database()"))).scalar_one()
            if bind.dialect.name == "postgresql"
            else bind.url.database or bind.dialect.name
        )
        targets = await candidates(session, after=after, limit=args.limit)
    print(f"database: {database}")
    print(f"shipments in this batch: {len(targets)}")
    if not args.apply:
        print("DRY RUN: nothing was fetched or written. Add --apply to import.")
        return 0
    if args.confirm_database != database:
        print("REFUSED: --confirm-database does not match the connected database.")
        return 1
    register_all_adapters()
    adapter = get_adapter(IntegrationCode.SHIPROCKET)
    if not isinstance(adapter, ShiprocketAdapter):
        print("REFUSED: Shiprocket is not configured.")
        return 1
    result = await run_import(
        AsyncSessionLocal,
        adapter,
        after=after,
        limit=args.limit,
        pause_seconds=args.pause,
        time_budget_seconds=args.time_budget,
    )
    print(
        f"checked: {result.shipments_checked}  events added: {result.events_added}  "
        f"dates filled: {result.dates_filled}  failed: {len(result.failed)}"
    )
    if result.stopped_reason:
        print(f"stopped early: {result.stopped_reason}")
    if result.last_shipment_id:
        print(f"resume with: --after {result.last_shipment_id}")
    return 1 if result.stopped_reason and "error" in result.stopped_reason else 0


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--confirm-database", default="")
    parser.add_argument("--after", default="")
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--pause", type=float, default=0.5)
    parser.add_argument("--time-budget", type=float, default=420)
    args = parser.parse_args()
    if not 1 <= args.limit <= 500:
        parser.error("--limit must be between 1 and 500")
    raise SystemExit(asyncio.run(run_with_cleanup(_main(args))))


if __name__ == "__main__":
    main()
