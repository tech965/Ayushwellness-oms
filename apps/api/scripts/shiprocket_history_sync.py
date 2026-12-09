"""Pull Shiprocket delivery / RTO history into a LOCAL file and reconcile it.

GET requests only (plus the login). Never opens the OMS database. See
`app.integrations.shiprocket.history_archive`.

    python scripts/shiprocket_history_sync.py --from 2026-10 --to 2026-10
    python scripts/shiprocket_history_sync.py --track 500     # scan histories
    python scripts/shiprocket_history_sync.py                 # report only
    OMS_COMPARE_DATABASE_URL=<local url> python scripts/shiprocket_history_sync.py --compare

--compare reads shipments from a LOCAL database only (it refuses any other host)
inside a read-only transaction. It never reads DATABASE_URL, which in `.env`
points at the hosted database.

Prints counts only.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

DEFAULT_STORE = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / (
    "ayush-oms-localdb/shiprocket_history.sqlite3"
)


async def _main(args: argparse.Namespace) -> int:
    from app.integrations.shiprocket import history_archive as archive
    from app.integrations.shiprocket.client import ShiprocketClient
    from app.integrations.shiprocket.config import ShiprocketConfig

    path = Path(args.store).resolve()
    if path.is_relative_to(REPO):
        print("REFUSED: keep the history file outside the repository.")
        return 1
    path.parent.mkdir(parents=True, exist_ok=True)
    store = archive.open_store(str(path))
    try:
        if args.first or args.track:
            config = ShiprocketConfig.from_settings()
            if config is None:
                print("Shiprocket is not configured; nothing was called.")
                return 1
            client = ShiprocketClient(config)
            try:
                if args.first:
                    for month, start, end in archive.months(args.first, args.last or args.first):
                        n, complete = await archive.sync_month(
                            client, store, month, start, end, pause=args.pause
                        )
                        print(f"{month}: {n} orders{'' if complete else '  INCOMPLETE'}")
                if args.track:
                    done, failed = await archive.sync_tracking(
                        client, store, limit=args.track, pause=args.pause
                    )
                    print(f"tracking fetched: {done}  failed: {failed}")
            finally:
                await client.aclose()
        print(json.dumps(archive.report(store), indent=2))
        if args.compare:
            return await _compare(archive, store)
    finally:
        store.close()
    return 0


async def _compare(archive, store) -> int:
    from sqlalchemy import text
    from sqlalchemy.engine import make_url
    from sqlalchemy.ext.asyncio import create_async_engine

    raw = os.environ.get("OMS_COMPARE_DATABASE_URL", "")
    if not raw:
        print("REFUSED: set OMS_COMPARE_DATABASE_URL to a local database.")
        return 1
    url = make_url(raw)
    if url.host not in ("localhost", "127.0.0.1", "::1"):
        print("REFUSED: the comparison reads local databases only.")
        return 1
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            if conn.dialect.name == "postgresql":
                await conn.execute(text("SET TRANSACTION READ ONLY"))
            rows = (
                await conn.execute(
                    text("SELECT awb, current_status, actual_delivery_date FROM shipments "
                         "WHERE awb IS NOT NULL")
                )
            ).all()
    finally:
        await engine.dispose()
    print(f"oms database: {url.database}  shipments with an AWB: {len(rows)}")
    print(json.dumps(archive.compare(store, iter(rows)), indent=2))
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--from", dest="first", help="first month, YYYY-MM")
    parser.add_argument("--to", dest="last", help="last month, YYYY-MM")
    parser.add_argument("--track", type=int, default=0, help="fetch up to N tracking histories")
    parser.add_argument("--compare", action="store_true", help="compare with a local OMS database")
    parser.add_argument("--pause", type=float, default=0.5)
    parser.add_argument("--store", default=str(DEFAULT_STORE))
    logging.disable(logging.CRITICAL)
    import structlog

    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.CRITICAL))
    sys.exit(asyncio.run(_main(parser.parse_args())))
