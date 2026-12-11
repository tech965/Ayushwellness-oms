"""Deduction on courier pickup, and NimbusPost returns under a separate return AWB.

Real webhook and tracking-refresh services; NimbusPost bodies follow its
documented 23-key format. Return AWB tests run with OMS box inventory
automation OFF, which is the application default. Test data only.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid

import pytest
from app.core.config import settings
from app.core.exceptions import ConflictError
from app.integrations.shiprocket.sync import refresh_tracking
from app.models.enums import (
    IntegrationStatus,
    IntegrationType,
    ShipmentStatus,
    SyncJobStatus,
    SyncType,
)
from app.models.ims import ImsBalance, ImsLedger
from app.models.integration import Integration, SyncJob, WebhookEvent
from app.models.rto import RTO
from app.models.shipment import Shipment, ShipmentEvent
from app.models.shipment_return_awb import ShipmentReturnAwb
from app.services import return_awb_service
from app.services.ims_shipment_stock_service import (
    ShipmentStockService,
    scan_status,
    sweep,
    unrecognised_status,
)
from app.services.nimbuspost_webhook_service import NimbusPostWebhookService
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.conftest import _TestSessionLocal
from tests.ims_shipment_stock_helpers import World, activate, courier_time, hold_automatic_rto
from tests.test_ims_shipment_stock_nimbuspost import payload
from tests.test_nimbuspost_sync import FakeNimbus, record, run, scan

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _tracking_only(monkeypatch, _box_inventory_automation_on):
    activate(monkeypatch)
    hold_automatic_rto(monkeypatch)
    monkeypatch.setattr(settings, "OMS_BOX_INVENTORY_AUTOMATION_ENABLED", False)


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await World(db_session).setup()
    await w.item("SKU-A", stock=100, other_stock=50)
    await w.approve("SKU-A", ("SKU-A", 1))
    return w


async def _count(db: AsyncSession, model, *conditions) -> int:
    return await db.scalar(select(func.count()).select_from(model).where(*conditions))


async def _ledger_matches_balances(db: AsyncSession) -> None:
    ledger = {
        (w, i): int(q)
        for w, i, q in (
            await db.execute(
                select(
                    ImsLedger.warehouse_id, ImsLedger.item_id, func.sum(ImsLedger.quantity_delta)
                ).group_by(ImsLedger.warehouse_id, ImsLedger.item_id)
            )
        ).all()
    }
    for warehouse_id, item_id, quantity in (
        await db.execute(select(ImsBalance.warehouse_id, ImsBalance.item_id, ImsBalance.quantity))
    ).all():
        assert ledger.get((warehouse_id, item_id), 0) == int(quantity)


async def _integration(db: AsyncSession, code: str) -> uuid.UUID:
    row = Integration(
        name=code, code=code, type=IntegrationType.COURIER, status=IntegrationStatus.CONNECTED
    )
    db.add(row)
    await db.commit()
    return row.id


async def _poll(w: World, awb: str, *activities: dict) -> None:
    """One Shiprocket tracking refresh returning these scans."""
    integration = await w.db.scalar(select(Integration.id).where(Integration.code == "shiprocket"))
    integration = integration or await _integration(w.db, "shiprocket")
    job = SyncJob(integration_id=integration, entity_type="tracking", sync_type=SyncType.FULL)
    w.db.add(job)
    await w.db.commit()

    class Adapter:
        async def get_tracking(self, value: str):
            assert value == awb
            return {"tracking_data": {"shipment_track_activities": list(activities)}}

    await refresh_tracking(w.db, job.id, Adapter(), pause_seconds=0)
    job.status = SyncJobStatus.COMPLETED  # one open job per integration at a time
    await w.db.commit()


async def _return(w: World, shipment_id, sellable: int, damaged: int = 0) -> dict:
    [movement] = await w.movements(shipment_id)
    return await ShipmentStockService(w.db, await w.user()).confirm_return(
        shipment_id,
        [{"movement_id": movement.id, "sellable_quantity": sellable, "damaged_quantity": damaged}],
    )


# ------------------------------------------------------------ pickup trigger
@pytest.mark.parametrize("status", ["PICKED UP", "SHIPPED"])
async def test_either_shiprocket_handover_status_deducts_once(world: World, status):
    shipment_id, awb = await world.parcel(quantity=2)
    await world.webhook(awb, status, 24)

    assert await world.balance("SKU-A") == 98
    assert await world.status(shipment_id) == ("deducted", None)


async def test_webhook_polling_retries_and_later_scans_deduct_only_once(world: World):
    shipment_id, awb = await world.parcel(quantity=3)
    picked = {"id": "1", "status": "PICKED UP", "date": courier_time(24)}
    await _poll(world, awb, picked)
    assert await world.balance("SKU-A") == 97  # polling alone deducts

    for status, hours in (("PICKED UP", 24), ("PICKED UP", 24), ("SHIPPED", 26)):
        await world.webhook(awb, status, hours)
    await _poll(world, awb, picked, {"id": "2", "status": "SHIPPED", "date": courier_time(26)})
    await world.travel(awb, "IN TRANSIT", "OUT FOR DELIVERY", "DELIVERED", first_hour=40)
    for _ in range(3):
        await ShipmentStockService(world.db).reconcile(shipment_id)
    await sweep(_TestSessionLocal)

    assert await world.balance("SKU-A") == 97
    assert len(await world.movements(shipment_id)) == 1
    assert await world.shipment_ledger_rows() == 1
    await _ledger_matches_balances(world.db)


async def test_statuses_before_handover_neither_deduct_nor_raise_a_review(world: World):
    shipment_id, awb = await world.parcel()
    await world.travel(awb, "NEW", "PICKUP SCHEDULED", "PICKUP GENERATED", "OUT FOR PICKUP")

    state = await world.state(shipment_id)
    assert state is None or state.status == "awaiting_trigger"
    assert await world.balance("SKU-A") == 100


async def test_an_unrecognised_status_is_held_until_a_real_pickup(world: World):
    shipment_id, awb = await world.parcel(quantity=2)
    await world.webhook(awb, "HANDED SOMEWHERE", 24)

    state = await world.state(shipment_id)
    assert (state.status, state.reason_code) == ("needs_review", "unrecognised_courier_status")
    assert state.reason_detail == {"statuses": ["HANDED SOMEWHERE"]}
    assert await world.balance("SKU-A") == 100

    await world.webhook(awb, "PICKED UP", 30)
    assert await world.status(shipment_id) == ("deducted", None)
    assert await world.balance("SKU-A") == 98


async def test_a_carrier_code_never_overrides_an_unknown_shiprocket_label(world: World):
    shipment_id, awb = await world.parcel()
    await _poll(
        world,
        awb,
        {"id": "1", "status": "SHIPPED", "sr-status-label": "SOMETHING NEW",
         "date": courier_time(24)},
    )

    assert await world.balance("SKU-A") == 100
    assert await world.status(shipment_id) == ("needs_review", "unrecognised_courier_status")


@pytest.mark.parametrize(
    ("code", "meaning"),
    [
        # NimbusPost Partner API v2, "Tracking statuses".
        ("PP", ShipmentStatus.PENDING),
        ("PKD", ShipmentStatus.PICKED_UP),
        ("PF", ShipmentStatus.PENDING),
        ("PEX", ShipmentStatus.PENDING),
        ("IT", ShipmentStatus.IN_TRANSIT),
        ("RAD", ShipmentStatus.IN_TRANSIT),
        ("OFD", ShipmentStatus.OUT_FOR_DELIVERY),
        ("DL", ShipmentStatus.DELIVERED),
        ("EX", ShipmentStatus.NDR),
        ("RT", ShipmentStatus.RTO_INITIATED),
        ("RT-IT", ShipmentStatus.RTO_INITIATED),
        ("RT-OFD", ShipmentStatus.RTO_INITIATED),
        ("RT-UD", ShipmentStatus.RTO_INITIATED),
        ("RT-DL", ShipmentStatus.RTO_DELIVERED),
        ("CAN", ShipmentStatus.CANCELLED),
        ("DG", None),
        ("LT", None),
        ("UNK", None),
    ],
)
async def test_documented_nimbuspost_codes(code, meaning):
    event = ShipmentEvent(
        source="nimbuspost_webhook", status="x", raw_payload={"status_code": code}
    )
    assert scan_status(event) == meaning
    assert unrecognised_status(event) == (code if meaning is None else None)


async def test_unknown_nimbuspost_code_is_held_for_review(world: World):
    order_id, rows = await world.order(("SKU-A", 2))
    shipment = Shipment(order_id=order_id, awb="NPUNK", source_system="nimbuspost",
                        external_id="NPUNK")
    world.db.add(shipment)
    await world.db.commit()
    await world.confirm(shipment.id, {rows["SKU-A"]: 2})

    await NimbusPostWebhookService(world.db).apply_tracking_webhook(payload("NPUNK", "UNK", 24))

    assert await world.status(shipment.id) == ("needs_review", "unrecognised_courier_status")
    assert await world.balance("SKU-A") == 100


async def test_split_shipments_deduct_and_restore_only_their_own_parcel(world: World):
    order_id, rows = await world.order(("SKU-A", 5))
    first, first_awb = await world.shipment(order_id)
    second, second_awb = await world.shipment(order_id)
    await world.confirm(first, {rows["SKU-A"]: 3})
    await world.confirm(second, {rows["SKU-A"]: 2})

    await world.webhook(first_awb, "PICKED UP", 24)
    await world.webhook(first_awb, "PICKED UP", 24)
    assert await world.balance("SKU-A") == 97
    await world.webhook(second_awb, "PICKED UP", 25)
    assert await world.balance("SKU-A") == 95

    await world.webhook(second_awb, "RTO DELIVERED", 90)
    with pytest.raises(ConflictError, match="has not reported RTO Delivered"):
        await _return(world, first, 3)
    await _return(world, second, 1, 1)

    assert await world.balance("SKU-A") == 96
    assert await world.status(first) == ("deducted", None)
    await _ledger_matches_balances(world.db)


# ------------------------------------------------- NimbusPost return AWB
async def _np(w: World, awb: str, quantity: int = 4, *, nimbus_id: str | None = None, order=None):
    """A picked-up (so deducted) NimbusPost parcel with confirmed contents."""
    if order is None:
        order = await w.order(("SKU-A", quantity))
    order_id, rows = order
    shipment = Shipment(
        order_id=order_id, awb=awb, source_system="nimbuspost", external_id=nimbus_id or awb
    )
    w.db.add(shipment)
    await w.db.commit()
    shipment_id = shipment.id
    await w.confirm(shipment_id, {rows["SKU-A"]: quantity})
    await _np_send(w, awb, "PKD", 24, order_id=nimbus_id or "")
    return shipment_id


async def _np_send(w: World, awb: str, code: str, hours: float, **extra):
    return await NimbusPostWebhookService(w.db).apply_tracking_webhook(
        payload(awb, code, hours, **extra)
    )


async def _awb(w: World, shipment_id) -> str:
    return (await w.db.get(Shipment, shipment_id, populate_existing=True)).awb


async def test_return_awb_full_cycle_with_partial_sellable_quantity(world: World):
    shipment_id = await _np(world, "FWD1", 4)
    assert await world.balance("SKU-A") == 96

    await _np_send(world, "FWD1", "RT", 40, rto_awb="RET1")
    await _np_send(world, "FWD1", "RT", 40, rto_awb="RET1")  # repeat
    for code, hours in (("RT-IT", 50), ("RT-DL", 60), ("RT-DL", 60), ("RT-DL", 61)):
        result = await _np_send(world, "RET1", code, hours, rto_awb="RET1")
        assert (result.matched, result.shipment_id) == (True, shipment_id)

    assert await world.status(shipment_id) == ("awaiting_return_verification", "rto_time_unproven")
    assert await world.balance("SKU-A") == 96  # courier status alone restores nothing
    assert await _awb(world, shipment_id) == "FWD1"
    assert await _count(world.db, Shipment) == 1
    assert await _count(world.db, ShipmentReturnAwb) == 1
    assert await _count(world.db, RTO) == 0  # tracking-only: no OMS box record needed

    await _return(world, shipment_id, 2, 1)  # 2 sellable, 1 damaged, 1 missing
    assert await world.balance("SKU-A") == 98
    with pytest.raises(ConflictError, match="already been confirmed"):
        await _return(world, shipment_id, 1)
    await _np_send(world, "RET1", "RT-DL", 70)
    await sweep(_TestSessionLocal)

    assert await world.balance("SKU-A") == 98
    assert len(await world.movements(shipment_id, "restoration")) == 1
    await _ledger_matches_balances(world.db)


async def test_return_leg_that_declares_itself_on_the_same_nimbuspost_order(world: World):
    """The forward AWB never mentioned a return AWB."""
    shipment_id = await _np(world, "FWD2", nimbus_id="np-order-2")

    result = await _np_send(world, "RET2", "RT-DL", 60, order_id="np-order-2", rto_awb="RET2")

    assert (result.match_strategy, result.shipment_id) == ("declared_return_awb", shipment_id)
    assert await _awb(world, shipment_id) == "FWD2"
    assert await world.status(shipment_id) == ("awaiting_return_verification", "rto_time_unproven")
    again = await _np_send(world, "RET2", "RT-DL", 60)
    assert again.match_strategy == "rto_awb"


@pytest.mark.parametrize(
    ("code", "extra", "reason"),
    [
        ("RT-DL", {"order_id": "np-order-3"}, "return_awb_unverified"),
        ("IT", {"order_id": "np-order-3"}, "awb_differs_after_pickup"),
        ("RT-DL", {"order_number": "ORDER", "order_id": "other-order"}, "return_awb_unverified"),
        ("RT-DL", {"order_number": "ORDER"}, "return_awb_unverified"),
    ],
)
async def test_an_unproven_return_awb_is_held_and_changes_nothing(
    world: World, code, extra, reason
):
    from app.models.order import Order

    shipment_id = await _np(world, "FWD3", nimbus_id="np-order-3")
    if "order_number" in extra:
        order_id = (await world.db.get(Shipment, shipment_id)).order_id
        extra = {**extra, "order_number": (await world.db.get(Order, order_id)).order_number}

    result = await _np_send(world, "STRANGER", code, 60, **extra)

    assert (result.matched, result.match_strategy) == (False, reason)
    assert await _awb(world, shipment_id) == "FWD3"  # the original is never replaced
    assert await _count(world.db, Shipment) == 1
    assert await world.status(shipment_id) == ("deducted", None)
    assert await world.balance("SKU-A") == 96


async def test_rebooking_before_pickup_still_updates_the_awb(world: World):
    order_id, _ = await world.order(("SKU-A", 1))
    shipment = Shipment(order_id=order_id, awb="OLD", source_system="nimbuspost",
                        external_id="np-order-4")
    world.db.add(shipment)
    await world.db.commit()
    shipment_id = shipment.id

    result = await _np_send(world, "NEW", "PP", 20, order_id="np-order-4")

    assert result.matched is True
    assert await _awb(world, shipment_id) == "NEW"


async def test_a_return_awb_claimed_twice_matches_neither(world: World):
    a = await _np(world, "FWDA", 2)
    b = await _np(world, "FWDB", 2)
    await _np_send(world, "FWDA", "RT", 40, rto_awb="SHARED")
    await _np_send(world, "FWDB", "RT", 40, rto_awb="SHARED")

    result = await _np_send(world, "SHARED", "RT-DL", 60)

    assert (result.matched, result.match_strategy) == (False, "ambiguous_return_awb")
    for shipment_id in (a, b):
        assert await world.status(shipment_id) == ("deducted", None)
    assert await world.balance("SKU-A") == 96


async def test_another_shipments_awb_is_never_recorded_as_a_return(world: World):
    a = await _np(world, "FWDC", 2)
    await _np(world, "FWDD", 2)

    await _np_send(world, "FWDC", "RT", 40, rto_awb="FWDD")

    assert await _count(world.db, ShipmentReturnAwb) == 0
    shipment = await world.db.get(Shipment, a)
    assert await return_awb_service.record(world.db, shipment, "FWDC", source="t") is False


async def test_split_order_with_separate_return_awbs(world: World):
    order = await world.order(("SKU-A", 5))
    first = await _np(world, "SPL1", 3, order=order)
    second = await _np(world, "SPL2", 2, order=order)
    assert await world.balance("SKU-A") == 95
    await _np_send(world, "SPL1", "RT", 40, rto_awb="SPLR1")
    await _np_send(world, "SPL2", "RT", 40, rto_awb="SPLR2")

    await _np_send(world, "SPLR2", "RT-DL", 60)

    assert await world.status(first) == ("deducted", None)
    assert await world.status(second) == ("awaiting_return_verification", "rto_time_unproven")
    await _return(world, second, 2)
    assert await world.balance("SKU-A") == 97
    await _np_send(world, "SPLR1", "RT-DL", 70)
    await _return(world, first, 1, 2)
    assert await world.balance("SKU-A") == 98
    await _ledger_matches_balances(world.db)


async def test_signed_return_delivery_that_arrived_too_early_can_be_retried(
    db_session, make_authenticated_client, world: World, monkeypatch
):
    monkeypatch.setattr(settings, "NIMBUSPOST_WEBHOOK_SECRET", "test-secret")
    await _integration(db_session, "nimbuspost")
    shipment_id = await _np(world, "FWDE", nimbus_id="np-order-5")
    client = await make_authenticated_client(
        db_session, permission_codes=["ims.read", "ims.stock.write"]
    )

    async def post(body: dict, delivery: str):
        raw = json.dumps(body).encode()
        signature = "sha256=" + hmac.new(b"test-secret", raw, hashlib.sha256).hexdigest()
        response = await client.post(
            "/api/v1/webhooks/couriers/nimbuspost",
            content=raw,
            headers={"x-nimbus-signature": signature, "x-nimbus-event": "tracking.updated",
                     "x-nimbus-delivery": delivery, "content-type": "application/json"},
        )
        assert response.status_code == 200, response.text

    await post(payload("RETE", "RT-DL", 60, order_id="np-order-5"), "early")
    assert await world.status(shipment_id) == ("deducted", None)
    early = await db_session.scalar(
        select(WebhookEvent.id).where(WebhookEvent.external_event_id == "early")
    )
    await post(payload("FWDE", "RT", 40, order_id="np-order-5", rto_awb="RETE"), "declare")

    response = await client.post(f"/api/v1/ims/shipment-stock/webhooks/{early}/retry")

    assert response.status_code == 200, response.text
    assert await world.status(shipment_id) == ("awaiting_return_verification", "rto_time_unproven")
    assert await world.balance("SKU-A") == 96


async def test_nimbuspost_sync_records_the_booked_return_awb(world: World):
    order_id, _ = await world.order(("SKU-A", 1))
    from app.models.order import Order

    number = (await world.db.get(Order, order_id)).order_number
    row = record(number, "SYNCF", "rto_initiated")
    row["shipment"]["rto_awb"] = "SYNCR"

    fake = FakeNimbus([row])
    fake.scans["SYNCF"] = [scan("PKD", 1), scan("RT", 30)]
    for _ in range(2):  # the second run finds nothing changed
        await run(world, fake)

    [link] = (await world.db.execute(select(ShipmentReturnAwb))).scalars().all()
    assert link.return_awb == "SYNCR"
    result = await _np_send(world, "SYNCR", "RT-DL", 80)
    assert (result.matched, result.shipment_id) == (True, link.shipment_id)
    assert await world.balance("SKU-A") == 100  # never deducted by a sync
