"""The read-only integrity check: clean books pass, every kind of drift is found,
the report carries internal ids only, and the CLI and daily task use it safely.

Schema constraints are never weakened. Where a constraint makes a fault
impossible to store (a broken ledger chain), the test switches SQLite's
constraint checking off for one statement on its own isolated test database,
then back on; where a unique constraint forbids the fault (a second
deduction), the pure detector is tested with plain records and the database's
refusal is tested separately.
"""

from __future__ import annotations

import importlib.util
import json
import os
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from app.models.ims import ImsBalance, ImsLedger
from app.models.ims_shipment_stock import ImsShipmentMovement
from app.services.ims_reconciliation import analyse_movements, read_only, reconcile
from sqlalchemy import select, text, update
from sqlalchemy.exc import IntegrityError

from tests.conftest import _TestSessionLocal
from tests.ims_shipment_stock_helpers import World, activate

# The constraint-bypass pragma exists only in SQLite.
sqlite_only = pytest.mark.skipif(
    bool(os.environ.get("OMS_TEST_DATABASE_URL")), reason="uses a SQLite-only pragma"
)
SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_warehouse_stock.py"


async def _book(db, monkeypatch) -> World:
    activate(monkeypatch)
    world = await World(db).setup()
    await world.item("SKU-A", stock=10)
    await world.approve("SKU-A", ("SKU-A", 1))
    _, awb = await world.parcel("SKU-A", 3)
    await world.travel(awb, "PICKED UP", "OUT FOR DELIVERY")
    return world


async def _unchecked(db, statement) -> None:
    """One statement with SQLite CHECK constraints off, on the test database."""
    await db.commit()
    await db.execute(text("PRAGMA ignore_check_constraints = ON"))
    try:
        await db.execute(statement)
        await db.commit()
    finally:
        await db.execute(text("PRAGMA ignore_check_constraints = OFF"))


