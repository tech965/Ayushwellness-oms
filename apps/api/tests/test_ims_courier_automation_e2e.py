"""The whole warehouse 402 path through the real HTTP API: a Shiprocket webhook
comes in, staff review it, and the result is read back from Inventory History.
Automation is switched on only inside the test, against isolated test data."""

from __future__ import annotations

from app.core.config import settings
from app.integrations.shiprocket.normalizer import TRACKING_NORMALIZER
from app.models.enums import ShipmentStatus, WebhookEventStatus
from app.models.ims import ImsBalance, ImsLedger
from app.models.integration import Integration, IntegrationCode, IntegrationType, WebhookEvent
from app.models.shipment import Shipment
from app.services.shiprocket_webhook_service import ShiprocketWebhookService
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.ims_shipment_stock_helpers import World, activate, courier_time, hold_automatic_rto

HOOK = "/api/v1/webhooks/shiprocket/tracking"
SHIP = "/api/v1/ims/shipment-stock"
SECRET = "test-secret"


async def _setup(db: AsyncSession, monkeypatch) -> World:
    activate(monkeypatch)
    hold_automatic_rto(monkeypatch)
    monkeypatch.setattr(settings, "SHIPROCKET_WEBHOOK_SECRET", SECRET)
    db.add(
        Integration(
            code=IntegrationCode.SHIPROCKET,
            name="Shiprocket",
            type=IntegrationType.COURIER,
            enabled=True,
        )
    )
    await db.commit()
    return await World(db).setup()


async def _post(client, awb: str, status: str, hours: float, **extra) -> None:
    body = {"awb": awb, "current_status": status, "current_timestamp": courier_time(hours), **extra}
    response = await client.post(HOOK, json=body, headers={"X-Api-Key": SECRET})
    assert response.status_code == 200, response.text


async def _data(response) -> dict:
    assert response.status_code == 200, response.text
    return response.json()["data"]


async def _reconciles(db: AsyncSession) -> None:
    """Every balance equals the sum of its ledger rows."""
    ledger = dict(
        ((row[0], row[1]), int(row[2]))
        for row in (
            await db.execute(
                select(
                    ImsLedger.warehouse_id, ImsLedger.item_id, func.sum(ImsLedger.quantity_delta)
                ).group_by(ImsLedger.warehouse_id, ImsLedger.item_id)
            )
        ).all()
    )
    balances = (
        await db.execute(select(ImsBalance.warehouse_id, ImsBalance.item_id, ImsBalance.quantity))
    ).all()
    for warehouse_id, item_id, quantity in balances:
        assert ledger.get((warehouse_id, item_id), 0) == int(quantity)


