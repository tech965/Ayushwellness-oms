"""Fetch Shiprocket shipments for the Delivered & RTO Report.

See `app.integrations.shiprocket.report_fetch`. GET requests only; writes only
the two reporting tables. It never changes orders, shipments, tracking events
or stock, and does not use or enable the stock automation.

SAFE BY DESIGN
  * DRY RUN by default: asks Shiprocket only for the page counts, writes nothing.
  * --apply requires --confirm-database <the exact database name it will write>,
    checked against the server's own answer.
  * Paced, resumable; running it again refreshes the same rows.

    python scripts/fetch_shiprocket_report_data.py --from 2026-11-01 --to 2026-11-30
    ... --apply --confirm-database <name>                   # orders
    ... --apply --confirm-database <name> --tracking        # then tracking history

`--from/--to` is the REPORT range. Orders are fetched from `--lookback-days`
before it, because a parcel can be delivered or returned long after ordering.
Running it against PRODUCTION needs a separate, explicit approval.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.db.session import AsyncSessionLocal, run_with_cleanup  # noqa: E402
from app.integrations.bootstrap import register_all_adapters  # noqa: E402
from app.integrations.registry import get_adapter  # noqa: E402
from app.integrations.shiprocket.adapter import ShiprocketAdapter  # noqa: E402
from app.integrations.shiprocket.report_fetch import (  # noqa: E402
    fetch_orders,
    fetch_tracking,
    month_windows,
)
from app.models.integration import IntegrationCode  # noqa: E402
from sqlalchemy import text  # noqa: E402


def _say(message: str) -> None:
    print(message, flush=True)


async def _main(args: argparse.Namespace) -> int:
    date_from, date_to = date.fromisoformat(args.date_from), date.fromisoformat(args.date_to)
    if date_from > date_to:
        _say("REFUSED: --from is after --to.")
        return 1
    created_from = date_from - timedelta(days=args.lookback_days)
    async with AsyncSessionLocal() as session:
        bind = session.get_bind()
        database = (
            (await session.execute(text("select current_database()"))).scalar_one()
            if bind.dialect.name == "postgresql"
            else bind.url.database or bind.dialect.name
        )
    _say(f"database: {database}")
    _say(f"report range {date_from} to {date_to}; orders created {created_from} to {date_to}")
    if args.apply and args.confirm_database != database:
        _say("REFUSED: --confirm-database does not match the connected database.")
        return 1
    register_all_adapters()
    adapter = get_adapter(IntegrationCode.SHIPROCKET)
    if not isinstance(adapter, ShiprocketAdapter) or not adapter._configured:  # noqa: SLF001
        _say("REFUSED: Shiprocket is not configured.")
        return 1
    client = adapter._get_client()  # noqa: SLF001

    async def get(path: str, params: dict[str, Any]) -> Any:
        return await client.request("GET", path, params=params or None)

    if not args.apply:
        for lo, hi in month_windows(created_from, date_to):
            body = await get(
                "/orders", {"from": lo.isoformat(), "to": hi.isoformat(), "per_page": 1}
            )
            meta = (body.get("meta") or {}).get("pagination") or {}
            _say(f"{lo:%Y-%m}: {meta.get('total') or 0} orders")
        _say("DRY RUN: nothing was written. Add --apply to fetch.")
        return 0

    failed = False
    if not args.tracking_only:
        result = await fetch_orders(
            AsyncSessionLocal, get, created_from, date_to,
            pause_seconds=args.pause, progress=_say,
        )
        for window in result.windows:
            _say(str(window))
        _say(
            f"ORDERS pages={result.pages} orders={result.orders_read} "
            f"shipments={result.shipments_saved} "
            f"orders_without_shipment={result.orders_without_shipment} "
            f"complete={result.complete} stopped={result.stopped_reason}"
        )
        failed = not result.complete
    if args.tracking or args.tracking_only:
        tracked = await fetch_tracking(
            AsyncSessionLocal, get, date_from, date_to, limit=args.tracking_limit,
            pause_seconds=args.pause, progress=_say,
        )
        _say(
            f"TRACKING targets={tracked.targets} checked={tracked.checked} "
            f"with_event={tracked.with_event} without_event={tracked.without_event} "
            f"failed={tracked.failed} stopped={tracked.stopped_reason}"
        )
        failed = failed or bool(tracked.stopped_reason)
    return 1 if failed else 0


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--from", dest="date_from", required=True)
    parser.add_argument("--to", dest="date_to", required=True)
    parser.add_argument("--lookback-days", type=int, default=90)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--confirm-database", default="")
    parser.add_argument("--tracking", action="store_true", help="also read tracking history")
    parser.add_argument("--tracking-only", action="store_true")
    parser.add_argument("--tracking-limit", type=int, default=None)
    parser.add_argument("--pause", type=float, default=0.5, help="seconds between requests")
    sys.exit(asyncio.run(run_with_cleanup(_main(parser.parse_args()))))


if __name__ == "__main__":
    main()
