"""Set every IMS stock balance to zero, as recorded adjustments.

    python scripts/zero_ims_stock.py                      # preview only, writes nothing
    python scripts/zero_ims_stock.py --apply --confirm-host <database host>

Each non-zero balance (every IMS warehouse and item, including listings hidden
from the screens) gets one "count_correction / out" adjustment through the
normal IMS service, so the append-only ledger keeps the full history. Nothing is
deleted. Running it again does nothing once all balances are zero. No customer
data is read or printed.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import settings  # noqa: E402
from app.db.session import AsyncSessionLocal  # noqa: E402
from app.models.ims import ImsBalance, ImsItem  # noqa: E402
from app.models.inventory_architecture import Warehouse  # noqa: E402
from app.services.ims_service import IMSService  # noqa: E402
from sqlalchemy import select  # noqa: E402
from sqlalchemy.engine.url import make_url  # noqa: E402

REASON = "Stock reset to zero before physical count"


async def zero_stock(session, *, apply: bool) -> list[tuple[str, str, int]]:
    """(warehouse code, item name, units) for every non-zero balance."""
    found = (
        await session.execute(
            select(
                Warehouse.id,
                Warehouse.code,
                ImsItem.id,
                ImsItem.name,
                ImsItem.sku,
                ImsBalance.quantity,
            )
            .join(ImsBalance, ImsBalance.warehouse_id == Warehouse.id)
            .join(ImsItem, ImsItem.id == ImsBalance.item_id)
            .where(Warehouse.is_ims.is_(True), ImsBalance.quantity > 0)
            .order_by(Warehouse.code, ImsItem.name)
        )
    ).all()
    if apply:
        service = IMSService(session, None)
        for warehouse_id, _, item_id, _, _, quantity in found:
            await service.adjust(
                {
                    "idempotency_key": f"zero-{uuid.uuid4().hex}",
                    "warehouse_id": warehouse_id,
                    "item_id": item_id,
                    "adjustment_type": "count_correction",
                    "direction": "out",
                    "quantity": int(quantity),
                    "reason": REASON,
                }
            )
    return [(code, f"{name} [{sku or 'no SKU'}]", int(q)) for _, code, _, name, sku, q in found]


async def main(apply: bool, confirm_host: str | None) -> int:
    url = make_url(str(settings.DATABASE_URL))
    host = url.host or "sqlite"
    local = host in ("127.0.0.1", "localhost", "sqlite")
    print(f"database: {'local' if local else 'HOSTED'} / {url.database}")
    if apply and confirm_host != host:
        print("Refused: --apply needs --confirm-host with this database's host name.")
        return 2
    async with AsyncSessionLocal() as session:
        rows = await zero_stock(session, apply=apply)
    for code, name, quantity in rows:
        print(f"  {code}  {quantity:>8}  {name}")
    total = sum(q for *_, q in rows)
    print(f"{'Removed' if apply else 'Would remove'}: {total} units in {len(rows)} balances")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--confirm-host")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(main(args.apply, args.confirm_host)))
