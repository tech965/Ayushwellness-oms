"""Fetch Shopify products and orders for the Delivered / RTO Products report.

See `app.integrations.shopify.report_fetch`. Shopify QUERIES only; writes only
the reporting tables. It never changes Shopify, OMS orders, products or stock.

Delivered Products needs Shopify only: `--updated-since DATE` stores every order
changed on or after DATE, so deliveries from DATE on are complete. Afterwards
`--refresh-updated` fetches what changed since the last complete run.

Without either, orders are chosen from Shiprocket's delivered and returned
parcels (RTO Products): run `fetch_shiprocket_report_data.py` first.

SAFE BY DESIGN
  * DRY RUN by default: counts what would be asked for and calls nothing.
  * --apply requires --confirm-database <the exact database name it will write>.
  * Paced and resumable; --refresh asks again for orders already stored.

    python scripts/fetch_shopify_report_data.py
    python scripts/fetch_shopify_report_data.py --apply --confirm-database <name>
    python scripts/fetch_shopify_report_data.py --updated-since 2026-11-01 \\
        --apply --confirm-database <name>
    python scripts/fetch_shopify_report_data.py --refresh-updated \\
        --apply --confirm-database <name>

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

from app.core.timezone import to_ist  # noqa: E402
from app.db.session import AsyncSessionLocal, run_with_cleanup  # noqa: E402
from app.integrations.shopify.client import ShopifyClient  # noqa: E402
from app.integrations.shopify.config import ShopifyConfig  # noqa: E402
from app.integrations.shopify.report_fetch import (  # noqa: E402
    RUN_UPDATED,
    fetch_orders,
    fetch_products,
    fetch_updated_orders,
    wanted_numbers,
)
from app.models.courier_snapshot import CourierFetchRun  # noqa: E402
from sqlalchemy import func, select, text  # noqa: E402


def _say(message: str) -> None:
    print(message, flush=True)


async def _main(args: argparse.Namespace) -> int:
    async with AsyncSessionLocal() as session:
        bind = session.get_bind()
        database = (
            (await session.execute(text("select current_database()"))).scalar_one()
            if bind.dialect.name == "postgresql"
            else bind.url.database or bind.dialect.name
        )
        since = args.updated_since
        if args.refresh_updated:
            last = await session.scalar(
                select(func.max(CourierFetchRun.started_at)).where(
                    CourierFetchRun.provider == RUN_UPDATED, CourierFetchRun.complete.is_(True)
                )
            )
            if last is None:
                _say("REFUSED: no complete run yet. Use --updated-since DATE first.")
                return 1
            # One day of overlap, so nothing falls between two runs.
            since = to_ist(last).date() - timedelta(days=1)
        numbers = [] if since else await wanted_numbers(session)
    _say(f"database: {database}")
    if since:
        _say(f"every order updated since {since.isoformat()} (IST)")
    else:
        _say(f"order numbers of delivered / returned parcels: {len(numbers)}")
    if not args.apply:
        _say("DRY RUN: nothing was fetched or written. Add --apply to fetch.")
        return 0
    if args.confirm_database != database:
        _say("REFUSED: --confirm-database does not match the connected database.")
        return 1
    config = ShopifyConfig.from_settings()
    if config is None:
        _say("REFUSED: Shopify is not configured.")
        return 1
    client = ShopifyClient(config)

    async def execute(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        return await client.execute(query, variables)

    try:
        products = await fetch_products(AsyncSessionLocal, execute, pause_seconds=args.pause)
        _say(
            f"PRODUCTS pages={products.pages} products={products.products} "
            f"variants={products.variants} truncated={products.truncated} "
            f"complete={products.complete}"
        )
        if since:
            updated = await fetch_updated_orders(
                AsyncSessionLocal, execute, since=since, max_pages=args.max_pages,
                pause_seconds=args.pause, progress=_say,
            )
            _say(
                f"ORDERS since={updated.since} pages={updated.pages} read={updated.orders} "
                f"stored={updated.stored} incomplete={updated.incomplete} "
                f"complete={updated.complete} stopped={updated.stopped_reason}"
            )
            return 0 if updated.complete else 1
        orders = await fetch_orders(
            AsyncSessionLocal, execute, limit=args.limit, refresh=args.refresh,
            pause_seconds=args.pause, progress=_say,
        )
        _say(
            f"ORDERS wanted={orders.wanted} already_stored={orders.already_stored} "
            f"requested={orders.requested} found={orders.found} not_found={orders.not_found} "
            f"truncated={orders.truncated} batches={orders.batches} "
            f"stopped={orders.stopped_reason}"
        )
        return 1 if orders.stopped_reason else 0
    finally:
        await client.aclose()


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--confirm-database", default="")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--refresh", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--updated-since", type=date.fromisoformat, default=None)
    mode.add_argument("--refresh-updated", action="store_true")
    parser.add_argument("--max-pages", type=int, default=None)
    parser.add_argument("--pause", type=float, default=0.3)
    sys.exit(asyncio.run(run_with_cleanup(_main(parser.parse_args()))))


if __name__ == "__main__":
    main()
