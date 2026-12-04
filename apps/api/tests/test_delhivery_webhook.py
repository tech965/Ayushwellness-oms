"""Delhivery Scan Push webhook: authentication, durable ingestion, enqueue-then-ack,
idempotency, recovery, matching rules, and stock safety end to end.

No network, no broker: Celery enqueueing is replaced by a recorder.
"""

from __future__ import annotations

import contextlib
import json
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from app.core.config import settings
from app.integrations.delhivery.normalizer import normalize_webhook
from app.models.enums import (
    IntegrationStatus,
    IntegrationType,
    PaymentType,
    ShipmentStatus,
    WebhookEventStatus,
)
from app.models.integration import Integration, IntegrationCode, WebhookEvent
from app.models.inventory import InventoryMovement
from app.models.product import ProductVariant
from app.models.shipment import Shipment, ShipmentEvent
from app.repositories.integration import IntegrationRepository
from app.repositories.product import ProductRepository, ProductVariantRepository
from app.repositories.webhook_event import WebhookEventRepository
from app.schemas.order import OrderItemCreateRequest
from app.services.delhivery_webhook_service import DelhiveryWebhookService
from app.services.order_service import OrderService
from app.services.shipment_service import ShipmentService
from app.services.webhook_service import WebhookService
from app.tasks import delhivery_webhook as delhivery_tasks
from app.tasks import webhook_processing
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

_SECRET = "delhivery-hook-secret-value"
_URL = "/api/v1/webhooks/couriers/delhivery"
_HEADER = "X-Delhivery-Webhook-Secret"


@pytest.fixture(autouse=True)
def _enable_webhook(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "DELHIVERY_WEBHOOK_ENABLED", True)
    monkeypatch.setattr(settings, "DELHIVERY_WEBHOOK_SECRET", _SECRET)
    monkeypatch.setattr(settings, "DELHIVERY_WEBHOOK_AUTH_HEADER", _HEADER)


