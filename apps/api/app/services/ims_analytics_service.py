"""Read-only analytics for the IMS dashboard.

Rules every figure here follows:

* **One unit per total.** Quantities are only added within one approved unit:
  the counting unit approved for a finished product (SKU conversion rules) or a
  packaging item's own unit. Finished products with no approved unit are
  reported as excluded, never summed.
* **Unknown is not zero.** A figure that cannot be known is `None`, with the
  reason. Zero means the records cover the question and nothing happened.
* **Reconciles with Inventory History.** Quantities come from `ims_ledger`
  using the same IST day boundaries (`day_range_utc`). Every movement type
  falls in exactly one bucket, so for every period
  closing = opening + inward - outward + adjustments + transfers + opening loads.
* **Nothing is written.**

Customer dispatches reach the ledger only through the warehouse 402 shipment
automation, so dispatch-based figures are unavailable unless it has recorded
something (or is active).
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ValidationError
from app.core.timezone import ist_today, to_ist
from app.models.enums import RTORestockStatus, ShipmentStatus
from app.models.ims import KIND_FINISHED, KIND_PACKAGING, ImsAdjustment, ImsItem, ImsLedger
from app.models.ims_shipment_stock import (
    STOCK_AWAITING_RETURN,
    ImsShipmentMovement,
    ImsShipmentReturnLine,
    ImsShipmentStock,
    ImsSkuUnitRule,
)
from app.models.rto import RTO
from app.models.shipment import Shipment, ShipmentEvent
from app.services import ims_catalog
from app.services.ims_service import (
    IMSService,
    bundle_condition,
    day_range_utc,
    display_name,
    effective_threshold,
    group_key,
    item_search,
    representatives,
    stock_status,
)
from app.services.ims_shipment_stock_service import (
    NIMBUSPOST_SYNC_SOURCE,
    SHIPROCKET_HISTORY_SOURCE,
    STOCK_EVENT_SOURCES,
    WAREHOUSE_CODE,
    automatic_return_lines,
    is_configured,
    relevant_event_filter,
    start_at,
)

GRANULARITIES = {"day": 92, "week": 400, "month": 1100}  # longest range, in days
DEFAULT_DAYS = 30
TOP_N = 10

INWARD_TYPES = frozenset({"inward", "return_in", "shipment_return_in"})
OUTWARD_TYPES = frozenset({"outward", "shipment_out"})
ADJUSTMENT_MOVES = frozenset({"adjustment_in", "adjustment_out", "damaged", "missing"})
TRANSFER_TYPES = frozenset({"transfer_in", "transfer_out"})
FLOW_FIELDS = (
    "inward",
    "outward",
    "adjustments_in",
    "adjustments_out",
    "transfers_in",
    "transfers_out",
    "opening_loaded",
)
ADJUSTMENT_GROUPS = (
    ("manual", "Manual adjustments"),
    ("corrections", "Stock-count corrections"),
    ("discrepancies", "Damaged and missing"),
    ("automated", "Automated shipment movements"),
)

NO_UNIT = "No inventory item matches these filters."
NO_DISPATCHES = (
    "Customer dispatches are not recorded in the IMS: warehouse 402 shipment "
    "automation has not recorded any."
)


def flow_bucket(movement_type: str, delta: int) -> str:
    if movement_type == "opening_balance":
        return "opening_loaded"
    if movement_type in INWARD_TYPES:
        return "inward"
    if movement_type in OUTWARD_TYPES:
        return "outward"
    if movement_type in TRANSFER_TYPES:
        return "transfers_in" if delta > 0 else "transfers_out"
    return "adjustments_in" if delta > 0 else "adjustments_out"


def metric(value: int | None, reason: str | None = None, note: str | None = None) -> dict:
    return {"value": value, "reason": None if value is not None else reason, "note": note}


def periods(date_from: date, date_to: date, granularity: str) -> list[tuple[date, date]]:
    """Calendar days, Monday weeks or months, clipped to the selected range."""
    out = []
    start = date_from
    while start <= date_to:
        if granularity == "day":
            end = start
        elif granularity == "week":
            end = start + timedelta(days=6 - start.weekday())
        else:
            end = (start.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
        end = min(end, date_to)
        out.append((start, end))
        start = end + timedelta(days=1)
    return out


def _ist_date(value: datetime) -> date:
    return to_ist(value).date()


@dataclass(frozen=True)
class _Unit:
    key: str
    label: str
    kind: str
    approved: bool = True


@dataclass
class _Row:
    day: date
    warehouse_id: uuid.UUID
    product: str
    movement_type: str
    delta: int
    adjustment_type: str | None


class ImsAnalyticsService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # --------------------------------------------------------------- scope
    async def _items(self, category: str | None, q: str | None) -> list[ImsItem]:
        # Inactive items stay in scope: their history is still history.
        stmt = select(ImsItem).where(~bundle_condition())  # bundles are not IMS products
        if category:
            stmt = stmt.where(ImsItem.category == category)
        if q and q.strip():
            stmt = stmt.where(item_search(q))
        return list((await self.session.execute(stmt)).scalars())

    async def _approved_finished_units(self) -> dict[str, str]:
        """product group -> its one approved counting unit."""
        rows = (
            await self.session.execute(
                select(ImsSkuUnitRule, ImsItem)
                .join(ImsItem, ImsItem.id == ImsSkuUnitRule.ims_item_id)
                .where(ImsSkuUnitRule.revoked_at.is_(None))
                .order_by(ImsSkuUnitRule.approved_at)
            )
        ).all()
        found: dict[str, dict[str, str]] = defaultdict(dict)
        for rule, item in rows:
            found[group_key(item)][rule.count_unit.casefold()] = rule.count_unit
        # Two different units for one product means neither can be trusted.
        return {k: next(iter(v.values())) for k, v in found.items() if len(v) == 1}

    @staticmethod
    def _unit_of(item: ImsItem, approved: dict[str, str], name: str) -> _Unit:
        if item.kind == KIND_PACKAGING:
            return _Unit(f"packaging:{item.unit}", f"Packaging · {item.unit}", KIND_PACKAGING)
        label = approved.get(group_key(item))
        if label is None:
            # No approved counting unit: the product is charted on its own, in the
            # units it was recorded in. It is never added to any other product.
            return _Unit(
                f"product:{group_key(item)}", f"{name} (unit not approved)", KIND_FINISHED, False
            )
        return _Unit(f"finished:{label.casefold()}", label, KIND_FINISHED)

    # ---------------------------------------------------------------- main
    async def analytics(
        self,
        *,
        date_from: date | None = None,
        date_to: date | None = None,
        granularity: str = "day",
        warehouse_id: uuid.UUID | None = None,
        category: str | None = None,
        q: str | None = None,
        unit: str | None = None,
    ) -> dict[str, Any]:
        if granularity not in GRANULARITIES:
            raise ValidationError("granularity must be day, week or month.")
        today = ist_today()
        date_to = min(date_to or today, today)
        date_from = date_from or date_to - timedelta(days=DEFAULT_DAYS - 1)
        if date_from > date_to:
            raise ValidationError("'From' must not be after 'To' (or in the future).")
        if (date_to - date_from).days + 1 > GRANULARITIES[granularity]:
            raise ValidationError(
                f"A {granularity} view covers at most {GRANULARITIES[granularity]} days. "
                "Choose a longer period size or a shorter range."
            )

        warehouses = await IMSService(self.session).list_warehouses()
        items = await self._items(category, q)
        by_id = {i.id: i for i in items}
        reps = representatives(items)
        product_of = {i.id: group_key(i) for i in items}
        names = {group_key(i): display_name(reps[i.id]) for i in items}
        category_of = {
            group_key(i): (
                "Packaging"
                if i.kind == KIND_PACKAGING
                else reps[i.id].category or ims_catalog.UNCATEGORISED
            )
            for i in items
        }
        approved = await self._approved_finished_units()
        unit_of_product: dict[str, _Unit] = {}
        for item in items:
            unit_of_product[group_key(item)] = self._unit_of(
                item, approved, names[group_key(item)]
            )

        # Every ledger row up to the end of the range, for the scoped items.
        _, end = day_range_utc(None, date_to)
        rows: list[_Row] = []
        if items:
            result = await self.session.execute(
                select(
                    ImsLedger.occurred_at,
                    ImsLedger.warehouse_id,
                    ImsLedger.item_id,
                    ImsLedger.movement_type,
                    ImsLedger.quantity_delta,
                    ImsAdjustment.adjustment_type,
                )
                .outerjoin(ImsAdjustment, ImsAdjustment.id == ImsLedger.adjustment_id)
                .where(ImsLedger.occurred_at < end, ImsLedger.item_id.in_(by_id))
            )
            rows = [
                _Row(_ist_date(r[0]), r[1], product_of[r[2]], r[3], int(r[4]), r[5])
                for r in result.all()
            ]
        scoped = [r for r in rows if warehouse_id is None or r.warehouse_id == warehouse_id]

        units = self._unit_list(items, unit_of_product, scoped)
        keys = [u["key"] for u in units]
        # An unknown requested unit selects nothing; it never falls back to another.
        unit_selected = (
            (unit if unit in keys else None) if unit else next(iter(keys), None)
        )
        chosen = {p for p, u in unit_of_product.items() if u.key == unit_selected}
        unit_rows = [r for r in scoped if r.product in chosen]

        dispatch = await self._dispatch_coverage()
        unavailable_unit = (
            None
            if unit_selected
            else (NO_UNIT if not unit else "The selected unit has no products under these filters.")
        )

        excluded = sorted(
            {
                names[group_key(i)]
                for i in items
                if i.kind == KIND_FINISHED and not unit_of_product[group_key(i)].approved
            }
        )
        return {
            "filters": {
                "date_from": date_from.isoformat(),
                "date_to": date_to.isoformat(),
                "granularity": granularity,
                "warehouse_id": str(warehouse_id) if warehouse_id else None,
                "category": category,
                "q": q,
                "unit": unit_selected,
            },
            "units": units,
            "unapproved": {"products": len(excluded), "names": excluded[:50]},
            "dispatch_tracking": dispatch,
            "health": await self._health(items, reps, scoped, warehouse_id),
            "balance": self._balance(
                unit_rows, date_from, date_to, granularity, dispatch, unavailable_unit
            ),
            "warehouses": self._warehouse_rows(
                [r for r in rows if r.product in chosen],
                warehouses,
                warehouse_id,
                unavailable_unit,
            ),
            "top_stock": self._top_stock(unit_rows, names, unavailable_unit),
            "category_stock": self._category_stock(
                unit_rows, category_of, names, unavailable_unit
            ),
            "fastest_moving": self._fastest(
                unit_rows, names, date_from, date_to, dispatch, unavailable_unit
            ),
            "adjustments": self._adjustments(
                unit_rows, date_from, dispatch, date_to, unavailable_unit
            ),
            "rto": await self._rto(
                date_from,
                date_to,
                warehouse_id,
                warehouses,
                product_filtered=bool(category or (q and q.strip())),
                chosen=chosen,
                unit_selected=unit_selected,
                dispatch=dispatch,
                unavailable_unit=unavailable_unit,
            ),
        }

    # --------------------------------------------------------------- units
    @staticmethod
    def _unit_list(
        items: list[ImsItem], unit_of_product: dict[str, _Unit], rows: list[_Row]
    ) -> list[dict[str, Any]]:
        products: dict[_Unit, set[str]] = defaultdict(set)
        for item in items:
            found = unit_of_product.get(group_key(item))
            if found:
                products[found].add(group_key(item))
        out = []
        for found, members in products.items():
            recorded = [r for r in rows if r.product in members]
            out.append(
                {
                    "key": found.key,
                    "label": found.label,
                    "kind": found.kind,
                    "approved": found.approved,
                    "products": len(members),
                    # Stock at the end of the range; None when never recorded.
                    "quantity": sum(r.delta for r in recorded) if recorded else None,
                    "products_with_records": len({r.product for r in recorded}),
                }
            )
        # Approved units first (finished goods before packaging), then products
        # charted on their own, those holding the most stock first, so the
        # default chart opens on a product that has something to show.
        out.sort(
            key=lambda u: (
                not u["approved"],
                u["kind"] != KIND_FINISHED,
                -u["products"],
                -(u["quantity"] or 0),
                u["label"],
            )
        )
        return out

    # ------------------------------------------------------------- health
    async def _health(
        self,
        items: list[ImsItem],
        reps: dict[uuid.UUID, ImsItem],
        rows: list[_Row],
        warehouse_id: uuid.UUID | None,
    ) -> dict[str, Any]:
        """Product COUNTS from the current balances (not date filtered)."""
        active = [i for i in items if i.is_active]
        quantities = await IMSService(self.session)._qty_by_item_wh(  # noqa: SLF001
            [i.id for i in active]
        )
        totals: dict[str, int] = defaultdict(int)
        for (item_id, wid), n in quantities.items():
            if warehouse_id is None or wid == warehouse_id:
                totals[group_key(reps[item_id])] += n
        recorded = {r.product for r in rows}
        counts = {"healthy": 0, "low_stock": 0, "out_of_stock": 0}
        no_history = no_threshold = 0
        categories: dict[str, set[str]] = defaultdict(set)
        seen: set[str] = set()
        for item in active:
            key = group_key(item)
            if key in seen:
                continue
            seen.add(key)
            rep = reps[item.id]
            if rep.kind == KIND_FINISHED:
                categories[rep.category or ims_catalog.UNCATEGORISED].add(key)
            if key not in recorded and not totals.get(key):
                no_history += 1  # never recorded: unknown, not "out of stock"
                continue
            threshold = effective_threshold(rep)
            status = stock_status(totals.get(key, 0), threshold)
            if status == "in_stock" and threshold is None:
                no_threshold += 1  # healthy or low cannot be judged
                continue
            counts["healthy" if status == "in_stock" else status] += 1
        classified = sum(counts.values())
        return {
            "available": classified > 0,
            "reason": None
            if classified
            else "No product under these filters has recorded stock to classify.",
            **counts,
            "no_history": no_history,
            "no_threshold": no_threshold,
            "categories": [
                {"category": c, "products": len(p)} for c, p in sorted(categories.items())
            ],
        }

    # ------------------------------------------------------------- balance
    async def _dispatch_coverage(self) -> dict[str, Any]:
        first, last = (
            await self.session.execute(
                select(func.min(ImsLedger.occurred_at), func.max(ImsLedger.occurred_at)).where(
                    ImsLedger.movement_type.in_(("shipment_out", "shipment_return_in"))
                )
            )
        ).one()
        active = is_configured()
        begin = start_at() if active else None
        since = begin or first
        until = None if active else last
        return {
            "tracked": since is not None,
            "active": active,
            "since": _ist_date(since).isoformat() if since else None,
            # Set once automation is off: later periods are not recorded.
            "until": _ist_date(until).isoformat() if until else None,
        }

    @staticmethod
    def _covered(dispatch: dict, start: date, end: date) -> bool:
        if not dispatch["tracked"]:
            return False
        if end < date.fromisoformat(dispatch["since"]):
            return False
        return dispatch["until"] is None or start <= date.fromisoformat(dispatch["until"])

    def _balance(
        self,
        rows: list[_Row],
        date_from: date,
        date_to: date,
        granularity: str,
        dispatch: dict,
        unavailable: str | None,
    ) -> dict[str, Any]:
        base = {"available": False, "reason": unavailable, "periods": [], "totals": None,
                "history": None, "history_start": None}
        if unavailable:
            return base
        if not rows:
            return {**base, "reason": "No stock has been recorded up to the end of this range."}
        first = min(r.day for r in rows)
        running = sum(r.delta for r in rows if r.day < date_from)
        in_range = [r for r in rows if r.day >= date_from]
        totals = dict.fromkeys(FLOW_FIELDS, 0)
        range_opening = running if first < date_from else None
        out = []
        for start, end in periods(date_from, date_to, granularity):
            label = {"start": start.isoformat(), "end": end.isoformat()}
            if end < first:
                out.append({**label, "has_data": False, "opening": None, "closing": None,
                            **dict.fromkeys(FLOW_FIELDS, None)})
                continue
            flows = dict.fromkeys(FLOW_FIELDS, 0)
            for r in in_range:
                if start <= r.day <= end:
                    flows[flow_bucket(r.movement_type, r.delta)] += abs(r.delta) if (
                        r.movement_type != "opening_balance"
                    ) else r.delta
            for field in FLOW_FIELDS:
                totals[field] += flows[field]
            opening = running if first < start else None
            running += (
                flows["inward"] - flows["outward"] + flows["adjustments_in"]
                - flows["adjustments_out"] + flows["transfers_in"] - flows["transfers_out"]
                + flows["opening_loaded"]
            )
            if not self._covered(dispatch, start, end) and not flows["outward"]:
                flows["outward"] = None  # not recorded, which is not zero
            out.append({**label, "has_data": True, "opening": opening, "closing": running,
                        **flows})
        shown_outward = (
            totals["outward"]
            if totals["outward"] or self._covered(dispatch, date_from, date_to)
            else None
        )
        return {
            "available": True,
            "reason": None,
            "history_start": first.isoformat(),
            "periods": out,
            "totals": {**totals, "outward": shown_outward, "opening": range_opening,
                       "closing": running},
            # The same two figures Inventory History calls "inward"/"outward":
            # every positive and every negative ledger row in the range, except
            # warehouse-transfer legs (History reports those on their own).
            "history": {
                "inward": sum(
                    r.delta for r in in_range
                    if r.delta > 0 and r.movement_type not in TRANSFER_TYPES
                ),
                "outward": -sum(
                    r.delta for r in in_range
                    if r.delta < 0 and r.movement_type not in TRANSFER_TYPES
                ),
            },
        }

    # ---------------------------------------------------------- warehouses
    @staticmethod
    def _warehouse_rows(
        rows: list[_Row],
        warehouses: list[dict],
        warehouse_id: uuid.UUID | None,
        unavailable: str | None,
    ) -> dict[str, Any]:
        out = []
        for w in warehouses:
            mine = [r.delta for r in rows if str(r.warehouse_id) == w["id"]]
            out.append(
                {
                    "id": w["id"],
                    "code": w["code"],
                    "name": w["name"],
                    "quantity": sum(mine) if mine else None,
                    "highlight": w["code"] == WAREHOUSE_CODE,
                    "selected": str(warehouse_id) == w["id"] if warehouse_id else None,
                }
            )
        known = any(r["quantity"] is not None for r in out)
        return {
            "available": unavailable is None and known,
            "reason": unavailable or (None if known else "No warehouse has records for this unit."),
            "rows": out if unavailable is None else [],
        }

    @staticmethod
    def _top_stock(rows: list[_Row], names: dict, unavailable: str | None) -> dict[str, Any]:
        totals: dict[str, int] = defaultdict(int)
        for r in rows:
            totals[r.product] += r.delta
        ranked = sorted(
            ((names[p], n) for p, n in totals.items() if n > 0), key=lambda x: (-x[1], x[0])
        )[:TOP_N]
        return {
            "available": unavailable is None and bool(ranked),
            "reason": unavailable or (None if ranked else "No product has stock on hand."),
            "rows": [{"product": p, "quantity": n} for p, n in ranked],
        }

    @staticmethod
    def _category_stock(
        rows: list[_Row], category_of: dict, names: dict, unavailable: str | None
    ) -> dict[str, Any]:
        """Stock on hand per category, in the one selected unit only."""
        totals: dict[str, int] = defaultdict(int)
        products: dict[str, set[str]] = defaultdict(set)
        for r in rows:
            category = category_of[r.product]
            totals[category] += r.delta
            products[category].add(r.product)
        ranked = sorted(totals.items(), key=lambda x: (-x[1], x[0]))
        return {
            "available": unavailable is None and bool(ranked),
            "reason": unavailable or (None if ranked else "No stock has been recorded."),
            "rows": [
                {"category": c, "quantity": n, "products": len(products[c])} for c, n in ranked
            ],
        }

    def _fastest(
        self,
        rows: list[_Row],
        names: dict,
        date_from: date,
        date_to: date,
        dispatch: dict,
        unavailable: str | None,
    ) -> dict[str, Any]:
        if unavailable or not self._covered(dispatch, date_from, date_to):
            return {"available": False, "reason": unavailable or NO_DISPATCHES, "rows": []}
        totals: dict[str, int] = defaultdict(int)
        for r in rows:
            if r.movement_type == "shipment_out" and r.day >= date_from:
                totals[r.product] -= r.delta
        ranked = sorted(
            ((names[p], n) for p, n in totals.items()), key=lambda x: (-x[1], x[0])
        )[:TOP_N]
        return {
            "available": True,
            "reason": None,
            "rows": [{"product": p, "quantity": n} for p, n in ranked],
        }

    # --------------------------------------------------------- adjustments
    def _adjustments(
        self,
        rows: list[_Row],
        date_from: date,
        dispatch: dict,
        date_to: date,
        unavailable: str | None,
    ) -> dict[str, Any]:
        if unavailable or not rows:
            return {
                "available": False,
                "reason": unavailable or "No stock has been recorded up to the end of this range.",
                "rows": [],
            }
        sums = {key: {"added": 0, "removed": 0, "entries": 0} for key, _ in ADJUSTMENT_GROUPS}
        for r in rows:
            if r.day < date_from:
                continue
            if r.movement_type in ("shipment_out", "shipment_return_in"):
                group = "automated"
            elif r.movement_type in ADJUSTMENT_MOVES:
                if r.adjustment_type == "count_correction":
                    group = "corrections"
                elif r.movement_type in ("damaged", "missing"):
                    group = "discrepancies"
                else:
                    group = "manual"
            else:
                continue
            sums[group]["added" if r.delta > 0 else "removed"] += abs(r.delta)
            sums[group]["entries"] += 1
        covered = self._covered(dispatch, date_from, date_to)
        out = []
        for key, label in ADJUSTMENT_GROUPS:
            known = key != "automated" or covered or sums[key]["entries"] > 0
            out.append(
                {
                    "key": key,
                    "label": label,
                    "added": sums[key]["added"] if known else None,
                    "removed": sums[key]["removed"] if known else None,
                    "entries": sums[key]["entries"] if known else None,
                    "reason": None if known else NO_DISPATCHES,
                }
            )
        return {"available": True, "reason": None, "rows": out}

    # ----------------------------------------------------------------- RTO
    async def _first_scans(self, statuses: set[ShipmentStatus]) -> dict[uuid.UUID, date]:
        rows = (
            await self.session.execute(
                select(ShipmentEvent.shipment_id, func.min(ShipmentEvent.event_timestamp))
                .where(relevant_event_filter(statuses, include_history=True))
                .group_by(ShipmentEvent.shipment_id)
            )
        ).all()
        return {r[0]: _ist_date(r[1]) for r in rows}

    async def _rto(
        self,
        date_from: date,
        date_to: date,
        warehouse_id: uuid.UUID | None,
        warehouses: list[dict],
        *,
        product_filtered: bool,
        chosen: set[str],
        unit_selected: str | None,
        dispatch: dict,
        unavailable_unit: str | None,
    ) -> dict[str, Any]:
        keys = (
            "initiated", "delivered", "awaiting_oms", "awaiting_ims",
            "sellable_restored", "damaged_received",
        )
        selected = next((w for w in warehouses if w["id"] == str(warehouse_id)), None)
        if warehouse_id and (selected is None or selected["code"] != WAREHOUSE_CODE):
            reason = "Customer shipments and their returns belong to warehouse 402 only."
            return {k: metric(None, reason) for k in keys}

        out: dict[str, Any] = {}
        first_event = (
            await self.session.execute(
                select(func.min(ShipmentEvent.event_timestamp)).where(
                    ShipmentEvent.source.in_(
                        STOCK_EVENT_SOURCES
                        + (SHIPROCKET_HISTORY_SOURCE, NIMBUSPOST_SYNC_SOURCE)
                    )
                )
            )
        ).scalar_one()
        no_filter = (
            "Not available with a category or product filter: parcel contents are not "
            "recorded for shipments."
        )
        for name, status in (
            ("initiated", ShipmentStatus.RTO_INITIATED),
            ("delivered", ShipmentStatus.RTO_DELIVERED),
        ):
            if product_filtered:
                out[name] = metric(None, no_filter)
            elif first_event is None or _ist_date(first_event) > date_to:
                out[name] = metric(None, "No courier tracking is stored for this range.")
            else:
                days = await self._first_scans({status})
                count = sum(1 for d in days.values() if date_from <= d <= date_to)
                note = None
                if _ist_date(first_event) > date_from:
                    note = f"Tracking is stored from {_ist_date(first_event):%d %b %Y}."
                out[name] = metric(count, note=note)
        if out["delivered"]["value"] is not None:
            # Marked RTO delivered with no tracking scan: cannot be dated.
            scanned = select(ShipmentEvent.shipment_id).where(
                relevant_event_filter({ShipmentStatus.RTO_DELIVERED}, include_history=True)
            )
            undated = (
                await self.session.execute(
                    select(func.count())
                    .select_from(Shipment)
                    .where(
                        Shipment.current_status == ShipmentStatus.RTO_DELIVERED,
                        Shipment.id.not_in(scanned),
                    )
                )
            ).scalar_one()
            if undated:
                extra = (
                    f"{undated} more shipment(s) show RTO delivered without a courier "
                    "scan, so they cannot be dated or counted here."
                )
                out["delivered"]["note"] = " ".join(
                    filter(None, (out["delivered"]["note"], extra))
                )

        if product_filtered:
            out["awaiting_oms"] = metric(None, no_filter)
        else:
            total_rtos, awaiting = (
                await self.session.execute(
                    select(
                        func.count(),
                        func.count().filter(
                            RTO.restock_status == RTORestockStatus.AWAITING_VERIFICATION
                        ),
                    ).select_from(RTO)
                )
            ).one()
            out["awaiting_oms"] = (
                metric(awaiting, note="Current figure; the date range does not apply.")
                if total_rtos
                else metric(None, "No OMS RTO records exist.")
            )

        if not dispatch["tracked"]:
            reason = (
                "Warehouse 402 shipment automation is off and has recorded nothing, so "
                "IMS returns are not tracked."
            )
            for name in ("awaiting_ims", "sellable_restored", "damaged_received"):
                out[name] = metric(None, reason)
            return out

        if product_filtered:
            out["awaiting_ims"] = metric(None, no_filter)
        else:
            awaiting_returns = (
                await self.session.execute(
                    select(func.count())
                    .select_from(ImsShipmentStock)
                    .where(ImsShipmentStock.status == STOCK_AWAITING_RETURN)
                )
            ).scalar_one()
            out["awaiting_ims"] = metric(
                awaiting_returns, note="Current figure; the date range does not apply."
            )

        if unavailable_unit or not self._covered(dispatch, date_from, date_to):
            reason = unavailable_unit or "IMS returns were not tracked in this date range."
            out["sellable_restored"] = metric(None, reason)
            out["damaged_received"] = metric(None, reason)
            return out
        start, end = day_range_utc(date_from, date_to)
        lines = (
            await self.session.execute(
                select(ImsShipmentReturnLine, ImsShipmentMovement, ImsItem)
                .join(
                    ImsShipmentMovement,
                    ImsShipmentMovement.id == ImsShipmentReturnLine.deduction_movement_id,
                )
                .join(ImsItem, ImsItem.id == ImsShipmentMovement.ims_item_id)
                .where(
                    ImsShipmentReturnLine.confirmed_at >= start,
                    ImsShipmentReturnLine.confirmed_at < end,
                )
            )
        ).all()
        automatic = await automatic_return_lines(self.session, start=start, end=end)
        if automatic:
            items = {
                i.id: i
                for i in (
                    await self.session.execute(
                        select(ImsItem).where(
                            ImsItem.id.in_({m.ims_item_id for _, m in automatic})
                        )
                    )
                ).scalars()
            }
            lines = [*lines, *((line, m, items[m.ims_item_id]) for line, m in automatic)]
        unit_label = (unit_selected or "").split(":", 1)[-1]
        mine = [
            line
            for line, movement, item in lines
            if group_key(item) in chosen and movement.count_unit.casefold() == unit_label
        ]
        out["sellable_restored"] = metric(sum(x.sellable_quantity for x in mine))
        out["damaged_received"] = metric(sum(x.damaged_quantity for x in mine))
        return out
