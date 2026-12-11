"""Shiprocket sync failure messages (S1), batched tracking refresh (S3), the
stock-free historical import (S4), NimbusPost return-AWB matching, courier
alerts and setup checks."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from app.core.config import settings
from app.core.exceptions import IntegrationError
from app.integrations.shiprocket import history_import
from app.integrations.shiprocket.history_import import import_shipment_history, run_import
from app.integrations.shiprocket.sync import TRACKING_CURSOR_KEY, refresh_tracking
from app.models.enums import (
    IntegrationStatus,
    IntegrationType,
    ShipmentStatus,
    SyncJobStatus,
    SyncType,
)
from app.models.integration import Integration, WebhookEvent
from app.models.inventory import InventoryMovement
from app.models.order import Order, OrderItem
from app.models.product import Product, ProductVariant
from app.models.rto import RTO
from app.models.shipment import Shipment, ShipmentEvent
from app.services import courier_monitoring_service as monitor
from app.services.ims_shipment_stock_service import ShipmentStockService, sweep
from app.services.nimbuspost_webhook_service import NimbusPostWebhookService
from app.services.sync_service import SyncService
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.conftest import _TestSessionLocal
from tests.ims_shipment_stock_helpers import World, activate, hold_automatic_rto
from tests.test_ims_shipment_stock_nimbuspost import payload as np_payload
from tests.test_shiprocket_sync import (
    _make_order_with_shipment,
    _make_shiprocket_integration,
    _tracking_response,
)

pytestmark = pytest.mark.asyncio


def _activities(*rows: tuple[int, str, str]) -> dict:
    return {
        "tracking_data": {
            "shipment_track_activities": [
                {"id": i, "status": s, "date": d, "activity": s, "location": "Hub"}
                for i, s, d in rows
            ]
        }
    }


async def _job(db: AsyncSession, integration: Integration, entity: str = "tracking"):
    return await SyncService(db).start_sync(
        integration_id=integration.id, sync_type=SyncType.FULL, entity_type=entity
    )


async def _count(db: AsyncSession, model, *where) -> int:
    return await db.scalar(select(func.count()).select_from(model).where(*where))


# ------------------------------------------------------------------- S1
async def test_failed_sync_records_its_own_error_message(db_session: AsyncSession):
    integration = await _make_shiprocket_integration(db_session)
    integration.last_failure_message = "an old connection-check message"
    await db_session.commit()
    service = SyncService(db_session)
    job = await _job(db_session, integration, "ndr")
    await service.record_error(
        job.id,
        entity_type="ndr",
        error_type="authorization_error",
        error_message="Shiprocket account lacks permission for this operation.",
    )
    await service.complete_sync(job.id, success=False)
    await db_session.refresh(integration)
    assert integration.status == IntegrationStatus.ERROR
    assert integration.last_failure_message == (
        "ndr sync failed: Shiprocket account lacks permission for this operation. "
        "(authorization_error)"
    )


async def test_failure_message_fits_the_column_and_handles_no_detail(db_session):
    integration = await _make_shiprocket_integration(db_session)
    service = SyncService(db_session)
    job = await _job(db_session, integration, "shipments")
    await service.record_error(
        job.id, entity_type="shipments", error_type="http_500", error_message="x" * 1000
    )
    await service.complete_sync(job.id, success=False)
    await db_session.refresh(integration)
    assert len(integration.last_failure_message) == 500
    job2 = await _job(db_session, integration, "ndr")
    await service.complete_sync(job2.id, success=False)
    await db_session.refresh(integration)
    assert integration.last_failure_message == "ndr sync failed: no error detail was recorded"


async def test_success_keeps_health_connected(db_session):
    integration = await _make_shiprocket_integration(db_session)
    job = await _job(db_session, integration)
    job = await SyncService(db_session).complete_sync(job.id, success=True)
    await db_session.refresh(integration)
    assert job.status == SyncJobStatus.COMPLETED
    assert integration.status == IntegrationStatus.CONNECTED


# ------------------------------------------------------------------- S3
class _Recorder:
    def __init__(self, fail: dict[str, Exception] | None = None):
        self.calls: list[str] = []
        self.fail = fail or {}

    async def get_tracking(self, awb: str) -> dict:
        self.calls.append(awb)
        if awb in self.fail:
            raise self.fail[awb]
        return _tracking_response(status="IN TRANSIT", event_id=hash(awb) % 10**6)


async def _shipments(db, n: int) -> list[Shipment]:
    made = [(await _make_order_with_shipment(db, awb=f"BATCH{i:02d}"))[1] for i in range(n)]
    return sorted(made, key=lambda s: s.id)


async def test_refresh_works_in_batches_and_resumes_round_robin(db_session):
    shipments = await _shipments(db_session, 5)
    integration = await _make_shiprocket_integration(db_session)
    seen: list[str] = []
    for _ in range(3):
        adapter = _Recorder()
        job = await _job(db_session, integration)
        await refresh_tracking(db_session, job.id, adapter, batch_size=2, pause_seconds=0)
        await SyncService(db_session).complete_sync(job.id, success=True)
        assert len(adapter.calls) == 2
        seen += adapter.calls
    # five shipments in id order, then round again from the start
    assert seen == [s.awb for s in shipments] + [shipments[0].awb]
    await db_session.refresh(integration)
    assert integration.configuration[TRACKING_CURSOR_KEY] == str(shipments[0].id)


async def test_a_short_final_batch_starts_the_next_run_from_the_beginning(db_session):
    shipments = await _shipments(db_session, 3)
    integration = await _make_shiprocket_integration(db_session)
    job = await _job(db_session, integration)
    adapter = _Recorder()
    await refresh_tracking(db_session, job.id, adapter, batch_size=10, pause_seconds=0)
    assert adapter.calls == [s.awb for s in shipments]
    await db_session.refresh(integration)
    assert TRACKING_CURSOR_KEY not in (integration.configuration or {})


async def test_permission_failure_stops_the_batch_and_keeps_progress(db_session):
    shipments = await _shipments(db_session, 4)
    integration = await _make_shiprocket_integration(db_session)
    denied = IntegrationError(
        "Shiprocket account lacks permission for this operation.",
        details={"error_type": "authorization_error"},
    )
    adapter = _Recorder(fail={shipments[1].awb: denied})
    job = await _job(db_session, integration)
    with pytest.raises(IntegrationError):
        await refresh_tracking(db_session, job.id, adapter, batch_size=4, pause_seconds=0)
    assert adapter.calls == [shipments[0].awb, shipments[1].awb]  # stopped, not 4 calls
    await db_session.refresh(integration)
    assert integration.configuration[TRACKING_CURSOR_KEY] == str(shipments[0].id)


async def test_other_errors_are_recorded_with_their_type_and_the_batch_continues(db_session):
    shipments = await _shipments(db_session, 3)
    first_awb = shipments[0].awb  # read now: the rollback later expires the object
    integration = await _make_shiprocket_integration(db_session)
    adapter = _Recorder(
        fail={first_awb: IntegrationError("rate limited", details={"error_type": "http_429"})}
    )
    job = await _job(db_session, integration)
    await refresh_tracking(db_session, job.id, adapter, batch_size=3, pause_seconds=0)
    job = await SyncService(db_session).complete_sync(job.id, success=True)
    assert len(adapter.calls) == 3 and job.status == SyncJobStatus.PARTIAL
    from app.models.integration import SyncError

    error = (await db_session.execute(select(SyncError))).scalar_one()
    assert (error.error_type, error.error_message, error.external_id) == (
        "http_429",
        "rate limited",
        first_awb,
    )
    # the failure did not break the shipments after it
    assert job.records_failed == 1 and await _count(db_session, ShipmentEvent) == 2


async def test_time_budget_stops_early(db_session):
    await _shipments(db_session, 3)
    integration = await _make_shiprocket_integration(db_session)
    adapter = _Recorder()
    job = await _job(db_session, integration)
    await refresh_tracking(
        db_session, job.id, adapter, batch_size=3, pause_seconds=0, time_budget_seconds=-1
    )
    assert adapter.calls == []


async def test_tracking_refresh_is_not_scheduled():
    from app.workers.celery_app import celery_app

    tasks = {entry["task"] for entry in celery_app.conf.beat_schedule.values()}
    assert "shiprocket.refresh_tracking" not in tasks
    from app.tasks.sync_tasks import _SCHEDULED_SYNC_ENTITIES

    assert "tracking" not in _SCHEDULED_SYNC_ENTITIES["shiprocket"]


# ------------------------------------------------------------------- S4
async def _order_with_stock(db: AsyncSession, awb: str, *, status=ShipmentStatus.DELIVERED):
    product = Product(title="P", status="active", source_system="manual")
    db.add(product)
    await db.flush()
    variant = ProductVariant(
        product_id=product.id,
        sku=f"SKU-{awb}",
        title="Default Title",
        price=Decimal("1"),
        status="active",
        source_system="manual",
        available_quantity=50,
    )
    db.add(variant)
    order = Order(order_number=f"#{awb}", order_datetime=datetime.now(UTC), source_system="manual")
    db.add(order)
    await db.flush()
    db.add(
        OrderItem(
            order_id=order.id,
            sku=variant.sku,
            product_name="P",
            quantity=3,
            product_variant_id=variant.id,
            unit_price=Decimal("10"),
            total_amount=Decimal("30"),
            source_system="manual",
        )
    )
    shipment = Shipment(
        order_id=order.id,
        awb=awb,
        source_system="shiprocket",
        external_id=awb,
        current_status=status,
    )
    db.add(shipment)
    await db.commit()
    return shipment, variant


HISTORY = _activities(
    (1, "PICKUP SCHEDULED", "2025-06-01 09:00:00"),
    (2, "PICKED UP", "2025-06-02 10:00:00"),
    (3, "OUT FOR DELIVERY", "2025-06-04 08:00:00"),
    (4, "RTO INITIATED", "2025-06-05 08:00:00"),
    (5, "RTO DELIVERED", "2025-06-09 08:00:00"),
    (6, "DELIVERED", "2025-06-05 18:00:00"),
)


async def test_history_import_stores_events_and_missing_dates_only(db_session):
    shipment, variant = await _order_with_stock(db_session, "HIST1")
    known_delivery = datetime(2025, 6, 6, tzinfo=UTC)
    shipment.actual_delivery_date = known_delivery  # an existing date is never moved
    await db_session.commit()

    added, filled = await import_shipment_history(db_session, shipment.id, HISTORY)

    assert (added, filled) == (6, 1)
    await db_session.refresh(shipment)
    await db_session.refresh(variant)
    assert shipment.pickup_date == datetime(2025, 6, 2, 4, 30, 0, tzinfo=UTC)
    assert shipment.actual_delivery_date == known_delivery
    assert shipment.current_status == ShipmentStatus.DELIVERED  # status untouched
    assert variant.available_quantity == 50  # no OMS stock change
    assert await _count(db_session, InventoryMovement) == 0
    assert await _count(db_session, RTO) == 0  # no RTO record despite RTO scans
    sources = set((await db_session.execute(select(ShipmentEvent.source))).scalars())
    assert sources == {history_import.HISTORY_SOURCE}


async def test_history_import_is_idempotent(db_session):
    shipment, _ = await _order_with_stock(db_session, "HIST2")
    assert await import_shipment_history(db_session, shipment.id, HISTORY) == (6, 2)
    assert await import_shipment_history(db_session, shipment.id, HISTORY) == (0, 0)
    assert await _count(db_session, ShipmentEvent) == 6


async def test_history_import_never_calls_stock_or_rto_code(db_session, monkeypatch):
    from app.services.inventory_service import InventoryService
    from app.services.rto_service import RTOService

    def forbidden(*_a, **_k):
        raise AssertionError("must not be called by the history import")

    for target, name in (
        (InventoryService, "apply_dispatch"),
        (InventoryService, "apply_rto_restock"),
        (RTOService, "process_courier_rto_status"),
        (ShipmentStockService, "reconcile"),
    ):
        monkeypatch.setattr(target, name, forbidden)
    shipment, _ = await _order_with_stock(db_session, "HIST3")
    await import_shipment_history(db_session, shipment.id, HISTORY)


async def test_imported_history_never_moves_warehouse_402_stock(db_session, monkeypatch):
    activate(monkeypatch)
    hold_automatic_rto(monkeypatch)
    w = await World(db_session).setup()
    await w.item("SKU-A", stock=100)
    await w.approve("SKU-A", ("SKU-A", 1))
    shipment_id, awb = await w.parcel()
    recent = (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    later = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
    await import_shipment_history(
        db_session,
        shipment_id,
        _activities((1, "PICKED UP", recent), (2, "OUT FOR DELIVERY", later)),
    )
    await ShipmentStockService(db_session).reconcile(shipment_id)
    await sweep(_TestSessionLocal)
    assert await w.balance("SKU-A") == 100


async def test_run_import_batches_resumes_and_stops_on_auth_errors(db_session):
    shipments = sorted(
        [(await _order_with_stock(db_session, f"RUN{i}"))[0] for i in range(3)], key=lambda s: s.id
    )

    class Adapter:
        def __init__(self, deny: str | None = None):
            self.calls, self.deny = [], deny

        async def get_tracking(self, awb):
            self.calls.append(awb)
            if awb == self.deny:
                raise IntegrationError(
                    "login failed", details={"error_type": "authentication_error"}
                )
            return HISTORY

    first = await run_import(_TestSessionLocal, Adapter(), limit=2, pause_seconds=0)
    assert (first.shipments_checked, first.events_added) == (2, 12)
    assert first.last_shipment_id == str(shipments[1].id)
    adapter = Adapter(deny=shipments[2].awb)
    rest = await run_import(
        _TestSessionLocal,
        adapter,
        after=uuid.UUID(first.last_shipment_id),
        limit=2,
        pause_seconds=0,
    )
    assert adapter.calls == [shipments[2].awb]
    assert rest.stopped_reason.startswith("authentication_error")
    again = await run_import(_TestSessionLocal, Adapter(), limit=2, pause_seconds=0)
    assert again.events_added == 0  # idempotent


async def test_import_script_dry_run_writes_nothing(db_session, monkeypatch, capsys):
    import importlib.util
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "import_history_script",
        Path(__file__).resolve().parent.parent
        / "scripts"
        / "import_shiprocket_tracking_history.py",
    )
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    monkeypatch.setattr(script, "AsyncSessionLocal", _TestSessionLocal)
    await _order_with_stock(db_session, "DRY1")
    args = type(
        "A",
        (),
        {
            "after": "",
            "limit": 10,
            "apply": False,
            "confirm_database": "",
            "pause": 0,
            "time_budget": 10,
        },
    )()
    assert await script._main(args) == 0
    assert "DRY RUN" in capsys.readouterr().out
    assert await _count(db_session, ShipmentEvent) == 0
    args.apply, args.confirm_database = True, "not-this-one"
    assert await script._main(args) == 1  # refuses a mismatched database
    monkeypatch.setattr(settings, "SHOPIFY_LIVE_MODE", True)
    assert await script._main(args) == 1


# ------------------------------------------------------------ NimbusPost
async def _np_shipment(db: AsyncSession, awb: str, order_number: str | None = None):
    order = Order(
        order_number=order_number or f"#NP-{awb}",
        order_datetime=datetime.now(UTC),
        source_system="manual",
    )
    db.add(order)
    await db.flush()
    shipment = Shipment(order_id=order.id, awb=awb, source_system="nimbuspost", external_id=awb)
    db.add(shipment)
    await db.commit()
    return shipment


async def test_return_leg_awb_matches_the_original_shipment(db_session):
    shipment = await _np_shipment(db_session, "NPFWD1")
    service = NimbusPostWebhookService(db_session)
    await service.apply_tracking_webhook(np_payload("NPFWD1", "RT", 10, rto_awb="NPRET1"))
    rto = (await db_session.execute(select(RTO))).scalar_one()
    assert rto.rto_metadata["rto_awb"] == "NPRET1"

    result = await service.apply_tracking_webhook(np_payload("NPRET1", "RT-DL", 20))

    assert (result.matched, result.match_strategy, result.shipment_id) == (
        True,
        "rto_awb",
        shipment.id,
    )
    await db_session.refresh(shipment)
    assert shipment.awb == "NPFWD1"  # the return AWB never replaces it
    assert shipment.current_status == ShipmentStatus.RTO_DELIVERED
    assert await _count(db_session, Shipment) == 1


async def test_unknown_or_ambiguous_return_awb_is_never_guessed(db_session):
    a = await _np_shipment(db_session, "NPA", order_number="#ORD-X")
    await _np_shipment(db_session, "NPB", order_number="#ORD-Y")
    for shipment_id in (a.id,):
        db_session.add(
            RTO(
                shipment_id=shipment_id,
                order_id=a.order_id,
                source_system="nimbuspost",
                external_id="NPA",
                rto_metadata={"rto_awb": "DUP"},
            )
        )
    b = (await db_session.execute(select(Shipment).where(Shipment.awb == "NPB"))).scalar_one()
    db_session.add(
        RTO(
            shipment_id=b.id,
            order_id=b.order_id,
            source_system="nimbuspost",
            external_id="NPB",
            rto_metadata={"rto_awb": "DUP"},
        )
    )
    await db_session.commit()
    service = NimbusPostWebhookService(db_session)
    for awb in ("DUP", "NEVER-SEEN"):
        result = await service.apply_tracking_webhook(np_payload(awb, "RT-DL", 20))
        assert result.matched is False, awb


async def test_return_awb_lets_warehouse_402_await_the_receipt(db_session, monkeypatch):
    activate(monkeypatch)
    hold_automatic_rto(monkeypatch)
    w = await World(db_session).setup()
    await w.item("SKU-A", stock=100)
    await w.approve("SKU-A", ("SKU-A", 1))
    order_id, rows = await w.order(("SKU-A", 4))
    shipment = Shipment(
        order_id=order_id, awb="NPF2", source_system="nimbuspost", external_id="NPF2"
    )
    db_session.add(shipment)
    await db_session.commit()
    await w.confirm(shipment.id, {rows["SKU-A"]: 4})
    service = NimbusPostWebhookService(db_session)
    for code, hours in (("PKD", 24), ("OFD", 30)):
        await service.apply_tracking_webhook(np_payload("NPF2", code, hours))
    await service.apply_tracking_webhook(np_payload("NPF2", "RT", 40, rto_awb="NPR2"))
    await service.apply_tracking_webhook(np_payload("NPR2", "RT-DL", 60))
    assert await w.status(shipment.id) == ("awaiting_return_verification", "rto_time_unproven")
    assert await w.balance("SKU-A") == 96  # nothing restored without staff


# ---------------------------------------------------------------- alerts
async def test_damaged_lost_and_stale_alerts(db_session):
    damaged = await _np_shipment(db_session, "NPDG")
    lost = await _np_shipment(db_session, "NPLT")
    fresh = await _np_shipment(db_session, "NPOK")
    stale = await _np_shipment(db_session, "NPOLD")
    done = await _np_shipment(db_session, "NPDONE")
    service = NimbusPostWebhookService(db_session)
    await service.apply_tracking_webhook(np_payload("NPDG", "DG", 10))
    await service.apply_tracking_webhook(np_payload("NPLT", "LT", 11))
    await service.apply_tracking_webhook(np_payload("NPOK", "IT", 12))
    await service.apply_tracking_webhook(np_payload("NPDONE", "DL", 12))
    old = datetime.now(UTC) - timedelta(days=30)
    for shipment in (stale, done):
        shipment.created_at = old
    await db_session.commit()
    events = (
        (
            await db_session.execute(
                select(ShipmentEvent).where(ShipmentEvent.shipment_id == done.id)
            )
        )
        .scalars()
        .all()
    )
    for event in events:
        event.created_at = old
    await db_session.commit()

    data = await monitor.alerts(db_session)

    assert {(a["kind"], a["awb"]) for a in data["damaged_or_lost"]} == {
        ("Damaged", "NPDG"),
        ("Lost", "NPLT"),
    }
    assert [a["awb"] for a in data["stale"]] == ["NPOLD"]  # delivered and fresh excluded
    assert data["stale_days"] == settings.COURIER_STALE_UPDATE_DAYS
    assert damaged.id and lost.id and fresh.id


async def test_setup_checks_report_booleans_never_secret_values(
    db_session, make_authenticated_client, monkeypatch
):
    monkeypatch.setattr(settings, "SHIPROCKET_WEBHOOK_SECRET", "super-secret-value")
    monkeypatch.setattr(settings, "NIMBUSPOST_WEBHOOK_SECRET", None)
    integration = await _make_shiprocket_integration(db_session)
    service = SyncService(db_session)
    job = await _job(db_session, integration, "ndr")
    await service.record_error(
        job.id,
        entity_type="ndr",
        error_type="authorization_error",
        error_message="Shiprocket account lacks permission.",
    )
    await service.complete_sync(job.id, success=False)
    db_session.add(
        WebhookEvent(
            integration_id=integration.id,
            event_type="x",
            external_event_id="e1",
            received_at=datetime.now(UTC),
            status="processed",
            payload={},
        )
    )
    await db_session.commit()

    reader = await make_authenticated_client(
        db_session, permission_codes=["ims.read"], email="s@x.com"
    )
    response = await reader.get("/api/v1/ims/shipment-stock/courier-setup")
    assert response.status_code == 200
    assert "super-secret-value" not in response.text
    data = response.json()["data"]
    sr = {c["key"]: c for c in data["shiprocket"]["checks"]}
    assert sr["webhook_secret"]["ok"] is True and sr["webhook_received"]["ok"] is True
    assert sr["last_sync"]["ok"] is False and "lacks permission" in sr["last_sync"]["detail"]
    assert sr["tracking_schedule"]["ok"] is None
    np_checks = {c["key"]: c for c in data["nimbuspost"]["checks"]}
    assert np_checks["integration"]["ok"] is False and "404" in np_checks["integration"]["detail"]
    assert np_checks["webhook_secret"]["ok"] is False
    assert data["common"][0]["ok"] is True

    alerts = await reader.get("/api/v1/ims/shipment-stock/courier-alerts")
    assert alerts.status_code == 200
    outsider = await make_authenticated_client(
        db_session, permission_codes=["orders.read"], email="o@x.com"
    )
    for path in ("courier-setup", "courier-alerts"):
        assert (await outsider.get(f"/api/v1/ims/shipment-stock/{path}")).status_code == 403
    assert await _count(db_session, Integration, Integration.code == "nimbuspost") == 0
    assert IntegrationType.COURIER  # imported for clarity of the fixture types