async def test_webhook_to_inventory_history_and_back_again(
    db_session: AsyncSession, make_authenticated_client, monkeypatch
) -> None:
    world = await _setup(db_session, monkeypatch)
    await world.item("SKU-A", stock=20)
    await world.approve("SKU-A", ("SKU-A", 1))
    order_id, rows = await world.order(("SKU-A", 5))
    first, first_awb = await world.shipment(order_id)
    # The order is split: Shiprocket already has its second shipment (no AWB yet),
    # so the first parcel's contents cannot be taken from the order.
    db_session.add(Shipment(order_id=order_id, source_system="shiprocket", external_id="SR-SECOND"))
    await db_session.commit()
    client = await make_authenticated_client(
        db_session, permission_codes=["ims.read", "ims.stock.write", "ims.manage"]
    )

    # Picked up before anyone confirmed the parcel: held, nothing moves.
    await _post(client, first_awb, "PICKED UP", 24)
    assert await world.balance("SKU-A") == 20
    data = await _data(await client.get(f"{SHIP}/activity"))
    assert [p["awb"] for p in data["pending_contents"]] == [first_awb]
    assert data["courier_events"][0]["order_number"]

    # Staff confirm a partial parcel (3 of 5); the held deduction applies once.
    await _data(
        await client.put(
            f"{SHIP}/shipments/{first}/contents",
            json={
                "lines": [{"order_item_id": str(rows["SKU-A"]), "quantity": 3}],
                "parcel_checked": True,
                "warehouse_id": str(world.w402),
            },
        )
    )
    assert await world.balance("SKU-A") == 17
    await _post(client, first_awb, "PICKED UP", 24)  # identical repeat
    await _post(client, first_awb, "OUT FOR DELIVERY", 31)  # a later scan
    assert await world.balance("SKU-A") == 17
    data = await _data(await client.get(f"{SHIP}/activity"))
    assert data["counts"]["duplicates_7_days"] == 1
    assert data["counts"]["deductions"] == 1
    assert data["pending_contents"] == []

    history = await _data(await client.get("/api/v1/ims/ledger?movement_type=shipment_out"))
    assert history["total_items"] == 1
    row = history["items"][0]
    assert row["quantity_delta"] == -3
    assert row["warehouse"]["code"] == "402"
    assert row["item"]["sku"] == "SKU-A"
    assert row["reference_no"].startswith("SHP-")
    assert row["occurred_at"]
    assert row["shipment"]["awb"] == first_awb
    assert row["shipment"]["order_number"]
    assert row["shipment"]["courier_status"] == "Picked up by courier"
    assert row["shipment"]["courier_event_at"]
    assert row["shipment"]["sold_skus"] == ["SKU-A"]

    # The second parcel of the split order arrives under an AWB the OMS does
    # not know. It must not be applied to the first parcel.
    number = row["shipment"]["order_number"]
    await _post(client, "SECOND-AWB", "PICKED UP", 40, order_id=number)
    await _post(client, "SECOND-AWB", "OUT FOR DELIVERY", 44, order_id=number)
    assert await world.balance("SKU-A") == 17
    data = await _data(await client.get(f"{SHIP}/activity"))
    [waiting] = data["unmatched"]
    assert (waiting["awb"], waiting["deliveries"], waiting["reason"]) == (
        "SECOND-AWB",
        2,
        "ambiguous_multiple_shipments_for_order",
    )

    linked = await _data(
        await client.post(
            f"{SHIP}/webhooks/{waiting['webhook_event_id']}/link",
            json={"order_number": number, "new_parcel": True, "confirmed": True},
        )
    )
    assert (linked["applied"], linked["unmatched"], linked["failed"]) == (2, 0, 0)
    assert await world.balance("SKU-A") == 17  # linking moves no stock
    second = linked["shipment_id"]
    too_many = await client.put(
        f"{SHIP}/shipments/{second}/contents",
        json={
            "lines": [{"order_item_id": str(rows["SKU-A"]), "quantity": 3}],
            "parcel_checked": True,
            "warehouse_id": str(world.w402),
        },
    )
    assert too_many.status_code == 409
    await _data(
        await client.put(
            f"{SHIP}/shipments/{second}/contents",
            json={
                "lines": [{"order_item_id": str(rows["SKU-A"]), "quantity": 2}],
                "parcel_checked": True,
                "warehouse_id": str(world.w402),
            },
        )
    )
    assert await world.balance("SKU-A") == 15

    # RTO Delivered alone restores nothing; one staff receipt restores sellable.
    await _post(client, first_awb, "RTO DELIVERED", 90)
    assert await world.balance("SKU-A") == 15
    data = await _data(await client.get(f"{SHIP}/activity"))
    assert [p["shipment_id"] for p in data["pending_returns"]] == [str(first)]
    detail = await _data(await client.get(f"{SHIP}/shipments/{first}"))
    receipt = {
        "lines": [
            {
                "movement_id": detail["movements"][0]["movement_id"],
                "sellable_quantity": 1,
                "damaged_quantity": 1,
            }
        ],
        "physically_received": True,
        "warehouse_id": str(world.w402),
    }
    await _data(await client.post(f"{SHIP}/shipments/{first}/return-receipt", json=receipt))
    again = await client.post(f"{SHIP}/shipments/{first}/return-receipt", json=receipt)
    assert again.status_code == 409
    assert await world.balance("SKU-A") == 16
    restored = await _data(await client.get("/api/v1/ims/ledger?movement_type=shipment_return_in"))
    [back] = restored["items"]
    assert back["quantity_delta"] == 1
    assert back["actor"]
    assert back["shipment"]["courier_status"].startswith("RTO Delivered")
    data = await _data(await client.get(f"{SHIP}/activity"))
    assert data["pending_returns"] == []
    assert data["counts"]["restorations"] == 1
    await _reconciles(db_session)


