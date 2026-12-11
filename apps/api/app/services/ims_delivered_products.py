"""RTO Products, by IMS category and product. READ ONLY: nothing is written, no
stock is moved and no courier or sales channel is called.

The Delivered Products report is `ims_shopify_delivered` (Shopify only). Its
section of this report's payload is replaced by that one at the API; the
Shiprocket-based delivered figures built here are not shown to anyone.

Sources (already stored): the Shiprocket snapshot and OMS courier scans (what
happened to each parcel), the Shopify snapshot and OMS orders (what was in it),
warehouse 402 deductions, staff-confirmed contents and staff return receipts.

* **Delivered**: the courier's current status is Delivered; dated by its first
  Delivered tracking scan (IST). Anything else never appears here.
* **RTO received**: staff receipts confirmed in Shipment Stock in the range,
  split into sellable, damaged and missing. A courier "RTO Delivered" is only
  "awaiting receipt"; RTO initiated and in transit are parcel counts only.
* **What was in a parcel**, first that applies: its warehouse 402 deduction;
  staff-confirmed contents; the Shopify fulfilment that lists its AWB; the OMS
  order (one live AWB, or once when every AWB is delivered).
* **Quantities**: in a counting unit only where the SKU has an approved
  conversion, one total per unit: the SKU conversion (Shipment Stock), else the
  verified SKU table of the Delivered Products report. Otherwise the order's own
  quantity is shown per SKU as packs, never converted and never added to units.
* A parcel whose contents are not established is a data exception, with a reason.
"""

from __future__ import annotations

import uuid
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from io import BytesIO
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.timezone import to_ist
from app.integrations.shopify.report_fetch import (
    RUN_ORDERS,
    RUN_PRODUCTS,
    SELF_FULFILLED,
    plain_number,
)
from app.models.commerce_snapshot import CommerceOrderSnapshot, CommerceVariantSnapshot
from app.models.courier_snapshot import CourierFetchRun, CourierShipmentSnapshot
from app.models.enums import ShipmentStatus
from app.models.ims import KIND_FINISHED, ImsItem
from app.models.ims_rto import ImsRtoReceipt, ImsRtoReceiptLine, ImsRtoReconciliation
from app.models.ims_shipment_stock import (
    KIND_DEDUCTION,
    ImsShipmentAllocationLine,
    ImsShipmentMovement,
    ImsShipmentReturnLine,
    ImsShipmentStock,
)
from app.models.order import Order, OrderItem
from app.models.shipment import Shipment
from app.services import ims_catalog
from app.services.ims_delivery_report import (
    EXCEPTION_PREVIEW,
    DeliveryReport,
    _write,
    attribute_return,
    resolve_range,
)
from app.services.ims_delivery_sources import (
    CourierSources,
    Parcel,
    Scan,
    chunks,
    courier_scan,
    ist_wall,
    status_category,
)
from app.services.ims_service import day_range_utc, display_name, group_key
from app.services.ims_shipment_stock_service import automatic_return_lines, warehouse_402
from app.services.ims_shopify_delivered import SKU_UNITS
from app.services.ims_sku_service import inactive_keys, registry

REASONS = {
    "unmatched_order": "AWB and order number not found in Shopify or OMS orders",
    "awb_not_in_shopify": "The Shopify order's fulfilments do not list this AWB",
    "shared_fulfilment": (
        "One Shopify fulfilment lists several AWBs, so this parcel's items are not known"
    ),
    "split_order": (
        "Order has several AWBs that are not all delivered, and what each AWB held is not recorded"
    ),
    "contents_mismatch": "Shiprocket order lines differ from the order items",
    "no_order_items": "No items are recorded for this parcel",
}
OUTSIDE_REASON = (
    "Orders Shopify shows delivered in these dates but shipped outside Shiprocket "
    "(Self Fulfilled): not counted"
)
RTO_STATUSES = {
    "initiated": "RTO Initiated",
    "in_transit": "RTO In Transit",
    "delivered": "Courier RTO Delivered, awaiting staff receipt",
    "received": "Physically received by staff",
}
_NOT_DELIVERED = (
    ShipmentStatus.CANCELLED,
    ShipmentStatus.RTO_INITIATED,
    ShipmentStatus.RTO_DELIVERED,
)
# What a staff receipt has done to the stock figure.
STOCK_RESTORED = "Sellable units restored by the receipt"
STOCK_UNRECONCILED = "Awaiting stock reconciliation"
STOCK_RECONCILED = {
    "still_in_stock": "Reconciled: still counted in stock",
    "already_removed": "Reconciled: was already removed from stock",
    "handled_elsewhere": "Reconciled: handled elsewhere",
}
# Where a SKU's counting conversion came from.
BY_RULE = "Approved SKU conversion"
BY_LABEL = "Verified SKU table"
BY_DEDUCTION = "Warehouse 402 deduction"

# The conversions the business approved for the Delivered Products report (2 Dec
# 2026), also used for awaiting-receipt units here. They apply to these reports
# only: no conversion is stored and stock automation ignores them.
LABEL_UNITS: dict[str, tuple[str, int]] = dict(SKU_UNITS)


# ------------------------------------------------------------ product master
@dataclass
class _Product:
    category: str
    name: str
    order: tuple[int, int, str]
    listed: bool = True  # shown even with nothing delivered or returned


class ProductMaster:
    """The IMS product list and which product each SKU or variant belongs to:
    the Categories page list, then Shopify and OMS catalogue products and IMS
    stock items. Kits and bundles are not products (the IMS rule)."""

    def __init__(self) -> None:
        self.products: dict[str, _Product] = {}
        self.of_sku: dict[str, str] = {}
        self.of_variant: dict[str, str] = {}
        self.packaging: dict[str, str] = {}
        self.variant_names: dict[str, str] = {}  # Shopify's short pack name
        self.categories = list(ims_catalog.CURATED_CATALOG)

    def _add(self, key: str, category: str, name: str, listed: bool = True) -> None:
        if key in self.products:
            return
        if category not in self.categories:
            self.categories.append(category)
        self.products[key] = _Product(
            category, name, (self.categories.index(category), 999, name), listed
        )

    def of(self, sku: str, variant_id: str | None = None) -> str | None:
        return self.of_sku.get(sku) or self.of_variant.get(variant_id or "") or (
            self.of_variant.get(sku)  # couriers send the variant id when no SKU exists
        )

    @classmethod
    async def load(cls, session: AsyncSession) -> ProductMaster:
        master = cls()
        for c, category in enumerate(ims_catalog.CURATED_CATALOG):
            for g, group in enumerate(ims_catalog.CURATED_CATALOG[category]):
                key = ""
                for sku, packaging in group["skus"]:
                    key = ims_catalog.product_key(None, sku)
                    master.of_sku[sku] = key
                    master.packaging[sku] = packaging
                master.products[key] = _Product(category, group["name"], (c, g, ""))

        for sku, (anchor, _, packaging) in ims_catalog.RETIRED_SKUS.items():
            master.of_sku[sku] = master.of_sku[anchor]
            master.packaging[sku] = packaging

        variants = (await session.execute(select(CommerceVariantSnapshot))).scalars().all()
        curated_products = {v.product_id for v in variants if v.sku in master.packaging}
        for v in sorted(variants, key=lambda v: (v.product_title, v.variant_id)):
            if ims_catalog._is_bundle_or_kit(v.product_title):  # noqa: SLF001
                continue
            sku = (v.sku or "").strip()
            if v.variant_title and v.variant_title != "Default Title":
                master.variant_names[sku or v.variant_id] = v.variant_title
            if sku in master.packaging:
                master.of_variant[v.variant_id] = master.of_sku[sku]
                continue
            key = ims_catalog.product_key(v.product_id, sku)
            name = v.product_title
            if v.product_id in curated_products:
                name = f"{name} — other variants"
            master._add(
                key,
                ims_catalog._ims_bucket(v.product_id, (v.product_type or "").strip()),  # noqa: SLF001
                name,
                listed=v.product_status == "active" and v.product_id not in curated_products,
            )
            master.of_variant[v.variant_id] = key
            if sku:
                master.of_sku.setdefault(sku, key)
        for product in (await ims_catalog.get_catalog(session, include_manual=False)).products:
            for variant in product["variants"]:
                sku = (variant["sku"] or "").strip()
                if not sku or sku in master.of_sku:
                    continue
                key = ims_catalog.product_key(product["product_id"], sku)
                master.of_sku[sku] = key
                master._add(key, product["category"], product["title"])
        items = (
            await session.execute(select(ImsItem).where(ImsItem.kind == KIND_FINISHED))
        ).scalars()
        for item in items:
            key = group_key(item)
            master._add(key, item.category or ims_catalog.UNCATEGORISED, display_name(item))
            if item.sku:
                master.of_sku.setdefault(item.sku.strip(), key)
        return master