@pytest.fixture
def enqueued(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    def _apply_async(args=None, kwargs=None, **options):
        assert options.get("retry") is False  # fail fast: never hold the request on a dead broker
        calls.append(args[0])

    monkeypatch.setattr(delhivery_tasks.process_delhivery_event_task, "apply_async", _apply_async)
    return calls


class _SessionCM:
    """Stands in for `AsyncSessionLocal` using the test's own session."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def __call__(self):
        return self

    async def __aenter__(self) -> AsyncSession:
        return self._session

    async def __aexit__(self, *exc_info: object) -> None:
        return None


def _payload(
    *, awb="DL100", status="In Transit", stype="UD", when="2026-12-01T10:00:00", ref="ORD-1"
) -> dict:
    return {
        "Shipment": {
            "AWB": awb,
            "ReferenceNo": ref,
            "NSLCode": "X-UCI",
            "Status": {
                "Status": status,
                "StatusType": stype,
                "StatusDateTime": when,
                "StatusLocation": "Delhi_Hub (Delhi)",
                "Instructions": "Shipment in transit",
            },
            "Consignee": {"Name": "Private Person", "Phone": "9999999999", "Address": "1 Road"},
        }
    }


def _headers(secret: str = _SECRET, name: str = _HEADER) -> dict[str, str]:
    return {name: secret, "content-type": "application/json"}


async def _integration(session: AsyncSession) -> Integration:
    integration = await IntegrationRepository(session).create(
        name="Delhivery",
        code=IntegrationCode.DELHIVERY,
        type=IntegrationType.COURIER,
        status=IntegrationStatus.DISCONNECTED,
        enabled=True,
    )
    await session.commit()
    return integration


async def _post(client: AsyncClient, body, headers=None):
    content = body if isinstance(body, bytes) else json.dumps(body).encode()
    return await client.post(_URL, content=content, headers=headers or _headers())


async def _events(session: AsyncSession) -> list[WebhookEvent]:
    session.expire_all()
    return list((await session.execute(select(WebhookEvent))).scalars().all())


async def _setup_shipment(session: AsyncSession, *, awb="DL100", stock=10):
    product, _ = await ProductRepository(session).upsert_by_external_id(
        source_system="shopify", external_id="prod-DW", title="Product DW"
    )
    variant, _ = await ProductVariantRepository(session).upsert_by_external_id(
        source_system="shopify",
        external_id="var-DW",
        product_id=product.id,
        sku="SKU-DW",
        price=Decimal("100.00"),
        available_quantity=stock,
        packets_per_box=1,
        pack_size=1,
        inventory_quantity=0,
    )
    variant_id = variant.id
    await session.commit()
    order = await OrderService(session).create_order(
        actor=None,
        order_number="ORD-1",
        customer_id=None,
        order_datetime=datetime.now(UTC),
        currency="INR",
        payment_type=PaymentType.PREPAID,
        shipping_charge=Decimal("0"),
        notes=None,
        items=[
            OrderItemCreateRequest(
                product_variant_id=None,
                sku="SKU-DW",
                product_name="P",
                quantity=2,
                unit_price=Decimal("100.00"),
            )
        ],
    )
    order_id = order.id
    shipment = await ShipmentService(session).create_shipment(
        actor=None, order_id=order_id, awb=awb, courier_id=None, expected_delivery_date=None
    )
    return variant_id, order_id, SimpleNamespace(id=shipment.id)


async def _stock(session: AsyncSession, variant_id) -> int:
    session.expire_all()
    return (await session.get(ProductVariant, variant_id)).available_quantity


async def _count(session: AsyncSession, model) -> int:
    return (await session.execute(select(func.count()).select_from(model))).scalar_one()


async def _shipment(session: AsyncSession, shipment_id) -> Shipment:
    session.expire_all()
    shipment = await session.get(Shipment, shipment_id)
    await session.refresh(shipment)
    return shipment


# --- gate and authentication -------------------------------------------


async def test_disabled_webhook_rejects_without_storing(
    client: AsyncClient, db_session: AsyncSession, enqueued, monkeypatch
) -> None:
    await _integration(db_session)
    monkeypatch.setattr(settings, "DELHIVERY_WEBHOOK_ENABLED", False)
    response = await _post(client, _payload())
    assert response.status_code == 503
    assert await _events(db_session) == []
    assert enqueued == []


@pytest.mark.parametrize("configured_secret", [None, "", "   "])
async def test_unset_secret_rejects_every_delivery(
    client: AsyncClient, db_session: AsyncSession, enqueued, monkeypatch, configured_secret
) -> None:
    await _integration(db_session)
    monkeypatch.setattr(settings, "DELHIVERY_WEBHOOK_SECRET", configured_secret)
    response = await _post(client, _payload(), headers=_headers(secret="anything"))
    assert response.status_code == 401
    assert await _events(db_session) == [] and enqueued == []


@pytest.mark.parametrize("headers", [{}, {_HEADER: ""}, {_HEADER: "wrong"}, {"X-Other": _SECRET}])
async def test_missing_or_wrong_credentials_are_rejected(
    client: AsyncClient, db_session: AsyncSession, enqueued, headers
) -> None:
    await _integration(db_session)
    response = await client.post(_URL, content=json.dumps(_payload()).encode(), headers={**headers})
    assert response.status_code == 401
    assert _SECRET not in response.text
    assert await _events(db_session) == [] and enqueued == []


async def test_custom_authorization_style_header_is_supported(
    client: AsyncClient, db_session: AsyncSession, enqueued, monkeypatch
) -> None:
    await _integration(db_session)
    monkeypatch.setattr(settings, "DELHIVERY_WEBHOOK_AUTH_HEADER", "Authorization")
    monkeypatch.setattr(settings, "DELHIVERY_WEBHOOK_SECRET", "Token abc123")
    ok = await _post(client, _payload(), headers=_headers("Token abc123", "Authorization"))
    assert ok.status_code == 200
    bad = await _post(client, _payload(), headers=_headers("Token nope", "Authorization"))
    assert bad.status_code == 401


async def test_malformed_and_non_object_bodies_are_400(
    client: AsyncClient, db_session: AsyncSession, enqueued
) -> None:
    await _integration(db_session)
    assert (await _post(client, b"{not json")).status_code == 400
    assert (await _post(client, [1, 2])).status_code == 400
    assert await _events(db_session) == [] and enqueued == []


async def test_oversized_body_is_rejected(client: AsyncClient, db_session: AsyncSession) -> None:
    await _integration(db_session)
    assert (await _post(client, b"x" * (256 * 1024 + 1))).status_code == 413


async def test_missing_integration_row_is_404(client: AsyncClient, enqueued) -> None:
    assert (await _post(client, _payload())).status_code == 404
    assert enqueued == []


# --- durable ingestion, enqueue-then-ack, idempotency -------------------


async def test_valid_delivery_is_stored_enqueued_then_acked(
    client: AsyncClient, db_session: AsyncSession, enqueued
) -> None:
    await _integration(db_session)
    response = await _post(client, _payload())

    assert response.status_code == 200 and response.json() == {"success": True}
    (event,) = await _events(db_session)
    assert event.status == WebhookEventStatus.RECEIVED
    assert event.external_event_id == normalize_webhook(_payload())["external_event_id"]
    assert event.external_resource_id == "DL100"
    assert enqueued == [str(event.id)]
    # Consignee details are never persisted.
    assert "Private Person" not in json.dumps(event.payload)
    assert "9999999999" not in json.dumps(event.payload)
    assert event.payload["Shipment"]["AWB"] == "DL100"


async def test_enqueue_failure_is_a_503_and_the_event_is_kept_for_retry(
    client: AsyncClient, db_session: AsyncSession, enqueued, monkeypatch
) -> None:
    await _integration(db_session)

    def _down(*args, **kwargs):
        raise ConnectionError("broker down")

    monkeypatch.setattr(delhivery_tasks.process_delhivery_event_task, "apply_async", _down)
    first = await _post(client, _payload())
    assert first.status_code == 503
    (event,) = await _events(db_session)
    assert event.status == WebhookEventStatus.RECEIVED

    # Delhivery retries once the broker is back: same event, now enqueued.
    monkeypatch.undo()
    monkeypatch.setattr(settings, "DELHIVERY_WEBHOOK_ENABLED", True)
    monkeypatch.setattr(settings, "DELHIVERY_WEBHOOK_SECRET", _SECRET)
    monkeypatch.setattr(settings, "DELHIVERY_WEBHOOK_AUTH_HEADER", _HEADER)
    recorded: list[str] = []
    monkeypatch.setattr(
        delhivery_tasks.process_delhivery_event_task,
        "apply_async",
        lambda args=None, kwargs=None, **o: recorded.append(args[0]),
    )
    second = await _post(client, _payload())
    assert second.status_code == 200
    assert len(await _events(db_session)) == 1
    assert recorded == [str(event.id)]


async def test_redelivery_of_a_finished_event_is_a_noop(
    client: AsyncClient, db_session: AsyncSession, enqueued
) -> None:
    await _integration(db_session)
    await _post(client, _payload())
    (event,) = await _events(db_session)
    await WebhookService(db_session).mark_processed(event.id)

    again = await _post(client, _payload())
    assert again.status_code == 200
    assert len(await _events(db_session)) == 1
    assert len(enqueued) == 1  # not queued a second time


async def test_distinct_scans_are_distinct_events(
    client: AsyncClient, db_session: AsyncSession, enqueued
) -> None:
    await _integration(db_session)
    await _post(client, _payload(when="2026-12-01T10:00:00"))
    await _post(client, _payload(when="2026-12-01T11:00:00"))
    await _post(client, _payload(status="Dispatched", when="2026-12-01T10:00:00"))
    assert len(await _events(db_session)) == 3


async def test_changed_instructions_do_not_create_a_second_event(
    client: AsyncClient, db_session: AsyncSession, enqueued
) -> None:
    await _integration(db_session)
    other = _payload()
    other["Shipment"]["Status"]["Instructions"] = "Different wording"
    other["Shipment"]["NSLCode"] = "X-OTHER"
    await _post(client, _payload())
    await _post(client, other)
    assert len(await _events(db_session)) == 1


async def test_concurrent_identical_delivery_losing_the_insert_race_is_a_duplicate(
    client: AsyncClient, db_session: AsyncSession, enqueued, monkeypatch
) -> None:
    await _integration(db_session)
    real_ingest = WebhookService.ingest

    async def _lost_race(self, **kwargs):
        await real_ingest(self, **kwargs)  # the "other" delivery wins and commits
        raise IntegrityError("insert", {}, Exception("duplicate key"))

    monkeypatch.setattr(WebhookService, "ingest", _lost_race)
    response = await _post(client, _payload())
    assert response.status_code == 200
    assert len(await _events(db_session)) == 1


async def test_unusable_payload_is_stored_ignored_and_acked_once(
    client: AsyncClient, db_session: AsyncSession, enqueued
) -> None:
    await _integration(db_session)
    body = _payload(awb="")
    assert (await _post(client, body)).status_code == 200
    assert (await _post(client, body)).status_code == 200
    (event,) = await _events(db_session)
    assert event.status == WebhookEventStatus.IGNORED
    assert event.error_message == "unusable_payload"
    assert enqueued == []


async def test_ack_is_fast_on_the_request_path(
    client: AsyncClient, db_session: AsyncSession, enqueued
) -> None:
    await _integration(db_session)
    await _post(client, _payload(when="2026-12-01T09:00:00"))  # warm-up
    started = time.perf_counter()
    response = await _post(client, _payload(when="2026-12-01T09:30:00"))
    elapsed = time.perf_counter() - started
    assert response.status_code == 200
    assert elapsed < 0.5, f"webhook took {elapsed:.3f}s"


# --- processing: matching and state ----------------------------------------


async def _deliver_and_process(client, session, enqueued, body, monkeypatch=None):
    response = await _post(client, body)
    assert response.status_code == 200
    event_id = enqueued[-1]
    import uuid

    return await delhivery_tasks.process_delhivery_event(_SessionCM(session), uuid.UUID(event_id))


async def test_end_to_end_awb_match_updates_shipment_and_never_touches_stock(
    client: AsyncClient, db_session: AsyncSession, enqueued, monkeypatch
) -> None:
    from app.services import ims_shipment_stock_service as ims_stock
    from app.services.inventory_service import InventoryService

    async def _boom(*a, **k):
        raise AssertionError("stock code must never run for a Delhivery scan")

    monkeypatch.setattr(InventoryService, "apply_dispatch", _boom)
    monkeypatch.setattr(InventoryService, "apply_rto_restock", _boom)
    monkeypatch.setattr(ims_stock, "run_shipment_stock_hook", _boom)
    monkeypatch.setattr(ims_stock.ShipmentStockService, "reconcile", _boom)

    await _integration(db_session)
    variant_id, _, shipment = await _setup_shipment(db_session)

    for status, stype, when in [
        ("In Transit", "UD", "2026-12-01T10:00:00"),
        ("Dispatched", "UD", "2026-12-02T09:00:00"),
        ("Delivered", "DL", "2026-12-02T15:00:00"),
    ]:
        outcome = await _deliver_and_process(
            client, db_session, enqueued, _payload(status=status, stype=stype, when=when)
        )
        assert outcome == "processed"

    state = await _shipment(db_session, shipment.id)
    assert state.current_status == ShipmentStatus.DELIVERED
    assert state.actual_delivery_date == datetime(2026, 12, 2, 9, 30, tzinfo=UTC)
    assert await _stock(db_session, variant_id) == 10
    assert await _count(db_session, InventoryMovement) == 0
    assert {e.status for e in await _events(db_session)} == {WebhookEventStatus.PROCESSED}


async def test_processing_the_same_event_twice_changes_nothing(
    client: AsyncClient, db_session: AsyncSession, enqueued
) -> None:
    await _integration(db_session)
    _, _, shipment = await _setup_shipment(db_session)
    import uuid

    await _post(client, _payload())
    event_id = uuid.UUID(enqueued[-1])
    assert await delhivery_tasks.process_delhivery_event(_SessionCM(db_session), event_id) == (
        "processed"
    )
    assert await delhivery_tasks.process_delhivery_event(_SessionCM(db_session), event_id) == (
        "already_done"
    )
    assert await _count(db_session, ShipmentEvent) == 1


async def test_a_redelivered_event_after_processing_does_not_duplicate_the_scan(
    client: AsyncClient, db_session: AsyncSession, enqueued
) -> None:
    await _integration(db_session)
    await _setup_shipment(db_session)
    await _deliver_and_process(client, db_session, enqueued, _payload())
    # Delhivery sends the same scan again, and the poll later returns it too.
    await _post(client, _payload())
    assert await _count(db_session, ShipmentEvent) == 1
    svc = DelhiveryWebhookService(db_session)
    again = await svc.apply(_payload())
    assert again.matched is True and again.created_event is False
    assert await _count(db_session, ShipmentEvent) == 1


async def test_unmatched_awb_is_ignored_and_no_shipment_is_created(
    client: AsyncClient, db_session: AsyncSession, enqueued
) -> None:
    await _integration(db_session)
    before = await _count(db_session, Shipment)
    outcome = await _deliver_and_process(
        client, db_session, enqueued, _payload(awb="UNKNOWN", ref="NO-SUCH-ORDER")
    )
    assert outcome == "ignored"
    (event,) = await _events(db_session)
    assert event.status == WebhookEventStatus.IGNORED
    assert event.error_message == "no_matching_shipment:unmatched"
    assert await _count(db_session, Shipment) == before


async def test_reference_no_matches_the_orders_single_awbless_shipment(
    client: AsyncClient, db_session: AsyncSession, enqueued
) -> None:
    await _integration(db_session)
    _, _, shipment = await _setup_shipment(db_session, awb=None)
    outcome = await _deliver_and_process(client, db_session, enqueued, _payload(awb="DLNEW1"))
    assert outcome == "processed"
    state = await _shipment(db_session, shipment.id)
    assert state.awb == "DLNEW1"
    assert state.current_status == ShipmentStatus.IN_TRANSIT


async def test_reference_no_never_attaches_to_a_shipment_with_a_different_awb(
    client: AsyncClient, db_session: AsyncSession, enqueued
) -> None:
    await _integration(db_session)
    _, _, shipment = await _setup_shipment(db_session, awb="OTHERAWB")
    await _deliver_and_process(client, db_session, enqueued, _payload(awb="DLNEW1"))
    (event,) = await _events(db_session)
    assert event.error_message == "no_matching_shipment:reference_no_conflicting_shipment"
    state = await _shipment(db_session, shipment.id)
    assert state.awb == "OTHERAWB" and state.current_status == ShipmentStatus.PENDING
    assert await _count(db_session, ShipmentEvent) == 0


async def test_reference_no_with_several_shipments_is_ambiguous(
    client: AsyncClient, db_session: AsyncSession, enqueued
) -> None:
    await _integration(db_session)
    _, order_id, _ = await _setup_shipment(db_session, awb=None)
    await ShipmentService(db_session).create_shipment(
        actor=None, order_id=order_id, awb=None, courier_id=None, expected_delivery_date=None
    )
    await _deliver_and_process(client, db_session, enqueued, _payload(awb="DLNEW1"))
    (event,) = await _events(db_session)
    assert event.error_message == "no_matching_shipment:ambiguous_multiple_shipments_for_order"


@pytest.mark.parametrize("owner", ["shiprocket_id", "nimbuspost_source"])
async def test_a_shipment_owned_by_another_courier_integration_is_left_alone(
    client: AsyncClient, db_session: AsyncSession, enqueued, owner
) -> None:
    await _integration(db_session)
    _, _, shipment = await _setup_shipment(db_session)
    fields = (
        {"shiprocket_shipment_id": "SR-1"}
        if owner == "shiprocket_id"
        else {"source_system": "nimbuspost"}
    )
    await ShipmentService(db_session).update_shipment(shipment.id, actor=None, **fields)

    await _deliver_and_process(client, db_session, enqueued, _payload())
    (event,) = await _events(db_session)
    assert event.error_message == "no_matching_shipment:owned_by_other_courier_integration"
    state = await _shipment(db_session, shipment.id)
    assert state.current_status == ShipmentStatus.PENDING
    assert await _count(db_session, ShipmentEvent) == 0


async def test_processing_stays_off_when_the_switch_is_off_and_nothing_is_lost(
    client: AsyncClient, db_session: AsyncSession, enqueued, monkeypatch
) -> None:
    import uuid

    await _integration(db_session)
    await _setup_shipment(db_session)
    await _post(client, _payload())
    event_id = uuid.UUID(enqueued[-1])

    monkeypatch.setattr(settings, "DELHIVERY_WEBHOOK_ENABLED", False)
    assert await delhivery_tasks.process_delhivery_event(_SessionCM(db_session), event_id) == (
        "disabled"
    )
    (event,) = await _events(db_session)
    assert event.status == WebhookEventStatus.RECEIVED
    assert await _count(db_session, ShipmentEvent) == 0

    monkeypatch.setattr(settings, "DELHIVERY_WEBHOOK_ENABLED", True)
    assert await delhivery_tasks.process_delhivery_event(_SessionCM(db_session), event_id) == (
        "processed"
    )


async def test_a_processing_failure_marks_failed_and_a_retry_recovers(
    client: AsyncClient, db_session: AsyncSession, enqueued, monkeypatch
) -> None:
    import uuid

    await _integration(db_session)
    _, _, shipment = await _setup_shipment(db_session)
    await _post(client, _payload())
    event_id = uuid.UUID(enqueued[-1])

    real_apply = DelhiveryWebhookService.apply

    async def _broken(self, payload, **kwargs):
        raise RuntimeError("database hiccup with secret-looking text " + _SECRET)

    monkeypatch.setattr(DelhiveryWebhookService, "apply", _broken)
    with pytest.raises(RuntimeError):
        await delhivery_tasks.process_delhivery_event(_SessionCM(db_session), event_id)
    (event,) = await _events(db_session)
    assert event.status == WebhookEventStatus.FAILED
    assert _SECRET not in (event.error_message or "")  # only the exception type is stored

    monkeypatch.setattr(DelhiveryWebhookService, "apply", real_apply)
    assert await delhivery_tasks.process_delhivery_event(_SessionCM(db_session), event_id) == (
        "processed"
    )
    assert (await _shipment(db_session, shipment.id)).current_status == ShipmentStatus.IN_TRANSIT
    assert await _count(db_session, ShipmentEvent) == 1


async def test_a_failed_event_is_requeued_by_the_webhook_retry(
    client: AsyncClient, db_session: AsyncSession, enqueued
) -> None:
    await _integration(db_session)
    await _post(client, _payload())
    (event,) = await _events(db_session)
    await WebhookService(db_session).mark_failed(event.id, error_message="x")
    await _post(client, _payload())
    assert len(enqueued) == 2 and len(await _events(db_session)) == 1


# --- recovery of stuck events ------------------------------------------------


async def test_stuck_received_event_is_recovered_through_the_generic_sweeper(
    client: AsyncClient, db_session: AsyncSession, enqueued, monkeypatch
) -> None:
    """A Delhivery event whose enqueue was lost is re-driven by
    `webhooks.recover_stuck` and processed by the Delhivery processor (not
    marked IGNORED by the generic adapter dispatch)."""
    integration = await _integration(db_session)
    integration_id = integration.id
    _, _, shipment = await _setup_shipment(db_session)
    await _post(client, _payload())
    (event,) = await _events(db_session)
    event_id = event.id
    await WebhookEventRepository(db_session).update(
        event, received_at=datetime.now(UTC) - timedelta(minutes=10)
    )
    await db_session.commit()

    monkeypatch.setattr(webhook_processing, "AsyncSessionLocal", _SessionCM(db_session))
    redriven: list[str] = []
    monkeypatch.setattr(
        webhook_processing.process_webhook_event_task, "delay", lambda i: redriven.append(i)
    )
    recovered = await webhook_processing._recover_stuck_webhook_events()
    assert recovered == [str(event_id)] and redriven == [str(event_id)]

    await webhook_processing._process_webhook_event(str(event_id))

    (after,) = await _events(db_session)
    assert after.status == WebhookEventStatus.PROCESSED
    assert after.integration_id == integration_id
    assert (await _shipment(db_session, shipment.id)).current_status == ShipmentStatus.IN_TRANSIT
    assert await _count(db_session, ShipmentEvent) == 1

    # Re-driving it again (sweeper + redelivery overlap) is harmless.
    await webhook_processing._process_webhook_event(str(event_id))
    assert await _count(db_session, ShipmentEvent) == 1


async def test_other_integrations_still_use_the_generic_path(
    db_session: AsyncSession, monkeypatch
) -> None:
    """Shopify-style events keep going through the adapter dispatch."""
    integration = await IntegrationRepository(db_session).create(
        name="Shopify",
        code=IntegrationCode.SHOPIFY,
        type=IntegrationType.ECOMMERCE,
        status=IntegrationStatus.DISCONNECTED,
        enabled=True,
    )
    await db_session.commit()
    event, _ = await WebhookService(db_session).ingest(
        integration_id=integration.id,
        event_type="orders/create",
        payload={"id": 1},
        external_event_id="gen-1",
    )
    event_id = event.id
    monkeypatch.setattr(webhook_processing, "AsyncSessionLocal", _SessionCM(db_session))
    called: list[str] = []

    async def _spy(*a, **k):
        called.append("delhivery")
        return "x"

    monkeypatch.setattr(webhook_processing, "process_delhivery_event", _spy)
    # The generic handler may itself reject this made-up body; that is not the point.
    with contextlib.suppress(Exception):
        await webhook_processing._process_webhook_event(str(event_id))
    assert called == []  # never routed to the Delhivery processor
