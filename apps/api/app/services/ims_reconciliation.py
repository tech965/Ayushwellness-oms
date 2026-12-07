"""Read-only stock integrity check for one warehouse (default 402).

It only SELECTs. It never repairs anything: a finding means a person looks.

Checks
* every balance equals the sum of its ledger rows;
* every ledger row's before + change equals its after (an unbroken chain);
* no negative balance;
* every courier shipment movement is matched by ledger rows of the same size
  (deduction: minus, restoration: plus);
* a shipment is never restored more than it was deducted, and never has two
  deductions for the same product.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ims import ImsBalance, ImsLedger
from app.models.ims_shipment_stock import KIND_DEDUCTION, KIND_RESTORATION, ImsShipmentMovement
from app.models.inventory_architecture import Warehouse


def analyse_movements(movements, ledger_by_movement: dict) -> tuple[list, list, list]:
    """(movements whose ledger rows differ in size, shipments restored more than
    deducted, shipments deducted twice for one product). Pure: takes any records
    with the movement fields, so it can be tested without a database."""
    mismatch, deducted, restored, deduction_count = [], {}, {}, {}
    for m in movements:
        expected = -m.quantity if m.movement_kind == KIND_DEDUCTION else m.quantity
        if ledger_by_movement.get(m.id, 0) != expected:
            mismatch.append(
                {
                    "movement_id": str(m.id),
                    "awb": m.awb,
                    "expected": expected,
                    "ledger": ledger_by_movement.get(m.id, 0),
                }
            )
        key = (m.shipment_id, m.product_key)
        if m.movement_kind == KIND_DEDUCTION:
            deducted[key] = deducted.get(key, 0) + m.quantity
            deduction_count[key] = deduction_count.get(key, 0) + 1
        elif m.movement_kind == KIND_RESTORATION:
            restored[key] = restored.get(key, 0) + m.quantity
    over = [
        {
            "shipment_id": str(k[0]),
            "product_key": k[1],
            "deducted": deducted.get(k, 0),
            "restored": q,
        }
        for k, q in restored.items()
        if q > deducted.get(k, 0)
    ]
    twice = [
        {"shipment_id": str(k[0]), "product_key": k[1], "deductions": n}
        for k, n in deduction_count.items()
        if n > 1
    ]
    return mismatch, over, twice


@asynccontextmanager
async def read_only(session: AsyncSession):
    """A transaction that cannot write (PostgreSQL, or SQLite in tests). Always
    ends with a rollback, since nothing may be kept."""
    postgres = session.get_bind().dialect.name == "postgresql"
    await session.execute(
        text("SET TRANSACTION READ ONLY" if postgres else "PRAGMA query_only = ON")
    )
    try:
        yield session
    finally:
        await session.rollback()
        if not postgres:
            await session.execute(text("PRAGMA query_only = OFF"))


async def reconcile(session: AsyncSession, warehouse_code: str = "402") -> dict:
    wid = await session.scalar(select(Warehouse.id).where(Warehouse.code == warehouse_code))
    if wid is None:
        return {"warehouse": warehouse_code, "ok": False, "error": "warehouse not found"}

    ledger = {
        row.item_id: int(row.total)
        for row in (
            await session.execute(
                select(ImsLedger.item_id, func.sum(ImsLedger.quantity_delta).label("total"))
                .where(ImsLedger.warehouse_id == wid)
                .group_by(ImsLedger.item_id)
            )
        )
    }
    balances = {
        r.item_id: int(r.quantity)
        for r in (
            await session.execute(select(ImsBalance).where(ImsBalance.warehouse_id == wid))
        ).scalars()
    }
    balance_mismatch = [
        {"item_id": str(i), "balance": balances.get(i, 0), "ledger": ledger.get(i, 0)}
        for i in sorted(set(balances) | set(ledger), key=str)
        if balances.get(i, 0) != ledger.get(i, 0)
    ]
    negative = [{"item_id": str(i), "balance": q} for i, q in balances.items() if q < 0]
    broken_chain = [
        {"ledger_id": str(r.id), "item_id": str(r.item_id)}
        for r in (
            await session.execute(
                select(ImsLedger.id, ImsLedger.item_id).where(
                    ImsLedger.warehouse_id == wid,
                    ImsLedger.quantity_before + ImsLedger.quantity_delta
                    != ImsLedger.quantity_after,
                )
            )
        )
    ]

    movements = (
        (
            await session.execute(
                select(ImsShipmentMovement).where(ImsShipmentMovement.warehouse_id == wid)
            )
        )
        .scalars()
        .all()
    )
    ledger_by_movement = {
        r.mid: int(r.total)
        for r in (
            await session.execute(
                select(
                    ImsLedger.shipment_movement_id.label("mid"),
                    func.sum(ImsLedger.quantity_delta).label("total"),
                )
                .where(ImsLedger.shipment_movement_id.is_not(None))
                .group_by(ImsLedger.shipment_movement_id)
            )
        )
    }
    movement_mismatch, over_restored, double_deduction = analyse_movements(
        movements, ledger_by_movement
    )
    findings = {
        "balance_differs_from_ledger": balance_mismatch,
        "negative_balances": negative,
        "ledger_chain_breaks": broken_chain,
        "movement_ledger_mismatch": movement_mismatch,
        "restored_more_than_deducted": over_restored,
        "deducted_twice": double_deduction,
    }
    categories = {name: len(found) for name, found in findings.items() if found}
    return {
        "warehouse": warehouse_code,
        "checked_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "ok": not categories,
        "issue_count": sum(categories.values()),
        "categories": categories,
        "items_with_balance": len(balances),
        "total_units": sum(balances.values()),
        "shipment_movements": len(movements),
        **findings,
    }
