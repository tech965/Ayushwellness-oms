"""Read-only integrity check of one warehouse's stock (default 402).

    python scripts/check_warehouse_stock.py [--warehouse 402]

Prints the database host kind and counts only (no customer data, no secrets).
Runs in a read-only transaction and never writes. Exit code 1 on any finding.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import settings  # noqa: E402
from app.db.session import AsyncSessionLocal  # noqa: E402
from app.services.ims_reconciliation import read_only, reconcile  # noqa: E402
from sqlalchemy.engine.url import make_url  # noqa: E402


async def main(code: str) -> int:
    url = make_url(str(settings.DATABASE_URL))
    local = (url.host or "") in ("127.0.0.1", "localhost")
    print(f"database: {'local' if local else 'HOSTED'} / {url.database} (read-only)")
    async with AsyncSessionLocal() as session, read_only(session):
        result = await reconcile(session, code)
    print(json.dumps(result, indent=2, default=str))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--warehouse", default="402")
    raise SystemExit(asyncio.run(main(parser.parse_args().warehouse)))
