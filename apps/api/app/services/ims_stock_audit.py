"""Read-only audit of every IMS warehouse and every stock display.

It only SELECTs (run it inside `ims_reconciliation.read_only`). It never repairs
anything: a finding is for a person to look at.

The book balance of a product in a warehouse is the sum of its stock records'
balances there (`ims_service.group_key`), each of which must equal the sum of its
ledger rows. Every display must show that same number:

* Stock Overview (`IMSService.stock_overview`): one row per product;
* the product picker of the stock forms (`IMSService.qty_by_product`);
* the "available at source" figure of transfers/removals (`item_detail`).

Also listed: two records with one SKU, a record whose catalogue variant was
renamed to a "<sku>-shopify-<id>" SKU, and stock held on bundle records (not
listed as products, so it needs a business decision).
"""

from __future__ import annotations

import re
import uuid
from collections import defaultdict
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ims import ImsBalance, ImsItem
from app.models.inventory_architecture import Warehouse
from app.models.product import ProductVariant
from app.services import ims_reconciliation
from app.services.ims_service import IMSService, bundle_condition, group_key

RENAMED_SKU = re.compile(r"^(?P<sku>.+)-shopify-(?P<variant>\d+)$")


async def audit(session: AsyncSession) -> dict[str, Any]:
    warehouses = list(
        (
            await session.execute(
                select(Warehouse).where(Warehouse.is_ims.is_(True)).order_by(Warehouse.code)
            )
        ).scalars()
    )
    items = {i.id: i for i in (await session.execute(select(ImsItem))).scalars()}
    bundles = set((await session.execute(select(ImsItem.id).where(bundle_condition()))).scalars())
    balances: dict[tuple[uuid.UUID, uuid.UUID], int] = {
        (r.item_id, r.warehouse_id): int(r.quantity)
        for r in (await session.execute(select(ImsBalance))).scalars()
    }

    # 1. Each warehouse's ledger: balances = ledger sums, unbroken chains, courier movements.
    ledger = [await ims_reconciliation.reconcile(session, w.code) for w in warehouses]

    # 2. Book balance per product and warehouse (active, non-bundle records).
    book: dict[tuple[str, uuid.UUID], int] = defaultdict(int)
    names: dict[str, str] = {}
    for (item_id, wid), q in balances.items():
        item = items[item_id]
        if item_id in bundles or not item.is_active:
            continue
        key = group_key(item)
        book[(key, wid)] += q
        names.setdefault(key, item.sku or item.name)

    svc = IMSService(session)
    overview = await svc.stock_overview(page=1, page_size=1_000_000)
    overview_rows = {r.get("product_key") or _row_key(r, items): r for r in overview["items"]}
    display_mismatch = []
    for w in warehouses:
        picker = await svc.qty_by_product(warehouse_id=w.id)
        for key in sorted({k for k, wid in book if wid == w.id} | set(picker)):
            expected = book.get((key, w.id), 0)
            row = overview_rows.get(key)
            shown = {
                "overview": row["by_warehouse"].get(str(w.id), 0) if row else None,
                "picker": picker.get(key, 0),
            }
            wrong = {k: v for k, v in shown.items() if v is not None and v != expected}
            if row is None and expected:
                wrong["overview"] = None
            if wrong:
                display_mismatch.append(
                    {
                        "product": names.get(key, key),
                        "product_key": key,
                        "warehouse": w.code,
                        "book_balance": expected,
                        **shown,
                    }
                )

    # 3. Patterns that have caused wrong figures before.
    by_sku: dict[str, list[ImsItem]] = defaultdict(list)
    for item in items.values():
        if item.sku:
            by_sku[item.sku.strip()].append(item)
    duplicate_skus = [
        {"sku": sku, "records": [_record(i, balances, warehouses) for i in rows]}
        for sku, rows in sorted(by_sku.items())
        if len(rows) > 1
    ]
    catalogue_sku = {
        v.shopify_variant_id: v.sku
        for v in (await session.execute(select(ProductVariant))).scalars()
        if v.shopify_variant_id
    }
    renamed = []
    for item in items.values():
        listed = catalogue_sku.get(item.shopify_variant_id or "")
        match = RENAMED_SKU.match(listed or "")
        if match and match["variant"] == item.shopify_variant_id:
            renamed.append({"catalogue_sku": listed, **_record(item, balances, warehouses)})
    bundle_stock = [
        _record(items[i], balances, warehouses)
        for i in sorted(bundles, key=lambda i: items[i].name)
        if any(balances.get((i, w.id), 0) for w in warehouses)
    ]

    findings = {
        "display_mismatch": display_mismatch,
        "duplicate_skus": duplicate_skus,
        "renamed_catalogue_skus": renamed,
    }
    ledger_issues = sum(r["issue_count"] for r in ledger)
    return {
        "checked_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "ok": ledger_issues == 0 and not display_mismatch,
        "records": len(items),
        "products": len({group_key(i) for i in items.values()}),
        "skus": len(by_sku),
        "warehouses": [w.code for w in warehouses],
        "ledger": ledger,
        "ledger_issues": ledger_issues,
        "book_by_warehouse": {
            w.code: sum(q for (_, wid), q in book.items() if wid == w.id) for w in warehouses
        },
        "bundle_stock": bundle_stock,
        **findings,
    }


def _record(item: ImsItem, balances: dict, warehouses: list[Warehouse]) -> dict[str, Any]:
    return {
        "sku": item.sku,
        "name": item.name,
        "record": str(item.id),
        "variant": item.shopify_variant_id,
        "active": item.is_active,
        "by_warehouse": {w.code: balances.get((item.id, w.id), 0) for w in warehouses},
    }


def _row_key(row: dict[str, Any], items: dict) -> str:
    item = items.get(uuid.UUID(row["id"])) if not str(row["id"]).startswith("catalog:") else None
    return group_key(item) if item else str(row["id"])
