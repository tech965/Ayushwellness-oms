"""The stock reset: preview writes nothing; apply zeroes every balance through
recorded adjustments and keeps the history."""

from __future__ import annotations

import importlib.util
from pathlib import Path

from app.models.ims import ImsBalance, ImsLedger
from sqlalchemy import func, select

from tests.ims_shipment_stock_helpers import World

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "zero_ims_stock.py"


def _script():
    spec = importlib.util.spec_from_file_location("zero_ims_stock_cli", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_preview_writes_nothing_and_apply_zeroes_keeping_history(db_session):
    world = await World(db_session).setup()
    await world.item("SKU-A", stock=100, other_stock=50)
    await world.item("SKU-B", stock=7)
    count = select(func.count()).select_from(ImsLedger)
    total = select(func.coalesce(func.sum(ImsBalance.quantity), 0))
    before = await db_session.scalar(count)
    script = _script()

    preview = await script.zero_stock(db_session, apply=False)
    assert sum(q for *_, q in preview) == 157
    assert await db_session.scalar(total) == 157 and await db_session.scalar(count) == before

    await script.zero_stock(db_session, apply=True)
    assert await db_session.scalar(total) == 0
    assert await db_session.scalar(count) == before + 3  # added to history, nothing removed
    assert await script.zero_stock(db_session, apply=True) == []


async def test_apply_is_refused_without_the_matching_host(capsys):
    assert await _script().main(True, "wrong-host") == 2
    assert "Refused" in capsys.readouterr().out
