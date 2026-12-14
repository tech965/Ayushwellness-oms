"""Add back Warehouse 402 stock for RTO returns of parcels that left BEFORE the
opening stock count.

Those parcels were never deducted (the automation starts at the activation
date) and the opening count never held their goods, so the courier's RTO
Delivered brings real extra stock back. Each parcel is credited once, with the
same SKUs and units its sale would have deducted.

    python scripts/credit_pre_count_returns.py --count-at 2026-12-10T18:00:00+05:30
        PREVIEW ONLY. Runs in a read-only transaction and writes nothing.

    python scripts/credit_pre_count_returns.py --count-at ... --apply --confirm "<N> parcels"
        Writes, one transaction per parcel. Safe to re-run: a parcel already
        credited is reported and skipped. Needs the migration d8a4e2c6f1b9.

Uses the application's own DATABASE_URL: it is the real database when that is
the production URL. Run the preview first and compare it with what was approved.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.core.config import settings  # noqa: E402
from app.models.ims_shipment_stock import STOCK_NOT_ELIGIBLE, ImsShipmentStock  # noqa: E402
from app.models.shipment import Shipment  # noqa: E402
from app.services.ims_shipment_stock_service import ShipmentStockService  # noqa: E402
from sqlalchemy import select, text  # noqa: E402
from sqlalchemy.ext.asyncio import (  # noqa: E402
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)


def parse_count_at(raw: str) -> datetime:
    value = datetime.fromisoformat(raw)
    if value.tzinfo is None:
        raise SystemExit("--count-at needs a time zone, e.g. 2026-12-10T18:00:00+05:30")
    return value.astimezone(UTC)


async def candidates(session: AsyncSession) -> list:
    rows = (
        await session.execute(
            select(ImsShipmentStock.shipment_id, Shipment.awb)
            .join(Shipment, Shipment.id == ImsShipmentStock.shipment_id)
            .where(
                ImsShipmentStock.status == STOCK_NOT_ELIGIBLE,
                ImsShipmentStock.reason_code == "dispatched_before_start",
                ImsShipmentStock.rto_delivered_at.is_not(None),
            )
            .order_by(ImsShipmentStock.rto_delivered_at)
        )
    ).all()
    return [r[0] for r in rows]


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--count-at", required=True)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--confirm", default="", help='exactly "<N> parcels" as the preview printed')
    args = ap.parse_args()
    counted_at = parse_count_at(args.count_at)
    engine = create_async_engine(settings.DATABASE_URL)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    results = []
    async with factory() as session:
        await session.execute(text("SET TRANSACTION READ ONLY"))
        ids = await candidates(session)
        for sid in ids:
            results.append(
                await ShipmentStockService(session).credit_pre_count_return(
                    sid, counted_at, apply=False
                )
            )
        await session.rollback()
    credit = [r for r in results if r["result"] == "would_credit"]
    total: dict[str, int] = {}
    for r in credit:
        for p in r["products"]:
            total[p["sku"]] = total.get(p["sku"], 0) + p["units"]
    print(f"count time {counted_at.isoformat()}  candidates {len(ids)}")
    for r in results:
        products = ", ".join(f"{p['sku']} +{p['units']}" for p in r.get("products", []))
        what = products or r.get("reason")
        print(f"  {r['result']:14} {r.get('awb')}  left {r.get('left_at')}  {what}")
    print(f"WOULD CREDIT {len(credit)} parcels: {total}")
    print("HELD:", {r["awb"]: r["reason"] for r in results if r["result"] == "held"})
    if not args.apply:
        print("Preview only: nothing was written.")
        await engine.dispose()
        return 0
    if args.confirm != f"{len(credit)} parcels":
        print(f'Not applied. Re-run with --confirm "{len(credit)} parcels" to write exactly these.')
        await engine.dispose()
        return 2
    done = 0
    for r in credit:
        async with factory() as session:
            try:
                out = await ShipmentStockService(session).credit_pre_count_return(
                    __import__("uuid").UUID(r["shipment_id"]), counted_at, apply=True
                )
                if out["result"] == "credited":
                    await session.commit()
                    done += 1
                else:
                    await session.rollback()
                shown = out.get("reference_no", out.get("reason"))
                print("  ", out["result"], out.get("awb"), shown)
            except Exception as exc:  # one parcel failing must not stop the rest
                await session.rollback()
                print("   FAILED", r.get("awb"), type(exc).__name__)
    print(f"credited {done} of {len(credit)}")
    await engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
