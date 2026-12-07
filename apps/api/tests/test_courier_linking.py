"""Staff linking and unlinking of an unmatched Shiprocket AWB."""

from __future__ import annotations

from app.integrations.entity_sync import ENTITY_UPSERT_HANDLERS
from app.models.audit_log import AuditLog
from app.models.enums import OrderStatus, ShipmentStatus
from app.models.mixins import SourceSystem
from app.models.order import Order
from app.models.shipment import Shipment, ShipmentEvent
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.ims_shipment_stock_helpers import World
from tests.test_ims_courier_automation_e2e import SHIP, _data, _post, _setup

STAFF = ["ims.read", "ims.stock.write", "ims.manage"]


async def _number(db: AsyncSession, order_id) -> str:
    return await db.scalar(select(Order.order_number).where(Order.id == order_id))


async def _blank(db: AsyncSession, order_id, reference: str, **fields):
    shipment = Shipment(
        order_id=order_id, source_system="shiprocket", external_id=reference, **fields
    )
    db.add(shipment)
    await db.commit()
    return shipment.id


async def _shipment(db: AsyncSession, shipment_id) -> Shipment:
    return (
        await db.execute(
            select(Shipment)
            .where(Shipment.id == shipment_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()


async def _waiting(client, awb: str) -> str:
    data = await _data(await client.get(f"{SHIP}/activity"))
    [row] = [u for u in data["unmatched"] if u["awb"] == awb]
    return row["webhook_event_id"]


async def _scenario(db: AsyncSession, make_client, monkeypatch):
    """A split order: one parcel with an AWB, one without, contents confirmed on
    the one without."""
    world = await _setup(db, monkeypatch)
    await world.item("SKU-A", stock=20)
    await world.approve("SKU-A", ("SKU-A", 1))
    order_id, rows = await world.order(("SKU-A", 6))
    first, _ = await world.shipment(order_id, "AWB-FIRST")
    blank = await _blank(db, order_id, "SR-BLANK")
    await world.confirm(blank, {rows["SKU-A"]: 4})
    number = await _number(db, order_id)
    client = await make_client(db, permission_codes=STAFF)
    await _post(client, "AWB-NEW", "PICKED UP", 40, order_id=number)
    await _post(client, "AWB-NEW", "OUT FOR DELIVERY", 44, order_id=number)
    return world, client, order_id, rows, first, blank, number


async def test_staff_see_every_shipment_and_why_it_cannot_be_chosen(
    db_session: AsyncSession, make_authenticated_client, monkeypatch
) -> None:
    world, client, order_id, _, first, blank, number = await _scenario(
        db_session, make_authenticated_client, monkeypatch
    )
    cancelled = await _blank(
        db_session, order_id, "SR-GONE", current_status=ShipmentStatus.CANCELLED
    )
    event = await _waiting(client, "AWB-NEW")
    data = await _data(
        await client.get(
            f"{SHIP}/webhooks/{event}/link-candidates", params={"order_number": number}
        )
    )
    assert (data["awb"], data["order"]["order_number"]) == ("AWB-NEW", number)
    assert data["order_items"][0]["quantity"] == 6
    by_id = {row["shipment_id"]: row for row in data["shipments"]}
    assert by_id[str(blank)]["selectable"]
    assert by_id[str(blank)]["contents"] == [{"sku": "SKU-A", "quantity": 4}]
    assert by_id[str(blank)]["reference"] == "SR-BLANK"
    assert "AWB-FIRST" in by_id[str(first)]["why_not"]
    assert "cancelled" in by_id[str(cancelled)]["why_not"]

    link = f"{SHIP}/webhooks/{event}/link"
    base = {"order_number": number, "confirmed": True}
    assert (await client.post(link, json=base)).status_code == 422  # nothing chosen
    both = {**base, "shipment_id": str(blank), "new_parcel": True}
    assert (await client.post(link, json=both)).status_code == 422
    for wrong in (first, cancelled):
        refused = await client.post(link, json={**base, "shipment_id": str(wrong)})
        assert refused.status_code == 409
    assert await world.balance("SKU-A") == 20


async def test_linking_clears_the_earlier_confirmation_and_moves_no_stock(
    db_session: AsyncSession, make_authenticated_client, monkeypatch
) -> None:
    world, client, _, rows, _, blank, number = await _scenario(
        db_session, make_authenticated_client, monkeypatch
    )
    # The automatic match refuses a confirmed parcel that never had an AWB.
    data = await _data(await client.get(f"{SHIP}/activity"))
    assert data["unmatched"][0]["reason"] in (
        "awb_new_for_confirmed_parcel",
        "ambiguous_multiple_shipments_for_order",
    )
    event = await _waiting(client, "AWB-NEW")
    linked = await _data(
        await client.post(
            f"{SHIP}/webhooks/{event}/link",
            json={"order_number": number, "shipment_id": str(blank), "confirmed": True},
        )
    )
    assert linked["applied"] == 2
    assert linked["contents_cleared"] == [{"sku": "SKU-A", "quantity": 4}]
    assert await world.balance("SKU-A") == 20
    assert await world.status(blank) == ("blocked", "contents_unconfirmed")

    await world.confirm(blank, {rows["SKU-A"]: 4})  # staff confirm again, knowingly
    assert await world.balance("SKU-A") == 16

    refused = await client.post(f"{SHIP}/shipments/{blank}/unlink", json={"reason": "wrong one"})
    assert refused.status_code == 409  # stock has moved
    assert (await _shipment(db_session, blank)).awb == "AWB-NEW"


async def test_unlinking_before_any_deduction_restores_the_parcel_and_keeps_history(
    db_session: AsyncSession, make_authenticated_client, monkeypatch
) -> None:
    world, client, _, _, _, blank, number = await _scenario(
        db_session, make_authenticated_client, monkeypatch
    )
    event = await _waiting(client, "AWB-NEW")
    await _data(
        await client.post(
            f"{SHIP}/webhooks/{event}/link",
            json={"order_number": number, "shipment_id": str(blank), "confirmed": True},
        )
    )
    data = await _data(await client.get(f"{SHIP}/activity"))
    assert data["linked"][0]["awb"] == "AWB-NEW" and data["linked"][0]["can_unlink"]

    undone = await _data(
        await client.post(f"{SHIP}/shipments/{blank}/unlink", json={"reason": "wrong order"})
    )
    assert (undone["scans_withdrawn"], undone["deliveries_reopened"]) == (2, 2)
    shipment = await _shipment(db_session, blank)
    assert (shipment.awb, shipment.current_status) == (None, ShipmentStatus.PENDING)
    sources = (
        (
            await db_session.execute(
                select(ShipmentEvent.source).where(ShipmentEvent.shipment_id == blank)
            )
        )
        .scalars()
        .all()
    )
    assert sources == ["unlinked:shiprocket_webhook"] * 2  # kept, no longer counted
    actions = (await db_session.execute(select(AuditLog.action))).scalars().all()
    assert "courier.awb_linked" in actions and "courier.awb_unlinked" in actions

    # Linked correctly this time, as its own parcel: the scans are stored again.
    other_order, _ = await world.order(("SKU-A", 1))
    other = await _number(db_session, other_order)
    again = await _data(
        await client.post(
            f"{SHIP}/webhooks/{await _waiting(client, 'AWB-NEW')}/link",
            json={"order_number": other, "new_parcel": True, "confirmed": True},
        )
    )
    assert again["applied"] == 2
    assert (await _shipment(db_session, again["shipment_id"])).order_id == other_order
    assert await world.balance("SKU-A") == 20
    gone = await _data(
        await client.post(
            f"{SHIP}/shipments/{again['shipment_id']}/unlink", json={"reason": "again"}
        )
    )
    assert gone["scans_withdrawn"] == 2
    removed = await _shipment(db_session, again["shipment_id"])
    assert (removed.awb, removed.current_status) == (None, ShipmentStatus.CANCELLED)


async def test_a_cancelled_order_and_another_orders_shipment_are_refused(
    db_session: AsyncSession, make_authenticated_client, monkeypatch
) -> None:
    world, client, order_id, _, _, blank, number = await _scenario(
        db_session, make_authenticated_client, monkeypatch
    )
    other_order, _ = await world.order(("SKU-A", 1))
    other = await _number(db_session, other_order)
    event = await _waiting(client, "AWB-NEW")
    link = f"{SHIP}/webhooks/{event}/link"
    wrong = await client.post(
        link, json={"order_number": other, "shipment_id": str(blank), "confirmed": True}
    )
    assert wrong.status_code == 422
    order = await db_session.get(Order, other_order)
    order.status = OrderStatus.CANCELLED
    await db_session.commit()
    cancelled = await client.post(
        link, json={"order_number": other, "new_parcel": True, "confirmed": True}
    )
    assert cancelled.status_code == 409


async def test_linking_needs_the_manage_permission(
    db_session: AsyncSession, make_authenticated_client, monkeypatch
) -> None:
    _, client, _, _, _, blank, number = await _scenario(
        db_session, make_authenticated_client, monkeypatch
    )
    event = await _waiting(client, "AWB-NEW")
    reader = await make_authenticated_client(
        db_session, email="reader@example.com", permission_codes=["ims.read", "ims.stock.write"]
    )
    url = f"{SHIP}/webhooks/{event}"
    candidates = await reader.get(f"{url}/link-candidates", params={"order_number": number})
    assert candidates.status_code == 403
    body = {"reason": "because"}
    assert (await reader.post(f"{url}/dismiss", json=body)).status_code == 403
    assert (await reader.post(f"{SHIP}/shipments/{blank}/unlink", json=body)).status_code == 403


async def test_the_shipment_sync_adopts_a_parcel_that_was_keyed_by_its_awb(
    db_session: AsyncSession,
) -> None:
    world = await World(db_session).setup()
    order_id, _ = await world.order(("SKU-A", 1))
    shipment_id = await _blank(db_session, order_id, "AWB-ONLY", awb="AWB-ONLY")
    await ENTITY_UPSERT_HANDLERS["shipments"](
        db_session,
        {
            "source_system": SourceSystem.SHIPROCKET,
            "external_id": "SR-99",
            "shiprocket_shipment_id": "SR-99",
            "awb": "AWB-ONLY",
        },
    )
    shipment = await _shipment(db_session, shipment_id)
    assert (shipment.external_id, shipment.shiprocket_shipment_id) == ("SR-99", "SR-99")
