"""NimbusPost returns that have no warehouse 402 deduction.

Two separate steps, each possible exactly once per parcel:

1. **Receipt** (`ims.stock.write`): staff record what physically came back as
   sellable and damaged; the rest of the expected quantity is missing. It needs
   a stored courier RTO Delivered scan, staff-confirmed parcel contents and an
   approved conversion for every SKU. It changes NO stock balance, and from
   then on automation never deducts the parcel.
2. **Reconciliation** (`ims.manage`): a person states how the stock figure
   already treats these goods. Nothing is chosen for them:

   =====================  ===================  ==========================
   decision               sellable             damaged and missing
   =====================  ===================  ==========================
   still_in_stock         no change            decrease
   already_removed        increase             no change
   handled_elsewhere      no change            no change
   =====================  ===================  ==========================

   Changes are ordinary IMS adjustments in warehouse 402, written with the
   receipt locked, all or nothing.

Parcels WITH a deduction keep using `ShipmentStockService.confirm_return`.
Shiprocket parcels are never handled here. Receiving works whether or not the
automatic stock updates are switched on.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import exists, func, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictError, NotFoundError, ValidationError
from app.integrations.nimbuspost.normalizer import NIMBUSPOST_SYNC_SOURCE
from app.models.auth import User
from app.models.enums import ShipmentStatus
from app.models.ims import ImsAdjustment, ImsItem, ImsLedger
from app.models.ims_rto import (
    RECONCILE_ALREADY_REMOVED,
    RECONCILE_DECISIONS,
    RECONCILE_STILL_IN_STOCK,
    ImsRtoReceipt,
    ImsRtoReceiptLine,
    ImsRtoReconciliation,
)
from app.models.ims_shipment_stock import (
    KIND_DEDUCTION,
    STOCK_RETURN_CONFIRMED,
    ImsShipmentMovement,
    ImsShipmentStock,
)
from app.models.mixins import SourceSystem
from app.models.order import Order
from app.models.shipment import Shipment, ShipmentEvent
from app.services.ims_delivery_sources import convert_lines
from app.services.ims_service import _ADJ_RULES, display_name, new_reference
from app.services.ims_shipment_stock_service import (
    NIMBUSPOST_EVENT_SOURCES,
    SHIPROCKET_EVENT_SOURCES,
    SHIPROCKET_HISTORY_SOURCE,
    ShipmentStockService,
    is_nimbuspost_shipment,
    relevant_event_filter,
    rto_delivered_event,
    start_at,
    warehouse_402,
)

VIEWS = ("awaiting", "unreconciled", "reconciled")
_NIMBUSPOST_SOURCES = (*NIMBUSPOST_EVENT_SOURCES, NIMBUSPOST_SYNC_SOURCE)
_NOT_SHIPMENT_MOVES = ("shipment_out", "shipment_return_in", "transfer_in", "transfer_out")
RELATED_LIMIT = 20

DECISION_LABELS = {
    "still_in_stock": "Still counted in stock: write off damaged and missing",
    "already_removed": "Already removed from stock: add the sellable units back",
    "handled_elsewhere": "Handled elsewhere: no stock change",
}


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def planned_changes(lines: list[Any], decision: str) -> list[tuple[Any, str, int]]:
    """[(receipt line, adjustment type, quantity)] a decision would apply."""
    out = []
    for line in lines:
        if decision == RECONCILE_STILL_IN_STOCK:
            wanted = (("damaged", line.damaged_quantity), ("missing", line.missing_quantity))
        elif decision == RECONCILE_ALREADY_REMOVED:
            wanted = (("increase", line.sellable_quantity),)
        else:
            wanted = ()
        out += [(line, kind, quantity) for kind, quantity in wanted if quantity > 0]
    return out


class RtoReceiptService:
    def __init__(self, session: AsyncSession, actor: User | None = None) -> None:
        self.session = session
        self.actor = actor
        self.stock = ShipmentStockService(session, actor)
        self.ims = self.stock.ims

    # ------------------------------------------------------------ expected
    async def _expected(
        self, shipment: Shipment, state: ImsShipmentStock | None
    ) -> tuple[list[Any], str | None, list[str]]:
        """(contents per product, why they cannot be established, SKUs)."""
        allocation = await self.stock._allocation(shipment.id)  # noqa: SLF001
        if state is None or state.contents_confirmed_at is None or not allocation:
            return [], "contents_unconfirmed", []
        items = {
            i.id: i
            for i in await self.stock._items_of_order(shipment.order_id)  # noqa: SLF001
        }
        stale = [
            a.sku
            for a in allocation
            if a.order_item_id not in items or items[a.order_item_id].sku.strip() != a.sku
        ]
        if stale:
            return [], "order_changed_reconfirm_contents", stale
        elsewhere = await self.stock._allocated_elsewhere(  # noqa: SLF001
            shipment.order_id, shipment.id
        )
        over = [
            a.sku
            for a in allocation
            if a.quantity + elsewhere.get(a.order_item_id, 0) > items[a.order_item_id].quantity
        ]
        if over:
            return [], "allocation_exceeds_order", over
        rules = await self.stock._active_rules({a.sku for a in allocation})  # noqa: SLF001
        unmapped = sorted({a.sku for a in allocation} - set(rules))
        if unmapped:
            return [], "sku_not_approved", unmapped
        rule_items = {
            i.id: i
            for i in (
                await self.session.execute(
                    select(ImsItem).where(
                        ImsItem.id.in_({r.ims_item_id for rs in rules.values() for r in rs})
                    )
                )
            ).scalars()
        }
        found = convert_lines(
            shipment.id,
            "Staff-confirmed contents",
            [(a.sku, a.quantity, str(a.order_item_id)) for a in allocation],
            rules,
            rule_items,
        )
        if found.code:
            return [], found.code, sorted({a.sku for a in allocation})
        return found.contents, None, []

    async def _receipt_of(self, shipment_id: uuid.UUID) -> ImsRtoReceipt | None:
        return (
            await self.session.execute(
                select(ImsRtoReceipt).where(ImsRtoReceipt.shipment_id == shipment_id)
            )
        ).scalar_one_or_none()

    async def _product_names(self, item_ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
        if not item_ids:
            return {}
        rows = await self.session.execute(select(ImsItem).where(ImsItem.id.in_(item_ids)))
        return {i.id: display_name(i) for i in rows.scalars()}

    async def shipment_block(self, shipment_id: uuid.UUID) -> dict[str, Any]:
        """What the shipment screen needs to receive this parcel, or why not."""
        shipment = await self.stock._shipment(shipment_id)  # noqa: SLF001
        events = await self.stock._events(shipment_id)  # noqa: SLF001
        if not is_nimbuspost_shipment(shipment, events):
            return {"applicable": False}
        state = await self.stock._state(shipment_id)  # noqa: SLF001
        returned = rto_delivered_event(shipment, events)
        deducted = any(
            m.movement_kind == KIND_DEDUCTION
            for m in await self.stock._movements(shipment_id)  # noqa: SLF001
        )
        receipt = await self._receipt_of(shipment_id)
        closed = receipt is not None or bool(state and state.return_confirmed_at)
        expected: list[Any] = []
        blocker: str | None = None
        skus: list[str] = []
        if returned is not None and not deducted and not closed:
            expected, blocker, skus = await self._expected(shipment, state)
            if blocker is None and await warehouse_402(self.session) is None:
                blocker = "warehouse_402_unavailable"
        names = await self._product_names({c.ims_item_id for c in expected})
        return {
            "applicable": True,
            "rto_delivered_at": _iso(returned.event_timestamp) if returned else None,
            "rto_source": returned.source if returned else None,
            "has_deduction": deducted,
            "can_receive": bool(
                returned is not None and not deducted and not closed and blocker is None
            ),
            "blocker": blocker,
            "blocker_skus": skus,
            "expected": [
                {
                    "product_key": c.product_key,
                    "product": names.get(c.ims_item_id, c.product_key),
                    "count_unit": c.count_unit,
                    "expected_quantity": sum(p["units"] for p in c.sku_breakdown),
                    "skus": sorted({p["sku"] for p in c.sku_breakdown}),
                }
                for c in expected
            ],
            "receipt": await self.receipt_detail(receipt.id) if receipt else None,
        }

    # ------------------------------------------------------------- receipt
    async def receive(
        self, shipment_id: uuid.UUID, lines: list[dict[str, Any]], notes: str | None = None
    ) -> dict[str, Any]:
        """The one physical receipt of this parcel. Writes no stock."""
        if self.actor is None:
            raise ValidationError("A signed-in user must confirm a return.")
        try:
            shipment = await self.stock._shipment(shipment_id)  # noqa: SLF001
            events = await self.stock._events(shipment_id)  # noqa: SLF001
            if not is_nimbuspost_shipment(shipment, events):
                raise ValidationError(
                    "Only NimbusPost returns can be received without a stock deduction."
                )
            # The same order and shipment locks the automation takes, so a
            # deduction and a receipt can never both happen.
            state = await self.stock._lock(shipment)  # noqa: SLF001
            shipment = await self.stock._shipment(shipment_id)  # noqa: SLF001
            events = await self.stock._events(shipment_id)  # noqa: SLF001
            if state.return_confirmed_at is not None or await self._receipt_of(shipment_id):
                raise ConflictError("This return has already been confirmed.")
            returned = rto_delivered_event(shipment, events)
            if returned is None:
                raise ConflictError("The courier has not reported RTO Delivered for this shipment.")
            if any(
                m.movement_kind == KIND_DEDUCTION
                for m in await self.stock._movements(shipment_id)  # noqa: SLF001
            ):
                raise ConflictError(
                    "Stock was deducted for this shipment: confirm the return against that "
                    "deduction instead."
                )
            expected, blocker, skus = await self._expected(shipment, state)
            if blocker:
                raise ConflictError(
                    {
                        "contents_unconfirmed": "Confirm what was in this parcel first.",
                        "sku_not_approved": "Approve a unit conversion first for: "
                        + ", ".join(skus),
                        "order_changed_reconfirm_contents": "The order's items changed. "
                        "Confirm the contents again.",
                        "allocation_exceeds_order": "The confirmed quantities exceed what the "
                        "order still has. Confirm them again.",
                        "mapped_item_inactive": "A mapped inventory item is inactive.",
                        "conflicting_count_units": "The same product is mapped with two "
                        "different counting units.",
                    }.get(blocker, "The expected contents cannot be established."),
                    details={"error_type": blocker, "skus": skus},
                )
            wanted = {c.product_key: c for c in expected}
            keys = [line["product_key"] for line in lines]
            if len(set(keys)) != len(keys) or set(keys) != set(wanted):
                raise ValidationError(
                    "Confirm every expected product exactly once, entering 0 where nothing "
                    "was received."
                )
            for line in lines:
                total = sum(p["units"] for p in wanted[line["product_key"]].sku_breakdown)
                counts = (line["sellable_quantity"], line["damaged_quantity"])
                for value in (*counts, line["expected_quantity"]):
                    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                        raise ValidationError("Quantities must be whole numbers, 0 or more.")
                if line["expected_quantity"] != total:
                    raise ConflictError(
                        "The expected contents changed while you were counting. Reload."
                    )
                if sum(counts) > total:
                    raise ConflictError(
                        f"Sellable plus damaged ({sum(counts)}) is more than the {total} units "
                        "expected."
                    )
            warehouse = await warehouse_402(self.session)
            if warehouse is None:
                raise ConflictError("Warehouse 402 is missing or inactive.")

            now = datetime.now(UTC)
            receipt = ImsRtoReceipt(
                id=uuid.uuid4(),
                shipment_id=shipment.id,
                order_id=shipment.order_id,
                awb=shipment.awb,
                warehouse_id=warehouse.id,
                rto_event_id=returned.id,
                rto_event_source=returned.source,
                courier_event_at=returned.event_timestamp,
                notes=(notes or "").strip() or None,
                confirmed_by=self.actor.id,
                confirmed_at=now,
            )
            self.session.add(receipt)
            await self.session.flush()  # the unique key rejects a second receipt here
            summary = []
            for line in sorted(lines, key=lambda x: x["product_key"]):
                contents = wanted[line["product_key"]]
                total = line["expected_quantity"]
                sellable, damaged = line["sellable_quantity"], line["damaged_quantity"]
                self.session.add(
                    ImsRtoReceiptLine(
                        receipt_id=receipt.id,
                        product_key=contents.product_key,
                        ims_item_id=contents.ims_item_id,
                        count_unit=contents.count_unit,
                        expected_quantity=total,
                        sellable_quantity=sellable,
                        damaged_quantity=damaged,
                        missing_quantity=total - sellable - damaged,
                        sku_breakdown=list(contents.sku_breakdown),
                    )
                )
                summary.append(
                    {
                        "product": contents.product_key,
                        "expected": total,
                        "sellable": sellable,
                        "damaged": damaged,
                        "missing": total - sellable - damaged,
                    }
                )
            state.return_confirmed_by = self.actor.id
            state.return_confirmed_at = now
            state.return_notes = receipt.notes
            state.rto_delivered_at = returned.event_timestamp
            state.last_evaluated_at = now
            state.awb = shipment.awb
            self.stock._set(  # noqa: SLF001
                state, STOCK_RETURN_CONFIRMED, "received_without_deduction"
            )
            await self.stock.audit.record(
                user=self.actor,
                action="ims.rto_receipt_recorded",
                entity_type="shipment",
                entity_id=str(shipment.id),
                new_value={"receipt_id": str(receipt.id), "awb": shipment.awb, "lines": summary},
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError("This return was already confirmed.") from exc
        except Exception:
            await self.session.rollback()
            raise
        return await self.receipt_detail(receipt.id)

    # ------------------------------------------------------ reconciliation
    async def reconcile(
        self, receipt_id: uuid.UUID, decision: str, note: str
    ) -> dict[str, Any]:
        """Apply the one stock decision for a receipt, chosen by a person."""
        if self.actor is None:
            raise ValidationError("A signed-in user must reconcile a return.")
        if decision not in RECONCILE_DECISIONS:
            raise ValidationError("Choose how the stock figure treats these goods.")
        note = (note or "").strip()
        if len(note) < 3:
            raise ValidationError("Write what you checked to reach this decision.")
        try:
            if self.session.get_bind().dialect.name == "postgresql":
                await self.session.execute(text("SET LOCAL lock_timeout = '15s'"))
            receipt = (
                await self.session.execute(
                    select(ImsRtoReceipt)
                    .where(ImsRtoReceipt.id == receipt_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if receipt is None:
                raise NotFoundError("Return receipt not found.")
            if await self._reconciliation(receipt_id) is not None:
                raise ConflictError("This receipt has already been reconciled.")
            lines = await self._lines(receipt_id)
            changes = planned_changes(lines, decision)
            applied: list[dict[str, Any]] = []
            if changes:
                await self._apply(receipt, changes, decision, note, applied)
            self.session.add(
                ImsRtoReconciliation(
                    receipt_id=receipt.id,
                    decision=decision,
                    note=note[:2000],
                    adjustments=applied,
                    decided_by=self.actor.id,
                    decided_at=datetime.now(UTC),
                )
            )
            await self.stock.audit.record(
                user=self.actor,
                action="ims.rto_receipt_reconciled",
                entity_type="shipment",
                entity_id=str(receipt.shipment_id),
                new_value={
                    "receipt_id": str(receipt.id),
                    "awb": receipt.awb,
                    "decision": decision,
                    "note": note[:2000],
                    "adjustments": applied,
                },
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError("This receipt has already been reconciled.") from exc
        except Exception:
            await self.session.rollback()
            raise
        return await self.receipt_detail(receipt_id)

    async def _apply(
        self,
        receipt: ImsRtoReceipt,
        changes: list[tuple[ImsRtoReceiptLine, str, int]],
        decision: str,
        note: str,
        applied: list[dict[str, Any]],
    ) -> None:
        """Ordinary IMS adjustments for `changes`, inside the caller's
        transaction: any failure (e.g. not enough stock) rolls all of it back."""
        assert self.actor is not None
        warehouse = await self.ims._warehouse(receipt.warehouse_id)  # noqa: SLF001
        items = await self.ims._items({line.ims_item_id for line, _, _ in changes})  # noqa: SLF001
        members = {
            item_id: await self.ims._product_items(item)  # noqa: SLF001
            for item_id, item in items.items()
        }
        # Every balance row is locked in one call, in the fixed order.
        locked = await self.ims._lock_balances(  # noqa: SLF001
            (warehouse.id, member.id) for rows in members.values() for member in rows
        )
        number = await self.session.scalar(
            select(Order.order_number).where(Order.id == receipt.order_id)
        )
        reason = (
            f"NimbusPost return · order {number or 'n/a'} · AWB {receipt.awb or 'n/a'} · "
            f"{DECISION_LABELS[decision]}"
        )[:500]
        now = datetime.now(UTC)
        for line, kind, quantity in sorted(changes, key=lambda c: (c[0].product_key, c[1])):
            item = items[line.ims_item_id]
            direction, movement_type = _ADJ_RULES[kind]
            adjustment = ImsAdjustment(
                id=uuid.uuid4(),
                reference_no=new_reference("ADJ"),
                # One change of each type per receipt line, ever.
                idempotency_key=f"rto-recon:{line.id}:{kind}",
                warehouse_id=warehouse.id,
                item_id=item.id,
                adjustment_type=kind,
                direction=direction,
                quantity=quantity,
                reason=reason,
                notes=note[:2000],
                created_by=self.actor.id,
            )
            self.session.add(adjustment)
            await self.session.flush()
            parts = (
                [(item, quantity)]
                if direction == "in"
                else self.ims._draw(  # noqa: SLF001
                    locked, warehouse.id, members[line.ims_item_id], quantity
                )
            )
            for part, amount in parts:
                self.ims._move(  # noqa: SLF001
                    locked[(warehouse.id, part.id)],
                    amount if direction == "in" else -amount,
                    movement_type,
                    item=part,
                    reference_no=adjustment.reference_no,
                    occurred_at=now,
                    notes=f"{reason} | {note}"[:2000],
                    adjustment_id=adjustment.id,
                )
            applied.append(
                {
                    "adjustment_id": str(adjustment.id),
                    "reference_no": adjustment.reference_no,
                    "receipt_line_id": str(line.id),
                    "product": display_name(item),
                    "type": kind,
                    "direction": direction,
                    "quantity": quantity,
                    "count_unit": line.count_unit,
                }
            )

    # ------------------------------------------------------------- queries
    async def _lines(self, receipt_id: uuid.UUID) -> list[ImsRtoReceiptLine]:
        rows = await self.session.execute(
            select(ImsRtoReceiptLine)
            .where(ImsRtoReceiptLine.receipt_id == receipt_id)
            .order_by(ImsRtoReceiptLine.product_key)
        )
        return list(rows.scalars())

    async def _reconciliation(self, receipt_id: uuid.UUID) -> ImsRtoReconciliation | None:
        return (
            await self.session.execute(
                select(ImsRtoReconciliation).where(ImsRtoReconciliation.receipt_id == receipt_id)
            )
        ).scalar_one_or_none()

    async def _related_entries(
        self, receipt: ImsRtoReceipt, lines: list[ImsRtoReceiptLine], since: datetime
    ) -> list[dict[str, Any]]:
        """Other stock changes to these products in warehouse 402 since the
        parcel left: manual returns, adjustments and counts that may already
        account for it. Shown to the person deciding; never used by the system."""
        member_ids: set[uuid.UUID] = set()
        items = await self.session.execute(
            select(ImsItem).where(ImsItem.id.in_({line.ims_item_id for line in lines}))
        )
        for item in items.scalars():
            member_ids |= {
                m.id for m in await self.ims._product_items(item)  # noqa: SLF001
            }
        rows = (
            await self.session.execute(
                select(ImsLedger, ImsItem)
                .join(ImsItem, ImsItem.id == ImsLedger.item_id)
                .where(
                    ImsLedger.warehouse_id == receipt.warehouse_id,
                    ImsLedger.item_id.in_(member_ids),
                    ImsLedger.occurred_at >= since,
                    ImsLedger.movement_type.not_in(_NOT_SHIPMENT_MOVES),
                )
                .order_by(ImsLedger.occurred_at.desc(), ImsLedger.id)
                .limit(RELATED_LIMIT)
            )
        ).all()
        return [
            {
                "occurred_at": _iso(ledger.occurred_at),
                "movement_type": ledger.movement_type,
                "product": display_name(item),
                "quantity_change": ledger.quantity_delta,
                "reference_no": ledger.reference_no,
                "notes": ledger.notes,
            }
            for ledger, item in rows
        ]

    async def receipt_detail(self, receipt_id: uuid.UUID) -> dict[str, Any]:
        receipt = await self.session.get(ImsRtoReceipt, receipt_id)
        if receipt is None:
            raise NotFoundError("Return receipt not found.")
        lines = await self._lines(receipt_id)
        done = await self._reconciliation(receipt_id)
        shipment = await self.session.get(Shipment, receipt.shipment_id)
        number = await self.session.scalar(
            select(Order.order_number).where(Order.id == receipt.order_id)
        )
        names = await self._product_names({line.ims_item_id for line in lines})
        users = await self.ims._names(  # noqa: SLF001
            {receipt.confirmed_by, done.decided_by if done else None} - {None}
        )
        left_at = (
            (shipment.pickup_date or shipment.created_at) if shipment else receipt.courier_event_at
        )
        begin = start_at()
        options = None
        related: list[dict[str, Any]] = []
        if done is None:
            # What each choice WOULD change, so nobody has to work it out.
            options = [
                {
                    "decision": decision,
                    "label": DECISION_LABELS[decision],
                    "changes": [
                        {
                            "product": names.get(line.ims_item_id, line.product_key),
                            "type": kind,
                            "quantity_change": quantity if kind == "increase" else -quantity,
                            "count_unit": line.count_unit,
                        }
                        for line, kind, quantity in planned_changes(lines, decision)
                    ],
                }
                for decision in RECONCILE_DECISIONS
            ]
            related = await self._related_entries(receipt, lines, left_at)
        return {
            "receipt_id": str(receipt.id),
            "shipment_id": str(receipt.shipment_id),
            "order_number": number,
            "awb": receipt.awb,
            "courier_event_at": _iso(receipt.courier_event_at),
            "rto_source": receipt.rto_event_source,
            "confirmed_at": _iso(receipt.confirmed_at),
            "confirmed_by": users.get(receipt.confirmed_by),
            "notes": receipt.notes,
            "left_warehouse_at": _iso(shipment.pickup_date if shipment else None),
            "stock_count_at": begin.isoformat() if begin else None,
            "lines": [
                {
                    "receipt_line_id": str(line.id),
                    "product": names.get(line.ims_item_id, line.product_key),
                    "count_unit": line.count_unit,
                    "expected_quantity": line.expected_quantity,
                    "sellable_quantity": line.sellable_quantity,
                    "damaged_quantity": line.damaged_quantity,
                    "missing_quantity": line.missing_quantity,
                    "skus": sorted({p["sku"] for p in line.sku_breakdown}),
                }
                for line in lines
            ],
            "reconciliation": None
            if done is None
            else {
                "decision": done.decision,
                "label": DECISION_LABELS[done.decision],
                "note": done.note,
                "decided_at": _iso(done.decided_at),
                "decided_by": users.get(done.decided_by),
                "adjustments": done.adjustments,
            },
            "options": options,
            "related_entries": related,
        }

    async def list_returns(
        self, *, view: str = "awaiting", q: str | None = None, page: int = 1, page_size: int = 25
    ) -> dict[str, Any]:
        """NimbusPost returns: waiting to be received (read straight from the
        stored scans, so it works with automation off), waiting for a stock
        decision, or settled."""
        if view not in VIEWS:
            raise ValidationError("Unknown view.")
        awaiting = self._awaiting_query(q)
        received = (
            select(ImsRtoReceipt, Order.order_number, ImsRtoReconciliation)
            .outerjoin(Order, Order.id == ImsRtoReceipt.order_id)
            .outerjoin(ImsRtoReconciliation, ImsRtoReconciliation.receipt_id == ImsRtoReceipt.id)
        )
        if q and q.strip():
            like = f"%{q.strip()}%"
            received = received.where(
                or_(ImsRtoReceipt.awb.ilike(like), Order.order_number.ilike(like))
            )
        queries = {
            "awaiting": awaiting,
            "unreconciled": received.where(ImsRtoReconciliation.id.is_(None)),
            "reconciled": received.where(ImsRtoReconciliation.id.is_not(None)),
        }
        counts = {
            name: await self.session.scalar(select(func.count()).select_from(query.subquery()))
            for name, query in queries.items()
        }
        query = queries[view]
        order_by = (
            (query.selected_columns.returned_at.asc(), Shipment.id)
            if view == "awaiting"
            else (ImsRtoReceipt.confirmed_at.desc(), ImsRtoReceipt.id)
        )
        rows = (
            await self.session.execute(
                query.order_by(*order_by).offset((page - 1) * page_size).limit(page_size)
            )
        ).all()
        if view == "awaiting":
            items = [
                {
                    "shipment_id": str(row.shipment_id),
                    "receipt_id": None,
                    "order_number": row.order_number,
                    "awb": row.awb,
                    "rto_delivered_at": _iso(row.returned_at),
                    "has_deduction": bool(row.has_deduction),
                    "confirmed_at": None,
                    "decision": None,
                }
                for row in rows
            ]
        else:
            items = [
                {
                    "shipment_id": str(receipt.shipment_id),
                    "receipt_id": str(receipt.id),
                    "order_number": number,
                    "awb": receipt.awb,
                    "rto_delivered_at": _iso(receipt.courier_event_at),
                    "has_deduction": False,
                    "confirmed_at": _iso(receipt.confirmed_at),
                    "decision": done.decision if done else None,
                }
                for receipt, number, done in rows
            ]
        return {
            "view": view,
            "items": items,
            "total_items": counts[view],
            "page": page,
            "page_size": page_size,
            "counts": counts,
        }

    def _awaiting_query(self, q: str | None):  # noqa: ANN202
        scans = (
            select(
                ShipmentEvent.shipment_id.label("shipment_id"),
                func.min(ShipmentEvent.event_timestamp).label("returned_at"),
            )
            .where(
                ShipmentEvent.source.in_(_NIMBUSPOST_SOURCES),
                relevant_event_filter({ShipmentStatus.RTO_DELIVERED}, include_history=True),
            )
            .group_by(ShipmentEvent.shipment_id)
            .subquery()
        )
        deducted = exists().where(
            ImsShipmentMovement.shipment_id == Shipment.id,
            ImsShipmentMovement.movement_kind == KIND_DEDUCTION,
        )
        shiprocket = exists().where(
            ShipmentEvent.shipment_id == Shipment.id,
            ShipmentEvent.source.in_((*SHIPROCKET_EVENT_SOURCES, SHIPROCKET_HISTORY_SOURCE)),
        )
        query = (
            select(
                Shipment.id.label("shipment_id"),
                Shipment.awb.label("awb"),
                Order.order_number.label("order_number"),
                scans.c.returned_at,
                deducted.label("has_deduction"),
            )
            .join(scans, scans.c.shipment_id == Shipment.id)
            .outerjoin(Order, Order.id == Shipment.order_id)
            .outerjoin(ImsShipmentStock, ImsShipmentStock.shipment_id == Shipment.id)
            .where(
                Shipment.shiprocket_shipment_id.is_(None),
                or_(
                    Shipment.source_system.is_(None),
                    Shipment.source_system != SourceSystem.SHIPROCKET,
                ),
                ~shiprocket,
                # Also true when there is no stock record at all (outer join).
                ImsShipmentStock.return_confirmed_at.is_(None),
            )
        )
        if q and q.strip():
            like = f"%{q.strip()}%"
            query = query.where(or_(Shipment.awb.ilike(like), Order.order_number.ilike(like)))
        return query
