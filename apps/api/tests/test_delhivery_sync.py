"""Delhivery tracking poll: shipment selection and rotation, applying scans,
idempotency against the webhook, failure handling, dry run, off-by-default
gating, and stock safety. `httpx.MockTransport` only — no network.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from app.core.config import settings
from app.integrations.delhivery import sync as poll_module
from app.integrations.delhivery.client import DelhiveryClient
from app.integrations.delhivery.config import DelhiveryConfig
from app.integrations.delhivery.normalizer import normalize_webhook
from app.integrations.delhivery.sync import (
    POLL_STATE_KEY,
    PollStats,
    next_batch,
    poll_tracking,
)
from app.integrations.retry import RetryPolicy
from app.models.courier import Courier
from app.models.enums import (
    IntegrationStatus,
    IntegrationType,
    PaymentType,
    ShipmentStatus,
)
from app.models.integration import Integration, IntegrationCode
from app.models.inventory import InventoryMovement
from app.models.shipment import Shipment, ShipmentEvent
from app.repositories.integration import IntegrationRepository
from app.services.delhivery_webhook_service import DelhiveryWebhookService
from app.services.order_service import OrderService
from app.services.shipment_service import ShipmentService
from app.tasks import delhivery_sync as sync_task
from app.workers.celery_app import celery_app
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

_TOKEN = "poll-test-token"
_CONFIG = DelhiveryConfig(api_token=_TOKEN, base_url="https://track.delhivery.com")
_FAST = RetryPolicy(max_retries=1, base_delay_seconds=0.001, max_delay_seconds=0.002)
_NOW = datetime.now(UTC)


def _client(handler) -> DelhiveryClient:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return DelhiveryClient(_CONFIG, http_client=http, retry_policy=_FAST)


def _body(awb: str, scans: list[tuple[str, str, str]]) -> dict:
    return {
        "ShipmentData": [
            {
                "Shipment": {
                    "AWB": awb,
                    "ReferenceNo": "X",
                    "Scans": [
                        {
                            "ScanDetail": {
                                "Scan": s,
                                "ScanType": t,
                                "ScanDateTime": when,
                                "ScannedLocation": "Hub",
                                "Instructions": s,
                            }
                        }
                        for s, t, when in scans
                    ],
                }
            }
        ]
    }


def _merge(*bodies: dict) -> dict:
    return {"ShipmentData": [item for b in bodies for item in b["ShipmentData"]]}


def _requested(request: httpx.Request) -> list[str]:
    return [w for w in request.url.params.get("waybill", "").split(",") if w]


_SCANS = [
    ("Manifested", "UD", "2026-12-01T08:00:00"),
    ("In Transit", "UD", "2026-12-01T10:00:00"),
]


def _serving(scans=_SCANS, record: list | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        awbs = _requested(request)
        if record is not None:
            record.append((dict(request.headers), awbs))
        return httpx.Response(200, json=_merge(*(_body(a, scans) for a in awbs)))

    return handler


async def _integration(session: AsyncSession) -> uuid.UUID:
    integration = await IntegrationRepository(session).create(
        name="Delhivery",
        code=IntegrationCode.DELHIVERY,
        type=IntegrationType.COURIER,
        status=IntegrationStatus.DISCONNECTED,
        enabled=True,
    )
    integration_id = integration.id
    await session.commit()
    return integration_id


_counter = {"n": 0}


async def _shipment(session: AsyncSession, awb: str | None, **fields) -> SimpleNamespace:
    _counter["n"] += 1
    order = await OrderService(session).create_order(
        actor=None,
        order_number=f"ORD-S{_counter['n']}",
        customer_id=None,
        order_datetime=datetime.now(UTC),
        currency="INR",
        payment_type=PaymentType.PREPAID,
        shipping_charge=0,
        notes=None,
        items=[],
    )
    order_id = order.id
    shipment = await ShipmentService(session).create_shipment(
        actor=None, order_id=order_id, awb=awb, courier_id=None, expected_delivery_date=None
    )
    shipment_id = shipment.id
    if fields:
        await ShipmentService(session).update_shipment(shipment_id, actor=None, **fields)
    return SimpleNamespace(id=shipment_id, awb=awb, order_id=order_id)


async def _delhivery(session: AsyncSession, awb: str, **fields) -> SimpleNamespace:
    return await _shipment(session, awb, source_system="delhivery", **fields)


async def _state(session: AsyncSession, shipment_id) -> Shipment:
    session.expire_all()
    shipment = await session.get(Shipment, shipment_id)
    await session.refresh(shipment)
    return shipment


async def _count(session: AsyncSession, model) -> int:
    return (await session.execute(select(func.count()).select_from(model))).scalar_one()


# --- selection ---------------------------------------------------------


async def test_only_in_flight_delhivery_shipments_are_selected(db_session: AsyncSession) -> None:
    courier = Courier(name="Delhivery", code="delhivery", is_active=True)
    other_courier = Courier(name="Other", code="other", is_active=True)
    db_session.add_all([courier, other_courier])
    await db_session.flush()
    courier_id, other_id = courier.id, other_courier.id
    await db_session.commit()

    by_source = await _delhivery(db_session, "A-SOURCE")
    by_courier = await _shipment(db_session, "A-COURIER", courier_id=courier_id)
    by_scan = await _shipment(db_session, "A-SCAN")
    await DelhiveryWebhookService(db_session).apply(
        {
            "Shipment": {
                "AWB": "A-SCAN",
                "Status": {
                    "Status": "In Transit",
                    "StatusType": "UD",
                    "StatusDateTime": "2026-12-01T10:00:00",
                },
            }
        }
    )

    await _shipment(db_session, None, source_system="delhivery")  # no AWB
    await _delhivery(db_session, "Z-DELIVERED", current_status=ShipmentStatus.DELIVERED)
    await _delhivery(db_session, "Z-CANCELLED", current_status=ShipmentStatus.CANCELLED)
    await _delhivery(db_session, "Z-RTO-DONE", current_status=ShipmentStatus.RTO_DELIVERED)
    await _delhivery(db_session, "Z-SR-ID", shiprocket_shipment_id="SR-9")
    await _shipment(db_session, "Z-NIMBUS", source_system="nimbuspost", courier_id=courier_id)
    await _shipment(db_session, "Z-PLAIN")  # manual, no Delhivery link at all
    await _shipment(db_session, "Z-OTHER-COURIER", courier_id=other_id)

    picked = await next_batch(db_session, after=None, limit=50, lookback_days=60, now=_NOW)
    assert {s.awb for s in picked} == {"A-SOURCE", "A-COURIER", "A-SCAN"}
    assert {by_source.id, by_courier.id, by_scan.id} == {s.id for s in picked}


async def test_lookback_excludes_old_shipments(db_session: AsyncSession) -> None:
    await _delhivery(db_session, "OLD-1")
    later = _NOW + timedelta(days=90)
    assert await next_batch(db_session, after=None, limit=10, lookback_days=60, now=later) == []
    assert len(await next_batch(db_session, after=None, limit=10, lookback_days=60, now=_NOW)) == 1


async def test_rotation_walks_every_shipment_and_wraps(db_session: AsyncSession) -> None:
    for i in range(5):
        await _delhivery(db_session, f"ROT-{i}")
    seen: list[str] = []
    after = None
    for _ in range(3):
        batch = await next_batch(db_session, after=after, limit=2, lookback_days=60, now=_NOW)
        assert len(batch) == 2
        seen.extend(s.awb for s in batch)
        after = batch[-1].id
    assert set(seen) == {f"ROT-{i}" for i in range(5)}
    assert len(seen) == 6  # wrapped around once to fill the last batch


# --- applying scans ----------------------------------------------------


async def test_poll_applies_scans_and_a_second_poll_changes_nothing(
    db_session: AsyncSession,
) -> None:
    await _integration(db_session)
    shipment = await _delhivery(db_session, "P1")
    seen: list = []

    stats = await poll_tracking(db_session, _client(_serving(record=seen)))

    assert (stats.shipments_selected, stats.batches) == (1, 1)
    assert (stats.scans_seen, stats.scans_created, stats.scans_duplicate) == (2, 2, 0)
    state = await _state(db_session, shipment.id)
    assert state.current_status == ShipmentStatus.IN_TRANSIT
    assert state.last_tracking_update_at == datetime(2026, 12, 1, 4, 30, tzinfo=UTC)
    events = (await db_session.execute(select(ShipmentEvent))).scalars().all()
    assert {e.source for e in events} == {"delhivery_sync"}
    assert {e.courier_name for e in events} == {"Delhivery"}
    assert seen[0][0]["authorization"] == f"Token {_TOKEN}"
    assert seen[0][1] == ["P1"]

    again = await poll_tracking(db_session, _client(_serving()))
    assert (again.scans_created, again.scans_duplicate) == (0, 2)
    assert await _count(db_session, ShipmentEvent) == 2


async def test_a_scan_already_received_by_webhook_is_not_stored_again(
    db_session: AsyncSession,
) -> None:
    await _integration(db_session)
    shipment = await _delhivery(db_session, "P2")
    await DelhiveryWebhookService(db_session).apply(
        {
            "Shipment": {
                "AWB": "P2",
                "ReferenceNo": "X",
                "NSLCode": "X-UCI",
                "Status": {
                    "Status": "In Transit",
                    "StatusType": "UD",
                    "StatusDateTime": "2026-12-01T10:00:00",
                    "Instructions": "worded differently here",
                },
            }
        }
    )
    stats = await poll_tracking(db_session, _client(_serving()))
    assert (stats.scans_created, stats.scans_duplicate) == (1, 1)  # only "Manifested" is new
    assert await _count(db_session, ShipmentEvent) == 2
    assert (await _state(db_session, shipment.id)).current_status == ShipmentStatus.IN_TRANSIT


async def test_poll_never_regresses_a_newer_webhook_status(db_session: AsyncSession) -> None:
    await _integration(db_session)
    shipment = await _delhivery(db_session, "P3")
    await DelhiveryWebhookService(db_session).apply(
        {
            "Shipment": {
                "AWB": "P3",
                "Status": {
                    "Status": "Delivered",
                    "StatusType": "DL",
                    "StatusDateTime": "2026-12-03T12:00:00",
                },
            }
        }
    )
    await poll_tracking(db_session, _client(_serving()))
    assert (await _state(db_session, shipment.id)).current_status == ShipmentStatus.DELIVERED


async def test_scans_for_unrequested_awbs_are_ignored(db_session: AsyncSession) -> None:
    await _integration(db_session)
    await _delhivery(db_session, "P4")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_merge(_body("P4", _SCANS[:1]), _body("STRANGER", _SCANS)))

    stats = await poll_tracking(db_session, _client(handler))
    assert stats.scans_unknown_awb == 2 and stats.scans_created == 1
    assert await _count(db_session, ShipmentEvent) == 1


async def test_awbs_with_no_data_are_counted(db_session: AsyncSession) -> None:
    await _integration(db_session)
    await _delhivery(db_session, "P5")
    stats = await poll_tracking(db_session, _client(lambda r: httpx.Response(200, json={})))
    assert stats.awbs_without_data == 1 and stats.errors == 0


async def test_unmapped_statuses_are_recorded_and_reported(db_session: AsyncSession) -> None:
    await _integration(db_session)
    shipment = await _delhivery(db_session, "P6")
    scans = [("Pending", "UD", "2026-12-01T09:00:00"), ("In Transit", "UD", "2026-12-01T10:00:00")]
    stats = await poll_tracking(db_session, _client(_serving(scans)))
    assert stats.unmapped == {("Pending", "UD"): 1}
    assert stats.as_dict()["unmapped"] == {"Pending|UD": 1}
    assert (await _state(db_session, shipment.id)).current_status == ShipmentStatus.IN_TRANSIT


# --- batching and failures ---------------------------------------------


async def test_batches_respect_the_size_and_the_per_run_cap(db_session: AsyncSession) -> None:
    await _integration(db_session)
    for i in range(7):
        await _delhivery(db_session, f"B{i}")
    seen: list = []
    stats = await poll_tracking(
        db_session, _client(_serving(record=seen)), batch_size=3, max_batches=2
    )
    assert [len(r[1]) for r in seen] == [3, 3]
    assert stats.shipments_selected == 6 and stats.batches == 2
    integration = (await db_session.execute(select(Integration))).scalars().one()
    state = integration.configuration[POLL_STATE_KEY]
    assert state["cursor"] is not None  # more shipments remain for the next run


async def test_cursor_wraps_when_the_whole_set_was_reached(db_session: AsyncSession) -> None:
    await _integration(db_session)
    for i in range(2):
        await _delhivery(db_session, f"W{i}")
    await poll_tracking(db_session, _client(_serving()), batch_size=5, max_batches=2)
    db_session.expire_all()
    integration = (await db_session.execute(select(Integration))).scalars().one()
    assert integration.configuration[POLL_STATE_KEY]["cursor"] is None
    assert integration.last_successful_sync_at is not None


async def test_a_rejected_batch_is_retried_awb_by_awb(db_session: AsyncSession) -> None:
    await _integration(db_session)
    await _delhivery(db_session, "GOOD1")
    await _delhivery(db_session, "BAD")
    await _delhivery(db_session, "GOOD2")
    calls: list[list[str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        awbs = _requested(request)
        calls.append(awbs)
        if len(awbs) > 1 or awbs == ["BAD"]:
            return httpx.Response(400, json={"detail": "bad waybill"})
        return httpx.Response(200, json=_body(awbs[0], _SCANS[:1]))

    stats = await poll_tracking(db_session, _client(handler))
    assert stats.errors == 0
    assert stats.scans_created == 2  # GOOD1 and GOOD2 still got their scans
    assert stats.awbs_without_data == 1  # only BAD has none
    assert calls[0] and len(calls[0]) == 3 and len(calls) == 4


@pytest.mark.parametrize(
    ("status", "reason"), [(401, "authentication_error"), (403, "authorization_error")]
)
async def test_auth_failures_stop_the_run_and_flag_the_integration(
    db_session: AsyncSession, status, reason
) -> None:
    await _integration(db_session)
    for i in range(4):
        await _delhivery(db_session, f"E{i}")
    calls: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(status, json={"detail": _TOKEN})

    stats = await poll_tracking(db_session, _client(handler), batch_size=2)
    assert stats.stopped_reason == reason and len(calls) == 1
    db_session.expire_all()
    integration = (await db_session.execute(select(Integration))).scalars().one()
    assert integration.last_failure_at is not None
    assert _TOKEN not in (integration.last_failure_message or "")
    assert _TOKEN not in str(integration.configuration)


async def test_rate_limiting_stops_the_run(db_session: AsyncSession) -> None:
    await _integration(db_session)
    for i in range(4):
        await _delhivery(db_session, f"R{i}")
    stats = await poll_tracking(
        db_session,
        _client(lambda r: httpx.Response(429, headers={"retry-after": "0"})),
        batch_size=2,
    )
    assert stats.stopped_reason == "http_429"


async def test_repeated_server_errors_stop_the_run(db_session: AsyncSession) -> None:
    await _integration(db_session)
    for i in range(8):
        await _delhivery(db_session, f"S{i}")
    stats = await poll_tracking(
        db_session, _client(lambda r: httpx.Response(503)), batch_size=2, max_batches=8
    )
    assert stats.stopped_reason == "repeated_errors" and stats.errors == 3


async def test_an_exhausted_time_budget_stops_before_any_call(db_session: AsyncSession) -> None:
    await _integration(db_session)
    await _delhivery(db_session, "T1")
    calls: list = []
    stats = await poll_tracking(db_session, _client(_serving(record=calls)), time_budget_seconds=-1)
    assert stats.stopped_reason == "time_budget" and calls == []


async def test_one_failing_scan_does_not_stop_the_rest(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _integration(db_session)
    await _delhivery(db_session, "F1")
    real = poll_module.apply_delhivery_tracking_event
    calls = {"n": 0}

    async def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom")
        return await real(*args, **kwargs)

    monkeypatch.setattr(poll_module, "apply_delhivery_tracking_event", flaky)
    stats = await poll_tracking(db_session, _client(_serving()))
    assert stats.errors == 1 and stats.scans_created == 1


# --- dry run ------------------------------------------------------------


async def test_dry_run_writes_nothing_but_reports_what_would_happen(
    db_session: AsyncSession,
) -> None:
    await _integration(db_session)
    shipment = await _delhivery(db_session, "D1")
    scans = [("Pending", "UD", "2026-12-01T09:00:00"), ("In Transit", "UD", "2026-12-01T10:00:00")]
    stats = await poll_tracking(db_session, _client(_serving(scans)), dry_run=True)

    assert stats.scans_created == 2 and stats.scans_duplicate == 0
    assert stats.unmapped == {("Pending", "UD"): 1}
    assert await _count(db_session, ShipmentEvent) == 0
    assert (await _state(db_session, shipment.id)).current_status == ShipmentStatus.PENDING
    db_session.expire_all()
    integration = (await db_session.execute(select(Integration))).scalars().one()
    assert POLL_STATE_KEY not in (integration.configuration or {})

    await poll_tracking(db_session, _client(_serving(scans)))
    again = await poll_tracking(db_session, _client(_serving(scans)), dry_run=True)
    assert again.scans_created == 0 and again.scans_duplicate == 2


# --- stock safety --------------------------------------------------------


async def test_polling_a_full_delivery_never_touches_stock_code(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services import ims_shipment_stock_service as ims_stock
    from app.services.inventory_service import InventoryService

    async def boom(*a, **k):
        raise AssertionError("stock code must never run for a Delhivery scan")

    monkeypatch.setattr(InventoryService, "apply_dispatch", boom)
    monkeypatch.setattr(InventoryService, "apply_rto_restock", boom)
    monkeypatch.setattr(ims_stock, "run_shipment_stock_hook", boom)
    monkeypatch.setattr(ims_stock.ShipmentStockService, "reconcile", boom)

    await _integration(db_session)
    shipment = await _delhivery(db_session, "K1")
    scans = [
        ("Manifested", "UD", "2026-12-01T08:00:00"),
        ("In Transit", "UD", "2026-12-01T10:00:00"),
        ("Dispatched", "UD", "2026-12-02T09:00:00"),
        ("Delivered", "DL", "2026-12-02T15:00:00"),
    ]
    await poll_tracking(db_session, _client(_serving(scans)))
    assert (await _state(db_session, shipment.id)).current_status == ShipmentStatus.DELIVERED
    assert await _count(db_session, InventoryMovement) == 0

    rto = await _delhivery(db_session, "K2")
    await poll_tracking(
        db_session,
        _client(
            _serving(
                [("In Transit", "RT", "2026-12-04T10:00:00"), ("RTO", "DL", "2026-12-06T10:00:00")]
            )
        ),
    )
    assert (await _state(db_session, rto.id)).current_status == ShipmentStatus.RTO_DELIVERED
    assert await _count(db_session, InventoryMovement) == 0


# --- off by default / gating ----------------------------------------------


async def test_everything_is_off_by_default() -> None:
    assert settings.DELHIVERY_SYNC_ENABLED is False
    assert sync_task.is_enabled() is False


@pytest.mark.parametrize(
    ("enabled", "token", "live", "expected"),
    [
        (True, "tok", False, True),
        (False, "tok", False, False),
        (True, None, False, False),
        (True, "  ", False, False),
        (True, "tok", True, False),
    ],
)
async def test_gating(monkeypatch, enabled, token, live, expected) -> None:
    monkeypatch.setattr(settings, "DELHIVERY_SYNC_ENABLED", enabled)
    monkeypatch.setattr(settings, "DELHIVERY_API_TOKEN", token)
    monkeypatch.setattr(settings, "SHOPIFY_LIVE_MODE", live)
    assert sync_task.is_enabled() is expected


async def test_disabled_task_makes_no_database_or_network_access(monkeypatch) -> None:
    monkeypatch.setattr(settings, "DELHIVERY_SYNC_ENABLED", False)

    def touched(*a, **k):
        raise AssertionError("must not run when disabled")

    monkeypatch.setattr(sync_task, "AsyncSessionLocal", touched)
    monkeypatch.setattr(sync_task, "DelhiveryClient", touched)
    monkeypatch.setattr(sync_task, "_poll", touched)
    assert sync_task.poll_delhivery_tracking_task.run() is None


async def test_the_poll_is_scheduled_by_beat_and_registered() -> None:
    entry = celery_app.conf.beat_schedule["poll-delhivery-tracking"]
    assert entry["task"] == "delhivery.poll_tracking"
    assert "delhivery.poll_tracking" in celery_app.tasks


async def test_a_poll_stats_object_carries_no_awb_or_token() -> None:
    stats = PollStats()
    stats.unmapped[("Pending", "UD")] += 1
    dumped = str(stats.as_dict())
    assert _TOKEN not in dumped and "AWB" not in dumped


async def test_poll_uses_the_same_event_key_as_the_webhook() -> None:
    from app.integrations.delhivery.normalizer import normalize_tracking_response

    hook = normalize_webhook(
        {
            "Shipment": {
                "AWB": "Q1",
                "Status": {
                    "Status": "In Transit",
                    "StatusType": "UD",
                    "StatusDateTime": "2026-12-01T10:00:00",
                },
            }
        }
    )
    keys = {e["external_event_id"] for e in normalize_tracking_response(_body("Q1", _SCANS))}
    assert hook["external_event_id"] in keys
