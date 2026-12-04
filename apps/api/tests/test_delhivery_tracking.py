"""Delhivery normalizer + tracking applier: status mapping, IST timestamps,
the shared event key, idempotency, out-of-order safety, RTO bookkeeping, and
— most importantly — that a Delhivery scan never touches stock.
"""

from __future__ import annotations

import ast
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from app.core.exceptions import ConflictError
from app.integrations.delhivery import tracking as tracking_module
from app.integrations.delhivery.normalizer import (
    SYNC_SOURCE,
    WEBHOOK_SOURCE,
    event_key,
    normalize_status,
    normalize_tracking_response,
    normalize_webhook,
    parse_delhivery_datetime,
)
from app.integrations.delhivery.tracking import apply_delhivery_tracking_event
from app.models.courier import Courier
from app.models.enums import (
    PaymentType,
    RTORestockStatus,
    RTOStatus,
    ShipmentStatus,
)
from app.models.inventory import InventoryMovement
from app.models.mixins import SourceSystem
from app.models.product import ProductVariant
from app.models.rto import RTO
from app.models.shipment import Shipment, ShipmentEvent
from app.repositories.product import ProductRepository, ProductVariantRepository
from app.schemas.order import OrderItemCreateRequest
from app.services.order_service import OrderService
from app.services.rto_service import RTOService
from app.services.shipment_service import ShipmentService
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

# --- helpers -----------------------------------------------------------


def _payload(
    *, awb="DL100", status="In Transit", stype="UD", when="2026-12-01T10:00:00", **extra
) -> dict:
    shipment = {
        "AWB": awb,
        "ReferenceNo": "ORD-1",
        "NSLCode": "X-UCI",
        "Status": {
            "Status": status,
            "StatusType": stype,
            "StatusDateTime": when,
            "StatusLocation": "Delhi_Hub (Delhi)",
            "Instructions": "Shipment in transit",
        },
        "Consignee": {"Name": "Private Person", "Phone": "9999999999"},
    }
    shipment.update(extra)
    return {"Shipment": shipment}


def _tracking_body(awb="DL100") -> dict:
    return {
        "ShipmentData": [
            {
                "Shipment": {
                    "AWB": awb,
                    "ReferenceNo": "ORD-1",
                    "Status": {
                        "Status": "In Transit",
                        "StatusType": "UD",
                        "StatusDateTime": "2026-12-01T10:00:00",
                        "StatusLocation": "Delhi_Hub (Delhi)",
                        "Instructions": "Shipment in transit",
                    },
                    "Scans": [
                        {
                            "ScanDetail": {
                                "Scan": "Manifested",
                                "ScanType": "UD",
                                "ScanDateTime": "2026-11-30T09:00:00",
                                "ScannedLocation": "Gurgaon_Hub",
                                "Instructions": "Manifest uploaded",
                            }
                        },
                        {
                            "ScanDetail": {
                                "Scan": "In Transit",
                                "ScanType": "UD",
                                "ScanDateTime": "2026-12-01T10:00:00",
                                "ScannedLocation": "Delhi_Hub (Delhi)",
                                "Instructions": "Shipment in transit",
                            }
                        },
                    ],
                }
            }
        ]
    }


async def _setup(session: AsyncSession, *, awb="DL100", sku="SKU-D", stock=10):
    product, _ = await ProductRepository(session).upsert_by_external_id(
        source_system="shopify", external_id=f"prod-{sku}", title=f"Product {sku}"
    )
    variant, _ = await ProductVariantRepository(session).upsert_by_external_id(
        source_system="shopify",
        external_id=f"var-{sku}",
        product_id=product.id,
        sku=sku,
        price=Decimal("100.00"),
        available_quantity=stock,
        packets_per_box=1,
        pack_size=1,
        inventory_quantity=0,
    )
    variant_id = variant.id  # read before the commit expires the instance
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
                sku=sku,
                product_name="P",
                quantity=2,
                unit_price=Decimal("100.00"),
            )
        ],
    )
    shipment = await ShipmentService(session).create_shipment(
        actor=None, order_id=order.id, awb=awb, courier_id=None, expected_delivery_date=None
    )
    return variant_id, order, SimpleNamespace(id=shipment.id)  # id read before expiry


async def _apply(session: AsyncSession, shipment_id, normalized, source=WEBHOOK_SOURCE) -> bool:
    shipment = await session.get(Shipment, shipment_id)
    await session.refresh(shipment)
    return await apply_delhivery_tracking_event(
        session,
        shipment,
        normalized,
        shipment_service=ShipmentService(session),
        rto_service=RTOService(session),
        source=source,
    )


