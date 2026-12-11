"""DEMO of the warehouse 402 shipment stock automation. NOT REAL STOCK.

Runs the real stock services and the real courier webhook path, by default on a
throwaway in-memory database. It calls no courier or sales channel and changes
no setting outside this process.

    python scripts/demo_warehouse402.py

Everything is labelled DEMO: products, SKUs, orders, AWBs, staff user,
stock-count reference and baseline.

Parcel contents are taken from the Shopify fulfilment that lists the AWB. That
step is done HERE, by the demo, on behalf of staff: the live automation does not
read Shopify fulfilments. It takes a parcel's contents from the OMS order only
when that order has this one AWB (and it was not linked by hand); otherwise a
person confirms the contents.
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

if __name__ == "__main__":
    # Before any app import: the application's own database settings point at a
    # closed port, so nothing can reach a real database even by mistake.
    os.environ["DATABASE_URL"] = "postgresql+asyncpg://demo:demo@127.0.0.1:1/demo_unreachable"
    os.environ["DATABASE_ECHO"] = "false"

DEMO_SETTINGS = (
    "IMS_SHIPMENT_STOCK_ENABLED",
    "IMS_SHIPMENT_STOCK_START_AT",
    "IMS_SHIPMENT_STOCK_COUNT_REFERENCE",
    "IMS_SHIPMENT_STOCK_COUNT_AT",
    "IMS_SHIPMENT_STOCK_TRACKING_MODE_VERIFIED",
    "SHOPIFY_LIVE_MODE",
)
MASALA, GUMMY = "DEMO-MASALA-60", "DEMO-GUMMY-30"
BASELINE = {MASALA: 100, GUMMY: 50}
IST = timedelta(hours=5, minutes=30)


async def run(connection: Any = None) -> dict[str, Any]:
    """Run every scenario and return what happened.

    With `connection` (a LOCAL PostgreSQL connection already inside a
    transaction that the caller rolls back), every commit becomes a savepoint
    inside that transaction instead of using an in-memory database.
    """
    from app.core.config import settings
    from app.core.exceptions import ConflictError
    from app.db.base import Base
    from app.models.auth import User
    from app.models.commerce_snapshot import CommerceOrderSnapshot
    from app.models.ims import ImsBalance, ImsItem, ImsLedger
    from app.models.ims_shipment_stock import ImsShipmentMovement, ImsShipmentStock
    from app.models.ims_sku import ImsSku
    from app.models.inventory_architecture import Warehouse
    from app.models.order import Order, OrderItem
    from app.models.shipment import Shipment
    from app.services import ims_activation_service
    from app.services import ims_shipment_stock_service as stock_module
    from app.services.ims_delivered_products import shopify_contents
    from app.services.ims_service import IMSService
    from app.services.ims_shipment_stock_service import (
        ShipmentStockService,
        publish_own_state,
        run_shipment_stock_hook,
        sweep,
    )
    from app.services.shiprocket_webhook_service import ShiprocketWebhookService
    from sqlalchemy import func, select
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
    from sqlalchemy.pool import StaticPool

    start = datetime.now(UTC).replace(microsecond=0) - timedelta(days=10)
    saved = {name: getattr(settings, name) for name in DEMO_SETTINGS}
    real_session = stock_module.AsyncSession
    engine = None
    if connection is None:
        engine = create_async_engine(
            "sqlite+aiosqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
        )
        factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    else:
        if not connection.in_transaction():
            raise RuntimeError("The demo needs a transaction that the caller rolls back.")

        class Savepoint(AsyncSession):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                kwargs.setdefault("join_transaction_mode", "create_savepoint")
                super().__init__(*args, **kwargs)

        factory = async_sessionmaker(
            bind=connection, class_=Savepoint, expire_on_commit=False, autoflush=False
        )
    steps: list[dict[str, Any]] = []
    try:
        settings.IMS_SHIPMENT_STOCK_ENABLED = True
        settings.IMS_SHIPMENT_STOCK_START_AT = start.isoformat()
        settings.IMS_SHIPMENT_STOCK_COUNT_REFERENCE = "DEMO-NOT-A-REAL-COUNT"
        settings.IMS_SHIPMENT_STOCK_COUNT_AT = start.isoformat()
        settings.IMS_SHIPMENT_STOCK_TRACKING_MODE_VERIFIED = True
        settings.SHOPIFY_LIVE_MODE = False
        if engine is not None:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
        else:
            stock_module.AsyncSession = Savepoint  # the webhook hook opens its own session
        async with factory() as db:
            # The demo stands for both processes, which report the same settings.
            for role in ("worker", "api"):
                ims_activation_service.set_process_role(role)
                await publish_own_state(db)
            # ------------------------------------------------ demo baseline
            user = User(
                name="DEMO Staff",
                email=f"demo.{uuid.uuid4().hex}@example.invalid",
                password_hash="x",
                is_active=True,
            )
            warehouse = (
                await db.execute(
                    select(Warehouse).where(Warehouse.code == "402", Warehouse.is_ims.is_(True))
                )
            ).scalar_one_or_none()
            db.add(user)
            if warehouse is None:
                warehouse = Warehouse(code="402", name="[DEMO] Warehouse 402", is_ims=True)
                db.add(warehouse)
            await db.commit()
            user_id, wid = user.id, warehouse.id

            async def actor() -> User:
                return await db.get(User, user_id)

            items: dict[str, uuid.UUID] = {}
            for sku, name, product in (
                (MASALA, "[DEMO] Masala", "demo-masala"),
                (GUMMY, "[DEMO] Gummies", "demo-gummy"),
            ):
                item = ImsItem(
                    kind="finished",
                    name=name,
                    sku=sku,
                    shopify_product_id=product,
                    shopify_variant_id=f"v-{sku}",
                )
                db.add(item)
                await db.commit()
                items[sku] = item.id
                await IMSService(db, await actor()).stock_in(
                    {
                        "idempotency_key": uuid.uuid4().hex,
                        "warehouse_id": wid,
                        "item_id": item.id,
                        "quantity": BASELINE[sku],
                        "reason": "DEMO baseline (not a physical count)",
                    }
                )

            # Approved conversions: units per pack sold, in one unit per product.
            for sold, base, per_pack, unit in (
                (MASALA, MASALA, 1, "Outer"),
                ("DEMO-MASALA-120", MASALA, 2, "Outer"),
                (GUMMY, GUMMY, 1, "Jar"),
            ):
                await ShipmentStockService(db, await actor()).approve_sku_rule(
                    sold,
                    [{"ims_item_id": items[base], "units_per_sale": per_pack, "count_unit": unit}],
                )

            # ------------------------------------------------ helpers
            async def order(
                number: str,
                lines: list[tuple[str, int]],
                *,
                shared: bool = False,
                parcels: list[int] | None = None,
                awb_override: str | None = None,
                unlisted: bool = False,
            ):
                """`parcels`: packs of the first line in each AWB (partial or split)."""
                row = Order(order_number=f"#{number}", order_datetime=start, source_system="manual")
                db.add(row)
                await db.flush()
                for sku, quantity in lines:
                    db.add(
                        OrderItem(
                            order_id=row.id,
                            sku=sku,
                            product_name=f"[DEMO] {sku}",
                            quantity=quantity,
                            unit_price=Decimal("1"),
                            total_amount=Decimal(quantity),
                            source_system="manual",
                        )
                    )
                awb = awb_override or f"DEMO-AWB-{number}"
                sizes: list[int | None] = list(parcels) if parcels else [None]
                awbs = [awb if i == 0 else f"{awb}-{i + 1}" for i in range(len(sizes))]
                shipments = []
                for i, code in enumerate(awbs):
                    external = f"DEMO-SR-{number}-{i}"
                    shipment = Shipment(
                        order_id=row.id,
                        awb=code,
                        source_system="shiprocket",
                        external_id=external,
                        shiprocket_shipment_id=external,
                    )
                    db.add(shipment)
                    shipments.append(shipment)
                fulfillments = []
                for code, size in zip(awbs, sizes, strict=True):
                    tracking = [code, f"{code}-B"] if shared else [code]
                    fulfillments.append(
                        {
                            "status": "SUCCESS",
                            "tracking": ["DEMO-ELSEWHERE"] if unlisted else tracking,
                            "lines": [
                                {"line_id": str(n), "quantity": size or q}
                                for n, (_, q) in enumerate(lines)
                                if size is None or n == 0
                            ],
                        }
                    )
                db.add(
                    CommerceOrderSnapshot(
                        provider="shopify",
                        external_order_id=f"demo-{number}",
                        order_number=number,
                        order_created_at=start,
                        fetched_at=start,
                        lines=[
                            {
                                "line_id": str(n),
                                "sku": sku,
                                "variant_id": None,
                                "quantity": q,
                                "title": sku,
                            }
                            for n, (sku, q) in enumerate(lines)
                        ],
                        fulfillments=fulfillments,
                    )
                )
                await db.commit()
                made = [(row.id, s.id, s.awb, number) for s in shipments]
                return made if len(made) > 1 else made[0]

            async def confirm_from_shopify(made) -> str | None:
                """Confirm contents from the fulfilment listing this AWB. Returns
                why it was held for a person, or None."""
                order_id, shipment_id, awb, number = made
                snapshots = (
                    (
                        await db.execute(
                            select(CommerceOrderSnapshot).where(
                                CommerceOrderSnapshot.order_number.like("DEMO-%")
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                mine = next(s for s in snapshots if s.order_number == number)
                if any(
                    s.order_number != number and any(awb in f["tracking"] for f in s.fulfillments)
                    for s in snapshots
                ):
                    return "awb_on_several_orders"
                contents = shopify_contents(mine, None, awb)
                if contents.code:
                    return contents.code
                rows = {
                    i.sku: i.id
                    for i in (
                        await db.execute(select(OrderItem).where(OrderItem.order_id == order_id))
                    ).scalars()
                }
                await ShipmentStockService(db, await actor()).confirm_contents(
                    shipment_id,
                    [
                        {"order_item_id": rows[x.sku], "quantity": x.quantity}
                        for x in contents.lines
                    ],
                    warehouse_id=wid,
                )
                return None

            hours = iter(range(24, 220))

            async def webhook(awb: str, status: str, hour: int | None = None) -> int:
                hour = next(hours) if hour is None else hour
                when = (start + timedelta(hours=hour) + IST).strftime("%Y-%m-%d %H:%M:%S")
                await ShiprocketWebhookService(db).apply_tracking_webhook(
                    {"awb": awb, "current_status": status, "current_timestamp": when}
                )
                return hour

            async def balances() -> dict[str, int]:
                found = {}
                for sku, item_id in items.items():
                    found[sku] = int(
                        await db.scalar(
                            select(ImsBalance.quantity).where(
                                ImsBalance.warehouse_id == wid, ImsBalance.item_id == item_id
                            )
                        )
                    )
                return found

            async def note(label: str, **extra: Any) -> None:
                if connection is not None and not connection.in_transaction():
                    raise RuntimeError("The rollback transaction was lost; stopping.")
                now = await balances()
                steps.append({"step": label, "masala": now[MASALA], "gummy": now[GUMMY], **extra})

            async def state(shipment_id) -> tuple[str, str | None]:
                row = (
                    await db.execute(
                        select(ImsShipmentStock)
                        .where(ImsShipmentStock.shipment_id == shipment_id)
                        .execution_options(populate_existing=True)
                    )
                ).scalar_one()
                return row.status, row.reason_code

            async def deductions(shipment_id) -> dict[str, ImsShipmentMovement]:
                rows = (
                    await db.execute(
                        select(ImsShipmentMovement).where(
                            ImsShipmentMovement.shipment_id == shipment_id,
                            ImsShipmentMovement.movement_kind == "deduction",
                        )
                    )
                ).scalars()
                return {m.count_unit: m for m in rows}

            async def set_active(sku: str, active: bool) -> None:
                row = (
                    await db.execute(select(ImsSku).where(ImsSku.sku_key == sku.lower()))
                ).scalar_one_or_none()
                if row is None:
                    row = ImsSku(
                        sku=sku, sku_key=sku.lower(), name=f"[DEMO] {sku}", source="synced"
                    )
                    db.add(row)
                row.is_active = active
                await db.commit()

            async def received(shipment_id, lines: list[dict], note_text: str) -> str | None:
                try:
                    await ShipmentStockService(db, await actor()).confirm_return(
                        shipment_id, lines, note_text, warehouse_id=wid
                    )
                except ConflictError as exc:
                    return exc.message
                return None

            await note("DEMO baseline")

            # ------------------------------------------------ courier pickup
            a = await order("DEMO-A", [("DEMO-MASALA-120", 1), (GUMMY, 3)])
            b = await order("DEMO-B", [(MASALA, 2)])
            for made in (a, b):
                assert await confirm_from_shopify(made) is None
            await note("Contents confirmed from Shopify fulfilments (nothing moves)")
            pickup_hour = await webhook(a[2], "PICKED UP")
            await note("A picked up: 1 x 120-pack (2 Outer) and 3 Jar")
            await webhook(b[2], "PICKED UP")
            await note("B picked up: 2 x 60-pack (2 Outer)")

            # ------------------------------------------------ duplicates
            await webhook(a[2], "PICKED UP", pickup_hour)
            await webhook(a[2], "PICKED UP")
            await webhook(a[2], "OUT FOR DELIVERY")
            await note("A pickup webhook repeated, then out for delivery")
            await run_shipment_stock_hook(db, a[1])
            first, second = await sweep(factory), await sweep(factory)
            await note("Scheduled sweep run twice", failures=first["failed"] + second["failed"])
            await webhook(b[2], "DELIVERED")
            await note("B delivered (no second deduction)")

            # ------------------------------------------------ RTO
            await webhook(a[2], "RTO INITIATED")
            await webhook(a[2], "RTO IN TRANSIT")
            await note("A RTO initiated and in transit (nothing restored)")
            back_hour = await webhook(a[2], "RTO DELIVERED")
            await webhook(a[2], "RTO DELIVERED", back_hour)
            await sweep(factory)
            await note("A RTO delivered, repeated: credited once", state=(await state(a[1]))[0])
            moves = await deductions(a[1])
            lines = [
                {"movement_id": moves["Outer"].id, "sellable_quantity": 2, "damaged_quantity": 0},
                {"movement_id": moves["Jar"].id, "sellable_quantity": 3, "damaged_quantity": 0},
            ]
            await note("A credited automatically: the 2 Outer and 3 Jar deducted, no staff step")
            refused = await received(a[1], lines, "again")
            await note("Staff confirm A (refused: already credited)", refused=refused)

            # ------------------------------------------------ cases that move nothing
            c = await order("DEMO-C", [(GUMMY, 4)])
            await confirm_from_shopify(c)
            await webhook(c[2], "IN TRANSIT")  # no pickup scan: held
            await webhook(c[2], "RTO DELIVERED")
            await note(
                "C returned without ever being deducted",
                refused=await received(c[1], [], "nothing"),
            )
            d = await order("DEMO-D", [("DEMO-UNAPPROVED", 1)])
            await confirm_from_shopify(d)
            await webhook(d[2], "PICKED UP")
            await note("D has a SKU with no approved conversion", state=(await state(d[1]))[1])
            e = await order("DEMO-E", [(GUMMY, 2)], shared=True)
            held = await confirm_from_shopify(e)
            await webhook(e[2], "PICKED UP")
            await note("E: one fulfilment lists two AWBs", held=held, state=(await state(e[1]))[1])

            # ------------------------------------------------ deactivated SKU
            await set_active(GUMMY, False)
            f = await order("DEMO-F", [(GUMMY, 1)])
            await confirm_from_shopify(f)
            await webhook(f[2], "PICKED UP")
            await note("F: SKU deactivated in SKU Management", state=(await state(f[1]))[1])
            await set_active(GUMMY, True)
            await ShipmentStockService(db).reconcile(f[1])
            await ShipmentStockService(db).reconcile(f[1])
            await note("F reactivated: deducted once (1 Jar)")

            # ------------------------------------------------ split and partial parcels
            g1, g2 = await order("DEMO-G", [(GUMMY, 5)], parcels=[3, 2])
            for made in (g1, g2):
                assert await confirm_from_shopify(made) is None
            await webhook(g1[2], "PICKED UP")
            await note("G split order of 5: first parcel picked up (3 Jar)")
            await webhook(g2[2], "PICKED UP")
            await note("G second parcel picked up (2 Jar)")
            h = await order("DEMO-H", [(MASALA, 6)], parcels=[2])
            assert await confirm_from_shopify(h) is None
            await webhook(h[2], "PICKED UP")
            await note("H partial: 2 of 6 ordered fulfilled (2 Outer)")
            i = await order("DEMO-I", [(GUMMY, 1)], awb_override="DEMO-AWB-SHARED")
            db.add(  # a second Shopify order whose fulfilment lists the same AWB
                CommerceOrderSnapshot(
                    provider="shopify",
                    external_order_id="demo-DEMO-I2",
                    order_number="DEMO-I2",
                    order_created_at=start,
                    fetched_at=start,
                    lines=[],
                    fulfillments=[{"status": "SUCCESS", "tracking": [i[2]], "lines": []}],
                )
            )
            await db.commit()
            held = await confirm_from_shopify(i)
            await webhook(i[2], "PICKED UP")
            await note("I: same AWB on two orders", held=held, state=(await state(i[1]))[1])
            j = await order("DEMO-J", [(GUMMY, 1)], unlisted=True)
            held = await confirm_from_shopify(j)
            await webhook(j[2], "PICKED UP")
            await note("J: AWB in no Shopify fulfilment", held=held, state=(await state(j[1]))[1])

            # ------------------------------------------------ automatic return, split parcel
            await webhook(g1[2], "RTO DELIVERED")
            await note("G first parcel RTO Delivered: its own 3 Jar credited, G second stays out")
            jar = (await deductions(g1[1]))["Jar"]
            one = [{"movement_id": jar.id, "sellable_quantity": 1, "damaged_quantity": 1}]
            refused = await received(g1[1], one, "DEMO: a second receipt")
            await note("G first parcel: a staff receipt is refused", refused=refused)

            # ------------------------------------------------ history and reconciliation
            found: list[dict[str, Any]] = []
            for item_id in items.values():
                page = await IMSService(db).list_ledger(item_id=item_id, page_size=200)
                found += page["items"]
            ledger = []
            for r in sorted(found, key=lambda r: (r["occurred_at"], r["item"]["sku"])):
                parcel = r["shipment"] or {}
                ledger.append(
                    {
                        "sku": r["item"]["sku"],
                        "product": r["item"]["name"],
                        "warehouse": r["warehouse"]["code"],
                        "type": r["movement_type"],
                        "change": r["quantity_delta"],
                        "balance": r["quantity_after"],
                        "reference": r["reference_no"],
                        "occurred_at": r["occurred_at"],
                        "order": parcel.get("order_number"),
                        "awb": parcel.get("awb"),
                        "event": parcel.get("courier_status"),
                        "courier_event_at": parcel.get("courier_event_at"),
                    }
                )
            reconciled = {}
            for sku, item_id in items.items():
                total = await db.scalar(
                    select(func.sum(ImsLedger.quantity_delta)).where(ImsLedger.item_id == item_id)
                )
                reconciled[sku] = (int(total), (await balances())[sku])
    finally:
        for name, value in saved.items():
            setattr(settings, name, value)
        stock_module.AsyncSession = real_session
        if engine is not None:
            await engine.dispose()
    return {
        "steps": steps,
        "ledger": ledger,
        "reconciled": reconciled,
        "automation_enabled_after": settings.IMS_SHIPMENT_STOCK_ENABLED,
    }


def report(result: dict[str, Any]) -> None:
    print(f"{'DEMO step':70} {'Outer':>5} {'Jar':>4}")
    for s in result["steps"]:
        extra = ", ".join(f"{k}={v}" for k, v in s.items() if k not in ("step", "masala", "gummy"))
        print(f"{s['step']:70} {s['masala']:>5} {s['gummy']:>4}  {extra}")
    print("\nDEMO Inventory History (courier time in UTC)")
    for r in result["ledger"]:
        print(
            f"  {r['type']:18} {r['change']:>+4} -> {r['balance']:>3} {r['sku']:15} "
            f"wh {r['warehouse']} {r['order'] or '-':8} {r['awb'] or '-':17} "
            f"{(r['courier_event_at'] or '-')[:19]:19} {r['reference']}"
        )
    print("\nReconciliation (sum of ledger, balance):", result["reconciled"])
    print("Automation enabled after the demo:", result["automation_enabled_after"])


def main() -> None:
    result = asyncio.run(run())
    print("\n=== DEMO MODE: throwaway in-memory database. NOT REAL STOCK. ===\n")
    report(result)


if __name__ == "__main__":
    main()
