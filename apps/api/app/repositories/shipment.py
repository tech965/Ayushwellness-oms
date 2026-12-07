from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.orm import selectinload

from app.core.timezone import IST_OFFSET, to_ist
from app.integrations.shiprocket.normalizer import (
    TRACKING_NORMALIZER,
    WEBHOOK_TRACKING_NORMALIZER,
)
from app.models.order import Order
from app.models.shipment import Shipment, ShipmentEvent
from app.repositories.base import AppendOnlyRepository, BaseRepository


def _confirmed_by_scope(telecaller_ids: list[uuid.UUID] | None):
    """`EXISTS`-based scope filter shared by every dashboard aggregate
    below — "this Shipment's Order was confirmed by one of these
    Telecallers." `None` means unscoped (Admin/Fulfillment, unchanged
    behavior); an empty list correctly matches nothing (a Shipment Staff
    user with no Telecallers assigned yet sees zero rows, never
    everything) since `Order.confirmed_by_telecaller_id.in_([])` is
    always false.
    """
    if telecaller_ids is None:
        return None
    return exists(
        select(1).where(
            and_(
                Order.id == Shipment.order_id,
                Order.confirmed_by_telecaller_id.in_(telecaller_ids),
            )
        )
    )


class ShipmentRepository(BaseRepository[Shipment]):
    model = Shipment

    async def status_counts(
        self, *, telecaller_ids: list[uuid.UUID] | None = None
    ) -> dict[str, int]:
        """Whole-table breakdown by `current_status` — backs the shipment
        dashboard's summary cards and the analytics status breakdown.
        `telecaller_ids` scopes it to a Shipment Staff user's permitted
        Telecallers (see `_confirmed_by_scope`); omitted entirely for
        Admin/Fulfillment, preserving the exact prior unscoped query.
        """
        stmt = select(Shipment.current_status, func.count())
        scope = _confirmed_by_scope(telecaller_ids)
        if scope is not None:
            stmt = stmt.where(scope)
        stmt = stmt.group_by(Shipment.current_status)
        rows = (await self.session.execute(stmt)).all()
        return {status.value: count for status, count in rows}

    async def payment_type_counts(
        self, *, telecaller_ids: list[uuid.UUID] | None = None
    ) -> dict[str, int]:
        stmt = (
            select(Order.payment_type, func.count())
            .select_from(Shipment)
            .join(Order, Order.id == Shipment.order_id)
        )
        if telecaller_ids is not None:
            stmt = stmt.where(Order.confirmed_by_telecaller_id.in_(telecaller_ids))
        stmt = stmt.group_by(Order.payment_type)
        rows = (await self.session.execute(stmt)).all()
        return {ptype.value: count for ptype, count in rows}

    async def count_created_in_range(
        self,
        *,
        date_from: datetime,
        date_to: datetime,
        telecaller_ids: list[uuid.UUID] | None = None,
    ) -> int:
        stmt = select(func.count()).where(
            Shipment.created_at >= date_from, Shipment.created_at <= date_to
        )
        scope = _confirmed_by_scope(telecaller_ids)
        if scope is not None:
            stmt = stmt.where(scope)
        return int(await self.session.scalar(stmt) or 0)

    async def daily_created_and_delivered(
        self,
        *,
        date_from: datetime,
        date_to: datetime,
        telecaller_ids: list[uuid.UUID] | None = None,
    ) -> list[dict[str, object]]:
        """Day-bucketed (IST) shipment creation + delivery counts — both
        from real, already-existing timestamps (`Shipment.created_at`,
        `Shipment.actual_delivery_date`), never a fabricated "shipped at"
        column. A per-order fetch-then-bucket-in-Python, same portability
        rationale as `CallAttemptRepository.resolve_current_for_order`
        (small result set for a dashboard trend, dialect-portable without
        a Postgres-only `date_trunc`).
        """
        created_stmt = select(Shipment.created_at).where(
            Shipment.created_at >= date_from, Shipment.created_at <= date_to
        )
        delivered_stmt = select(Shipment.actual_delivery_date).where(
            Shipment.actual_delivery_date >= date_from,
            Shipment.actual_delivery_date <= date_to,
        )
        scope = _confirmed_by_scope(telecaller_ids)
        if scope is not None:
            created_stmt = created_stmt.where(scope)
            delivered_stmt = delivered_stmt.where(scope)
        created_rows = (await self.session.execute(created_stmt)).scalars().all()
        delivered_rows = (await self.session.execute(delivered_stmt)).scalars().all()

        buckets: dict[str, dict[str, int]] = {}
        for ts in created_rows:
            key = to_ist(ts).date().isoformat()
            buckets.setdefault(key, {"created": 0, "delivered": 0})["created"] += 1
        for delivered_ts in delivered_rows:
            if delivered_ts is None:
                continue
            key = to_ist(delivered_ts).date().isoformat()
            buckets.setdefault(key, {"created": 0, "delivered": 0})["delivered"] += 1
        return [{"date": date, **counts} for date, counts in sorted(buckets.items())]

    async def get_by_awb(self, awb: str) -> Shipment | None:
        stmt = select(Shipment).where(Shipment.awb == awb)
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def list_for_order(self, order_id: uuid.UUID) -> list[Shipment]:
        stmt = select(Shipment).where(Shipment.order_id == order_id)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    def search_query(
        self,
        *,
        q: str | None = None,
        status: str | None = None,
        courier_id: uuid.UUID | None = None,
        order_id: uuid.UUID | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        telecaller_ids: list[uuid.UUID] | None = None,
    ):
        # Eager-loads what the list view denormalizes (order number,
        # customer, confirming telecaller, courier) so it never needs an
        # N+1 request per row — same pattern as `OrderRepository.
        # shipment_queue_query`.
        stmt = self._base_query().options(
            selectinload(Shipment.order).selectinload(Order.customer),
            selectinload(Shipment.order).selectinload(Order.confirmed_by_telecaller),
            selectinload(Shipment.courier),
        )
        if q:
            stmt = stmt.where(
                or_(Shipment.awb.ilike(f"%{q}%"), Shipment.shiprocket_shipment_id.ilike(f"%{q}%"))
            )
        if status:
            stmt = stmt.where(Shipment.current_status == status)
        if courier_id:
            stmt = stmt.where(Shipment.courier_id == courier_id)
        if order_id:
            stmt = stmt.where(Shipment.order_id == order_id)
        if date_from:
            stmt = stmt.where(Shipment.expected_delivery_date >= date_from)
        if date_to:
            stmt = stmt.where(Shipment.expected_delivery_date <= date_to)
        scope = _confirmed_by_scope(telecaller_ids)
        if scope is not None:
            stmt = stmt.where(scope)
        return stmt