async def _state(session: AsyncSession, shipment_id) -> Shipment:
    session.expire_all()
    shipment = await session.get(Shipment, shipment_id)
    await session.refresh(shipment)
    return shipment


async def _event_count(session: AsyncSession, shipment_id) -> int:
    return (
        await session.execute(
            select(func.count())
            .select_from(ShipmentEvent)
            .where(ShipmentEvent.shipment_id == shipment_id)
        )
    ).scalar_one()


# --- pure normalizer ---------------------------------------------------


@pytest.mark.parametrize(
    ("status", "stype", "expected"),
    [
        ("Manifested", "UD", ShipmentStatus.PENDING),
        ("Not Picked", "UD", ShipmentStatus.PENDING),
        ("In Transit", "UD", ShipmentStatus.IN_TRANSIT),
        ("Dispatched", "UD", ShipmentStatus.OUT_FOR_DELIVERY),
        ("Delivered", "DL", ShipmentStatus.DELIVERED),
        ("RTO", "DL", ShipmentStatus.RTO_DELIVERED),
        ("In Transit", "RT", ShipmentStatus.RTO_INITIATED),
        ("Dispatched", "RT", ShipmentStatus.RTO_INITIATED),
        ("Picked up", "PU", ShipmentStatus.PICKED_UP),
        ("Pickup Pending", "PP", ShipmentStatus.PENDING),
        ("Cancelled", "CN", ShipmentStatus.CANCELLED),
        (" in transit ", " ud ", ShipmentStatus.IN_TRANSIT),
    ],
)
def test_status_mapping(status, stype, expected) -> None:
    assert normalize_status(status, stype) == expected


@pytest.mark.parametrize(
    ("status", "stype"),
    [
        ("Lost", "UD"),
        ("Damaged", "UD"),
        ("Pending", "UD"),
        ("Whatever", "XX"),
        ("", ""),
        ("Delivered", "UD"),
    ],
)
def test_unknown_or_unsupported_statuses_never_map(status, stype) -> None:
    assert normalize_status(status, stype) is None


def test_naive_timestamps_are_ist_and_explicit_offsets_are_respected() -> None:
    assert parse_delhivery_datetime("2026-12-01T10:00:00") == datetime(
        2026, 12, 1, 4, 30, tzinfo=UTC
    )
    assert parse_delhivery_datetime("2026-12-01 10:00:00.250") == datetime(
        2026, 12, 1, 4, 30, 0, 250000, tzinfo=UTC
    )
    assert parse_delhivery_datetime("2026-12-01T10:00:00Z") == datetime(
        2026, 12, 1, 10, 0, tzinfo=UTC
    )
    assert parse_delhivery_datetime("2026-12-01T10:00:00+05:30") == datetime(
        2026, 12, 1, 4, 30, tzinfo=UTC
    )
    assert parse_delhivery_datetime("garbage") is None
    assert parse_delhivery_datetime(None) is None


def test_event_key_is_deterministic_and_ignores_fields_the_poll_may_lack() -> None:
    when = datetime(2026, 12, 1, 4, 30, tzinfo=UTC)
    a = event_key(awb="DL1", status="In Transit", status_type="UD", event_time=when)
    assert a == event_key(awb=" dl1 ", status="in transit", status_type="ud", event_time=when)
    assert a == event_key(
        awb="DL1", status="In Transit", status_type="UD", event_time=when.replace(microsecond=900)
    )
    assert a != event_key(awb="DL2", status="In Transit", status_type="UD", event_time=when)
    assert a != event_key(awb="DL1", status="Delivered", status_type="DL", event_time=when)
    assert a.startswith("delhivery:")


def test_webhook_and_poll_produce_the_same_key_for_the_same_scan() -> None:
    hook = normalize_webhook(_payload())
    poll = {e["external_event_id"] for e in normalize_tracking_response(_tracking_body())}
    assert hook is not None
    assert hook["external_event_id"] in poll
    assert len(poll) == 2  # manifest + in transit; the duplicate "current" scan is collapsed


def test_flat_webhook_shape_is_accepted_too() -> None:
    flat = {
        "Shipment": {
            "AWB": "DL100",
            "Status": "In Transit",
            "StatusType": "UD",
            "StatusDateTime": "2026-12-01T10:00:00",
            "StatusLocation": "Delhi",
            "Instructions": "x",
            "NSLCode": "X-UCI",
        }
    }
    event = normalize_webhook(flat)
    assert event is not None
    assert event["external_event_id"] == normalize_webhook(_payload())["external_event_id"]


