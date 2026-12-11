"""Warehouse 402 stock driven by real-format NimbusPost v2 webhooks, plus the
auditable movement history. Payload fields follow NimbusPost's documented
23-key B2C body."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import timedelta

import pytest
from app.core.config import settings
from app.models.enums import IntegrationStatus, IntegrationType, ShipmentStatus
from app.models.integration import Integration, WebhookEvent
from app.models.rto import RTO
from app.services.ims_shipment_stock_service import ShipmentStockService, scan_status, sweep
from app.services.nimbuspost_webhook_service import NimbusPostWebhookService
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.conftest import _TestSessionLocal
from tests.ims_shipment_stock_helpers import START, World, activate, hold_automatic_rto

pytestmark = pytest.mark.asyncio

STATUS_TEXT = {
    "PP": "pending pickup", "PKD": "picked", "IT": "in transit", "OFD": "out for delivery",
    "DL": "delivered", "EX": "exception", "RT": "rto initiated", "RT-IT": "rto in transit",
    "RT-OFD": "rto out for delivery", "RT-UD": "rto ud", "RT-DL": "rto delivered",
    "CAN": "cancelled", "DG": "damaged", "LT": "lost",
}


def payload(awb: str, code: str, hours: float | None, **extra) -> dict:
    body = dict.fromkeys(
        ("id", "order_id", "order_number", "created", "location", "message", "rto_awb", "edd",
         "payment_type", "courier_id", "courier_name", "pickup_date", "rto_initiate_date",
         "delivered_date", "shipped_date", "warehouse_id", "rto_warehouse_id", "rto_status",
         "shipment_info"), "")
    body.update(
        awb_number=awb, status_code=code, status=STATUS_TEXT.get(code, code),
        event_time="" if hours is None
        else (START + timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S"), **extra)
    return body


async def send(db: AsyncSession, awb: str, code: str, hours: float | None) -> None:
    await NimbusPostWebhookService(db).apply_tracking_webhook(payload(awb, code, hours))


async def travel(w: World, awb: str, *codes: str, first_hour: float = 24) -> None:
    for offset, code in enumerate(codes):
        await send(w.db, awb, code, first_hour + offset)


@pytest.fixture(autouse=True)
def _active(monkeypatch):
    activate(monkeypatch)
    hold_automatic_rto(monkeypatch)


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await World(db_session).setup()
    await w.item("SKU-A", stock=100, other_stock=50)
    await w.item("SKU-B", stock=40)
    await w.approve("SKU-A", ("SKU-A", 3))
    await w.approve("SKU-B", ("SKU-B", 1))
    return w


async def nimbus_parcel(w: World, *lines: tuple[str, int]):
    """A NimbusPost shipment for an OMS order, with staff-confirmed contents."""
    from app.models.shipment import Shipment

    lines = lines or (("SKU-A", 2),)
    order_id, rows = await w.order(*lines)
    awb = f"NP{order_id.hex[:12].upper()}"
    shipment = Shipment(order_id=order_id, awb=awb, source_system="nimbuspost", external_id=awb)
    w.db.add(shipment)
    await w.db.commit()
    await w.confirm(shipment.id, {rows[sku]: n for sku, n in lines})
    return shipment.id, awb, order_id


async def test_pickup_deducts_multiple_products_once_despite_repeats(world: World):
    shipment_id, awb, _ = await nimbus_parcel(world, ("SKU-A", 2), ("SKU-B", 5))
    await travel(world, awb, "PP", "PF", "PEX")
    assert (await world.balance("SKU-A"), await world.balance("SKU-B")) == (100, 40)

    for hours in (48, 48, 48, 55, 60):  # repeats and later pickup scans
        await send(world.db, awb, "PKD", hours)
    await travel(world, awb, "IT", "OFD", "EX", "DL", first_hour=70)
    for _ in range(3):
        await ShipmentStockService(world.db).reconcile(shipment_id)
    await sweep(_TestSessionLocal)

    assert (await world.balance("SKU-A"), await world.balance("SKU-B")) == (94, 35)
    assert await world.balance("SKU-A", world.w251) == 50
    assert len(await world.movements(shipment_id)) == 2
    assert await world.shipment_ledger_rows() == 2


@pytest.mark.parametrize(
    "code", ["PP", "PF", "PEX", "IT", "RAD", "EX", "DL", "DG", "LT", "UNK", "NEWCODE"]
)
async def test_no_status_but_pickup_deducts(world: World, code):
    _, awb, _ = await nimbus_parcel(world)
    await send(world.db, awb, code, 48)
    await sweep(_TestSessionLocal)
    assert await world.balance("SKU-A") == 100


async def test_only_rto_delivered_asks_for_receipt_and_only_staff_restore(world: World):
    shipment_id, awb, _ = await nimbus_parcel(world, ("SKU-A", 4))  # 12 units
    await travel(world, awb, "PKD", "OFD")
    # initiated, in transit, out for return delivery, failed return delivery
    for hours, code in enumerate(("RT", "RT-IT", "RT-OFD", "RT-UD"), start=60):
        await send(world.db, awb, code, hours)
        assert await world.status(shipment_id) == ("deducted", None), code
        assert await world.balance("SKU-A") == 88
    [movement] = await world.movements(shipment_id)
    service = ShipmentStockService(world.db, await world.user())
    receipt = [{"movement_id": movement.id, "sellable_quantity": 7, "damaged_quantity": 2}]
    from app.core.exceptions import ConflictError

    with pytest.raises(ConflictError, match="has not reported RTO Delivered"):
        await service.confirm_return(shipment_id, receipt)

    await send(world.db, awb, "RT-DL", 90)
    await send(world.db, awb, "RT-DL", 90)
    assert await world.status(shipment_id) == ("awaiting_return_verification", "rto_time_unproven")
    assert await world.balance("SKU-A") == 88  # courier status alone restores nothing
    assert (await world.db.execute(select(RTO))).scalar_one().source_system == "nimbuspost"
    # A new request: the rejected one above rolled its session back.
    service = ShipmentStockService(world.db, await world.user())

    await service.confirm_return(shipment_id, receipt)
    assert await world.balance("SKU-A") == 95  # only the 7 sellable
    with pytest.raises(ConflictError, match="already been confirmed"):
        await service.confirm_return(shipment_id, receipt)
    await send(world.db, awb, "RT-DL", 99)
    await sweep(_TestSessionLocal)
    assert await world.balance("SKU-A") == 95


async def test_nimbuspost_utc_times_need_no_margin(world: World):
    shipment_id, awb, _ = await nimbus_parcel(world)
    await send(world.db, awb, "PKD", 1)  # one hour after the start: provably after
    await send(world.db, awb, "OFD", 2)
    assert await world.status(shipment_id) == ("deducted", None)


@pytest.mark.parametrize(
    ("pickup", "expected"),
    [(-24, ("not_eligible", "dispatched_before_start")),
     (None, ("needs_review", "no_reliable_pickup_scan"))],
)
async def test_historical_or_untimed_nimbuspost_parcels_do_not_move(world, pickup, expected):
    shipment_id, awb, _ = await nimbus_parcel(world)
    await send(world.db, awb, "PKD", pickup)  # None: no event_time, stamped "now"
    if pickup is not None:  # a timed OFD would be the fallback trigger
        await send(world.db, awb, "OFD", 48)
    await sweep(_TestSessionLocal)
    assert await world.status(shipment_id) == expected
    assert await world.balance("SKU-A") == 100


async def test_order_updated_cancellation_is_understood(world: World):
    shipment_id, awb, _ = await nimbus_parcel(world)
    body = payload(awb, "", 30)
    body["status"] = "cancelled"
    await NimbusPostWebhookService(world.db).apply_order_updated_webhook(body)
    assert await world.status(shipment_id) == ("cancelled", None)
    assert await world.balance("SKU-A") == 100


async def test_free_text_status_is_not_trusted_without_a_code(world: World):
    from app.models.shipment import ShipmentEvent

    for raw, expected in (
        ({"status_code": "OFD"}, ShipmentStatus.OUT_FOR_DELIVERY),
        ({"status_code": ""}, None),
        ({}, None),
    ):
        event = ShipmentEvent(source="nimbuspost_webhook", status="OUT FOR DELIVERY",
                              raw_payload=raw)
        assert scan_status(event) == expected, raw


async def test_sweep_recovers_a_missed_nimbuspost_update(world: World, monkeypatch):
    shipment_id, awb, _ = await nimbus_parcel(world)
    await send(world.db, awb, "PP", 24)

    async def lost(*_a, **_k):
        return None

    monkeypatch.setattr("app.services.nimbuspost_webhook_service.run_shipment_stock_hook", lost)
    await send(world.db, awb, "PKD", 48)
    assert await world.balance("SKU-A") == 100
    await sweep(_TestSessionLocal)
    assert await world.balance("SKU-A") == 94
    assert (await world.status(shipment_id))[0] == "deducted"


async def test_signed_webhook_route_end_to_end_with_duplicate_deliveries(
    db_session, client, world: World, monkeypatch
):
    monkeypatch.setattr(settings, "NIMBUSPOST_WEBHOOK_SECRET", "test-secret")
    db_session.add(Integration(name="NimbusPost", code="nimbuspost",
                               type=IntegrationType.COURIER, status=IntegrationStatus.CONNECTED))
    await db_session.commit()
    shipment_id, awb, _ = await nimbus_parcel(world)

    async def post(code: str, hours: float, delivery: str, secret: str = "test-secret"):
        raw = json.dumps(payload(awb, code, hours)).encode()
        signature = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        return await client.post(
            "/api/v1/webhooks/couriers/nimbuspost", content=raw,
            headers={"x-nimbus-signature": signature, "x-nimbus-event": "tracking.updated",
                     "x-nimbus-delivery": delivery, "content-type": "application/json"})

    assert (await post("PP", 24, "d1")).status_code == 200
    assert (await post("PKD", 48, "d2", secret="wrong")).status_code == 401
    assert await world.balance("SKU-A") == 100
    for delivery in ("d2", "d2", "d3"):  # same delivery twice, then re-sent anew
        assert (await post("PKD", 48, delivery)).status_code == 200

    assert await world.balance("SKU-A") == 94
    assert len(await world.movements(shipment_id)) == 1
    assert await db_session.scalar(select(func.count()).select_from(WebhookEvent)) == 3


async def test_movement_history_is_a_complete_audit_trail(
    db_session, make_authenticated_client, world: World
):
    shipment_id, awb, order_id = await nimbus_parcel(world, ("SKU-A", 4), ("SKU-B", 2))
    await travel(world, awb, "PKD", "OFD", "RT", "RT-DL")
    moves = {m.ims_item_id: m for m in await world.movements(shipment_id)}
    await ShipmentStockService(world.db, await world.user()).confirm_return(
        shipment_id,
        [{"movement_id": moves[world.items["SKU-A"]].id, "sellable_quantity": 5,
          "damaged_quantity": 1},
         {"movement_id": moves[world.items["SKU-B"]].id, "sellable_quantity": 0,
          "damaged_quantity": 2}],
    )

    reader = await make_authenticated_client(
        db_session, permission_codes=["ims.read"], email="h@x.com")
    url = "/api/v1/ims/shipment-stock/history"
    data = (await reader.get(f"{url}?shipment_id={shipment_id}")).json()["data"]
    rows = {(r["event_type"], r["product_id"]): r for r in data["items"]}
    assert data["total_items"] == 3  # two deductions, one restoration

    out = rows[("shipment_out", str(world.items["SKU-A"]))]
    assert (out["quantity"], out["quantity_change"], out["previous_stock"], out["new_stock"]) == (
        12, -12, 100, 88)
    assert (out["order_id"], out["awb"], out["warehouse_code"], out["trigger"]) == (
        str(order_id), awb, "402", "nimbuspost_webhook")
    assert out["skus"] == ["SKU-A"] and out["occurred_at"] and out["courier_event_at"]
    back = rows[("shipment_return_in", str(world.items["SKU-A"]))]
    assert (back["quantity"], back["previous_stock"], back["new_stock"]) == (5, 88, 93)
    assert back["trigger"] == "staff_return_receipt" and back["actor"] == "Staff"
    assert ("shipment_return_in", str(world.items["SKU-B"])) not in rows  # nothing sellable

    assert (await reader.get(f"{url}?q={awb}")).json()["data"]["total_items"] == 3
    assert (await reader.get(f"{url}?q=nothing")).json()["data"]["total_items"] == 0
    outsider = await make_authenticated_client(
        db_session, permission_codes=["orders.read"], email="n@x.com")
    assert (await outsider.get(url)).status_code == 403


async def test_nimbuspost_shipments_can_be_found_and_confirmed(world: World):
    shipment_id, awb, _ = await nimbus_parcel(world)
    found = await ShipmentStockService(world.db).lookup(awb)
    assert [f["shipment_id"] for f in found] == [str(shipment_id)]
    detail = await ShipmentStockService(world.db).detail(shipment_id)
    assert detail["contents_confirmed_at"]
