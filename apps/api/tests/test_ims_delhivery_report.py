"""Delhivery in the IMS Delivered & RTO Report: a separate, additive section,
dated by IST day of the first scan, that changes no existing figure and moves
no stock — checked with the warehouse 402 stock automation switched ON.
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from io import BytesIO

import pytest
from app.models.enums import ShipmentStatus
from app.models.ims import ImsBalance, ImsLedger
from app.models.ims_shipment_stock import ImsShipmentMovement, ImsShipmentStock
from app.models.shipment import Shipment, ShipmentEvent
from app.services.delhivery_webhook_service import DelhiveryWebhookService
from app.services.ims_delivered_service import _dispatch_date, _event_status
from app.services.ims_delivery_report import DeliveryReport, to_xlsx
from app.services.ims_shipment_stock_service import sweep
from openpyxl import load_workbook
from sqlalchemy import func, select

from tests.conftest import _TestSessionLocal
from tests.ims_shipment_stock_helpers import START, World, activate
from tests.test_ims_delivery_report import at, dispatch, event

D = (START + timedelta(days=3)).date()
END = D + timedelta(days=10)


@pytest.fixture(autouse=True)
def _active(monkeypatch):
    activate(monkeypatch)  # stock automation ON: Delhivery must still never reach it


@pytest.fixture
async def world(db_session) -> World:
    w = await World(db_session).setup()
    await w.item("SKU-A", stock=500)
    await w.approve("SKU-A", ("SKU-A", 1))
    return w


async def delhivery_parcel(w: World, awb: str | None = None) -> tuple[uuid.UUID, str]:
    order_id, _ = await w.order(("SKU-A", 2))
    awb = awb or f"DL{uuid.uuid4().hex[:10].upper()}"
    shipment = Shipment(order_id=order_id, awb=awb, source_system="delhivery", external_id=awb)
    w.db.add(shipment)
    await w.db.commit()
    return shipment.id, awb


async def scan(
    w: World, awb: str, status: str, stype: str, when: str, *, day: date | None = None
) -> None:
    stamp = when if "T" in when else f"{day.isoformat()}T{when}"
    await DelhiveryWebhookService(w.db).apply(
        {
            "Shipment": {
                "AWB": awb,
                "Status": {"Status": status, "StatusType": stype, "StatusDateTime": stamp},
            }
        }
    )


async def delhivery_section(w: World, start: date = D, end: date = END) -> dict:
    return (await DeliveryReport(w.db).build(date_from=start, date_to=end))["delhivery"]


async def stock_state(w: World) -> tuple:
    ledger = (await w.db.execute(select(func.count(), func.sum(ImsLedger.quantity_delta)))).one()
    balances = await w.db.scalar(select(func.sum(ImsBalance.quantity)))
    moves = await w.db.scalar(select(func.count()).select_from(ImsShipmentMovement))
    rows = await w.db.scalar(select(func.count()).select_from(ImsShipmentStock))
    return (*ledger, balances, moves, rows)


# --- the section itself -------------------------------------------------


async def test_empty_section_has_the_documented_shape(world: World) -> None:
    section = await delhivery_section(world)
    assert section["parcels"] == {"delivered": 0, "rto_initiated": 0, "rto_delivered": 0}
    assert section["daily"] == []
    assert section["contents_verified"] is False
    assert "warehouse 402" in section["note"]


async def test_delivered_and_rto_are_counted_by_ist_day_of_the_first_scan(world: World) -> None:
    _, a = await delhivery_parcel(world)
    _, b = await delhivery_parcel(world)
    _, c = await delhivery_parcel(world)
    await scan(world, a, "Delivered", "DL", "10:00:00", day=D)
    await scan(world, b, "In Transit", "RT", "09:00:00", day=D + timedelta(days=1))
    await scan(world, b, "RTO", "DL", "11:00:00", day=D + timedelta(days=3))
    await scan(world, c, "Delivered", "DL", "15:00:00", day=D + timedelta(days=3))

    section = await delhivery_section(world)

    assert section["parcels"] == {"delivered": 2, "rto_initiated": 1, "rto_delivered": 1}
    assert section["daily"] == [
        {"date": D.isoformat(), "delivered": 1, "rto_initiated": 0, "rto_delivered": 0},
        {
            "date": (D + timedelta(days=1)).isoformat(),
            "delivered": 0,
            "rto_initiated": 1,
            "rto_delivered": 0,
        },
        {
            "date": (D + timedelta(days=3)).isoformat(),
            "delivered": 1,
            "rto_initiated": 0,
            "rto_delivered": 1,
        },
    ]


async def test_the_ist_day_boundary_is_respected(world: World) -> None:
    """23:30 IST and 00:30 IST fall on different days although they are an hour apart."""
    _, late = await delhivery_parcel(world)
    _, early = await delhivery_parcel(world)
    await scan(world, late, "Delivered", "DL", "23:30:00", day=D)
    await scan(world, early, "Delivered", "DL", "00:30:00", day=D + timedelta(days=1))

    days = {row["date"]: row["delivered"] for row in (await delhivery_section(world))["daily"]}
    assert days == {D.isoformat(): 1, (D + timedelta(days=1)).isoformat(): 1}


async def test_a_parcel_counts_once_on_its_first_scan_only(world: World) -> None:
    _, awb = await delhivery_parcel(world)
    await scan(world, awb, "Delivered", "DL", "10:00:00", day=D)
    await scan(world, awb, "Delivered", "DL", "10:00:01", day=D)  # a later duplicate scan
    await scan(world, awb, "Delivered", "DL", "09:00:00", day=D + timedelta(days=2))
    section = await delhivery_section(world)
    assert section["parcels"]["delivered"] == 1
    assert [r["date"] for r in section["daily"]] == [D.isoformat()]


async def test_a_first_scan_outside_the_range_is_not_counted_by_a_later_repeat(
    world: World,
) -> None:
    _, awb = await delhivery_parcel(world)
    await scan(world, awb, "Delivered", "DL", "10:00:00", day=D - timedelta(days=3))
    await scan(world, awb, "Delivered", "DL", "10:00:00", day=D + timedelta(days=1))
    assert (await delhivery_section(world))["parcels"]["delivered"] == 0


async def test_the_range_filters_each_kind(world: World) -> None:
    _, awb = await delhivery_parcel(world)
    await scan(world, awb, "Delivered", "DL", "10:00:00", day=D)
    assert (await delhivery_section(world, D, D))["parcels"]["delivered"] == 1
    assert (await delhivery_section(world, D + timedelta(days=1), END))["parcels"]["delivered"] == 0


async def test_out_for_delivery_and_in_transit_are_not_deliveries(world: World) -> None:
    _, awb = await delhivery_parcel(world)
    await scan(world, awb, "In Transit", "UD", "08:00:00", day=D)
    await scan(world, awb, "Dispatched", "UD", "09:00:00", day=D)
    assert (await delhivery_section(world))["parcels"] == {
        "delivered": 0,
        "rto_initiated": 0,
        "rto_delivered": 0,
    }


async def test_other_couriers_events_never_appear_in_the_section(world: World) -> None:
    _, awb = await world.parcel(quantity=2)  # a Shiprocket parcel
    await dispatch(world, awb)
    await event(world, awb, "DELIVERED", at(D))
    assert (await delhivery_section(world))["parcels"]["delivered"] == 0


# --- existing figures are untouched, and no stock moves ------------------


async def test_existing_report_figures_are_identical_with_and_without_delhivery(
    world: World,
) -> None:
    _, sr_awb = await world.parcel(quantity=3)
    await dispatch(world, sr_awb)
    await event(world, sr_awb, "DELIVERED", at(D))
    before = await DeliveryReport(world.db).build(date_from=D, date_to=END, include_audit=True)
    state_before = await stock_state(world)

    for kind in range(4):
        _, awb = await delhivery_parcel(world)
        await scan(world, awb, "In Transit", "UD", "08:00:00", day=D)
        await scan(world, awb, "Delivered", "DL", "10:00:00", day=D + timedelta(days=kind % 2))
    _, returned = await delhivery_parcel(world)
    await scan(world, returned, "In Transit", "RT", "08:00:00", day=D)
    await scan(world, returned, "RTO", "DL", "10:00:00", day=D + timedelta(days=2))

    after = await DeliveryReport(world.db).build(date_from=D, date_to=END, include_audit=True)

    assert after["delhivery"]["parcels"] == {
        "delivered": 4,
        "rto_initiated": 1,
        "rto_delivered": 1,
    }
    assert before["delhivery"]["parcels"]["delivered"] == 0
    # `generated_at` is the build time (one-second precision), not report data.
    ignored = {"delhivery", "generated_at"}
    untouched = {k: v for k, v in after.items() if k not in ignored}
    assert untouched == {k: v for k, v in before.items() if k not in ignored}
    assert await stock_state(world) == state_before


async def test_with_automation_on_a_delhivery_parcel_still_creates_no_stock_record(
    world: World,
) -> None:
    shipment_id, awb = await delhivery_parcel(world)
    for status, stype, day in (
        ("In Transit", "UD", D - timedelta(days=1)),
        ("Dispatched", "UD", D - timedelta(days=1)),
        ("Delivered", "DL", D),
    ):
        await scan(world, awb, status, stype, "10:00:00", day=day)
    state_before = await stock_state(world)

    result = await sweep(_TestSessionLocal)

    assert result.get("failed", 0) == 0
    assert await stock_state(world) == state_before
    assert (
        await world.db.scalar(
            select(func.count())
            .select_from(ImsShipmentStock)
            .where(ImsShipmentStock.shipment_id == shipment_id)
        )
        == 0
    )


async def test_excel_export_is_unchanged_with_the_extra_section(world: World) -> None:
    _, awb = await delhivery_parcel(world)
    await scan(world, awb, "Delivered", "DL", "10:00:00", day=D)
    data = await DeliveryReport(world.db).build(date_from=D, date_to=END)
    book = load_workbook(BytesIO(to_xlsx(data)))
    assert book.sheetnames == [
        "Monthly Summary",
        "Product Summary",
        "SKU Breakdown",
        "Daily Summary",
        "Warehouse 402 Reconciliation",
        "Shiprocket SKU Packs",
        "Exceptions",
    ]


# --- Stock Delivered page reads Delhivery events with Delhivery's table ----


async def test_stock_delivered_reads_delhivery_events_by_their_own_status_table(
    world: World,
) -> None:
    shipment_id, awb = await delhivery_parcel(world)
    await scan(world, awb, "Manifested", "UD", "08:00:00", day=D)
    await scan(world, awb, "Dispatched", "UD", "09:00:00", day=D)
    await scan(world, awb, "Delivered", "DL", "10:00:00", day=D)
    await scan(world, awb, "RTO", "DL", "10:00:00", day=D + timedelta(days=5))

    world.db.expire_all()
    events = list(
        (
            await world.db.execute(
                select(ShipmentEvent)
                .where(ShipmentEvent.shipment_id == shipment_id)
                .order_by(ShipmentEvent.event_timestamp)
            )
        ).scalars()
    )
    assert [_event_status(e) for e in events] == [
        ShipmentStatus.PENDING,
        ShipmentStatus.OUT_FOR_DELIVERY,
        ShipmentStatus.DELIVERED,
        ShipmentStatus.RTO_DELIVERED,
    ]
    shipment = await world.db.get(Shipment, shipment_id)
    _, source = _dispatch_date(events, shipment)
    assert source == "first_later_scan"  # Delhivery has no separate pickup scan here