def test_unusable_payloads_return_none() -> None:
    assert normalize_webhook({}) is None
    assert normalize_webhook(_payload(awb="")) is None
    assert normalize_webhook(_payload(when="not-a-date")) is None
    assert normalize_webhook(_payload(status="")) is None


def test_raw_payload_is_a_whitelist_without_consignee_details() -> None:
    event = normalize_webhook(_payload())
    raw = event["raw_payload"]
    assert "Consignee" not in str(raw) and "9999999999" not in str(raw)
    assert raw["AWB"] == "DL100" and raw["NSLCode"] == "X-UCI"
    assert event["courier_name"] == "Delhivery"


# --- applier: events, idempotency, state -------------------------------


async def test_new_event_is_stored_and_state_advances(db_session: AsyncSession) -> None:
    _, _, shipment = await _setup(db_session)
    event = normalize_webhook(_payload())

    assert await _apply(db_session, shipment.id, event) is True

    state = await _state(db_session, shipment.id)
    assert state.current_status == ShipmentStatus.IN_TRANSIT
    assert state.current_location == "Delhi_Hub (Delhi)"
    assert state.pickup_date is not None
    stored = (await db_session.execute(select(ShipmentEvent))).scalars().one()
    assert stored.source == WEBHOOK_SOURCE
    assert stored.courier_name == "Delhivery"
    assert stored.event_timestamp == datetime(2026, 12, 1, 4, 30, tzinfo=UTC)


async def test_replay_is_a_noop(db_session: AsyncSession) -> None:
    _, _, shipment = await _setup(db_session)
    event = normalize_webhook(_payload())
    assert await _apply(db_session, shipment.id, event) is True
    assert await _apply(db_session, shipment.id, event) is False
    assert await _event_count(db_session, shipment.id) == 1


async def test_same_scan_from_webhook_then_poll_is_stored_once(db_session: AsyncSession) -> None:
    _, _, shipment = await _setup(db_session)
    assert await _apply(db_session, shipment.id, normalize_webhook(_payload())) is True
    created = [
        await _apply(db_session, shipment.id, e, source=SYNC_SOURCE)
        for e in normalize_tracking_response(_tracking_body())
    ]
    assert sorted(created) == [False, True]  # only the older manifest scan is new
    assert await _event_count(db_session, shipment.id) == 2


async def test_older_scan_arriving_late_does_not_regress_the_shipment(
    db_session: AsyncSession,
) -> None:
    _, _, shipment = await _setup(db_session)
    await _apply(
        db_session,
        shipment.id,
        normalize_webhook(_payload(status="Delivered", stype="DL", when="2026-12-03T12:00:00")),
    )
    await _apply(db_session, shipment.id, normalize_webhook(_payload()))  # older in-transit

    state = await _state(db_session, shipment.id)
    assert state.current_status == ShipmentStatus.DELIVERED
    assert state.last_tracking_update_at == datetime(2026, 12, 3, 6, 30, tzinfo=UTC)
    assert state.actual_delivery_date == datetime(2026, 12, 3, 6, 30, tzinfo=UTC)
    assert await _event_count(db_session, shipment.id) == 2  # still recorded


async def test_unmapped_scan_is_recorded_but_changes_no_state(db_session: AsyncSession) -> None:
    _, _, shipment = await _setup(db_session)
    await _apply(db_session, shipment.id, normalize_webhook(_payload()))
    await _apply(
        db_session,
        shipment.id,
        normalize_webhook(_payload(status="Lost", when="2026-12-02T10:00:00")),
    )
    state = await _state(db_session, shipment.id)
    assert state.current_status == ShipmentStatus.IN_TRANSIT
    assert await _event_count(db_session, shipment.id) == 2


async def test_courier_is_linked_only_when_missing(db_session: AsyncSession) -> None:
    courier = Courier(name="Delhivery", code="delhivery", is_active=True)
    db_session.add(courier)
    await db_session.flush()
    courier_id = courier.id
    await db_session.commit()
    _, _, shipment = await _setup(db_session)
    await _apply(db_session, shipment.id, normalize_webhook(_payload()))
    assert (await _state(db_session, shipment.id)).courier_id == courier_id


# --- RTO and stock safety ----------------------------------------------


async def _stock(session: AsyncSession, variant_id) -> int:
    session.expire_all()
    return (await session.get(ProductVariant, variant_id)).available_quantity


async def _movements(session: AsyncSession) -> int:
    return (await session.execute(select(func.count()).select_from(InventoryMovement))).scalar_one()


