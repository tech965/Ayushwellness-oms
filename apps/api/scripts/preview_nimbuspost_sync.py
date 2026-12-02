"""Preview the NimbusPost shipment import. WRITES NOTHING.

Reads orders and tracking from NimbusPost (GET only), matches them against the
database this service is connected to, and prints what a sync would do. Run it
where the API/worker settings are (for production: a Render Shell).

    python scripts/preview_nimbuspost_sync.py --pages 1
    python scripts/preview_nimbuspost_sync.py --all-history --pages 3

No credential or customer detail is printed. Uses the same rate limit as the
sync (about 55 requests a minute), so avoid running both at once.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import settings  # noqa: E402
from app.core.exceptions import IntegrationError  # noqa: E402
from app.db.session import AsyncSessionLocal, run_with_cleanup  # noqa: E402
from app.integrations.nimbuspost.adapter import NimbusPostAdapter  # noqa: E402
from app.integrations.nimbuspost.sync import NimbusPostShipmentSync, list_params  # noqa: E402


async def preview(*, full: bool, pages: int) -> int:
    if settings.SHOPIFY_LIVE_MODE:
        print("REFUSED: SHOPIFY_LIVE_MODE is on; shipments are not stored in live mode.")
        return 2
    adapter = NimbusPostAdapter()
    try:
        async with AsyncSessionLocal() as session:
            sync = NimbusPostShipmentSync(session, adapter.client(), dry_run=True)
            try:
                result = await sync.run(
                    list_params(full=full), max_pages=pages, time_budget_seconds=3600
                )
            finally:
                await session.rollback()
    except IntegrationError as exc:
        print(f"FAILED: {exc.message} ({exc.details.get('error_type')})")
        return 1
    finally:
        await adapter.aclose()
    print("PREVIEW ONLY - nothing was written.")
    print(
        json.dumps(
            {**result.stats.as_dict(), "more_pages": result.resume is not None}, indent=2
        )
    )
    print("'inserted', 'updated' and 'events_added' are what a sync WOULD write.")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--pages", type=int, default=1, help="Order pages to read (100 each).")
    parser.add_argument(
        "--all-history", action="store_true", help="All orders, not only the recent window."
    )
    args = parser.parse_args()
    sys.exit(
        asyncio.run(
            run_with_cleanup(preview(full=args.all_history, pages=max(args.pages, 1)))
        )
    )


if __name__ == "__main__":
    main()