def _load_cli():
    spec = importlib.util.spec_from_file_location("check_warehouse_stock_cli", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------- clean book
async def test_clean_book_after_a_courier_deduction_reconciles(db_session, monkeypatch):
    world = await _book(db_session, monkeypatch)
    assert await world.balance("SKU-A") == 7
    result = await reconcile(db_session)
    assert result["ok"] is True, result
    assert result["issue_count"] == 0 and result["categories"] == {}
    assert result["shipment_movements"] == 1


async def test_unknown_warehouse_is_reported_not_raised(db_session):
    assert (await reconcile(db_session, "nope"))["ok"] is False


# ----------------------------------------------------------------- each fault
async def test_a_balance_edited_without_a_ledger_row_is_found(db_session, monkeypatch):
    world = await _book(db_session, monkeypatch)
    await db_session.execute(
        update(ImsBalance)
        .where(ImsBalance.warehouse_id == world.w402)
        .values(quantity=ImsBalance.quantity + 5)
    )
    await db_session.commit()
    result = await reconcile(db_session)
    assert result["ok"] is False
    assert result["categories"] == {"balance_differs_from_ledger": 1}


@sqlite_only
async def test_a_negative_balance_is_found(db_session, monkeypatch):
    world = await _book(db_session, monkeypatch)
    await _unchecked(
        db_session,
        update(ImsBalance).where(ImsBalance.warehouse_id == world.w402).values(quantity=-4),
    )
    result = await reconcile(db_session)
    assert result["ok"] is False
    assert result["negative_balances"] and result["negative_balances"][0]["balance"] == -4
    assert "negative_balances" in result["categories"]


@sqlite_only
async def test_a_broken_ledger_chain_is_found_with_the_ledger_row_id(db_session, monkeypatch):
    world = await _book(db_session, monkeypatch)
    row_id = await db_session.scalar(
        select(ImsLedger.id).where(
            ImsLedger.warehouse_id == world.w402, ImsLedger.quantity_delta < 0
        )
    )
    await _unchecked(
        db_session,
        update(ImsLedger)
        .where(ImsLedger.id == row_id)
        .values(quantity_before=ImsLedger.quantity_before + 1),
    )
    result = await reconcile(db_session)
    assert result["ok"] is False
    assert [b["ledger_id"] for b in result["ledger_chain_breaks"]] == [str(row_id)]


async def test_a_shipment_movement_that_disagrees_with_the_ledger_is_found(db_session, monkeypatch):
    await _book(db_session, monkeypatch)
    await db_session.execute(
        update(ImsShipmentMovement).values(quantity=ImsShipmentMovement.quantity + 1)
    )
    await db_session.commit()
    result = await reconcile(db_session)
    assert result["ok"] is False
    assert len(result["movement_ledger_mismatch"]) == 1


async def test_restoring_more_than_was_deducted_is_found(db_session, monkeypatch):
    world = await _book(db_session, monkeypatch)
    deduction = (await db_session.execute(select(ImsShipmentMovement))).scalars().one()
    db_session.add(
        ImsShipmentMovement(
            id=uuid.uuid4(),
            idempotency_key=f"test-over-restore-{uuid.uuid4()}",
            movement_kind="restoration",
            shipment_id=deduction.shipment_id,
            order_id=deduction.order_id,
            awb=deduction.awb,
            warehouse_id=world.w402,
            product_key=deduction.product_key,
            ims_item_id=deduction.ims_item_id,
            quantity=deduction.quantity + 4,
            count_unit=deduction.count_unit,
            sku_breakdown=deduction.sku_breakdown,
            original_movement_id=deduction.id,
        )
    )
    await db_session.commit()
    result = await reconcile(db_session)
    assert result["ok"] is False
    (over,) = result["restored_more_than_deducted"]
    assert over["restored"] == over["deducted"] + 4
    assert over["shipment_id"] == str(deduction.shipment_id)


def _move(kind, quantity, *, mid=None, shipment="s1", product="p1"):
    return SimpleNamespace(
        id=mid or uuid.uuid4(),
        movement_kind=kind,
        quantity=quantity,
        awb="AWB1",
        shipment_id=shipment,
        product_key=product,
    )


def test_detector_finds_a_second_deduction_for_the_same_parcel_and_product():
    first, second = _move("deduction", 3), _move("deduction", 3)
    ledger = {first.id: -3, second.id: -3}
    mismatch, over, twice = analyse_movements([first, second], ledger)
    assert mismatch == [] and over == []
    assert twice == [{"shipment_id": "s1", "product_key": "p1", "deductions": 2}]


def test_detector_allows_partial_restoration_and_flags_only_excess():
    deduction, part = _move("deduction", 6), _move("restoration", 4)
    assert analyse_movements([deduction, part], {deduction.id: -6, part.id: 4})[1:] == ([], [])
    extra = _move("restoration", 3)
    _, over, _ = analyse_movements(
        [deduction, part, extra], {deduction.id: -6, part.id: 4, extra.id: 3}
    )
    assert over == [{"shipment_id": "s1", "product_key": "p1", "deducted": 6, "restored": 7}]


async def test_the_database_itself_refuses_a_second_deduction(db_session, monkeypatch):
    world = await _book(db_session, monkeypatch)
    first = (await db_session.execute(select(ImsShipmentMovement))).scalars().one()
    db_session.add(
        ImsShipmentMovement(
            id=uuid.uuid4(),
            idempotency_key=f"another-{uuid.uuid4()}",
            movement_kind="deduction",
            shipment_id=first.shipment_id,
            order_id=first.order_id,
            awb=first.awb,
            warehouse_id=world.w402,
            product_key=first.product_key,
            ims_item_id=first.ims_item_id,
            quantity=first.quantity,
            count_unit=first.count_unit,
            sku_breakdown=first.sku_breakdown,
        )
    )
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()


# ------------------------------------------------------------------- report
async def test_the_report_names_warehouse_time_category_and_internal_ids_only(
    db_session, monkeypatch
):
    world = await _book(db_session, monkeypatch)
    await db_session.execute(
        update(ImsShipmentMovement).values(quantity=ImsShipmentMovement.quantity + 1)
    )
    await db_session.commit()
    result = await reconcile(db_session)
    assert result["warehouse"] == "402" and result["checked_at"].endswith("+00:00")
    assert result["categories"] == {"movement_ledger_mismatch": 1}
    flat = json.dumps(result)
    for secret in ("@", "phone", "address", "customer", "email", "password"):
        assert secret not in flat.lower(), secret
    uuid.UUID(result["movement_ledger_mismatch"][0]["movement_id"])
    assert result["warehouse"] == "402" and world.w402


async def test_the_check_cannot_write_and_leaves_the_connection_writable(db_session, monkeypatch):
    await _book(db_session, monkeypatch)
    async with read_only(db_session):
        with pytest.raises(Exception, match="readonly|read-only|read only"):
            await db_session.execute(update(ImsBalance).values(quantity=0))
    await db_session.rollback()
    await db_session.execute(
        update(ImsBalance).values(quantity=ImsBalance.quantity)
    )  # writable again


# ---------------------------------------------------------------------- CLI
async def test_cli_exits_zero_on_a_clean_book_and_one_on_a_discrepancy(
    db_session, monkeypatch, capsys
):
    await _book(db_session, monkeypatch)
    cli = _load_cli()
    monkeypatch.setattr(cli, "AsyncSessionLocal", _TestSessionLocal)
    assert await cli.main("402") == 0
    clean = capsys.readouterr().out
    assert '"ok": true' in clean

    await db_session.execute(
        update(ImsShipmentMovement).values(quantity=ImsShipmentMovement.quantity + 1)
    )
    await db_session.commit()
    assert await cli.main("402") == 1
    assert '"movement_ledger_mismatch"' in capsys.readouterr().out
    assert await cli.main("999") == 1  # unknown warehouse is a failure, not a pass


# --------------------------------------------------------------- daily task
async def test_daily_task_logs_ok_or_findings_and_never_changes_stock(db_session, monkeypatch):
    from app.tasks import ims_reconciliation as task

    world = await _book(db_session, monkeypatch)
    monkeypatch.setattr(task, "AsyncSessionLocal", _TestSessionLocal)
    events: list[tuple[str, str]] = []
    monkeypatch.setattr(task.logger, "info", lambda event, **kw: events.append(("info", event)))
    monkeypatch.setattr(task.logger, "error", lambda event, **kw: events.append(("error", event)))

    assert (await task.run_check())["ok"] is True
    before = await world.balance("SKU-A")

    await db_session.execute(
        update(ImsShipmentMovement).values(quantity=ImsShipmentMovement.quantity + 1)
    )
    await db_session.commit()
    assert (await task.run_check())["ok"] is False
    assert events == [
        ("info", "stock_reconciliation_ok"),
        ("error", "stock_reconciliation_findings"),
    ]
    assert await world.balance("SKU-A") == before


async def test_daily_task_failure_is_logged_and_raised(monkeypatch):
    from app.tasks import ims_reconciliation as task

    logged: list[str] = []

    class Broken:
        async def __aenter__(self):
            raise RuntimeError("database unreachable")

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(task, "AsyncSessionLocal", lambda: Broken())
    monkeypatch.setattr(task.logger, "exception", lambda event, **kw: logged.append(event))
    with pytest.raises(RuntimeError):
        await task._run()
    assert logged == ["stock_reconciliation_failed"]


def test_daily_task_is_registered_on_the_beat_schedule_once():
    from app.workers.celery_app import celery_app

    celery_app.loader.import_default_modules()
    entries = [
        e
        for e in celery_app.conf.beat_schedule.values()
        if e["task"] == "ims.reconcile_warehouse_stock_daily"
    ]
    assert len(entries) == 1
    assert "ims.reconcile_warehouse_stock_daily" in celery_app.tasks