@pytest.fixture
def stock_tripwires(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Any call into the stock code from a Delhivery scan fails the test."""
    calls: list[str] = []

    def _boom(name: str):
        async def _raise(*args, **kwargs):
            calls.append(name)
            raise AssertionError(f"{name} must never run for a Delhivery scan")

        return _raise

    from app.services import ims_shipment_stock_service as ims_stock
    from app.services.inventory_service import InventoryService

    monkeypatch.setattr(InventoryService, "apply_dispatch", _boom("apply_dispatch"))
    monkeypatch.setattr(InventoryService, "apply_rto_restock", _boom("apply_rto_restock"))
    monkeypatch.setattr(ims_stock, "run_shipment_stock_hook", _boom("run_shipment_stock_hook"))
    monkeypatch.setattr(ims_stock.ShipmentStockService, "reconcile", _boom("reconcile"))
    return calls


async def test_every_status_leaves_stock_and_movements_untouched(
    db_session: AsyncSession, stock_tripwires: list[str]
) -> None:
    variant_id, _, shipment = await _setup(db_session, stock=10)
    timeline = [
        ("Manifested", "UD", "2026-12-01T08:00:00"),
        ("Picked up", "PU", "2026-12-01T09:00:00"),
        ("In Transit", "UD", "2026-12-01T10:00:00"),
        ("Dispatched", "UD", "2026-12-02T09:00:00"),
        ("Delivered", "DL", "2026-12-02T15:00:00"),
    ]
    for status, stype, when in timeline:
        await _apply(
            db_session,
            shipment.id,
            normalize_webhook(_payload(status=status, stype=stype, when=when)),
        )

    assert (await _state(db_session, shipment.id)).current_status == ShipmentStatus.DELIVERED
    assert await _stock(db_session, variant_id) == 10
    assert await _movements(db_session) == 0
    assert stock_tripwires == []


async def test_rto_flow_records_status_but_never_restocks(
    db_session: AsyncSession, stock_tripwires: list[str]
) -> None:
    variant_id, _, shipment = await _setup(db_session, stock=10)
    await _apply(
        db_session,
        shipment.id,
        normalize_webhook(_payload(status="In Transit", stype="RT", when="2026-12-02T10:00:00")),
    )
    rto = (await db_session.execute(select(RTO))).scalars().one()
    assert rto.source_system == SourceSystem.DELHIVERY
    assert rto.status == RTOStatus.INITIATED
    assert (await _state(db_session, shipment.id)).current_status == ShipmentStatus.RTO_INITIATED

    await _apply(
        db_session,
        shipment.id,
        normalize_webhook(_payload(status="RTO", stype="DL", when="2026-12-05T10:00:00")),
    )
    db_session.expire_all()
    rto = (await db_session.execute(select(RTO))).scalars().one()
    assert rto.status == RTOStatus.RECEIVED
    assert rto.restock_status == RTORestockStatus.AWAITING_VERIFICATION
    assert (await _state(db_session, shipment.id)).current_status == ShipmentStatus.RTO_DELIVERED

    assert await _stock(db_session, variant_id) == 10
    assert await _movements(db_session) == 0
    assert stock_tripwires == []


async def test_replayed_rto_scan_creates_no_second_rto_or_movement(
    db_session: AsyncSession, stock_tripwires: list[str]
) -> None:
    _, _, shipment = await _setup(db_session)
    event = normalize_webhook(_payload(status="RTO", stype="DL", when="2026-12-05T10:00:00"))
    await _apply(db_session, shipment.id, event)
    await _apply(db_session, shipment.id, event)
    assert (await db_session.execute(select(func.count()).select_from(RTO))).scalar_one() == 1
    assert await _movements(db_session) == 0


async def test_manual_receipt_check_cannot_restock_a_delhivery_return_without_dispatch(
    db_session: AsyncSession,
) -> None:
    variant_id, _, shipment = await _setup(db_session, stock=10)
    await _apply(
        db_session,
        shipment.id,
        normalize_webhook(_payload(status="RTO", stype="DL", when="2026-12-05T10:00:00")),
    )
    rto = (await db_session.execute(select(RTO))).scalars().one()

    with pytest.raises(ConflictError) as exc:
        await RTOService(db_session).verify_warehouse_receipt(rto.id, actor=None)

    assert exc.value.details["error_type"] == "rto_without_dispatch"
    assert "Delhivery" in str(exc.value.message)
    assert await _stock(db_session, variant_id) == 10
    assert await _movements(db_session) == 0


def test_tracking_module_imports_no_stock_code() -> None:
    tree = ast.parse(Path(tracking_module.__file__).read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
            imported.update(f"{node.module}.{a.name}" for a in node.names)
        elif isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
    forbidden = ("inventory", "ims_shipment_stock", "shiprocket", "nimbuspost")
    offenders = {m for m in imported if any(f in m for f in forbidden)}
    assert offenders == set()
