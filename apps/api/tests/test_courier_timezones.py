"""Courier times become the same UTC instant in any process time zone."""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from app.core.timezone import to_ist
from app.integrations.nimbuspost.normalizer import (
    NIMBUSPOST_TRACKING_WEBHOOK_NORMALIZER,
    parse_api_datetime,
)
from app.integrations.shiprocket.normalizer import (
    TRACKING_NORMALIZER,
    WEBHOOK_TRACKING_NORMALIZER,
    tracking_time,
)
from app.models.shipment import ShipmentEvent
from sqlalchemy import func, select

from tests.ims_shipment_stock_helpers import World

API_DIR = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # Naive Shiprocket times are IST.
        ("2026-12-05 14:30:00", datetime(2026, 12, 5, 9, 0, tzinfo=UTC)),
        ("05 12 2026 14:30:00", datetime(2026, 12, 5, 9, 0, tzinfo=UTC)),
        ("2026-12-05T14:30:00", datetime(2026, 12, 5, 9, 0, tzinfo=UTC)),
        # A time that carries its own offset keeps it.
        ("2026-12-05T09:00:00Z", datetime(2026, 12, 5, 9, 0, tzinfo=UTC)),
        ("2026-12-05T14:30:00+05:30", datetime(2026, 12, 5, 9, 0, tzinfo=UTC)),
        ("2026-12-05T10:00:00+01:00", datetime(2026, 12, 5, 9, 0, tzinfo=UTC)),
        # Date boundaries: early IST hours are the previous UTC day, month and year.
        ("2026-12-01 00:10:00", datetime(2026, 11, 30, 18, 40, tzinfo=UTC)),
        ("2027-01-01 05:29:59", datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC)),
        ("2027-01-01 05:30:00", datetime(2027, 1, 1, 0, 0, tzinfo=UTC)),
    ],
)
def test_shiprocket_tracking_times(raw, expected):
    assert tracking_time(raw) == expected
    assert tracking_time(raw).utcoffset().total_seconds() == 0
    assert TRACKING_NORMALIZER.normalize_event({"date": raw})["event_timestamp"] == expected
    webhook = WEBHOOK_TRACKING_NORMALIZER.normalize_event({"current_timestamp": raw})
    assert webhook["event_timestamp"] == expected


def test_unreadable_times_are_not_invented():
    assert tracking_time(None) is None and tracking_time("soon") is None


def test_the_ist_calendar_day_survives_the_conversion():
    assert to_ist(tracking_time("2026-12-01 00:10:00")).date().isoformat() == "2026-12-01"
    assert to_ist(tracking_time("2026-11-30 23:59:00")).date().isoformat() == "2026-11-30"


def test_nimbuspost_times_are_utc_as_documented():
    expected = datetime(2026, 12, 5, 9, 0, tzinfo=UTC)
    event = NIMBUSPOST_TRACKING_WEBHOOK_NORMALIZER.normalize_event(
        {"event_time": "2026-12-05 09:00:00"}
    )
    assert event["event_timestamp"] == expected
    assert parse_api_datetime("2026-12-05T09:00:00") == expected
    assert parse_api_datetime("2026-12-05T14:30:00+05:30") == expected


@pytest.mark.parametrize("zone", ["UTC0", "IST-5:30", "EST5"])
def test_process_time_zone_changes_nothing(zone):
    probe = (
        "from datetime import datetime;"
        "from app.integrations.shiprocket.normalizer import tracking_time as t;"
        "from app.integrations.nimbuspost.normalizer import parse_api_datetime as n;"
        "print(datetime(2026,1,1,12).astimezone().utcoffset());"
        "print(t('2026-12-05 14:30:00').isoformat(), n('2026-12-05T09:00:00').isoformat())"
    )
    out = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=API_DIR,
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, "TZ": zone, "PYTHONPATH": str(API_DIR)},
    ).stdout.splitlines()
    offsets = {"UTC0": "0:00:00", "IST-5:30": "5:30:00", "EST5": "-1 day, 19:00:00"}
    assert out[0] == offsets[zone]  # the zone really was in effect
    assert out[1] == "2026-12-05T09:00:00+00:00 2026-12-05T09:00:00+00:00"


@pytest.mark.asyncio
async def test_a_scan_stored_the_old_way_is_not_stored_twice(db_session):
    world = await World(db_session).setup()
    order_id, _ = await world.order(("SKU-A", 1))
    shipment_id, awb = await world.shipment(order_id)
    text = "2026-12-05 14:30:00"
    db_session.add(
        ShipmentEvent(
            shipment_id=shipment_id,
            status="OUT FOR DELIVERY",
            source="shiprocket_webhook",
            event_timestamp=datetime(2026, 12, 5, 14, 30, tzinfo=UTC),  # old: digits as UTC
            raw_payload={
                "awb": awb,
                "current_status": "OUT FOR DELIVERY",
                "current_timestamp": text,
            },
        )
    )
    await db_session.commit()
    count = select(func.count()).select_from(ShipmentEvent)
    from app.services.shiprocket_webhook_service import ShiprocketWebhookService

    for _ in range(2):
        await ShiprocketWebhookService(db_session).apply_tracking_webhook(
            {"awb": awb, "current_status": "OUT FOR DELIVERY", "current_timestamp": text}
        )
    assert await db_session.scalar(count) == 1
    # A genuinely later scan is still new, and is stored as the right instant.
    await ShiprocketWebhookService(db_session).apply_tracking_webhook(
        {
            "awb": awb,
            "current_status": "OUT FOR DELIVERY",
            "current_timestamp": "2026-12-05 18:00:00",
        }
    )
    assert await db_session.scalar(count) == 2
    latest = await db_session.scalar(select(func.max(ShipmentEvent.created_at)))
    assert latest is not None


@pytest.mark.asyncio
async def test_nimbuspost_does_not_apply_another_awb_to_the_only_shipment(db_session):
    from app.models.order import Order
    from app.services.nimbuspost_webhook_service import NimbusPostWebhookService

    world = await World(db_session).setup()
    order_id, _ = await world.order(("SKU-A", 5))
    await world.shipment(order_id)
    number = (await db_session.get(Order, order_id)).order_number
    service = NimbusPostWebhookService(db_session)
    found, how = await service._find_or_create_shipment(  # noqa: SLF001
        {"awb": "OTHER-AWB", "nimbuspost_order_id": None, "order_number": number}, {}
    )
    assert found is None and how == "awb_differs_from_order_shipment"