async def test_a_failed_delivery_is_processed_when_the_courier_retries(
    db_session: AsyncSession, make_authenticated_client, monkeypatch
) -> None:
    world = await _setup(db_session, monkeypatch)
    await world.item("SKU-A", stock=5)
    await world.approve("SKU-A", ("SKU-A", 1))
    _, awb = await world.parcel("SKU-A", 2)
    client = await make_authenticated_client(db_session, permission_codes=["ims.read"])
    await _post(client, awb, "PICKED UP", 24)

    real = ShiprocketWebhookService.apply_tracking_webhook

    async def broken(self, payload, **kwargs):
        raise RuntimeError("database went away")

    monkeypatch.setattr(ShiprocketWebhookService, "apply_tracking_webhook", broken)
    body = {"awb": awb, "current_status": "OUT FOR DELIVERY", "current_timestamp": courier_time(30)}
    headers = {"X-Api-Key": SECRET}
    assert (await client.post(HOOK, json=body, headers=headers)).status_code == 500
    data = await _data(await client.get(f"{SHIP}/activity"))
    assert data["counts"]["failed"] == 1

    monkeypatch.setattr(ShiprocketWebhookService, "apply_tracking_webhook", real)
    assert (await client.post(HOOK, json=body, headers=headers)).status_code == 200
    assert await world.balance("SKU-A") == 3
    statuses = (await db_session.execute(select(WebhookEvent.status))).scalars().all()
    assert WebhookEventStatus.FAILED not in statuses


async def test_review_actions_need_permission_and_never_move_an_awb(
    db_session: AsyncSession, make_authenticated_client, monkeypatch
) -> None:
    world = await _setup(db_session, monkeypatch)
    order_id, _ = await world.order(("SKU-A", 1))
    await world.shipment(order_id, "TAKEN-AWB")
    client = await make_authenticated_client(db_session, permission_codes=["ims.read"])
    await _post(client, "NOBODY-AWB", "OUT FOR DELIVERY", 30)
    [waiting] = (await _data(await client.get(f"{SHIP}/activity")))["unmatched"]
    url = f"{SHIP}/webhooks/{waiting['webhook_event_id']}"
    assert (await client.post(f"{url}/retry")).status_code == 403
    assert (
        await client.post(
            f"{url}/link", json={"order_number": "x", "new_parcel": True, "confirmed": True}
        )
    ).status_code == 403

    boss = await make_authenticated_client(
        db_session,
        email="boss@example.com",
        permission_codes=["ims.read", "ims.stock.write", "ims.manage"],
    )
    unconfirmed = await boss.post(
        f"{url}/link", json={"order_number": "x", "new_parcel": True, "confirmed": False}
    )
    assert unconfirmed.status_code == 422
    unknown = await boss.post(
        f"{url}/link", json={"order_number": "nope", "new_parcel": True, "confirmed": True}
    )
    assert unknown.status_code == 404
    retried = await _data(await boss.post(f"{url}/retry"))
    assert (retried["applied"], retried["unmatched"]) == (0, 1)
    count = await db_session.scalar(select(func.count()).select_from(Shipment))
    assert count == 1


def test_a_polled_scan_is_read_from_shiprockets_label_not_the_carrier_code() -> None:
    scan = {
        "date": "2026-12-01 09:00:00",
        "status": "X-DDD3FD",
        "activity": "Out for delivery",
        "sr-status": "17",
        "sr-status-label": "OUT FOR DELIVERY",
    }
    normalized = TRACKING_NORMALIZER.normalize_event(scan)
    assert normalized["mapped_status"] == ShipmentStatus.OUT_FOR_DELIVERY
    assert normalized["status"] == "OUT FOR DELIVERY"
    underscored = TRACKING_NORMALIZER.normalize_event({**scan, "sr-status-label": "RTO_DELIVERED"})
    assert underscored["mapped_status"] == ShipmentStatus.RTO_DELIVERED
    unknown = TRACKING_NORMALIZER.normalize_event({**scan, "sr-status-label": "NA"})
    assert (unknown["status"], unknown["mapped_status"]) == ("X-DDD3FD", None)
