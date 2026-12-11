"""Shared seed helpers for the warehouse 402 shipment stock tests."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.core.config import settings
from app.models.audit_log import AuditLog
from app.models.auth import User
from app.models.ims import ImsBalance, ImsItem, ImsLedger
from app.models.ims_shipment_stock import (
    ImsShipmentAllocationLine,
    ImsShipmentMovement,
    ImsShipmentStock,
)
from app.models.inventory_architecture import Warehouse
from app.models.order import Order, OrderItem
from app.models.shipment import Shipment
from app.services import ims_activation_service
from app.services.ims_service import IMSService
from app.services.ims_shipment_stock_service import ShipmentStockService
from app.services.shiprocket_webhook_service import ShiprocketWebhookService
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

START = datetime.now(UTC).replace(microsecond=0) - timedelta(days=10)


def activate(monkeypatch) -> None:
    monkeypatch.setattr(settings, "IMS_SHIPMENT_STOCK_ENABLED", True)
    monkeypatch.setattr(settings, "IMS_SHIPMENT_STOCK_START_AT", START.isoformat())
    monkeypatch.setattr(
        settings, "IMS_SHIPMENT_STOCK_COUNT_AT", (START - timedelta(hours=1)).isoformat()
    )

    async def agreed(session, mine):
        return [], None

    # One test process stands for an API and a worker that agree. The real
    # cross-process check is tested in test_ims_activation.py.
    monkeypatch.setattr(ims_activation_service, "agreement", agreed)
    monkeypatch.setattr(settings, "IMS_SHIPMENT_STOCK_COUNT_REFERENCE", "TEST-COUNT-1")
    monkeypatch.setattr(settings, "IMS_SHIPMENT_STOCK_TRACKING_MODE_VERIFIED", True)
    monkeypatch.setattr(settings, "SHOPIFY_LIVE_MODE", False)


def hold_automatic_rto(monkeypatch) -> None:
    """Make every RTO Delivered a held return, as when the automatic credit's
    safety checks fail. Tests of the staff receipt path (a held return staff
    record by hand) and of the receipt reports use this; the automatic credit
    itself is covered in test_ims_auto_rto_credit.py."""
    from app.services import ims_shipment_stock_service as stock

    async def held(self, state, shipment, returned, moved):
        self._set(state, stock.STOCK_AWAITING_RETURN, "rto_time_unproven")

    monkeypatch.setattr(ShipmentStockService, "_auto_credit", held)


def courier_time(hours_after_start: float) -> str:
    """A courier-style timestamp (IST wall clock, no zone), after the start."""
    moment = START + timedelta(hours=hours_after_start, minutes=330)
    return moment.strftime("%Y-%m-%d %H:%M:%S")


class World:
    """Warehouses 402 and 251, a user, and finished IMS items with stock."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db
        self.items: dict[str, uuid.UUID] = {}

    async def setup(self) -> World:
        user = User(
            name="Staff", email=f"{uuid.uuid4().hex}@x.com", password_hash="x", is_active=True
        )
        w402 = Warehouse(code="402", name="Office", is_ims=True)
        w251 = Warehouse(code="251", name="Palm", is_ims=True)
        self.db.add_all([user, w402, w251])
        await self.db.commit()
        self.user_id, self.w402, self.w251 = user.id, w402.id, w251.id
        return self

    async def user(self) -> User:
        return await self.db.get(User, self.user_id)

    async def item(
        self, sku: str, *, product: str | None = None, stock: int = 0, other_stock: int = 0
    ) -> uuid.UUID:
        """A finished IMS item. Items sharing `product` are pack sizes of one product."""
        item = ImsItem(
            kind="finished",
            name=f"Product {product or sku} — {sku}",
            sku=sku,
            shopify_product_id=product or f"p-{sku}",
            shopify_variant_id=f"v-{sku}",
        )
        self.db.add(item)
        await self.db.commit()
        self.items[sku] = item.id
        for warehouse, quantity in ((self.w402, stock), (self.w251, other_stock)):
            if quantity:
                await self.stock_in(warehouse, item.id, quantity)
        return item.id

    async def stock_in(self, warehouse_id, item_id, quantity: int) -> None:
        await IMSService(self.db, await self.user()).stock_in(
            {
                "idempotency_key": uuid.uuid4().hex,
                "warehouse_id": warehouse_id,
                "item_id": item_id,
                "quantity": quantity,
                "reason": "seed",
            }
        )

    async def approve(self, sku: str, *components: tuple[str, int], unit: str = "Bottle") -> None:
        """components: (item sku, units per sale)."""
        await ShipmentStockService(self.db, await self.user()).approve_sku_rule(
            sku,
            [
                {"ims_item_id": self.items[s], "units_per_sale": n, "count_unit": unit}
                for s, n in components
            ],
        )

    async def order(self, *lines: tuple[str, int]) -> tuple[uuid.UUID, dict[str, uuid.UUID]]:
        order = Order(
            order_number=f"#{uuid.uuid4().hex[:8]}",
            order_datetime=START,
            source_system="manual",
        )
        self.db.add(order)
        await self.db.flush()
        rows = {}
        for sku, quantity in lines:
            row = OrderItem(
                order_id=order.id,
                sku=sku,
                product_name=f"Sold {sku}",
                quantity=quantity,
                unit_price=Decimal("10"),
                total_amount=Decimal("10") * quantity,
                source_system="manual",
            )
            self.db.add(row)
            await self.db.flush()
            rows[sku] = row.id
        await self.db.commit()
        return order.id, rows

    async def shipment(self, order_id, awb: str | None = None) -> tuple[uuid.UUID, str]:
        awb = awb or f"AWB{uuid.uuid4().hex[:10].upper()}"
        shipment = Shipment(
            order_id=order_id,
            awb=awb,
            source_system="shiprocket",
            external_id=awb,
            shiprocket_shipment_id=awb,
        )
        self.db.add(shipment)
        await self.db.commit()
        return shipment.id, awb

    async def allocation(self, shipment_id) -> list[ImsShipmentAllocationLine]:
        return list(
            (
                await self.db.execute(
                    select(ImsShipmentAllocationLine)
                    .where(ImsShipmentAllocationLine.shipment_id == shipment_id)
                    .order_by(ImsShipmentAllocationLine.sku)
                )
            ).scalars()
        )

    async def confirm(self, shipment_id, lines: dict[uuid.UUID, int], warehouse_id=None) -> dict:
        return await ShipmentStockService(self.db, await self.user()).confirm_contents(
            shipment_id,
            [{"order_item_id": k, "quantity": v} for k, v in lines.items()],
            warehouse_id=warehouse_id,
        )

    async def parcel(
        self,
        sku: str = "SKU-A",
        quantity: int = 2,
        *,
        confirm: bool = True,
        warehouse_id=None,
        linked_by_hand: bool = False,
    ) -> tuple[uuid.UUID, str]:
        """A single-AWB order with confirmed contents. `warehouse_id` simulates a
        "supplied by" value recorded by an EARLIER version (written straight to
        the state row, since the API no longer accepts it): it must be ignored.
        `linked_by_hand` records that staff linked the AWB to the order, so the
        automation never takes its contents from the order: with
        `confirm=False` the contents stay unconfirmed."""
        order_id, rows = await self.order((sku, quantity))
        shipment_id, awb = await self.shipment(order_id)
        if linked_by_hand:
            self.db.add(
                AuditLog(
                    action="courier.awb_linked",
                    entity_type="shipment",
                    entity_id=str(shipment_id),
                )
            )
            await self.db.commit()
        if confirm:
            await self.confirm(shipment_id, {rows[sku]: quantity})
        if warehouse_id is not None:
            state = await self.state(shipment_id)
            state.source_warehouse_id = warehouse_id
            await self.db.commit()
        return shipment_id, awb

    async def webhook(self, awb: str, status: str, hours: float | None) -> None:
        payload = {"awb": awb, "current_status": status}
        if hours is not None:
            payload["current_timestamp"] = courier_time(hours)
        await ShiprocketWebhookService(self.db).apply_tracking_webhook(payload)

    async def travel(self, awb: str, *statuses: str, first_hour: float = 24) -> None:
        for offset, status in enumerate(statuses):
            await self.webhook(awb, status, first_hour + offset)

    async def balance(self, sku: str, warehouse_id=None) -> int:
        value = await self.db.scalar(
            select(ImsBalance.quantity).where(
                ImsBalance.warehouse_id == (warehouse_id or self.w402),
                ImsBalance.item_id == self.items[sku],
            )
        )
        return int(value or 0)

    async def state(self, shipment_id) -> ImsShipmentStock | None:
        return (
            await self.db.execute(
                select(ImsShipmentStock)
                .where(ImsShipmentStock.shipment_id == shipment_id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()

    async def status(self, shipment_id) -> tuple[str, str | None]:
        state = await self.state(shipment_id)
        assert state is not None
        return state.status, state.reason_code

    async def movements(self, shipment_id, kind: str = "deduction") -> list[ImsShipmentMovement]:
        return list(
            (
                await self.db.execute(
                    select(ImsShipmentMovement).where(
                        ImsShipmentMovement.shipment_id == shipment_id,
                        ImsShipmentMovement.movement_kind == kind,
                    )
                )
            ).scalars()
        )

    async def shipment_ledger_rows(self) -> int:
        return await self.db.scalar(
            select(func.count())
            .select_from(ImsLedger)
            .where(ImsLedger.movement_type.in_(("shipment_out", "shipment_return_in")))
        )