# ------------------------------------------------------------------ contents
@dataclass(frozen=True)
class _Line:
    sku: str
    quantity: int
    variant_id: str | None = None


@dataclass(frozen=True)
class _Received:
    """One product of a staff receipt, with or without a stock deduction."""

    shipment_id: uuid.UUID
    product_key: str
    ims_item_id: uuid.UUID
    count_unit: str
    sku_breakdown: list[dict[str, Any]]
    sellable: int
    damaged: int
    missing: int
    confirmed_at: datetime
    stock: str

    @property
    def unreconciled(self) -> int:
        return (
            self.sellable + self.damaged + self.missing
            if self.stock == STOCK_UNRECONCILED
            else 0
        )


@dataclass
class _Contents:
    code: str | None = None  # why not established; None: established
    lines: tuple[_Line, ...] = ()
    movements: tuple[Any, ...] = ()  # a warehouse 402 deduction gives units itself
    source: str | None = None
    order_found: bool = False
    awb_confirmed: bool = False
    known: tuple[_Line, ...] = ()  # courier lines, for an exception


@dataclass
class _Bag:
    """Quantities of one product: counting units, and SKU packs without one."""

    units: Counter = field(default_factory=Counter)  # unit -> quantity
    packs: Counter = field(default_factory=Counter)  # sku -> packs
    # (sku, unit, units per pack, basis) -> packs behind the units above
    converted: Counter = field(default_factory=Counter)


DELETED = "Deleted variant: "


def _sku_of(line: dict[str, Any]) -> str:
    """The key a courier uses: the SKU, else the variant id. A line whose
    variant was deleted has neither and keeps its title, to be listed."""
    return (
        (line.get("sku") or "").strip()
        or (line.get("variant_id") or "")
        or f"{DELETED}{(line.get('title') or 'no title').strip()}"[:200]
    )


def same_items(courier: tuple[_Line, ...], lines: tuple[_Line, ...]) -> bool:
    """Whether the courier's order lines and the fulfilment hold the same items.

    The courier knows a line by SKU or variant id. A deleted variant has
    neither in Shopify, so those lines are compared by quantity with whatever
    the courier lists that nothing else explains."""
    theirs: Counter[str] = Counter()
    for line in courier:
        theirs[line.sku] += line.quantity
    ours: Counter[str] = Counter()
    deleted = 0
    for line in lines:
        if line.sku.startswith(DELETED):
            deleted += line.quantity
            continue
        key = line.sku if line.sku in theirs else (line.variant_id or line.sku)
        ours[key] += line.quantity
    return not ours - theirs and sum((theirs - ours).values()) == deleted


def shopify_contents(
    order: CommerceOrderSnapshot, snap: CourierShipmentSnapshot | None, awb: str | None
) -> _Contents:
    """The items of the fulfilment that lists this AWB."""
    live = [f for f in order.fulfillments if f.get("status") != "CANCELLED"]
    mine = [f for f in live if awb and awb in f.get("tracking", [])]
    courier = tuple(
        _Line(line["sku"].strip(), line["quantity"]) for line in snap.lines
    ) if snap and snap.shipments_in_order == 1 else ()

    def fail(code: str) -> _Contents:
        return _Contents(code, order_found=True, awb_confirmed=bool(mine), known=courier)

    if not mine:
        return fail("awb_not_in_shopify")
    if any(len(set(f["tracking"])) > 1 for f in mine):
        return fail("shared_fulfilment")
    items = {line["line_id"]: line for line in order.lines}
    shipped = [
        (items[part["line_id"]], part["quantity"])
        for f in mine
        for part in f.get("lines", [])
        if part["line_id"] in items and part["quantity"] > 0
    ]
    lines = tuple(_Line(_sku_of(i), n, i["variant_id"]) for i, n in shipped)
    if not lines:
        return fail("no_order_items")
    if courier and len(live) == 1 and not same_items(courier, lines):
        return fail("contents_mismatch")
    return _Contents(
        lines=lines, source="Shopify fulfilment", order_found=True, awb_confirmed=True
    )


