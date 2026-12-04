"""Preview the Delhivery tracking poll. WRITES NOTHING to the database.

Calls Delhivery's tracking API (GET only) for the shipments the scheduled poll
would pick next, and prints what it would do: how many scans are new, and which
status/type pairs are not in the status table (so they move no state). Run it
where the API/worker settings are, on staging first.

    python scripts/preview_delhivery_tracking.py --batches 1

Use it to confirm the status table and timestamp handling against real Delhivery
responses before enabling DELHIVERY_SYNC_ENABLED. It makes real read-only calls
with the configured token. No token, AWB or customer detail is printed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import settings  # noqa: E402
from app.db.session import AsyncSessionLocal, run_with_cleanup  # noqa: E402
from app.integrations.delhivery.client import DelhiveryClient  # noqa: E402
from app.integrations.delhivery.config import DelhiveryConfig  # noqa: E402
from app.integrations.delhivery.errors import DelhiveryApiError  # noqa: E402
from app.integrations.delhivery.sync import poll_tracking  # noqa: E402


async def preview(*, batches: int) -> int:
    if settings.SHOPIFY_LIVE_MODE:
        print("REFUSED: SHOPIFY_LIVE_MODE is on; shipments are not stored in live mode.")
        return 2
    config = DelhiveryConfig.from_settings()
    if config is None:
        print("REFUSED: DELHIVERY_API_TOKEN is not set.")
        return 2
    client = DelhiveryClient(config, min_interval_seconds=0.5)
    try:
        async with AsyncSessionLocal() as session:
            try:
                stats = await poll_tracking(session, client, dry_run=True, max_batches=batches)
            except DelhiveryApiError as exc:
                print(f"FAILED: {exc.error_type}")
                return 1
    finally:
        await client.aclose()
    print(json.dumps(stats.as_dict(), indent=2, default=str))
    print("Nothing was written.")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batches", type=int, default=1, help="batches to fetch (default 1)")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(run_with_cleanup(preview(batches=max(1, args.batches)))))


if __name__ == "__main__":
    main()