class ShipmentEventRepository(AppendOnlyRepository[ShipmentEvent]):
    model = ShipmentEvent

    async def list_for_shipment(self, shipment_id: uuid.UUID) -> list[ShipmentEvent]:
        stmt = (
            select(ShipmentEvent)
            .where(ShipmentEvent.shipment_id == shipment_id)
            .order_by(ShipmentEvent.event_timestamp.asc())
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def find_duplicate(
        self,
        *,
        shipment_id: uuid.UUID,
        external_event_id: str | None,
        status: str,
        event_timestamp: datetime,
        ignore_source: str | None = None,
    ) -> ShipmentEvent | None:
        """The stored row this event repeats, if any. Rows from
        `ignore_source` do not count as the same event."""
        if external_event_id:
            stmt = select(ShipmentEvent).where(
                ShipmentEvent.shipment_id == shipment_id,
                ShipmentEvent.external_event_id == external_event_id,
            )
        else:
            stmt = select(ShipmentEvent).where(
                ShipmentEvent.shipment_id == shipment_id,
                ShipmentEvent.status == status,
                ShipmentEvent.event_timestamp == event_timestamp,
            )
        if ignore_source is not None:
            stmt = stmt.where(ShipmentEvent.source != ignore_source)
        # A scan withdrawn by unlinking an AWB does not block storing it again.
        stmt = stmt.where(ShipmentEvent.source.not_like("unlinked:%"))
        # One scan can be stored once by each NimbusPost path, so more than one
        # row may match.
        result = await self.session.execute(
            stmt.order_by(ShipmentEvent.created_at, ShipmentEvent.id).limit(1)
        )
        found = result.scalars().first()
        if found is None and not external_event_id and event_timestamp.tzinfo is not None:
            found = await self._stored_before_zone_fix(shipment_id, status, event_timestamp)
        return found

    async def _stored_before_zone_fix(
        self, shipment_id: uuid.UUID, status: str, instant: datetime
    ) -> ShipmentEvent | None:
        """Shiprocket scans saved before naive times were read as IST hold the
        wall-clock digits as UTC (5h30 later). Recognise a replay of one by
        reading its original text again, so it is not stored twice. The old row
        is left as it is."""
        rows = (
            await self.session.execute(
                select(ShipmentEvent)
                .where(
                    ShipmentEvent.shipment_id == shipment_id,
                    ShipmentEvent.status == status,
                    ShipmentEvent.source.like("shiprocket%"),
                    ShipmentEvent.event_timestamp > instant,
                    ShipmentEvent.event_timestamp <= instant + IST_OFFSET,
                )
                .order_by(ShipmentEvent.created_at, ShipmentEvent.id)
            )
        ).scalars()
        for row in rows:
            raw = row.raw_payload if isinstance(row.raw_payload, dict) else {}
            for normalizer in (TRACKING_NORMALIZER, WEBHOOK_TRACKING_NORMALIZER):
                if normalizer.normalize_event(raw)["event_timestamp"] == instant:
                    return row
        return None
