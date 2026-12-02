"""Shipment current-state + append-only tracking history.

`add_tracking_event` NEVER updates or deletes a prior `ShipmentEvent` — it
only appends, then refreshes `Shipment`'s current-state columns from the
new event. Dedup: by `external_event_id` when the source provides a
stable one, else by `(status, event_timestamp)` — see spec §22/§57.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import NotFoundError, ValidationError
from app.core.timezone import ist_day_bounds
from app.integrations.nimbuspost.normalizer import NIMBUSPOST_SYNC_SOURCE
from app.models.auth import User
from app.models.enums import ShipmentStatus
from app.models.order import Order
from app.models.shipment import Shipment, ShipmentEvent
from app.repositories.auth import UserRepository
from app.repositories.order import OrderRepository
from app.repositories.shipment import ShipmentEventRepository, ShipmentRepository
from app.schemas.common import PageParams, SortParams
from app.services.audit_service import AuditService
from app.services.live_shiprocket import LiveShiprocketService, live_ref_for
from app.services.order_ref import resolve_ref

DEFAULT_ANALYTICS_WINDOW_DAYS = 30


class ShipmentService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.shipments = ShipmentRepository(session)
        self.shipment_events = ShipmentEventRepository(session)
        self.orders = OrderRepository(session)
        self.users = UserRepository(session)
        self.audit = AuditService(session)

    async def list_shipments(
        self,
        *,
        page_params: PageParams,
        sort_params: SortParams,
        q: str | None = None,
        status: str | None = None,
        courier_id: uuid.UUID | None = None,
        order_id: uuid.UUID | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        telecaller_ids: list[uuid.UUID] | None = None,
    ) -> tuple[list[Shipment], int]:
        if settings.SHOPIFY_LIVE_MODE:
            if courier_id is not None or telecaller_ids is not None:
                raise ValidationError(
                    "Courier and staff-scope filters are not available while "
                    "live-data mode (Shiprocket does not expose them per shipment)."
                )
            order_ref = None
            if order_id is not None:
                ref = await resolve_ref(self.session, order_id)
                order_ref = ref.ref_id if ref is not None else order_id
            live_items, live_total, _estimate = await LiveShiprocketService(
                self.session
            ).list_shipments(
                page=page_params.page,
                page_size=page_params.page_size,
                order_ref_id=order_ref,
                status=status,
                q=q,
                date_from=date_from,
                date_to=date_to,
            )
            return live_items, live_total
        query = self.shipments.search_query(
            q=q,
            status=status,
            courier_id=courier_id,
            order_id=order_id,
            date_from=date_from,
            date_to=date_to,
            telecaller_ids=telecaller_ids,
        )
        items, total = await self.shipments.list(
            page_params=page_params, sort_params=sort_params, query=query
        )
        return list(items), total

    async def list_shipment_queue(
        self,
        *,
        page_params: PageParams,
        q: str | None = None,
        payment_type: str | None = None,
        telecaller_id: uuid.UUID | None = None,
        courier_id: uuid.UUID | None = None,
        sku: str | None = None,
        shipment_status: str | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        scope_telecaller_ids: list[uuid.UUID] | None = None,
    ) -> tuple[list[tuple[Order, Shipment | None]], int]:
        if settings.SHOPIFY_LIVE_MODE:
            if courier_id is not None or shipment_status is not None:
                raise ValidationError(
                    "Courier and shipment-status filters are not available on the shipment "
                    "queue in live-data mode (queued orders have no shipment yet)."
                )
            return await LiveShiprocketService(self.session).queue(
                page_params=page_params,
                q=q,
                payment_type=payment_type,
                telecaller_id=telecaller_id,
                sku=sku,
                date_from=date_from,
                date_to=date_to,
                scope_telecaller_ids=scope_telecaller_ids,
            )
        """Confirmed orders awaiting shipment processing — a distinct,
        narrower view from `list_shipments` above (which is every
        already-processed shipment); see
        `OrderRepository.shipment_queue_query`'s docstring for the exact
        membership rule. `scope_telecaller_ids` is the mandatory Shipment
        Staff security scope — deliberately named differently from
        `telecaller_id` (an optional admin/fulfillment filter-dropdown
        choice) so a caller can never confuse the two.
        """
        query = self.orders.shipment_queue_query(
            q=q,
            payment_type=payment_type,
            telecaller_id=telecaller_id,
            courier_id=courier_id,
            sku=sku,
            shipment_status=shipment_status,
            date_from=date_from,
            date_to=date_to,
            telecaller_ids=scope_telecaller_ids,
        )
        return await self.orders.list_shipment_queue(query, page_params=page_params)

    async def get_summary(
        self, *, scope_telecaller_ids: list[uuid.UUID] | None = None
    ) -> dict[str, object]:
        """Shipment dashboard cards — every figure a real aggregate query
        (`ShipmentRepository.status_counts`/`payment_type_counts`, plus
        the queue's own count query), no figure calculated client-side.
        `scope_telecaller_ids=None` (Admin/Fulfillment) preserves the
        exact prior org-wide behavior; a Shipment Staff caller passes
        their permitted Telecaller ids.
        """
        status_counts = await self.shipments.status_counts(telecaller_ids=scope_telecaller_ids)
        payment_counts = await self.shipments.payment_type_counts(
            telecaller_ids=scope_telecaller_ids
        )
        queue_query = self.orders.shipment_queue_query(telecaller_ids=scope_telecaller_ids)
        confirmed_awaiting = await self.session.scalar(
            select(func.count()).select_from(queue_query.subquery())
        )
        today_start, today_end = ist_day_bounds()
        todays_shipments = await self.shipments.count_created_in_range(
            date_from=today_start, date_to=today_end, telecaller_ids=scope_telecaller_ids
        )
        total_shipments = sum(status_counts.values())
        rto = status_counts.get(ShipmentStatus.RTO_INITIATED.value, 0) + status_counts.get(
            ShipmentStatus.RTO_DELIVERED.value, 0
        )
        return {
            "confirmed_awaiting_shipment": confirmed_awaiting or 0,
            "total_shipments": total_shipments,
            "pending": status_counts.get(ShipmentStatus.PENDING.value, 0),
            "picked_up": status_counts.get(ShipmentStatus.PICKED_UP.value, 0),
            "in_transit": status_counts.get(ShipmentStatus.IN_TRANSIT.value, 0),
            "out_for_delivery": status_counts.get(ShipmentStatus.OUT_FOR_DELIVERY.value, 0),
            "delivered": status_counts.get(ShipmentStatus.DELIVERED.value, 0),
            "ndr": status_counts.get(ShipmentStatus.NDR.value, 0),
            "rto": rto,
            "cancelled": status_counts.get(ShipmentStatus.CANCELLED.value, 0),
            "cod": payment_counts.get("cod", 0),
            "prepaid": payment_counts.get("prepaid", 0),
            "todays_shipments": todays_shipments,
        }

    async def get_analytics(
        self,
        *,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        scope_telecaller_ids: list[uuid.UUID] | None = None,
    ) -> dict[str, object]:
        """Breakdown/trend/telecaller-wise analytics — see
        `OrderRepository.telecaller_confirmation_counts`'s docstring for
        why the telecaller-wise figures are live snapshot counts, and
        `ShipmentRepository.daily_created_and_delivered`'s for why the
        daily trend uses only real, already-existing timestamps.
        `scope_telecaller_ids=None` preserves the exact prior org-wide
        (Admin/Fulfillment) behavior.
        """
        resolved_to = date_to or datetime.now(UTC)
        resolved_from = date_from or (resolved_to - timedelta(days=DEFAULT_ANALYTICS_WINDOW_DAYS))

        status_counts = await self.shipments.status_counts(telecaller_ids=scope_telecaller_ids)
        daily_trend = await self.shipments.daily_created_and_delivered(
            date_from=resolved_from, date_to=resolved_to, telecaller_ids=scope_telecaller_ids
        )
        confirmation_counts = await self.orders.telecaller_confirmation_counts(
            telecaller_ids=scope_telecaller_ids
        )

        telecaller_stats = []
        for telecaller_id, counts in confirmation_counts.items():
            telecaller = await self.users.get_by_id(telecaller_id)
            telecaller_stats.append(
                {
                    "telecaller_id": telecaller_id,
                    "telecaller_name": telecaller.name if telecaller else "Unknown",
                    "confirmed": counts["confirmed"],
                    "shipped": counts["shipped"],
                    "delivered": counts["delivered"],
                    "ndr": counts["ndr"],
                    "rto": counts["rto"],
                }
            )
        telecaller_stats.sort(key=lambda t: t["confirmed"], reverse=True)  # type: ignore[arg-type,return-value]

        ever_confirmed, shipped_or_later = await self.orders.confirmation_to_shipment_stats(
            telecaller_ids=scope_telecaller_ids
        )
        conversion_rate = (
            round((shipped_or_later / ever_confirmed) * 100, 1) if ever_confirmed else 0.0
        )

        return {
            "status_breakdown": [
                {"status": status, "count": count} for status, count in status_counts.items()
            ],
            "confirmation_to_shipment_rate": conversion_rate,
            "daily_trend": daily_trend,
            "telecaller_stats": telecaller_stats,
        }

    async def get_shipment(self, shipment_id: uuid.UUID) -> Shipment:
        if settings.SHOPIFY_LIVE_MODE and await live_ref_for(self.session, shipment_id):
            return await LiveShiprocketService(self.session).get_shipment(shipment_id)
        shipment = await self.shipments.get_by_id(shipment_id)
        if shipment is None:
            raise NotFoundError("Shipment not found.")
        return shipment

    async def get_timeline(self, shipment_id: uuid.UUID) -> list[ShipmentEvent]:
        if settings.SHOPIFY_LIVE_MODE and await live_ref_for(self.session, shipment_id):
            return await LiveShiprocketService(self.session).timeline(shipment_id)
        await self.get_shipment(shipment_id)
        return await self.shipment_events.list_for_shipment(shipment_id)

    async def create_shipment(
        self,
        *,
        actor: User | None,
        order_id: uuid.UUID,
        awb: str | None,
        courier_id: uuid.UUID | None,
        expected_delivery_date: datetime | None,
    ) -> Shipment:
        shipment = await self.shipments.create(
            order_id=order_id,
            awb=awb,
            courier_id=courier_id,
            expected_delivery_date=expected_delivery_date,
            source_system="manual",
        )
        await self.audit.record(
            user=actor,
            action="shipment.created",
            entity_type="shipment",
            entity_id=str(shipment.id),
            new_value={"order_id": str(order_id), "awb": awb},
        )
        await self.session.commit()
        return shipment

    async def update_shipment(
        self, shipment_id: uuid.UUID, *, actor: User | None, **fields
    ) -> Shipment:  # noqa: ANN003
        shipment = await self.get_shipment(shipment_id)
        clean = {k: v for k, v in fields.items() if v is not None}
        previous = {k: str(getattr(shipment, k)) for k in clean}
        if clean:
            await self.shipments.update(shipment, **clean)
            await self.audit.record(
                user=actor,
                action="shipment.updated",
                entity_type="shipment",
                entity_id=str(shipment.id),
                previous_value=previous,
                new_value={k: str(v) for k, v in clean.items()},
            )
        await self.session.commit()
        return shipment

    async def add_tracking_event(
        self,
        shipment_id: uuid.UUID,
        *,
        external_event_id: str | None,
        status: str,
        location: str | None,
        event_timestamp: datetime,
        description: str | None,
        courier_name: str | None,
        source: str = "manual",
        raw_payload: dict | None = None,
    ) -> tuple[ShipmentEvent, bool]:
        """Returns (event, created) — `created=False` means this exact
        event was already recorded and the existing row was returned
        untouched (idempotent replay, e.g. a webhook retry).
        """
        shipment = await self.get_shipment(shipment_id)

        # Delhivery's webhook and poll share one event key, so the lock is what
        # makes "check, then insert" safe between them.
        nimbuspost = source.startswith(("nimbuspost", "delhivery"))
        if nimbuspost:
            # One writer at a time per shipment (webhook deliveries and the
            # shipment sync), so "check, then insert" cannot race.
            await self.session.execute(
                select(Shipment.id).where(Shipment.id == shipment_id).with_for_update()
            )
        duplicate = await self.shipment_events.find_duplicate(
            shipment_id=shipment_id,
            external_event_id=external_event_id,
            status=status,
            event_timestamp=event_timestamp,
            # A webhook is stored even when the sync already holds the same
            # scan: only webhook evidence counts for stock. Stock itself is
            # protected by its own once-only keys.
            ignore_source=NIMBUSPOST_SYNC_SOURCE if source == "nimbuspost_webhook" else None,
        )
        if duplicate is not None:
            if nimbuspost:
                await self.session.commit()  # release the shipment lock
            return duplicate, False

        event = await self.shipment_events.create(
            shipment_id=shipment_id,
            external_event_id=external_event_id,
            status=status,
            location=location,
            event_timestamp=event_timestamp,
            description=description,
            courier_name=courier_name,
            source=source,
            raw_payload=raw_payload,
        )

        await self.shipments.update(
            shipment,
            current_location=location or shipment.current_location,
            last_tracking_update_at=event_timestamp,
        )

        await self.session.commit()
        return event, True

    async def upsert_synced_shipment(
        self,
        *,
        source_system: str,
        external_id: str,
        order_id: uuid.UUID,
        shiprocket_shipment_id: str | None = None,
        awb: str | None = None,
        courier_id: uuid.UUID | None = None,
        current_status: ShipmentStatus | None = None,
        raw_external_payload: dict | None = None,
    ) -> tuple[Shipment, bool]:
        """Idempotent create-or-update keyed by `(source_system, external_id)`
        — used both when a Shiprocket order/shipment is first created (the
        push flow, `ShiprocketOperationsService.create_shipment_for_order`)
        and by any future pull-based shipment sync.
        """
        optional = {
            k: v
            for k, v in {
                "shiprocket_shipment_id": shiprocket_shipment_id,
                "awb": awb,
                "courier_id": courier_id,
                "current_status": current_status,
                "raw_external_payload": raw_external_payload,
            }.items()
            if v is not None
        }
        shipment, created = await self.shipments.upsert_by_external_id(
            source_system=source_system, external_id=external_id, order_id=order_id, **optional
        )
        await self.session.commit()
        return shipment, created
