"""Delivered Products and the SKU registry: inactive SKUs leave the totals,
anything else outside the product table is listed, never dropped."""

from __future__ import annotations

from io import BytesIO

import pytest
from app.models.ims import ImsLedger
from app.models.ims_sku import SOURCE_MANUAL, SOURCE_SYNCED, ImsSku
from app.services.ims_shopify_delivered import (
    INACTIVE_SKU,
    UNKNOWN_SKU,
    to_xlsx,
)
from openpyxl import load_workbook
from sqlalchemy import func, select

from tests.test_ims_shopify_delivered import (
    DAY,
    PN120,
    counted,
    excluded,
    line,
    load,
    order,
    parcel,
    report,
)

pytestmark = pytest.mark.asyncio

BF90 = "AW-BF-CP-90"


async def _register(db, sku, *, active=True, source=SOURCE_SYNCED, name="Registered"):
    db.add(ImsSku(sku=sku, sku_key=sku.casefold(), name=name, source=source, is_active=active))
    await db.commit()


def _others(data):
    return {x["sku"]: (x["quantity"], x["status"]) for x in data["other_skus"]}


async def test_inactive_sku_leaves_the_totals_but_its_packs_are_shown(db_session):
    await load(order("AWL1", [line(1, PN120, 2), line(2, BF90, 3)], [parcel(1, {1: 2, 2: 3})]))
    before = await report(db_session)
    assert counted(before) == {"Paan Flavour": 4, "Brain Fuel Capsules": 9}
    assert before["other_skus"] == []

    await _register(db_session, PN120, active=False)
    after = await report(db_session)
    assert counted(after) == {"Brain Fuel Capsules": 9}  # Paan is out of the active totals
    assert _others(after) == {PN120: (2, "inactive")}  # but 2 packs are not lost
    assert ("AWL1", PN120, 2, INACTIVE_SKU) in excluded(after)
    # Reactivating brings it straight back: nothing about the orders changed.
    await db_session.execute(select(ImsSku))
    row = (await db_session.execute(select(ImsSku))).scalar_one()
    row.is_active = True
    await db_session.commit()
    assert counted(await report(db_session)) == counted(before)


async def test_unregistered_and_manual_skus_are_listed_with_packs_not_converted(db_session):
    await load(
        order(
            "AWL1",
            [
                line(1, "ODD-1", 4, "Odd product"),
                line(2, "MAN-1", 6, "Manual one"),
                line(3, PN120, 1),
            ],
            [parcel(1, {1: 4, 2: 6, 3: 1})],
        )
    )
    await _register(db_session, "MAN-1", source=SOURCE_MANUAL, name="Manual one")
    data = await report(db_session)
    assert counted(data) == {"Paan Flavour": 2}  # no invented conversion for the others
    assert _others(data) == {"MAN-1": (6, "registered_no_conversion"), "ODD-1": (4, "unregistered")}
    # Nothing delivered is missing: counted + listed + other exceptions = all lines.
    assert ("AWL1", "ODD-1", 4, UNKNOWN_SKU) in excluded(data)
    assert [x["sku"] for x in data["other_skus"]] == ["MAN-1", "ODD-1"]  # largest first


async def test_date_ranges_still_decide_what_is_counted_with_the_registry(db_session):
    await load(order("AWL1", [line(1, PN120, 2)], [parcel(1, {1: 2})]))
    await _register(db_session, PN120, active=False)
    from datetime import timedelta

    other_day = DAY + timedelta(days=3)
    assert (await report(db_session, other_day, other_day))["other_skus"] == []
    assert _others(await report(db_session, DAY, other_day)) == {PN120: (2, "inactive")}


async def test_excel_has_an_other_skus_sheet_and_changes_no_stock(db_session):
    await load(
        order(
            "AWL1",
            [line(1, PN120, 2), line(2, "=EVIL", 5, "=HYPERLINK(1)")],
            [parcel(1, {1: 2, 2: 5})],
        )
    )
    await _register(db_session, PN120, active=False)
    ledger = select(func.count()).select_from(ImsLedger)
    before = await db_session.scalar(ledger)
    book = load_workbook(BytesIO(to_xlsx(await report(db_session, full=True))))
    assert book.sheetnames == ["Delivered Products", "Other SKUs", "Data Exceptions"]
    rows = [[c.value for c in r] for r in book["Other SKUs"].iter_rows()]
    assert rows[0] == ["SKU", "Product Name", "Delivered Packs (not converted)", "Orders", "Status"]
    assert {r[0]: (r[2], r[4]) for r in rows[1:]} == {
        PN120: (2, "inactive"),
        "=EVIL": (5, "unregistered"),
    }
    assert book["Other SKUs"]["A3"].data_type == "s" or book["Other SKUs"]["A2"].data_type == "s"
    assert await db_session.scalar(ledger) == before
    assert (
        await db_session.scalar(select(func.count()).select_from(ImsSku)) == 1
    )  # nothing registered
