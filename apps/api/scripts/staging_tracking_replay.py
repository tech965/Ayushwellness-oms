"""Replays SYNTHETIC Shiprocket tracking events into a tracking-only staging OMS.

Every order, AWB and scan is invented here: no customer or production data.

    python scripts/staging_tracking_replay.py prepare          # staging database
    python scripts/staging_tracking_replay.py snapshot --out before.json
    python scripts/staging_tracking_replay.py send --base-url https://<staging-api> \
        --confirm-host <staging-api host> --send               # without --send: dry run
    python scripts/staging_tracking_replay.py snapshot --compare before.json

`prepare` and `snapshot` use DATABASE_URL (the staging database). `send` only
makes HTTP calls and reads the staging SHIPROCKET_WEBHOOK_SECRET from the
environment; the secret is never printed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

PREFIX = "#STG-"
SKU = "STG-SKU-1"
WEBHOOK_PATH = "/api/v1/webhooks/shipment-updates/tracking"
# Never a replay target. Add any other production address here.
PRODUCTION_HOSTS = ("ayushwellness-oms.onrender.com", "ayushwellness-oms.vercel.app")
# order number, quantity ordered, AWB recorded on the order's shipment
ORDERS = (
    (f"{PREFIX}1001", 2, "STG-AWB-1001"),
    (f"{PREFIX}1002", 3, "STG-AWB-1002"),
    (f"{PREFIX}1003", 4, "STG-AWB-1003A"),
)
# What the Activity tab should show afterwards.
EXPECTED = {"courier_events": 11, "unmatched_awbs": 2, "repeats_ignored": 1}

# Tables that must be identical before and after: (name, summed column or None)
STOCK_TABLES = (
    ("ims_ledger", "quantity_delta"),
    ("ims_balances", "quantity"),
    ("ims_shipment_movements", "quantity"),
    ("inventory_movements", "quantity_delta"),
    ("product_variants", "available_quantity"),
    ("order_inventory_reservations", "quantity"),
    ("rtos", None),
)


def sample_events(now: datetime) -> list[tuple[str, dict[str, str]]]:
    """(what it shows, webhook body). Times are India wall clock without a zone,
    the shape the OMS currently assumes for Shiprocket."""

    def at(hours_ago: int) -> str:
        moment = now.astimezone(UTC) - timedelta(hours=hours_ago) + timedelta(minutes=330)
        return moment.strftime("%Y-%m-%d %H:%M:%S")

    def scan(awb: str, status: str, hours_ago: int, **extra: str) -> dict[str, str]:
        return {"awb": awb, "current_status": status, "current_timestamp": at(hours_ago), **extra}

    delivered = "STG-AWB-1001"
    returned = "STG-AWB-1002"
    events = [
        ("delivered parcel", scan(delivered, "PICKUP SCHEDULED", 50)),
        ("delivered parcel", scan(delivered, "PICKED UP", 46)),
        ("delivered parcel", scan(delivered, "IN TRANSIT", 30)),
        ("delivered parcel", scan(delivered, "OUT FOR DELIVERY", 8)),
        ("identical repeat", scan(delivered, "OUT FOR DELIVERY", 8)),
        ("delivered parcel", scan(delivered, "DELIVERED", 4)),
        ("returned parcel", scan(returned, "PICKED UP", 48)),
        ("returned parcel", scan(returned, "OUT FOR DELIVERY", 28)),
        ("returned parcel", scan(returned, "UNDELIVERED", 26)),
        ("returned parcel", scan(returned, "RTO INITIATED", 24)),
        ("returned parcel", scan(returned, "RTO DELIVERED", 2)),
        ("first part of a split order", scan("STG-AWB-1003A", "PICKED UP", 20)),
    ]
    second = {"order_id": f"{PREFIX}1003"}
    events += [
        ("unrecorded second AWB", scan("STG-AWB-1003B", "PICKED UP", 18, **second)),
        ("unrecorded second AWB", scan("STG-AWB-1003B", "OUT FOR DELIVERY", 6, **second)),
        ("unknown AWB", scan("STG-AWB-9999", "IN TRANSIT", 5)),
    ]
    return events


def check_target(base_url: str, confirmed_host: str | None) -> str:
    parts = urlsplit(base_url)
    host = (parts.hostname or "").lower()
    local = host in ("localhost", "127.0.0.1")
    if not host or parts.scheme not in ("https", "http") or (parts.scheme == "http" and not local):
        raise SystemExit("REFUSED: give an https address (http only for localhost).")
    if host in PRODUCTION_HOSTS:
        raise SystemExit("REFUSED: that is a production address.")
    if (confirmed_host or "").lower() != host:
        raise SystemExit(f"REFUSED: repeat the host with --confirm-host {host}")
    return f"{parts.scheme}://{parts.netloc}{WEBHOOK_PATH}"


def check_environment() -> None:
    """`prepare` and `snapshot` run only with tracking-only, non-production settings."""
    from app.core.config import settings

    if settings.ENVIRONMENT == "production":
        raise SystemExit("REFUSED: ENVIRONMENT is production.")
    if settings.OMS_BOX_INVENTORY_AUTOMATION_ENABLED or settings.IMS_SHIPMENT_STOCK_ENABLED:
        raise SystemExit("REFUSED: a stock automation is switched on.")
    if settings.SHOPIFY_LIVE_MODE:
        raise SystemExit("REFUSED: SHOPIFY_LIVE_MODE is on; tracking would not be stored.")


async def prepare(session: Any) -> list[str]:
    """Synthetic orders and parcels. Only into a database that holds no other orders."""
    from app.models.order import Order, OrderItem
    from app.models.product import Product, ProductVariant
    from app.models.shipment import Shipment
    from sqlalchemy import func, select

    foreign = await session.scalar(
        select(func.count()).select_from(Order).where(Order.order_number.not_like(f"{PREFIX}%"))
    )
    if foreign:
        raise SystemExit(f"REFUSED: this database already holds {foreign} other orders.")
    existing = set(
        (
            await session.execute(
                select(Order.order_number).where(Order.order_number.like(f"{PREFIX}%"))
            )
        ).scalars()
    )
    variant = (
        await session.execute(select(ProductVariant).where(ProductVariant.sku == SKU))
    ).scalar_one_or_none()
    if variant is None:
        product = Product(title="STAGING TEST PRODUCT", source_system="manual")
        session.add(product)
        await session.flush()
        variant = ProductVariant(
            product_id=product.id, sku=SKU, available_quantity=100, source_system="manual"
        )
        session.add(variant)
        await session.flush()
    created = []
    for number, quantity, awb in ORDERS:
        if number in existing:
            continue
        order = Order(
            order_number=number,
            order_datetime=datetime.now(UTC) - timedelta(days=3),
            source_system="manual",
        )
        session.add(order)
        await session.flush()
        session.add(
            OrderItem(
                order_id=order.id,
                product_variant_id=variant.id,
                sku=SKU,
                product_name="STAGING TEST PRODUCT",
                quantity=quantity,
                unit_price=Decimal("1"),
                total_amount=Decimal(quantity),
                source_system="manual",
            )
        )
        session.add(
            Shipment(order_id=order.id, awb=awb, source_system="shiprocket", external_id=awb)
        )
        created.append(number)
    await session.commit()
    return created


async def snapshot(session: Any) -> dict[str, list[int]]:
    """Row count and quantity total of every stock-bearing table. Read-only."""
    from sqlalchemy import text

    picture = {}
    for table, column in STOCK_TABLES:
        total = f"coalesce(sum({column}), 0)" if column else "0"
        row = (await session.execute(text(f"select count(*), {total} from {table}"))).one()
        picture[table] = [int(row[0]), int(row[1])]
    return picture


async def send(
    post: Callable[[dict[str, str]], Awaitable[int]], now: datetime | None = None
) -> list[tuple[str, str, str, int]]:
    results = []
    for what, body in sample_events(now or datetime.now(UTC)):
        results.append((what, body["awb"], body["current_status"], await post(body)))
    return results


async def _main(args: argparse.Namespace) -> int:
    if args.command == "send":
        url = check_target(args.base_url, args.confirm_host)
        if not args.send:
            for what, body in sample_events(datetime.now(UTC)):
                print(f"DRY RUN {body['awb']:<14} {body['current_status']:<17} {what}")
            print(
                f"Nothing sent. Add --send to post {len(sample_events(datetime.now(UTC)))} "
                f"events to {url}"
            )
            return 0
        secret = os.environ.get("SHIPROCKET_WEBHOOK_SECRET", "").strip()
        if not secret:
            raise SystemExit("REFUSED: set SHIPROCKET_WEBHOOK_SECRET (the staging value).")
        import httpx

        async with httpx.AsyncClient(timeout=30) as client:
            wrong = await client.post(
                url, json={"awb": "STG-AWB-0000"}, headers={"X-Api-Key": "wrong-token"}
            )
            print(f"wrong token -> HTTP {wrong.status_code} (expected 401)")
            if wrong.status_code != 401:
                return 1

            async def post(body: dict[str, str]) -> int:
                response = await client.post(url, json=body, headers={"X-Api-Key": secret})
                return response.status_code

            results = await send(post)
        for what, awb, status, code in results:
            print(f"{code} {awb:<14} {status:<17} {what}")
        failed = sum(code != 200 for *_, code in results)
        print(f"sent {len(results)}, failed {failed}. Expected on Activity: {EXPECTED}")
        return 1 if failed else 0

    check_environment()
    from app.db.session import AsyncSessionLocal, engine

    try:
        async with AsyncSessionLocal() as session:
            if args.command == "prepare":
                created = await prepare(session)
                print(f"created: {created or 'nothing (already prepared)'}")
                return 0
            picture = await snapshot(session)
        if args.out:
            Path(args.out).write_text(json.dumps(picture, indent=1), encoding="utf-8")
        for table, (rows, total) in picture.items():
            print(f"{table:<30} rows={rows:<6} total={total}")
        if args.compare:
            before = json.loads(Path(args.compare).read_text(encoding="utf-8"))
            changed = [t for t in picture if before.get(t) != picture[t]]
            print("STOCK UNCHANGED" if not changed else f"STOCK CHANGED: {changed}")
            return 1 if changed else 0
        return 0
    finally:
        await engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("prepare")
    shot = commands.add_parser("snapshot")
    shot.add_argument("--out")
    shot.add_argument("--compare")
    sending = commands.add_parser("send")
    sending.add_argument("--base-url", required=True)
    sending.add_argument("--confirm-host")
    sending.add_argument("--send", action="store_true")
    return asyncio.run(_main(parser.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
