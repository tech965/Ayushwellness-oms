"""NimbusPost shipment/tracking import.

A fake NimbusPost answers through `httpx.MockTransport` in the response shapes
of the official Partner API v2 spec. No network, no real account, test data only.
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from app.core.config import settings
from app.integrations.nimbuspost import sync as nimbus_sync
from app.integrations.nimbuspost.adapter import NimbusPostAdapter
from app.integrations.nimbuspost.client import NimbusPostClient
from app.integrations.nimbuspost.config import NimbusPostConfig
from app.integrations.nimbuspost.errors import NimbusPostApiError
from app.integrations.nimbuspost.sync import NimbusPostShipmentSync, list_params
from app.integrations.registry import clear_adapters, register_adapter
from app.integrations.retry import RetryPolicy
from app.integrations.shiprocket.sync import next_tracking_batch
from app.models.enums import IntegrationStatus, IntegrationType, ShipmentStatus
from app.models.integration import Integration, IntegrationCode, SyncError
from app.models.inventory import InventoryMovement
from app.models.rto import RTO
from app.models.shipment import Shipment, ShipmentEvent
from app.services.ims_delivered_products import DeliveredProducts
from app.services.ims_delivery_report import DeliveryReport
from app.services.ims_shipment_stock_service import sweep
from app.services.integration_service import IntegrationService
from app.services.nimbuspost_webhook_service import NimbusPostWebhookService
from app.services.sync_service import SyncService
from app.tasks import sync_tasks
from sqlalchemy import func, select

from tests.conftest import _TestSessionLocal
from tests.ims_shipment_stock_helpers import START, World, activate

pytestmark = pytest.mark.asyncio

T0 = START + timedelta(days=1)
SKU = "SKU-NP"


def iso(hours: float) -> str:
    return (T0 + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


_STATUS_TEXT = {
    "PP": "pending pickup",
    "PKD": "picked",
    "IT": "in transit",
    "OFD": "out for delivery",
    "DL": "delivered",
    "RT": "rto initiated",
    "RT-DL": "rto delivered",
    "CAN": "cancelled",
    "LT": "lost",
    "UNK": "unknown",
}


def scan(code: str, hours: float, location: str = "Hub") -> dict:
    return {
        "timestamp": iso(hours),
        "status": _STATUS_TEXT[code],
        "status_code": code,
        "courier_status_code": "X1",
        "location": location,
        "remark": f"remark {code}",
    }


DELIVERED_SCANS = [scan("PKD", 1), scan("IT", 5), scan("OFD", 20), scan("DL", 24, "Pune")]
RTO_SCANS = [scan("PKD", 1), scan("RT", 30), scan("RT-DL", 72, "Origin")]


def record(
    number: str,
    awb: str | None = None,
    status: str = "delivered",
    *,
    order_id: str | None = None,
    updated: float = 24,
    items: list[tuple[str, int]] = (),
    order_type: str = "b2c",
) -> dict:
    awb = awb if awb is not None else f"NP{uuid.uuid4().hex[:10].upper()}"
    return {
        "order_id": order_id or f"ORD-{uuid.uuid4().hex[:8]}",
        "order_number": number,
        "order_type": order_type,
        "order_status": status,
        "updated_at": iso(updated),
        "items": [{"sku": s, "qty": q, "name": s, "price": 1} for s, q in items],
        "shipment": {
            "awb": awb,
            "courier_name": "Delhivery",
            "edd": iso(48),
            "updated_at": iso(updated),
            "rto_awb": "",
        },
    }


class FakeNimbus:
    def __init__(self, orders: list[dict], scans: dict[str, list[dict]] | None = None):
        self.orders = orders
        self.scans = scans or {}
        self.requests: list[httpx.Request] = []
        self.fail: dict[str, tuple[int, dict]] = {}  # AWB or "orders" -> response
        self.page_size = 100

    def awb(self, index: int) -> str:
        return self.orders[index]["shipment"]["awb"]

    def tracked(self) -> list[str]:
        return [r.url.path.rsplit("/", 1)[1] for r in self.requests if "tracking" in r.url.path]

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == "/v2/warehouses":
            return httpx.Response(200, json={"success": True, "data": []})
        if path == "/v2/orders":
            if "orders" in self.fail:
                status, body = self.fail["orders"]
                return httpx.Response(status, json=body)
            start = int(request.url.params.get("cursor") or 0)
            end = start + self.page_size
            following = str(end) if end < len(self.orders) else None
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": self.orders[start:end],
                    "meta": {"pagination": {"next_cursor": following, "limit": 100}},
                },
            )
        assert path.startswith("/v2/tracking/"), path
        awb = path.rsplit("/", 1)[1]
        if awb in self.fail:
            status, body = self.fail[awb]
            return httpx.Response(status, json=body)
        scans = list(reversed(self.scans.get(awb, [])))  # the API sends newest first
        return httpx.Response(200, json={"success": True, "data": {"scans": scans}})

    def client(self) -> NimbusPostClient:
        return NimbusPostClient(
            NimbusPostConfig("test-key", "test-secret", "https://api-v2.nimbuspost.com"),
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(self.handler)),
            retry_policy=RetryPolicy(max_retries=1, base_delay_seconds=0, max_delay_seconds=0),
        )


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    monkeypatch.setattr(settings, "SHOPIFY_LIVE_MODE", False)
    yield
    clear_adapters()


@pytest.fixture
async def world(db_session) -> World:
    return await World(db_session).setup()


async def oms_order(w: World, *lines: tuple[str, int]) -> tuple[uuid.UUID, str]:
    order_id, _ = await w.order(*(lines or ((SKU, 2),)))
    from app.models.order import Order

    return order_id, (await w.db.get(Order, order_id)).order_number


async def run(w: World, fake: FakeNimbus, **kwargs):
    result = await NimbusPostShipmentSync(w.db, fake.client(), **kwargs).run(
        list_params(full=True)
    )
    w.db.expire_all()
    return result


async def shipments(w: World) -> list[Shipment]:
    w.db.expire_all()
    return list((await w.db.execute(select(Shipment))).scalars())


async def events(w: World, shipment_id) -> list[ShipmentEvent]:
    stmt = (
        select(ShipmentEvent)
        .where(ShipmentEvent.shipment_id == shipment_id)
        .order_by(ShipmentEvent.event_timestamp)
    )
    return list((await w.db.execute(stmt)).scalars())


async def count(w: World, model) -> int:
    return await w.db.scalar(select(func.count()).select_from(model))


# ------------------------------------------------------------------ import
async def test_new_shipment_is_imported_with_history_dates_and_only_get_requests(world):
    order_id, number = await oms_order(world)
    fake = FakeNimbus([record(number)])
    fake.scans[fake.awb(0)] = DELIVERED_SCANS

    stats = (await run(world, fake)).stats

    assert (stats.fetched, stats.matched, stats.inserted, stats.failed) == (1, 1, 1, 0)
    assert stats.events_added == 4 and stats.matched_by == {"order_number": 1}
    [shipment] = await shipments(world)
    assert shipment.order_id == order_id and shipment.source_system == "nimbuspost"
    assert shipment.awb == fake.awb(0)
    assert shipment.current_status == ShipmentStatus.DELIVERED
    assert shipment.pickup_date == T0 + timedelta(hours=1)
    assert shipment.actual_delivery_date == T0 + timedelta(hours=24)
    assert shipment.expected_delivery_date == T0 + timedelta(hours=48)
    assert shipment.current_location == "Pune"
    # Nested, so Shiprocket code never mistakes the NimbusPost id for its own.
    assert "order_id" not in shipment.raw_external_payload
    stored = await events(world, shipment.id)
    assert [e.source for e in stored] == ["nimbuspost_sync"] * 4
    assert [e.status for e in stored] == ["picked", "in transit", "out for delivery", "delivered"]
    assert {r.method for r in fake.requests} == {"GET"}
    assert fake.requests[0].url.params["has_shipment"] == "true"
    assert fake.requests[0].headers["x-api-key"] == "test-key"


async def test_second_run_changes_nothing_and_asks_for_no_tracking(world):
    _, number = await oms_order(world)
    fake = FakeNimbus([record(number)])
    fake.scans[fake.awb(0)] = DELIVERED_SCANS
    await run(world, fake)
    fake.requests.clear()

    stats = (await run(world, fake)).stats

    assert (stats.matched, stats.unchanged, stats.inserted, stats.updated) == (1, 1, 0, 0)
    assert fake.tracked() == []
    assert await count(world, Shipment) == 1 and await count(world, ShipmentEvent) == 4


async def test_a_status_change_updates_the_shipment_without_duplicating_scans(world):
    _, number = await oms_order(world)
    first = record(number, status="in_transit", updated=5)
    fake = FakeNimbus([first])
    awb = fake.awb(0)
    fake.scans[awb] = DELIVERED_SCANS[:2]
    await run(world, fake)
    [shipment] = await shipments(world)
    assert shipment.current_status == ShipmentStatus.IN_TRANSIT

    fake.orders = [record(number, awb, order_id=first["order_id"], updated=24)]
    fake.scans[awb] = DELIVERED_SCANS
    stats = (await run(world, fake)).stats

    assert (stats.updated, stats.events_added) == (1, 2)
    assert stats.matched_by == {"awb": 1}
    [shipment] = await shipments(world)
    assert shipment.current_status == ShipmentStatus.DELIVERED
    assert await count(world, ShipmentEvent) == 4


async def test_a_scan_already_received_by_webhook_is_not_stored_twice(world):
    _, number = await oms_order(world)
    fake = FakeNimbus([record(number, status="in_transit")])
    awb = fake.awb(0)
    await NimbusPostWebhookService(world.db).apply_tracking_webhook(
        {
            "awb_number": awb,
            "order_number": number,
            "status": "in transit",
            "status_code": "IT",
            "event_time": (T0 + timedelta(hours=5)).strftime("%Y-%m-%d %H:%M:%S"),
        }
    )
    fake.scans[awb] = DELIVERED_SCANS[:2]

    stats = (await run(world, fake)).stats

    assert stats.events_added == 1  # only the pickup scan is new
    assert await count(world, ShipmentEvent) == 2
    assert await count(world, Shipment) == 1


async def test_import_moves_no_stock_and_creates_no_rto_record_even_with_automation_on(
    world, monkeypatch
):
    activate(monkeypatch)
    await world.item(SKU, stock=100)
    await world.approve(SKU, (SKU, 1))
    _, number = await oms_order(world)
    _, returned = await oms_order(world)
    fake = FakeNimbus([record(number), record(returned, status="rto_delivered")])
    fake.scans[fake.awb(0)] = DELIVERED_SCANS
    fake.scans[fake.awb(1)] = RTO_SCANS

    await run(world, fake)
    await sweep(_TestSessionLocal)

    assert await world.balance(SKU) == 100
    assert await count(world, InventoryMovement) == 0
    assert await count(world, RTO) == 0
    statuses = {s.current_status for s in await shipments(world)}
    assert statuses == {ShipmentStatus.DELIVERED, ShipmentStatus.RTO_DELIVERED}


async def test_final_status_is_never_moved_back(world):
    order_id, number = await oms_order(world)
    awb = "NPFINAL1"
    world.db.add(
        Shipment(
            order_id=order_id,
            awb=awb,
            source_system="nimbuspost",
            external_id="ORD-F",
            current_status=ShipmentStatus.DELIVERED,
        )
    )
    await world.db.commit()
    fake = FakeNimbus([record(number, awb, "in_transit", order_id="ORD-F")])
    fake.scans[awb] = DELIVERED_SCANS[:2]

    await run(world, fake)

    [shipment] = await shipments(world)
    assert shipment.current_status == ShipmentStatus.DELIVERED


async def test_unknown_and_lost_scans_are_kept_but_drive_no_status(world):
    _, number = await oms_order(world)
    fake = FakeNimbus([record(number, status="lost")])
    fake.scans[fake.awb(0)] = [scan("IT", 5), scan("UNK", 6), scan("LT", 7)]

    stats = (await run(world, fake)).stats

    assert stats.unknown_status_codes == {"UNK": 1, "LT": 1}
    [shipment] = await shipments(world)
    assert shipment.current_status == ShipmentStatus.IN_TRANSIT
    assert await count(world, ShipmentEvent) == 3


async def test_scan_without_a_time_is_never_given_one(world):
    _, number = await oms_order(world)
    fake = FakeNimbus([record(number, status="in_transit")])
    fake.scans[fake.awb(0)] = [scan("IT", 5), {**scan("DL", 6), "timestamp": None}]

    await run(world, fake)

    assert await count(world, ShipmentEvent) == 1
    [shipment] = await shipments(world)
    assert shipment.actual_delivery_date is None


async def test_delivered_order_without_its_delivery_scan_is_read_again(world):
    _, number = await oms_order(world)
    fake = FakeNimbus([record(number)])
    awb = fake.awb(0)
    fake.scans[awb] = DELIVERED_SCANS[:2]
    await run(world, fake)

    fake.scans[awb] = DELIVERED_SCANS
    stats = (await run(world, fake)).stats

    assert (stats.updated, stats.events_added) == (1, 2)


# ---------------------------------------------------------------- matching
async def test_shiprocket_data_is_never_touched(world):
    order_a, number_a = await oms_order(world)
    order_b, number_b = await oms_order(world)
    _, awb_a = await world.shipment(order_a)
    await world.shipment(order_b)
    before = await shipments(world)
    snapshot = {(s.id, s.awb, s.current_status, s.source_system) for s in before}
    fake = FakeNimbus([record(number_a, awb_a), record(number_b)])

    stats = (await run(world, fake)).stats

    assert stats.skip_reasons == {
        "awb_belongs_to_shiprocket": 1,
        "order_has_shiprocket_shipment": 1,
    }
    after = {(s.id, s.awb, s.current_status, s.source_system) for s in await shipments(world)}
    assert after == snapshot
    assert await count(world, ShipmentEvent) == 0 and fake.tracked() == []


async def test_a_cancelled_shiprocket_shipment_does_not_block_a_nimbuspost_one(world):
    order_id, number = await oms_order(world)
    shipment_id, _ = await world.shipment(order_id)
    (await world.db.get(Shipment, shipment_id)).current_status = ShipmentStatus.CANCELLED
    await world.db.commit()

    stats = (await run(world, FakeNimbus([record(number, status="booked")]))).stats

    assert stats.inserted == 1 and await count(world, Shipment) == 2


async def test_number_without_hash_matches_only_when_the_items_agree(world):
    _, number = await oms_order(world, (SKU, 2))
    _, other = await oms_order(world, (SKU, 2))
    fake = FakeNimbus(
        [
            record(number.lstrip("#"), status="booked", items=[(SKU, 2)]),
            record(other.lstrip("#"), status="booked", items=[(SKU, 1)]),
        ]
    )

    stats = (await run(world, fake)).stats

    assert stats.matched_by == {"order_number_and_items": 1}
    assert stats.skip_reasons == {"order_number_not_verified_by_items": 1}


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"order_number": "#nobody"}, "no_matching_order"),
        ({"order_type": "reverse"}, "not_a_forward_order"),
        ({"shipment": {"awb": ""}}, "no_awb"),
        ({"order_status": "cancelled"}, "cancelled_before_import"),
    ],
)
async def test_unusable_records_are_skipped_with_a_reason(world, change, reason):
    _, number = await oms_order(world)
    fake = FakeNimbus([{**record(number), **change}])

    stats = (await run(world, fake)).stats

    assert stats.skip_reasons == {reason: 1} and stats.skipped == 1
    assert await count(world, Shipment) == 0 and fake.tracked() == []


async def test_a_second_awb_for_one_order_is_left_for_a_person(world):
    _, number = await oms_order(world)
    first = record(number, status="booked")
    fake = FakeNimbus([first])
    await run(world, fake)

    fake.orders = [
        record(number, "NPOTHER", "booked", order_id=first["order_id"]),
        record(number, "NPTHIRD", "booked"),
    ]
    stats = (await run(world, fake)).stats

    assert stats.skip_reasons == {"awb_changed": 1, "order_has_other_shipment": 1}
    assert await count(world, Shipment) == 1


async def test_preview_counts_without_writing(world):
    _, number = await oms_order(world)
    fake = FakeNimbus([record(number)])
    fake.scans[fake.awb(0)] = DELIVERED_SCANS

    stats = (await run(world, fake, dry_run=True)).stats

    assert (stats.inserted, stats.events_added) == (1, 4)
    assert await count(world, Shipment) == 0 and await count(world, ShipmentEvent) == 0


# ------------------------------------------------------- failures and paging
async def test_one_failed_record_does_not_stop_the_others(world):
    _, a = await oms_order(world)
    _, b = await oms_order(world)
    fake = FakeNimbus([record(a), record(b)])
    fake.fail[fake.awb(0)] = (404, {"success": False, "error": {"code": "NOT_FOUND"}})
    fake.scans[fake.awb(1)] = DELIVERED_SCANS
    seen = []

    async def on_page(page, errors, resume):
        seen.extend(errors)

    result = await NimbusPostShipmentSync(world.db, fake.client()).run(
        list_params(full=True), on_page=on_page
    )

    assert (result.stats.failed, result.stats.inserted) == (1, 1)
    assert [e.error_type for e in seen] == ["not_found"]
    assert await count(world, Shipment) == 1


async def test_pages_follow_the_cursor_and_a_limited_run_can_resume(world):
    orders = [record((await oms_order(world))[1], status="booked") for _ in range(3)]
    fake = FakeNimbus(orders)
    fake.page_size = 2
    params = list_params(full=True)
    sync = NimbusPostShipmentSync(world.db, fake.client())

    first = await sync.run(params, max_pages=1)
    assert first.resume == {"params": params, "cursor": "2"}
    second = await sync.run(params, cursor=first.resume["cursor"])

    assert second.resume is None and second.stats.inserted == 1
    assert await count(world, Shipment) == 3


async def test_rate_limit_waits_for_retry_after(monkeypatch):
    waits: list[float] = []

    async def sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr("app.integrations.nimbuspost.client.asyncio.sleep", sleep)
    replies = [
        httpx.Response(429, headers={"Retry-After": "7"}, json={}),
        httpx.Response(200, json={"success": True, "data": []}),
    ]
    fake = FakeNimbus([])
    fake.handler = lambda request: replies.pop(0)

    await fake.client().list_orders({"limit": 1})

    assert waits == [7.0]


async def test_non_json_reply_is_an_api_error():
    fake = FakeNimbus([])
    fake.handler = lambda request: httpx.Response(200, text="<html>")

    with pytest.raises(NimbusPostApiError):
        await fake.client().list_orders({})


async def test_recent_sync_filters_by_creation_date(monkeypatch):
    monkeypatch.setattr(settings, "NIMBUSPOST_SYNC_LOOKBACK_DAYS", 10)
    now = datetime(2026, 12, 1, 12, 0, 5, 999, tzinfo=UTC)

    recent = list_params(full=False, now=now)

    assert recent["date_field"] == "createdAt"
    assert recent["date_from"] == "2026-11-21T12:00:05+00:00"
    assert "date_from" not in list_params(full=True)


# ------------------------------------------------------------- the sync job
async def integration(w: World, fake: FakeNimbus) -> uuid.UUID:
    row = Integration(
        name="NimbusPost",
        code=IntegrationCode.NIMBUSPOST,
        type=IntegrationType.COURIER,
        status=IntegrationStatus.CONNECTED,
    )
    w.db.add(row)
    await w.db.commit()
    register_adapter(NimbusPostAdapter(client=fake.client()))
    return row.id


async def job(w: World, integration_id, sync_type: str = "full"):
    done = await SyncService(w.db).run_sync(
        integration_id=integration_id, sync_type=sync_type, entity_type="shipments"
    )
    job_id = done.id
    w.db.expire_all()
    return job_id


async def reload(w: World, model, key):
    return await w.db.get(model, key, populate_existing=True)


async def test_job_records_counts_history_and_integration_times(world):
    from app.models.integration import SyncJob

    _, number = await oms_order(world)
    fake = FakeNimbus([record(number), record("#nobody")])
    fake.scans[fake.awb(0)] = DELIVERED_SCANS
    integration_id = await integration(world, fake)

    done = await reload(world, SyncJob, await job(world, integration_id))

    assert done.status == "completed"
    assert (done.records_received, done.records_created, done.records_skipped) == (2, 1, 1)
    details = done.job_metadata["nimbuspost"]
    assert details["matched"] == 1 and details["events_added"] == 4
    assert details["skip_reasons"] == {"no_matching_order": 1}
    assert details["more_pages"] is False
    row = await reload(world, Integration, integration_id)
    assert row.last_sync_at is not None and row.last_successful_sync_at is not None
    assert row.configuration["backlog_complete"] == {"shipments": True}


async def test_job_with_a_failed_record_is_partial(world):
    from app.models.integration import SyncJob

    _, number = await oms_order(world)
    fake = FakeNimbus([record(number)])
    fake.fail[fake.awb(0)] = (500, {})
    integration_id = await integration(world, fake)

    done = await reload(world, SyncJob, await job(world, integration_id))

    assert done.status == "partial" and done.records_failed == 1
    assert await count(world, SyncError) == 1


async def test_rejected_key_fails_the_job_and_records_the_failure(world):
    from app.models.integration import SyncJob

    fake = FakeNimbus([])
    fake.fail["orders"] = (401, {"success": False, "error": {"code": "UNAUTHORIZED"}})
    integration_id = await integration(world, fake)

    done = await reload(world, SyncJob, await job(world, integration_id))

    assert done.status == "failed" and len(fake.requests) == 1
    row = await reload(world, Integration, integration_id)
    assert row.last_failure_at is not None and row.last_successful_sync_at is None
    assert "authentication_error" in row.last_failure_message
    assert "test-secret" not in row.last_failure_message


async def test_job_resumes_an_unfinished_full_pass(world, monkeypatch):
    from app.models.integration import SyncJob

    orders = [record((await oms_order(world))[1], status="booked") for _ in range(2)]
    fake = FakeNimbus(orders)
    fake.page_size = 1
    integration_id = await integration(world, fake)
    monkeypatch.setattr(
        nimbus_sync.NimbusPostShipmentSync.run,
        "__kwdefaults__",
        {**nimbus_sync.NimbusPostShipmentSync.run.__kwdefaults__, "max_pages": 1},
    )

    first = await reload(world, SyncJob, await job(world, integration_id))
    assert first.job_metadata["nimbuspost"]["more_pages"] is True
    row = await reload(world, Integration, integration_id)
    assert row.configuration["backlog_complete"] == {"shipments": False}

    await job(world, integration_id)

    assert await count(world, Shipment) == 2
    row = await reload(world, Integration, integration_id)
    assert row.configuration["backlog_complete"] == {"shipments": True}
    assert row.configuration["nimbuspost_sync_state"] == {}


async def test_live_mode_refuses_the_sync(world, monkeypatch):
    from app.models.integration import SyncJob

    monkeypatch.setattr(settings, "SHOPIFY_LIVE_MODE", True)
    fake = FakeNimbus([])
    integration_id = await integration(world, fake)

    done = await reload(world, SyncJob, await job(world, integration_id))

    assert done.status == "failed" and fake.requests == []


@pytest.mark.parametrize(("enabled", "expected"), [(False, []), (True, ["full"])])
async def test_schedule_runs_only_when_enabled(world, monkeypatch, enabled, expected):
    await integration(world, FakeNimbus([]))
    monkeypatch.setattr(settings, "NIMBUSPOST_SYNC_ENABLED", enabled)
    monkeypatch.setattr(settings, "NIMBUSPOST_API_KEY", "k")
    monkeypatch.setattr(settings, "NIMBUSPOST_API_SECRET", "s")
    calls: list[str] = []
    monkeypatch.setattr(
        sync_tasks.run_sync_task, "delay", lambda _i, sync_type, _e: calls.append(sync_type)
    )

    @asynccontextmanager
    async def session():
        yield world.db

    monkeypatch.setattr(sync_tasks, "AsyncSessionLocal", session)

    await sync_tasks._run_scheduled_sync()

    assert calls == expected


async def test_connection_test_is_not_recorded_as_a_sync(world):
    integration_id = await integration(world, FakeNimbus([]))

    result = await IntegrationService(world.db).run_health_check(integration_id)

    assert result.connected
    row = await reload(world, Integration, integration_id)
    assert row.last_sync_at is None and row.last_successful_sync_at is None
    assert row.configuration["last_connection_test_at"]


async def test_shiprocket_tracking_refresh_ignores_nimbuspost_awbs(world):
    order_a, _ = await oms_order(world)
    _, number = await oms_order(world)
    _, shiprocket_awb = await world.shipment(order_a)
    await run(world, FakeNimbus([record(number, status="booked")]))

    batch = await next_tracking_batch(world.db, None, 10)

    assert [s.awb for s in batch] == [shiprocket_awb]


# -------------------------------------------------------------- IMS reports
async def test_imported_parcels_reach_ims_delivered_and_rto_reports(world):
    await world.item(SKU, stock=100)
    await world.approve(SKU, (SKU, 1))
    numbers = [(await oms_order(world, (SKU, q)))[1] for q in (2, 3, 4)]
    fake = FakeNimbus(
        [record(numbers[0]), record(numbers[1]), record(numbers[2], status="rto_delivered")]
    )
    fake.scans[fake.awb(0)] = DELIVERED_SCANS
    fake.scans[fake.awb(1)] = DELIVERED_SCANS
    fake.scans[fake.awb(2)] = RTO_SCANS
    await run(world, fake)
    delivered_day = (T0 + timedelta(hours=24 + 5.5)).date()

    products = await DeliveredProducts(world.db).build(
        date_from=delivered_day, date_to=delivered_day
    )

    delivered = products["delivered"]
    # 2 + 3; the returned parcel never counts
    assert [u["quantity"] for u in delivered["units"]] == [5]
    assert delivered["shipments"]["delivered"] == 2
    assert delivered["shipments"]["verified"] == 2

    returned_day = (T0 + timedelta(hours=72 + 5.5)).date()
    parcels = await DeliveryReport(world.db)._parcels(returned_day, returned_day)  # noqa: SLF001
    returns = [p for p in parcels.values() if p.returned]
    assert [p.returned.at.date() for p in returns] == [returned_day]