class DeliveredProducts:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.sources = CourierSources(session)
        self.scans = DeliveryReport(session)

    # ------------------------------------------------------------- parcels
    async def _date_parcels(
        self, parcels: dict[uuid.UUID, Parcel]
    ) -> tuple[dict[uuid.UUID, Scan], dict[uuid.UUID, tuple[str, Scan]], set[uuid.UUID]]:
        """(parcel -> delivery, parcel -> (RTO state, its date), cancelled)."""
        ids = [p.shipment_id for p in parcels.values() if p.shipment_id]
        bare = [p.shipment_id for p in parcels.values() if p.shipment_id and not p.snapshot]
        for sid, snapshot in (await self.sources.snapshots_for_shipments(bare)).items():
            parcels[sid].snapshot = snapshot
        status: dict[uuid.UUID, ShipmentStatus] = {}
        for chunk in chunks(ids):
            rows = await self.session.execute(
                select(Shipment.id, Shipment.order_id, Shipment.current_status).where(
                    Shipment.id.in_(chunk)
                )
            )
            for sid, order_id, current in rows.all():
                parcels[sid].order_id = order_id
                status[sid] = current
        first = self.scans._first_scans  # noqa: SLF001
        delivered = await first(ShipmentStatus.DELIVERED, ids)
        returned = await first(ShipmentStatus.RTO_DELIVERED, ids)
        initiated = await first(ShipmentStatus.RTO_INITIATED, ids)
        found: dict[uuid.UUID, Scan] = {}
        rto: dict[uuid.UUID, tuple[str, Scan]] = {}
        cancelled: set[uuid.UUID] = set()
        for key, p in parcels.items():
            snap = p.snapshot
            category = status_category(snap) if snap else None
            if category == "cancelled" or status.get(key) == ShipmentStatus.CANCELLED:
                cancelled.add(key)
            scan = courier_scan(
                delivered.get(p.shipment_id),
                snap.tracking_delivered_at if snap else None,
                snap.delivered_at if snap else None,
            )
            # The courier's CURRENT status decides what a parcel is.
            text = snap.order_status.upper().replace("_", " ") if snap else None
            is_delivered = (
                text == "DELIVERED"
                if snap
                else key not in returned and status.get(key) not in _NOT_DELIVERED
            )
            if scan and is_delivered:
                found[key] = scan
            back = courier_scan(
                returned.get(p.shipment_id),
                snap.tracking_rto_delivered_at if snap else None,
                snap.rto_delivered_at if snap else None,
            )
            started = courier_scan(
                initiated.get(p.shipment_id), None, snap.rto_initiated_at if snap else None
            )
            if text == "RTO DELIVERED" or (not snap and p.shipment_id in returned):
                if back:
                    rto[key] = ("delivered", back)
            elif text == "RTO INITIATED" or (not snap and p.shipment_id in initiated):
                if started:
                    rto[key] = ("initiated", started)
            elif started and text and text.startswith(("RTO", "REACHED BACK AT")):
                rto[key] = ("in_transit", started)
        return found, rto, cancelled

    async def _siblings(
        self, parcels: dict[uuid.UUID, Parcel], order_ids: set[uuid.UUID]
    ) -> dict[uuid.UUID, Parcel]:
        """Every other AWB of these OMS orders (any date)."""
        more: dict[uuid.UUID, Parcel] = {}
        numbers: set[str] = set()
        for chunk in chunks(order_ids):
            rows = await self.session.execute(
                select(Shipment.id, Shipment.order_id).where(Shipment.order_id.in_(chunk))
            )
            for sid, order_id in rows.all():
                if sid not in parcels:
                    more[sid] = Parcel(sid, sid, order_id)
        for p in parcels.values():
            if p.order_id in order_ids and p.snapshot and p.snapshot.channel_order_id:
                numbers.add(p.snapshot.channel_order_id)
        rows_: list[CourierShipmentSnapshot] = []
        for chunk in chunks(numbers):
            rows_.extend(
                (
                    await self.session.execute(
                        select(CourierShipmentSnapshot).where(
                            CourierShipmentSnapshot.channel_order_id.in_(chunk),
                            CourierShipmentSnapshot.is_return.is_(False),
                        )
                    )
                ).scalars()
            )
        for p in await self.sources.match(rows_):
            if p.key not in parcels and p.order_id in order_ids:
                more.setdefault(p.key, p)
        return more

    # ------------------------------------------------------------ contents
    async def _contents(
        self,
        parcels: dict[uuid.UUID, Parcel],
        done: dict[uuid.UUID, Scan],
        cancelled: set[uuid.UUID],
        wanted: Iterable[uuid.UUID],
        numbers: dict[uuid.UUID, str],
        refs: dict[uuid.UUID, tuple[str | None, str | None]],
    ) -> dict[uuid.UUID, _Contents]:
        wanted = list(wanted)
        order_ids = {parcels[k].order_id for k in wanted if parcels[k].order_id}
        of_order: dict[uuid.UUID, list[uuid.UUID]] = defaultdict(list)
        for key, p in parcels.items():
            if p.order_id in order_ids:
                of_order[p.order_id].append(key)
        shipment_ids = {parcels[k].shipment_id for k in wanted if parcels[k].shipment_id} | {
            parcels[k].shipment_id for keys in of_order.values() for k in keys
            if parcels[k].shipment_id
        }
        deducted: dict[uuid.UUID, list[ImsShipmentMovement]] = defaultdict(list)
        confirmed: set[uuid.UUID] = set()
        allocation: dict[uuid.UUID, list[ImsShipmentAllocationLine]] = defaultdict(list)
        for chunk in chunks(shipment_ids):
            moves = await self.session.execute(
                select(ImsShipmentMovement).where(
                    ImsShipmentMovement.shipment_id.in_(chunk),
                    ImsShipmentMovement.movement_kind == KIND_DEDUCTION,
                )
            )
            for movement in moves.scalars():
                if movement.warehouse_id == self.warehouse_id:
                    deducted[movement.shipment_id].append(movement)
            confirmed.update(
                (
                    await self.session.execute(
                        select(ImsShipmentStock.shipment_id).where(
                            ImsShipmentStock.shipment_id.in_(chunk),
                            ImsShipmentStock.contents_confirmed_at.is_not(None),
                        )
                    )
                ).scalars()
            )
            lines = await self.session.execute(
                select(ImsShipmentAllocationLine).where(
                    ImsShipmentAllocationLine.shipment_id.in_(chunk)
                )
            )
            for line in lines.scalars():
                allocation[line.shipment_id].append(line)
        shop: dict[str, CommerceOrderSnapshot] = {}
        for chunk in chunks({numbers[k] for k in wanted if numbers.get(k)}):
            rows = await self.session.execute(
                select(CommerceOrderSnapshot).where(CommerceOrderSnapshot.order_number.in_(chunk))
            )
            shop.update({o.order_number: o for o in rows.scalars()})
        items: dict[uuid.UUID, list[_Line]] = defaultdict(list)
        for chunk in chunks(order_ids):
            rows = await self.session.execute(
                select(OrderItem.order_id, OrderItem.sku, OrderItem.quantity)
                .where(OrderItem.order_id.in_(chunk))
                .order_by(OrderItem.sku, OrderItem.id)
            )
            for order_id, sku, quantity in rows.all():
                items[order_id].append(_Line((sku or "").strip(), quantity))

        def per_awb(key: uuid.UUID) -> bool:
            return key in deducted or (key in confirmed and bool(allocation.get(key)))

        out: dict[uuid.UUID, _Contents] = {}
        for key in wanted:
            p = parcels[key]
            snap = p.snapshot
            order = shop.get(numbers.get(key, ""))
            found = bool(order or p.order_id)
            # A parcel known only to the OMS has no courier snapshot.
            awb = (snap.awb if snap else None) or refs.get(key, (None, None))[1]
            confirmed_awb = bool(
                order and awb and any(awb in f.get("tracking", []) for f in order.fulfillments)
            )
            if key in deducted:
                out[key] = _Contents(
                    movements=tuple(deducted[key]), source="Warehouse 402 deduction",
                    order_found=found, awb_confirmed=confirmed_awb,
                )
                continue
            if per_awb(key):
                out[key] = _Contents(
                    lines=tuple(_Line(a.sku, a.quantity) for a in allocation[key]),
                    source="Staff-confirmed contents", order_found=found,
                    awb_confirmed=confirmed_awb,
                )
                continue
            if order is not None:
                out[key] = shopify_contents(order, snap, awb)
                continue
            single = snap is None or snap.shipments_in_order == 1
            courier = tuple(
                _Line(line["sku"].strip(), line["quantity"]) for line in snap.lines
            ) if snap and single else ()
            if p.order_id is None:
                out[key] = _Contents("unmatched_order", known=courier)
                continue
            live = [k for k in of_order[p.order_id] if k not in cancelled]
            declared = snap.shipments_in_order if snap else 1
            if len(live) > 1 or declared > 1:
                complete = (
                    key in done
                    and len(live) >= declared
                    and not any(per_awb(k) for k in live)
                    and all(k in done for k in live)
                )
                if not complete:
                    out[key] = _Contents("split_order", order_found=True)
                    continue
                if key != max(live, key=lambda k: (done[k].at, str(k))):
                    # The order's items are counted once, with its last AWB.
                    out[key] = _Contents(
                        source="Counted with the order's last AWB", order_found=True
                    )
                    continue
            order_lines = tuple(items.get(p.order_id, []))
            if not order_lines:
                out[key] = _Contents("no_order_items", order_found=True, known=courier)
                continue
            if courier and len(live) <= 1:
                theirs: Counter[str] = Counter()
                for line in courier:
                    theirs[line.sku] += line.quantity
                ours: Counter[str] = Counter()
                for line in order_lines:
                    ours[line.sku] += line.quantity
                if theirs != ours:
                    out[key] = _Contents("contents_mismatch", order_found=True, known=courier)
                    continue
            out[key] = _Contents(lines=order_lines, source="OMS order", order_found=True)
        return out

    # ---------------------------------------------------------------- main
    async def _receipts(self, start: datetime, end: datetime) -> list[_Received]:
        """Staff receipts confirmed in the range, both kinds, oldest first."""
        with_deduction = await self.session.execute(
            select(ImsShipmentReturnLine, ImsShipmentMovement)
            .join(
                ImsShipmentMovement,
                ImsShipmentMovement.id == ImsShipmentReturnLine.deduction_movement_id,
            )
            .where(
                ImsShipmentReturnLine.confirmed_at >= start,
                ImsShipmentReturnLine.confirmed_at < end,
                ImsShipmentMovement.warehouse_id == self.warehouse_id,
            )
        )
        found = [
            _Received(
                movement.shipment_id, movement.product_key, movement.ims_item_id,
                movement.count_unit, movement.sku_breakdown, line.sellable_quantity,
                line.damaged_quantity, line.not_received_quantity, line.confirmed_at,
                STOCK_RESTORED,
            )
            for line, movement in [
                *with_deduction.all(),
                *await automatic_return_lines(
                    self.session, warehouse_id=self.warehouse_id, start=start, end=end
                ),
            ]
        ]
        without = await self.session.execute(
            select(ImsRtoReceiptLine, ImsRtoReceipt, ImsRtoReconciliation.decision)
            .join(ImsRtoReceipt, ImsRtoReceipt.id == ImsRtoReceiptLine.receipt_id)
            .outerjoin(ImsRtoReconciliation, ImsRtoReconciliation.receipt_id == ImsRtoReceipt.id)
            .where(
                ImsRtoReceipt.confirmed_at >= start,
                ImsRtoReceipt.confirmed_at < end,
                ImsRtoReceipt.warehouse_id == self.warehouse_id,
            )
        )
        found += [
            _Received(
                receipt.shipment_id, line.product_key, line.ims_item_id, line.count_unit,
                line.sku_breakdown, line.sellable_quantity, line.damaged_quantity,
                line.missing_quantity, receipt.confirmed_at,
                STOCK_RECONCILED[decision] if decision else STOCK_UNRECONCILED,
            )
            for line, receipt, decision in without.all()
        ]
        return sorted(found, key=lambda r: (r.confirmed_at, r.product_key, str(r.shipment_id)))

    async def build(
        self,
        *,
        date_from: date | None = None,
        date_to: date | None = None,
        full: bool = False,
    ) -> dict[str, Any]:
        date_from, date_to = resolve_range(date_from, date_to)
        start, end = day_range_utc(date_from, date_to)
        warehouse = await warehouse_402(self.session)
        self.warehouse_id = warehouse.id if warehouse else uuid.UUID(int=0)
        master = await ProductMaster.load(self.session)
        inactive = await inactive_keys(self.session)
        registered = await registry(self.session)
        inactive_skus: dict[str, Counter] = defaultdict(Counter)

        parcels: dict[uuid.UUID, Parcel] = {}
        awbs: set[str] = set()
        snapshots = await self.sources.snapshots_in_window(date_from, date_to)
        # Delivered and returned rows first, so a repeated AWB keeps that row.
        snapshots.sort(
            key=lambda s: (status_category(s) in ("cancelled", "other"), s.external_shipment_id)
        )
        unique = []
        for snapshot in snapshots:
            if snapshot.awb and snapshot.awb in awbs:
                continue  # the same AWB twice is one parcel
            awbs.add(snapshot.awb or "")
            unique.append(snapshot)
        for parcel in await self.sources.match(unique):
            parcels.setdefault(parcel.key, parcel)
        for status in (
            ShipmentStatus.DELIVERED,
            ShipmentStatus.RTO_DELIVERED,
            ShipmentStatus.RTO_INITIATED,
        ):
            for sid in await self.scans._scan_candidates(status, date_from, date_to):  # noqa: SLF001
                parcels.setdefault(sid, Parcel(sid, sid))
        receipts = await self._receipts(start, end)
        for receipt in receipts:
            sid = receipt.shipment_id
            parcels.setdefault(sid, Parcel(sid, sid))
        done, rto, cancelled = await self._date_parcels(parcels)

        def inside(scan: Scan) -> bool:
            return date_from <= scan.at.date() <= date_to

        delivered = [k for k, s in done.items() if inside(s)]
        returning = {k: v for k, v in rto.items() if inside(v[1])}
        orders = {parcels[k].order_id for k in delivered if parcels[k].order_id}
        more = await self._siblings(parcels, orders)
        if more:
            parcels.update(more)
            more_done, _, more_cancelled = await self._date_parcels(more)
            done.update(more_done)
            cancelled |= more_cancelled

        # A parcel with any receipt (whenever confirmed) is not awaiting one.
        candidates = [k for k, (state, _) in returning.items() if state == "delivered"]
        received_ever: set[uuid.UUID] = set()
        for chunk in chunks(candidates):
            for column in (ImsShipmentReturnLine.shipment_id, ImsRtoReceipt.shipment_id):
                received_ever.update(
                    (await self.session.execute(select(column).where(column.in_(chunk)))).scalars()
                )
        awaiting = [k for k in candidates if k not in received_ever]
        receipt_parcels = list(dict.fromkeys(r.shipment_id for r in receipts))

        relevant = list(dict.fromkeys([*delivered, *returning, *receipt_parcels]))
        numbers: dict[uuid.UUID, str] = {}
        oms_numbers: dict[uuid.UUID, str] = {}
        for chunk in chunks({parcels[k].order_id for k in relevant if parcels[k].order_id}):
            rows = await self.session.execute(
                select(Order.id, Order.order_number).where(Order.id.in_(chunk))
            )
            oms_numbers.update(dict(rows.all()))
        for key in relevant:
            p = parcels[key]
            number = (p.snapshot.channel_order_id if p.snapshot else None) or oms_numbers.get(
                p.order_id
            )
            if number:
                numbers[key] = plain_number(number)
        refs = await self.scans._references(parcels, relevant)  # noqa: SLF001
        contents = await self._contents(parcels, done, cancelled, relevant, numbers, refs)

        rules, rule_items = await self.sources.rules(
            set(master.of_sku)
            | {line.sku for c in contents.values() for line in c.lines}
        )
        units: dict[str, str] = {}
        # A receipt's product is listed even if its SKU rule was since revoked.
        for chunk in chunks({r.ims_item_id for r in receipts} - set(rule_items)):
            rows = await self.session.execute(select(ImsItem).where(ImsItem.id.in_(chunk)))
            rule_items.update({i.id: i for i in rows.scalars()})

        def extra_product(key: str, item_id: uuid.UUID | None = None) -> None:
            item = rule_items.get(item_id) if item_id else None
            if key not in master.products and item is not None:
                master.products[key] = _Product(
                    item.category or ims_catalog.UNCATEGORISED, display_name(item), (999, 999, "")
                )

        sku_meta: dict[tuple[str, str, str], dict[str, Any]] = {}  # receipts

        def add(key: uuid.UUID, bags: dict[str, _Bag]) -> dict[str, Any]:
            """Add one parcel's contents to `bags`; says what could not be mapped."""
            c = contents[key]
            unknown: list[_Line] = []
            waiting: list[_Line] = []
            for movement in c.movements:
                unit = movement.count_unit.casefold()
                units.setdefault(unit, movement.count_unit)
                extra_product(movement.product_key, movement.ims_item_id)
                bag = bags[movement.product_key]
                for part in movement.sku_breakdown:
                    bag.units[unit] += int(part["units"])
                    sold = int(part["sold_quantity"])
                    per_pack = int(part.get("units_per_sale") or int(part["units"]) // sold)
                    bag.converted[(part["sku"], unit, per_pack, BY_DEDUCTION)] += sold
            for line in c.lines:
                if line.sku and line.sku.casefold() in inactive:
                    # Deactivated in SKU Management: out of the active totals, but
                    # listed so the packs are not lost.
                    inactive_skus[line.sku].update(packs=line.quantity)
                    continue
                found = rules.get(line.sku)
                if found:
                    for rule in found:
                        item = rule_items[rule.ims_item_id]
                        product = group_key(item)
                        extra_product(product, item.id)
                        unit = rule.count_unit.casefold()
                        units.setdefault(unit, rule.count_unit)
                        bags[product].units[unit] += line.quantity * rule.units_per_sale
                        bags[product].converted[
                            (line.sku, unit, rule.units_per_sale, BY_RULE)
                        ] += line.quantity
                    continue
                product = master.of(line.sku, line.variant_id)
                if product is None:
                    unknown.append(line)
                    continue
                if line.sku in LABEL_UNITS:
                    name, per_pack = LABEL_UNITS[line.sku]
                    unit = name.casefold()
                    units.setdefault(unit, name)
                    bags[product].units[unit] += line.quantity * per_pack
                    bags[product].converted[
                        (line.sku, unit, per_pack, BY_LABEL)
                    ] += line.quantity
                    continue
                bags[product].packs[line.sku] += line.quantity
                waiting.append(line)
            return {"unknown": unknown, "waiting": waiting}

        # ------------------------------------------------------- delivered
        delivered_bags: dict[str, _Bag] = defaultdict(_Bag)
        stats: Counter = Counter()
        reasons: dict[str, Counter] = defaultdict(Counter)
        unknown_skus: dict[str, Counter] = defaultdict(Counter)
        unverified: set[str] = set()
        delivered_orders: list[dict[str, Any]] = []
        names = self._names(parcels, relevant)

        def describe(lines: Iterable[_Line], movements: Iterable[Any] = ()) -> str:
            parts = [
                f"{b['sku']} × {b['sold_quantity']}"
                for m in movements
                for b in m.sku_breakdown
            ]
            parts += [f"{line.sku or '(no SKU)'} × {line.quantity}" for line in lines]
            return "; ".join(dict.fromkeys(parts))

        def exception(key: uuid.UUID, into: dict[str, Counter], into_skus: set[str]) -> None:
            c = contents[key]
            into[c.code].update(parcels=1, packs=sum(line.quantity for line in c.known))
            for line in c.known:
                product = master.of(line.sku, line.variant_id)
                if product:
                    into_skus.add(product)

        for key in sorted(delivered, key=lambda k: (done[k].at, str(k))):
            c = contents[key]
            stats["delivered"] += 1
            stats["matched_to_order"] += c.order_found
            stats["awb_confirmed_in_shopify"] += c.awb_confirmed
            stats["dated_by_order_list"] += done[key].source == "order_list"
            note = ""
            if c.code:
                stats["exceptions"] += 1
                exception(key, reasons, unverified)
                note = REASONS.get(c.code, c.code)
            else:
                stats["verified"] += 1
                result = add(key, delivered_bags)
                stats["matched_to_products"] += not result["unknown"]
                stats["awaiting_unit_approval"] += bool(result["waiting"])
                stats["with_unknown_sku"] += bool(result["unknown"])
                for line in result["unknown"]:
                    unknown_skus[line.sku].update(packs=line.quantity, parcels=1)
                if result["unknown"]:
                    note = "Some SKUs are not in the IMS product master"
            order_number, awb = refs.get(key, (None, None))
            delivered_orders.append(
                {
                    "order_number": order_number,
                    "awb": awb,
                    "date": done[key].at.date().isoformat(),
                    "verified": c.code is None,
                    "items": describe(c.lines or c.known, c.movements),
                    "source": c.source,
                    "note": note,
                }
            )

        # ------------------------------------------------------------- RTO
        sellable: dict[str, Counter] = defaultdict(Counter)
        damaged: dict[str, Counter] = defaultdict(Counter)
        missing: dict[str, Counter] = defaultdict(Counter)
        awaiting_bags: dict[str, _Bag] = defaultdict(_Bag)
        unreconciled: dict[str, Counter] = defaultdict(Counter)
        received_of: dict[uuid.UUID, Counter] = defaultdict(Counter)
        stock_of: dict[uuid.UUID, str] = {}
        unsplit = 0
        for got in receipts:
            unit = got.count_unit.casefold()
            units.setdefault(unit, got.count_unit)
            extra_product(got.product_key, got.ims_item_id)
            sellable[got.product_key][unit] += got.sellable
            damaged[got.product_key][unit] += got.damaged
            missing[got.product_key][unit] += got.missing
            unreconciled[got.product_key][unit] += got.unreconciled
            received_of[got.shipment_id].update(
                sellable=got.sellable, damaged=got.damaged, missing=got.missing
            )
            stock_of[got.shipment_id] = got.stock
            parts = attribute_return(got.sku_breakdown, got.sellable, got.damaged, got.missing)
            for skus, good, bad, gone in parts:
                name = " + ".join(skus)
                meta = sku_meta.setdefault((got.product_key, name, unit), {})
                meta["sellable"] = meta.get("sellable", 0) + good
                meta["damaged"] = meta.get("damaged", 0) + bad
                meta["missing"] = meta.get("missing", 0) + gone
                if got.stock == STOCK_UNRECONCILED:
                    meta["unreconciled"] = meta.get("unreconciled", 0) + good + bad + gone
                unsplit += len(skus) > 1

        rto_reasons: dict[str, Counter] = defaultdict(Counter)
        rto_unverified: set[str] = set()
        rto_stats: Counter = Counter()
        for state, _ in returning.values():
            rto_stats[state] += 1
        for key in sorted(awaiting, key=lambda k: (returning[k][1].at, str(k))):
            c = contents[key]
            if c.code:
                rto_stats["awaiting_unverified"] += 1
                exception(key, rto_reasons, rto_unverified)
                continue
            result = add(key, awaiting_bags)
            for line in result["unknown"]:
                unknown_skus[line.sku].update(rto_packs=line.quantity)

        rto_orders: list[dict[str, Any]] = []
        for key in dict.fromkeys([*receipt_parcels, *returning]):
            c = contents[key]
            state, scan = returning.get(key, (None, rto.get(key, (None, None))[1]))
            if key in received_of:
                state = "received"
            elif state == "delivered" and key in received_ever:
                continue  # received outside this range
            order_number, awb = refs.get(key, (None, None))
            got = received_of.get(key)
            rto_orders.append(
                {
                    "order_number": order_number,
                    "awb": awb,
                    "status": RTO_STATUSES[state],
                    "date": scan.at.date().isoformat() if scan else None,
                    "items": describe(c.lines or c.known, c.movements),
                    "sellable": got["sellable"] if got else None,
                    "damaged": got["damaged"] if got else None,
                    "missing": got["missing"] if got else None,
                    "stock": stock_of.get(key),
                    "note": REASONS.get(c.code, "") if c.code else "",
                }
            )
        rto_stats["awaiting_receipt"] = len(awaiting)
        rto_stats["received"] = len(receipt_parcels)
        rto_stats["received_unreconciled"] = sum(
            stock_of[k] == STOCK_UNRECONCILED for k in receipt_parcels
        )
        rto_stats["parcels"] = len(rto_orders)
        rto_stats["matched_to_order"] = sum(
            contents[k].order_found for k in dict.fromkeys([*receipt_parcels, *returning])
        )
        rto_stats["awb_confirmed_in_shopify"] = sum(
            contents[k].awb_confirmed for k in dict.fromkeys([*receipt_parcels, *returning])
        )

        # ------------------------------------------------------ categories
        approved_units: dict[str, str] = {
            master.of_sku[sku]: unit for sku, (unit, _) in LABEL_UNITS.items()
        }
        for found in rules.values():
            for rule in found:
                item = rule_items[rule.ims_item_id]
                approved_units[group_key(item)] = rule.count_unit
        active = (
            set(delivered_bags) | set(awaiting_bags) | set(sellable) | unverified | rto_unverified
        )

        def packs(bag: Counter, product: str) -> list[dict[str, Any]]:
            return [
                {
                    "sku": sku,
                    "label": master.packaging.get(sku)
                    or master.variant_names.get(sku)
                    or names.get(sku),
                    "quantity": n,
                }
                for sku, n in sorted(bag.items(), key=lambda x: (-x[1], x[0]))
                if n
            ]

        def converted(bag: Counter) -> list[dict[str, Any]]:
            return [
                {
                    "sku": sku,
                    "label": master.packaging.get(sku)
                    or master.variant_names.get(sku)
                    or names.get(sku),
                    "quantity": n,
                    "per_pack": per_pack,
                    "unit": units[unit],
                    "units": n * per_pack,
                    "basis": basis,
                }
                for (sku, unit, per_pack, basis), n in sorted(
                    bag.items(), key=lambda x: (master.packaging.get(x[0][0], ""), x[0])
                )
                if n
            ]

        delivered_categories: dict[str, list] = {}
        rto_categories: dict[str, list] = {}
        for key, product in sorted(master.products.items(), key=lambda x: x[1].order):
            if not product.listed and key not in active:
                continue
            bag = delivered_bags.get(key, _Bag())
            delivered_categories.setdefault(product.category, []).append(
                {
                    "key": key,
                    "name": product.name,
                    "approved_unit": approved_units.get(key),
                    "units": [
                        {"unit": units[u], "quantity": n} for u, n in sorted(bag.units.items())
                    ],
                    "converted": converted(bag.converted),
                    "packs": packs(bag.packs, key),
                    "has_unverified": key in unverified,
                }
            )
            waiting = awaiting_bags.get(key, _Bag())
            found_units = sorted(
                set(sellable.get(key, {})) | set(damaged.get(key, {}))
                | set(missing.get(key, {})) | set(waiting.units)
            )
            rto_categories.setdefault(product.category, []).append(
                {
                    "key": key,
                    "name": product.name,
                    "approved_unit": approved_units.get(key),
                    "units": [
                        {
                            "unit": units[u],
                            "sellable": sellable.get(key, {}).get(u, 0),
                            "damaged": damaged.get(key, {}).get(u, 0),
                            "missing": missing.get(key, {}).get(u, 0),
                            "awaiting": waiting.units.get(u, 0),
                            # Part of sellable + damaged + missing.
                            "unreconciled": unreconciled.get(key, {}).get(u, 0),
                        }
                        for u in found_units
                    ],
                    "awaiting_converted": converted(waiting.converted),
                    "awaiting_packs": packs(waiting.packs, key),
                    "has_unverified": key in rto_unverified,
                }
            )

        delivered_units: Counter = Counter()
        for bag in delivered_bags.values():
            delivered_units.update(bag.units)
        rto_units: dict[str, Counter] = defaultdict(Counter)
        for field_, source in (
            ("sellable", sellable), ("damaged", damaged), ("missing", missing),
            ("awaiting", {k: b.units for k, b in awaiting_bags.items()}),
            ("unreconciled", unreconciled),
        ):
            for found in source.values():
                for unit, n in found.items():
                    rto_units[unit][field_] += n

        def reason_list(found: dict[str, Counter]) -> list[dict[str, Any]]:
            return [
                {
                    "code": code,
                    "reason": REASONS.get(code, code),
                    "parcels": values["parcels"],
                    "packs": values["packs"],
                }
                for code, values in sorted(found.items(), key=lambda x: (-x[1]["parcels"], x[0]))
            ]

        def skus_of(categories: dict[str, list], packs_field: str) -> list[dict[str, Any]]:
            return [
                {"category": category, "product": p["name"], **s}
                for category, products in categories.items()
                for p in products
                for s in p[packs_field]
            ]

        delivered_missing = skus_of(delivered_categories, "packs")
        rto_missing = skus_of(rto_categories, "awaiting_packs")
        unit_skus = [
            {
                "category": master.products[product].category,
                "product": master.products[product].name,
                "sku": sku,
                "unit": units[unit],
                **{
                    f: meta.get(f, 0)
                    for f in ("sellable", "damaged", "missing", "unreconciled")
                },
            }
            for (product, sku, unit), meta in sorted(sku_meta.items())
            if product in master.products
        ]
        preview = (lambda rows: rows) if full else (lambda rows: rows[:EXCEPTION_PREVIEW])
        outside = await self._outside_courier(date_from, date_to)
        return {
            "filters": {"date_from": date_from.isoformat(), "date_to": date_to.isoformat()},
            "generated_at": f"{ist_wall(datetime.now(UTC)):%Y-%m-%dT%H:%M:%S}+05:30",
            "refresh": await self._refresh(),
            "coverage": await self.sources.coverage(date_from, date_to),
            "unknown_skus": [
                {
                    "sku": sku or "(no SKU)",
                    "name": names.get(sku),
                    "quantity": v["packs"],
                    "rto_quantity": v["rto_packs"],
                    "registered": (sku or "").casefold() in registered,
                }
                for sku, v in sorted(
                    unknown_skus.items(), key=lambda x: (-x[1]["packs"], x[0])
                )
            ],
            "inactive_skus": [
                {"sku": sku, "packs": v["packs"]}
                for sku, v in sorted(inactive_skus.items(), key=lambda x: (-x[1]["packs"], x[0]))
            ],
            "delivered": {
                "units": [
                    {"unit": units[u], "quantity": n} for u, n in sorted(delivered_units.items())
                ],
                "packs_awaiting_unit": sum(s["quantity"] for s in delivered_missing),
                "skus_missing_conversion": len({s["sku"] for s in delivered_missing}),
                "categories": [
                    {"category": c, "products": p} for c, p in delivered_categories.items()
                ],
                "shipments": {
                    name: stats[name]
                    for name in (
                        "delivered", "matched_to_order", "awb_confirmed_in_shopify", "verified",
                        "matched_to_products", "awaiting_unit_approval", "with_unknown_sku",
                        "exceptions", "dated_by_order_list",
                    )
                },
                "exception_reasons": reason_list(reasons),
                "outside_courier": outside,
                "converted_skus": skus_of(delivered_categories, "converted"),
                "skus": delivered_missing,
                "orders": preview(delivered_orders),
                "orders_total": len(delivered_orders),
            },
            "rto": {
                "units": [
                    {
                        "unit": units[u],
                        "received": v["sellable"] + v["damaged"],
                        **{
                            f: v[f]
                            for f in (
                                "sellable", "damaged", "missing", "awaiting", "unreconciled"
                            )
                        },
                    }
                    for u, v in sorted(rto_units.items())
                ],
                "awaiting_packs": sum(s["quantity"] for s in rto_missing),
                "categories": [
                    {"category": c, "products": p} for c, p in rto_categories.items()
                ],
                "shipments": {
                    name: rto_stats[name]
                    for name in (
                        "parcels", "initiated", "in_transit", "delivered", "awaiting_receipt",
                        "awaiting_unverified", "received", "received_unreconciled",
                        "matched_to_order", "awb_confirmed_in_shopify",
                    )
                },
                "receipt_lines": len(receipts),
                "unsplit_returns": unsplit,
                "exception_reasons": reason_list(rto_reasons),
                "converted_skus": skus_of(rto_categories, "awaiting_converted"),
                "skus": rto_missing,
                "received_skus": unit_skus,
                "orders": preview(rto_orders),
                "orders_total": len(rto_orders),
            },
        }

    async def _outside_courier(self, date_from: date, date_to: date) -> dict[str, int]:
        """Orders the courier lists as "Self Fulfilled" (shipped elsewhere):
        how many Shopify shows delivered in the range. They have no courier
        tracking here, so they are never counted as delivered."""
        s = CourierShipmentSnapshot
        found = await self.session.execute(
            select(s.channel_order_id).where(
                s.order_status == SELF_FULFILLED, s.channel_order_id.is_not(None)
            )
        )
        numbers = {plain_number(n) for n in found.scalars()}
        delivered = checked = 0
        for chunk in chunks(numbers):
            rows = await self.session.execute(
                select(CommerceOrderSnapshot.fulfillments).where(
                    CommerceOrderSnapshot.order_number.in_(chunk)
                )
            )
            for fulfillments in rows.scalars():
                checked += 1
                days = [
                    to_ist(datetime.fromisoformat(f["delivered_at"].replace("Z", "+00:00"))).date()
                    for f in fulfillments
                    if f.get("status") != "CANCELLED"
                    and f.get("display_status") == "DELIVERED"
                    and f.get("delivered_at")
                ]
                delivered += bool(days) and date_from <= min(days) <= date_to
        return {"delivered_per_shopify": delivered, "not_checked": len(numbers) - checked}

    @staticmethod
    def _names(parcels: dict[uuid.UUID, Parcel], keys: Iterable[uuid.UUID]) -> dict[str, str]:
        names: dict[str, str] = {}
        for key in keys:
            snap = parcels[key].snapshot
            for line in snap.lines if snap else []:
                names.setdefault(line["sku"].strip(), line["name"])
        return names

    async def _refresh(self) -> dict[str, Any]:
        """When each source was last fetched successfully."""

        async def last(provider: str) -> str | None:
            value = await self.session.scalar(
                select(func.max(CourierFetchRun.finished_at)).where(
                    CourierFetchRun.provider == provider, CourierFetchRun.complete.is_(True)
                )
            )
            return _iso(value)

        tracking = await self.session.scalar(
            select(func.max(CourierShipmentSnapshot.tracking_checked_at))
        )
        shop_orders = await self.session.scalar(
            select(func.count()).select_from(CommerceOrderSnapshot)
        )
        return {
            "shiprocket_orders": await last("shiprocket"),
            "shiprocket_tracking": _iso(tracking),
            "shopify_orders": await last(RUN_ORDERS),
            "shopify_products": await last(RUN_PRODUCTS),
            "shopify_orders_stored": shop_orders,
        }


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return to_ist(value).replace(tzinfo=None).isoformat(timespec="seconds") + "+05:30"


# --------------------------------------------------------------------- Excel
_HEAD_FILL = PatternFill("solid", fgColor="1F3A5F")
_TOTAL_FILL = PatternFill("solid", fgColor="E8EEF6")


def _table(ws, header: list[str], rows: list[list[Any]], widths: list[int] | None = None,
           totals: set[int] | None = None) -> None:
    head = ws.max_row + 1
    for column, label in enumerate(header, start=1):
        cell = ws.cell(head, column, label)
        cell.font, cell.fill = Font(bold=True, color="FFFFFF"), _HEAD_FILL
    for offset, row in enumerate(rows, start=1):
        for column, value in enumerate(row, start=1):
            cell = ws.cell(head + offset, column)
            _write(cell, value)
            if totals and offset - 1 in totals:
                cell.font, cell.fill = Font(bold=True), _TOTAL_FILL
    if widths:
        for column, width in enumerate(widths, start=1):
            ws.column_dimensions[get_column_letter(column)].width = width
        ws.freeze_panes = f"C{head + 1}"


def _sheet(wb: Workbook, name: str, report: dict[str, Any], *notes: str):
    ws = wb.create_sheet(name)
    lo, hi = (date.fromisoformat(report["filters"][k]) for k in ("date_from", "date_to"))
    generated = datetime.fromisoformat(report["generated_at"])
    for text in (
        name,
        f"Date range: {lo:%d-%m-%Y} to {hi:%d-%m-%Y} (IST)",
        f"Generated: {generated:%d-%m-%Y %H:%M} IST",
        *notes,
    ):
        ws.append([text])
    ws["A1"].font = Font(bold=True, size=15, color="1F3A5F")
    ws.append([])
    return ws


def _period(report: dict[str, Any]) -> str:
    lo, hi = (date.fromisoformat(report["filters"][k]) for k in ("date_from", "date_to"))
    return f"{lo:%d-%m-%Y} to {hi:%d-%m-%Y}"


def _packs_text(packs: list[dict[str, Any]]) -> str:
    out = []
    for p in packs:
        label = f" ({p['label']})" if p["label"] else ""
        out.append(f"{p['sku']}{label}: {p['quantity']}")
    return "; ".join(out)


def _converted_text(skus: list[dict[str, Any]]) -> str:
    return "; ".join(
        f"{s['sku']}: {s['quantity']} packs × {s['per_pack']} = {s['units']} {s['unit']}"
        for s in skus
    )


def to_xlsx(report: dict[str, Any]) -> bytes:
    """Delivered Products workbook."""
    d, period = report["delivered"], _period(report)
    s = d["shipments"]
    wb = Workbook()
    wb.remove(wb.active)
    ws = _sheet(
        wb, "Delivered Products", report,
        f"Contents verified for {s['verified']} of {s['delivered']} delivered parcels; "
        f"{s['exceptions']} are data exceptions and are not in these quantities.",
        "Units are per approved counting unit (the SKU conversion, else the Categories packaging "
        "label) and never added across units.",
        "SKU packs without a conversion are the order's own quantities, not product units.",
    )
    rows: list[list[Any]] = []
    totals: set[int] = set()
    for category in d["categories"]:
        for p in category["products"]:
            note = "Has unverified deliveries" if p["has_unverified"] else ""
            for u in p["units"] or [{"unit": p["approved_unit"], "quantity": 0}]:
                rows.append(
                    [
                        category["category"], p["name"], u["quantity"],
                        u["unit"] or "Not approved", _converted_text(p["converted"]),
                        _packs_text(p["packs"]), period, note,
                    ]
                )
    for u in d["units"]:
        totals.add(len(rows))
        rows.append(
            ["All categories", "Overall total", u["quantity"], u["unit"], "", "", period, ""]
        )
    _table(
        ws,
        ["Category", "Product", "Delivered quantity (units)", "Approved counting unit",
         "SKU breakdown", "SKU packs without approved unit", "Date range", "Note"],
        rows, [26, 40, 24, 24, 70, 60, 26, 30], totals,
    )
    ws = _sheet(wb, "SKU Breakdown", report, "Delivered packs per SKU and the units they make.")
    _table(
        ws, ["Category", "Product", "SKU", "Pack / name", "Delivered packs", "Units per pack",
             "Approved counting unit", "Delivered units", "Conversion from", "Date range"],
        [[r["category"], r["product"], r["sku"], r["label"], r["quantity"], r["per_pack"],
          r["unit"], r["units"], r["basis"], period] for r in d["converted_skus"]]
        + [[r["category"], r["product"], r["sku"], r["label"], r["quantity"], None,
            "Not approved", None, "No conversion", period] for r in d["skus"]],
        [26, 40, 24, 50, 18, 16, 24, 16, 30, 26],
    )
    ws = _sheet(wb, "Delivered Orders", report, "Delivered parcels only.")
    _table(
        ws, ["Delivered date (IST)", "Order ID", "AWB", "Items (SKU × quantity)",
             "Contents from", "Verified", "Note"],
        [[o["date"], o["order_number"], o["awb"], o["items"], o["source"],
          "Yes" if o["verified"] else "No", o["note"]] for o in d["orders"]],
        [20, 18, 22, 60, 30, 10, 60],
    )
    reasons = list(d["exception_reasons"])
    outside = d["outside_courier"]["delivered_per_shopify"]
    if outside:
        reasons.append({"reason": OUTSIDE_REASON, "parcels": outside, "packs": None})
    _exceptions(
        _sheet(wb, "Data Exceptions", report), report, {**d, "exception_reasons": reasons}
    )
    return _bytes(wb)


def rto_xlsx(report: dict[str, Any]) -> bytes:
    """RTO Products workbook."""
    r, period = report["rto"], _period(report)
    s = r["shipments"]
    wb = Workbook()
    wb.remove(wb.active)
    ws = _sheet(
        wb, "RTO Products", report,
        "Sellable, damaged and missing come only from staff receipts confirmed in Shipment Stock.",
        f"Parcels: RTO initiated {s['initiated']}, in transit {s['in_transit']}, courier RTO "
        f"Delivered awaiting receipt {s['awaiting_receipt']}, physically received {s['received']}.",
        "Awaiting receipt is not received stock. Units are never added across counting units.",
        f"Receipts without a stock deduction change no stock until reconciled: "
        f"{s['received_unreconciled']} parcel(s) are waiting. \"Not yet reconciled\" is part of "
        "Sellable + Damaged + Missing, not an extra quantity.",
        "Awaiting-receipt units use the SKU conversion, else the Categories packaging label.",
    )
    rows: list[list[Any]] = []
    totals: set[int] = set()
    for category in r["categories"]:
        for p in category["products"]:
            skus = _packs_text(p["awaiting_packs"])
            received = "; ".join(
                f"{x['sku']}: {x['sellable']} sellable, {x['damaged']} damaged, "
                f"{x['missing']} missing {x['unit']}"
                + (
                    f" ({x['unreconciled']} not yet reconciled)"
                    if x["unreconciled"]
                    else ""
                )
                for x in r["received_skus"]
                if (x["category"], x["product"]) == (category["category"], p["name"])
            )
            empty = {
                "unit": p["approved_unit"],
                **dict.fromkeys(
                    ("sellable", "damaged", "missing", "awaiting", "unreconciled"), 0
                ),
            }
            for u in p["units"] or [empty]:
                rows.append(
                    [
                        category["category"], p["name"], u["unit"] or "Not approved",
                        u["sellable"], u["damaged"], u["missing"], u["awaiting"],
                        _converted_text(p["awaiting_converted"]), skus, received, period,
                        u["unreconciled"],
                    ]
                )
    for u in r["units"]:
        totals.add(len(rows))
        rows.append(
            ["All categories", "Overall total", u["unit"], u["sellable"], u["damaged"],
             u["missing"], u["awaiting"], "", "", "", period, u["unreconciled"]]
        )
    _table(
        ws,
        ["Category", "Product", "Approved counting unit", "Sellable RTO", "Damaged RTO",
         "Missing", "Awaiting receipt (units)", "SKU breakdown (awaiting receipt)",
         "Awaiting receipt (SKU packs, unit not approved)", "SKU breakdown of receipts",
         "Date range", "Not yet reconciled (units)"],
        rows, [26, 40, 22, 14, 14, 10, 22, 70, 60, 50, 26, 26], totals,
    )
    ws = _sheet(wb, "SKU Breakdown", report)
    _table(
        ws, ["Category", "Product", "SKU", "Pack / name", "Unit", "Sellable", "Damaged",
             "Missing", "Awaiting receipt (packs)", "Units per pack", "Awaiting receipt (units)",
             "Conversion from", "Date range", "Not yet reconciled (units)"],
        [[x["category"], x["product"], x["sku"], None, x["unit"], x["sellable"], x["damaged"],
          x["missing"], None, None, None, "Staff receipt", period, x["unreconciled"]]
         for x in r["received_skus"]]
        + [[x["category"], x["product"], x["sku"], x["label"], x["unit"], None, None, None,
            x["quantity"], x["per_pack"], x["units"], x["basis"], period, None]
           for x in r["converted_skus"]]
        + [[x["category"], x["product"], x["sku"], x["label"], None, None, None, None,
            x["quantity"], None, None, "No conversion", period, None] for x in r["skus"]],
        [26, 40, 24, 50, 12, 12, 12, 10, 24, 16, 24, 30, 26, 26],
    )
    ws = _sheet(wb, "RTO Orders", report, "Returned parcels only.")
    _table(
        ws, ["RTO status", "Courier date (IST)", "Order ID", "AWB", "Items (SKU × quantity)",
             "Sellable", "Damaged", "Missing", "Note", "Stock"],
        [[o["status"], o["date"], o["order_number"], o["awb"], o["items"], o["sellable"],
          o["damaged"], o["missing"], o["note"], o["stock"]] for o in r["orders"]],
        [46, 18, 18, 22, 60, 10, 10, 10, 60, 44],
    )
    _exceptions(_sheet(wb, "Data Exceptions", report), report, r)
    return _bytes(wb)


def _exceptions(ws, report: dict[str, Any], section: dict[str, Any]) -> None:
    _table(
        ws, ["Reason", "Parcels", "Shiprocket packs"],
        [[x["reason"], x["parcels"], x["packs"]] for x in section["exception_reasons"]],
    )
    ws.append([])
    ws.append(["SKUs not in the IMS product master (kits, bundles or unknown)"])
    _table(
        ws, ["SKU", "Courier name", "Delivered quantity", "Awaiting-receipt quantity"],
        [[x["sku"], x["name"], x["quantity"], x["rto_quantity"]] for x in report["unknown_skus"]],
    )
    for column, width in enumerate((60, 50, 22, 26), start=1):
        ws.column_dimensions[get_column_letter(column)].width = width


def _bytes(wb: Workbook) -> bytes:
    buffer = BytesIO()
    wb.save(buffer)
    return buffer.getvalue()
