"""OMS-authoritative stock tracking, in BOXES.

Inventory is owned and controlled entirely by the OMS. The only external
signal that ever moves `ProductVariant.available_quantity` (boxes) is
Shiprocket shipment/RTO status, via `apply_dispatch`/`apply_rto_restock`
below (called from `app.integrations.shiprocket.sync.apply_tracking_event`
and `app.services.rto_service.RTOService.update_rto`). Shopify's own
`inventory_quantity` is a passive reference field only -- it is NEVER
read by any calculation in this module, never seeds/initializes OMS
stock (a newly-created `ProductVariant` starts at its column default, 0
boxes -- see `ProductService.upsert_synced_product`), and this module
never writes back to Shopify. From creation on, `available_quantity` is
only ever moved from here: down on dispatch, up on RTO restock, or by a
staff manual adjustment. Every move writes exactly one `InventoryMovement`
row -- the ledger is the audit trail and, for the two automatic movement
types, also the idempotency guard (see `apply_dispatch`/`apply_rto_restock`).

`OrderItem.quantity` is in UNITS of a specific variant/SKU (Shopify's own
per-line-item quantity, e.g. "1" for one 120-Pack bundle purchased), not
already in packets. Each variant configures two independent, per-variant
values (never hardcoded constants): `pack_size` (how many boxes ONE unit
of this variant consumes on dispatch) and `packets_per_box` (how many
packets fit in one physical warehouse box -- a SEPARATE concept, used
only when a variant is genuinely sold in loose-packet quantities). A
dispatch/restock computes boxes as `ceil(quantity * pack_size /
packets_per_box)` -- a partially-consumed box still consumes one whole
box-equivalent of physical stock. `packets_per_box` defaults to 1 (never
configured for this business's real catalog), which reduces the formula
to `boxes = quantity * pack_size` -- i.e. `pack_size` directly IS the
box-count a unit consumes, driven by whatever the real approved
business rule for that pack size is (see `scripts/backfill_pack_sizes.
py`'s `_PACK_SIZE_TO_BOXES` for the currently-approved 60/120/180
mapping -- business data, not a formula, already revised once without
any code change here). Both values default to 1, so a variant with
neither configured behaves exactly as
before this mechanism existed (1 unit ordered == 1 box).

Idempotency: `OrderItem` has no per-shipment/per-RTO quantity split (it
only ever records the order line's full quantity), so a dispatch/restock
is necessarily an order-scoped event applied once per (order, variant,
movement type) -- this is the correct behaviour for this data model, not
a simplification, since there is no way to know which of an order's
items went into which of the order's shipments if it ever has more than
one (the schema does not forbid that -- see `Shipment.order_id`/
`RTO.order_id`, plain non-unique foreign keys). The `exists_for_order`
check alone is only safe against sequential re-fires (a shipment
advancing through several statuses, a pull-sync re-scan); it is NOT
sufficient against two concurrent transactions racing the same check.
`inventory_movements` therefore also carries a DB-level
`UniqueConstraint("product_variant_id", "order_id", "movement_type")`
(see `app.models.inventory.InventoryMovement`) as the actual safety net
-- `apply_dispatch`/`apply_rto_restock` wrap their write in a SAVEPOINT
(`session.begin_nested()`) and treat the resulting `IntegrityError` as
"another transaction already recorded this movement," never as a
failure. Manual adjustments/initial-stock rows always have `order_id
IS NULL`, and NULL never collides with itself in a SQL unique
constraint, so this never restricts them.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, NamedTuple

from sqlalchemy import select  # pyright: ignore[reportMissingImports]
from sqlalchemy.exc import IntegrityError  # pyright: ignore[reportMissingImports]

from app.core.config import settings
from app.core.exceptions import NotFoundError, ValidationError
from app.core.logging import get_logger
from app.models.auth import User
from app.models.enums import InventoryMovementType, OrderStatus, StockStatus
from app.models.inventory import InventoryMovement
from app.models.product import (
    CatalogVariant,
    CatalogVariantStockAdjustment,
    Product,
    ProductVariant,
)
from app.models.settings import AppSettings
from app.repositories.inventory import (
    CatalogVariantStockAdjustmentRepository,
    InventoryMovementRepository,
    InventoryProductRepository,
    InventoryStockRepository,
)
from app.repositories.order import OrderItemRepository, OrderRepository
from app.repositories.product import CatalogVariantRepository, ProductVariantRepository
from app.schemas.common import PageParams, SortParams
from app.schemas.settings import AppSettingsData
from app.services.audit_service import AuditService
from app.services.inventory_reservation_service import InventoryReservationService
from app.services.order_reservation_service import (
    LegacyOrderReservationService,
    total_reserved_boxes,
)

logger = get_logger(__name__)


class OmsVariantGroup(NamedTuple):
    """One OMS-visible variant: either a real `CatalogVariant`
    (`catalog_variant_id` set) grouping >=1 underlying Shopify
    `ProductVariant` rows, or -- for a `ProductVariant` not yet grouped --
    an implicit single-member group (`catalog_variant_id` None). Never
    holds a synthetic/fabricated stock number; callers aggregate
    `variants[*].available_quantity` themselves.
    """

    catalog_variant_id: uuid.UUID | None
    name: str
    display_order: int
    is_active: bool
    variants: list[ProductVariant]


def _ceil_div(numerator: int, denominator: int) -> int:
    """Exact integer ceiling division -- 130 packets / 60 per box = 3
    boxes (not 2.166..., and not truncated to 2).
    """
    return -(-numerator // denominator)


class InventoryService:
    def __init__(self, session: Any) -> None:
        self.session = session
        self.products = InventoryProductRepository(session)
        self.stock = InventoryStockRepository(session)
        self.variants = ProductVariantRepository(session)
        self.catalog_variants = CatalogVariantRepository(session)
        self.catalog_variant_adjustments = CatalogVariantStockAdjustmentRepository(session)
        self.movements = InventoryMovementRepository(session)
        self.order_items = OrderItemRepository(session)
        self.orders = OrderRepository(session)
        self.audit = AuditService(session)

    # --- reads ----------------------------------------------------------

    async def get_low_stock_threshold(self) -> int:
        row = (await self.session.execute(select(AppSettings).limit(1))).scalar_one_or_none()
        values = row.values if row is not None else {}
        return AppSettingsData.model_validate(values or {}).inventory.low_stock_threshold

    @staticmethod
    def compute_stock_status(available_boxes: int, threshold: int) -> StockStatus:
        if available_boxes <= 0:
            return StockStatus.OUT_OF_STOCK
        if available_boxes <= threshold:
            return StockStatus.LOW_STOCK
        return StockStatus.IN_STOCK

    async def list_products(
        self, *, page_params: PageParams, sort_params: SortParams, q: str | None = None
    ) -> tuple[list[Product], int]:
        query = self.products.search_query(q=q)
        items, total = await self.products.list(
            page_params=page_params,
            sort_params=sort_params,
            query=query,
            default_sort_column="title",
        )
        return list(items), total

    async def list_variants_for_product(
        self, product_id: uuid.UUID
    ) -> tuple[Product, list[ProductVariant]]:
        product = await self.session.get(Product, product_id)
        if product is None:
            raise NotFoundError("Product not found.")
        variants = await self.variants.list_for_product(product_id)
        return product, variants

    async def get_oms_variants_for_product(
        self, product_id: uuid.UUID
    ) -> tuple[Product, list[OmsVariantGroup]]:
        """Resolve a product's OMS-visible variants -- the ONLY variant
        view the Inventory UI shows.

        Each declared `CatalogVariant` becomes one OMS variant grouping
        the underlying `ProductVariant` rows mapped to it (shown even
        when it has zero members yet). Any `ProductVariant` that is not
        mapped to a listed `CatalogVariant` (`catalog_variant_id` NULL,
        or -- defensively -- a dangling id) is surfaced as its own
        implicit single-member OMS variant, so a product that has not
        been grouped yet behaves exactly as before this layer existed.

        Underlying `ProductVariant` rows are never merged, renamed, or
        dropped -- they are only bucketed for display.
        """
        product = await self.session.get(Product, product_id)
        if product is None:
            raise NotFoundError("Product not found.")

        variants = await self.variants.list_for_product(product_id)
        catalog = await self.catalog_variants.list_for_product(product_id)

        members: dict[uuid.UUID | None, list[ProductVariant]] = {}
        for variant in variants:
            members.setdefault(variant.catalog_variant_id, []).append(variant)

        groups: list[OmsVariantGroup] = [
            OmsVariantGroup(
                catalog_variant_id=cv.id,
                name=cv.name,
                display_order=cv.display_order,
                is_active=cv.is_active,
                variants=members.pop(cv.id, []),
            )
            for cv in catalog
        ]

        leftover = sorted(
            (v for bucket in members.values() for v in bucket),
            key=lambda v: (v.title_override or v.title or v.sku).lower(),
        )
        for offset, variant in enumerate(leftover):
            groups.append(
                OmsVariantGroup(
                    catalog_variant_id=None,
                    name=variant.title_override or variant.title or variant.sku,
                    display_order=10_000 + offset,
                    is_active=True,
                    variants=[variant],
                )
            )

        groups.sort(key=lambda g: (g.display_order, g.name.lower()))
        return product, groups

    async def set_catalog_variant_name(
        self, catalog_variant_id: uuid.UUID, *, name: str, actor: User | None
    ) -> CatalogVariant:
        """Rename an OMS-visible `CatalogVariant`. Presentation only: no
        `ProductVariant`, stock, SKU, or ledger row is touched. Shopify
        sync never reads or writes this name.
        """
        cv = await self.session.get(CatalogVariant, catalog_variant_id)
        if cv is None:
            raise NotFoundError("Catalog variant not found.")

        normalized = name.strip()
        if not normalized:
            raise ValidationError("Name cannot be empty.")
        previous = cv.name
        if previous == normalized:
            return cv

        await self.catalog_variants.update(cv, name=normalized)
        await self.audit.record(
            user=actor,
            action="inventory.catalog_variant_name_updated",
            entity_type="catalog_variant",
            entity_id=str(cv.id),
            previous_value={"name": previous},
            new_value={"name": normalized},
        )
        await self.session.commit()
        return cv

    async def get_variant_stock(self, variant_id: uuid.UUID) -> ProductVariant:
        variant = await self.stock.get_by_id_with_product(variant_id)
        if variant is None:
            raise NotFoundError("Product variant not found.")
        return variant

    async def get_dashboard(
        self, *, date_from: datetime | None, date_to: datetime | None
    ) -> dict[str, int]:
        """Module 1.1 — every figure here is a live aggregate over
        `ProductVariant`/`InventoryMovement`/`RTO`, never a cached or
        hardcoded number, and never touches the separate IMS module's
        own warehouse ledger (`app.services.ims_service`) or the dormant
        API-first `InventoryReservation`/`OrderWorkflow` architecture.

        `opening_stock_boxes` is derived, not stored -- confirmed in the
        Phase 1 audit that `InventoryMovementType.INITIAL_STOCK` is
        declared but never actually written anywhere, and that every
        real write to `available_quantity` (dispatch, RTO restock,
        manual add) is 1:1 paired with an `InventoryMovement` row. That
        makes `today's total − all-time total delta` an exact
        reconstruction of the stock level before the ledger's first
        entry, not an approximation.

        `inward_boxes_in_range`/`outward_boxes_in_range` are scoped to
        `[date_from, date_to]` and are a SEPARATE figure from
        `opening_stock_boxes` (all-time, unscoped) -- the two are never
        combined into one number, so a caller can never mistake a
        date-ranged movement total for the stock level that preceded it.
        """
        totals = await self.stock.dashboard_totals()
        all_time_delta = await self.movements.all_time_delta_total()
        inward, outward = await self.movements.totals_by_sign_in_range(
            date_from=date_from, date_to=date_to
        )
        rto_boxes, rto_count = await self.movements.rto_in_transit_boxes_and_count()
        awaiting_boxes, awaiting_count = (
            await self.movements.rto_awaiting_verification_boxes_and_count()
        )
        threshold = await self.get_low_stock_threshold()
        low_stock_count, out_of_stock_count = await self.stock.low_and_out_of_stock_counts(
            low_stock_threshold=threshold
        )
        # Legacy order-placement reservation (`OrderInventoryReservation`,
        # Module 1 requirement 3) -- a "soft hold" overlay that never
        # touches `available_quantity` itself: `physical_stock_boxes` is
        # the same figure as `total_available_boxes` above, named
        # explicitly here so the dashboard can show physical/reserved/
        # available-to-sell as three clearly distinct numbers rather
        # than making the UI infer "physical" from the catalogue total.
        physical_boxes = totals["total_available_boxes"]
        reserved_boxes = await total_reserved_boxes(self.session)
        return {
            "total_products": totals["total_products"],
            "total_skus": totals["total_skus"],
            "total_available_boxes": totals["total_available_boxes"],
            "total_available_packets": totals["total_available_packets"],
            "opening_stock_boxes": totals["total_available_boxes"] - all_time_delta,
            "inward_boxes_in_range": inward,
            # `totals_by_sign_in_range` returns the raw signed ledger sum
            # (negative, by construction -- outward movements are
            # negative `quantity_delta`s); negated here, at the one
            # presentation boundary, so the API/UI always reports a
            # plain magnitude ("230 boxes went out"), never a number a
            # reader could misread as a credit.
            "outward_boxes_in_range": -outward,
            "rto_in_transit_boxes": rto_boxes,
            "rto_in_transit_count": rto_count,
            "rto_awaiting_verification_boxes": awaiting_boxes,
            "rto_awaiting_verification_count": awaiting_count,
            "low_stock_count": low_stock_count,
            "out_of_stock_count": out_of_stock_count,
            "physical_stock_boxes": physical_boxes,
            "reserved_stock_boxes": reserved_boxes,
            "available_to_sell_boxes": physical_boxes - reserved_boxes,
        }

    async def list_movements(
        self,
        *,
        page_params: PageParams,
        sort_params: SortParams,
        product_variant_id: uuid.UUID | None = None,
        product_id: uuid.UUID | None = None,
        catalog_variant_id: uuid.UUID | None = None,
        order_id: uuid.UUID | None = None,
        movement_type: str | None = None,
        sku: str | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
    ) -> tuple[list[InventoryMovement], int]:
        query = self.movements.search_query(
            product_variant_id=product_variant_id,
            product_id=product_id,
            catalog_variant_id=catalog_variant_id,
            order_id=order_id,
            movement_type=movement_type,
            sku=sku,
            date_from=date_from,
            date_to=date_to,
        )
        items, total = await self.movements.list(
            page_params=page_params, sort_params=sort_params, query=query
        )
        return list(items), total

    async def check_stock_available(
        self, order_id: uuid.UUID, *, items: list | None = None
    ) -> list[dict[str, object]]:
        """Pre-flight check before a shipment is created for this order
        (`ShiprocketOperationsService.create_shipment_for_order`) — does
        NOT move any stock (that only ever happens on confirmed dispatch,
        `apply_dispatch`), purely a read. Returns the list of line items
        that resolve to a real variant but don't have enough stock;
        empty means "ok to ship".

        Everything here is in BOXES, and the box requirement per line is
        computed exactly the way `apply_dispatch` will deduct it -- a
        ceiling division of the line's packet quantity by the variant's
        `packets_per_box` -- so this pre-flight check and the eventual
        deduction can never disagree. A zero-quantity line requires
        nothing and is skipped, same as in `apply_dispatch`.

        Mirrors `apply_dispatch`'s own leniency for a SKU that can't be
        resolved to any variant at all (logged there, silently skipped
        here too) — an unresolvable SKU is a data-linking gap, not proof
        of an actual stock shortage, so it must never block a real
        shipment.
        """
        # `items` is supplied for live (Shopify-only) orders, whose line
        # items are never stored locally.
        if items is None:
            items = await self.order_items.list_for_order(order_id)
        shortages: list[dict[str, object]] = []
        for item in items:
            if item.quantity <= 0:
                continue
            variant = await self._resolve_variant(
                product_variant_id=item.product_variant_id, sku=item.sku
            )
            if variant is None:
                continue
            required_boxes = _ceil_div(item.quantity * variant.pack_size, variant.packets_per_box)
            if variant.available_quantity < required_boxes:
                shortages.append(
                    {
                        "sku": item.sku,
                        "product_name": item.product_name,
                        "available": variant.available_quantity,
                        "required": required_boxes,
                        "required_packets": item.quantity,
                    }
                )
        return shortages

    # --- automatic movements (Shiprocket-driven only) --------------------

    async def apply_dispatch(
        self, *, order_id: uuid.UUID, shipment_id: uuid.UUID, items: list | None = None
    ) -> None:
        """Called once a shipment's courier tracking first reaches a
        dispatched-or-later status (`app.integrations.shiprocket.sync.
        apply_tracking_event`). Decrements every resolvable order line
        item's variant by the box-equivalent of its packet quantity, once
        per (order, variant) -- safe to call again for the same order as
        tracking advances through later statuses (IN_TRANSIT, DELIVERED,
        ...) or on a pull-sync re-scan; never reads anything from Shopify.

        A confirmed physical dispatch ALWAYS deducts stock, regardless of
        `Order.status` -- a courier that has genuinely picked up a
        package doesn't un-pick it up because the OMS separately marked
        the order cancelled (a late webhook, or a courier error). When
        the order is cancelled at the moment dispatch is confirmed, the
        deduction still happens exactly as below, but each such movement
        is additionally flagged (structured log + `AuditLog`,
        `action="inventory.dispatch_after_cancellation"`) for manual
        reconciliation -- never silently skipped, never silently
        unflagged. `order_id` is locked (`SELECT ... FOR UPDATE`) for
        this method's whole transaction -- `OrderService.transition_status`/
        `upsert_synced_order`'s cancellation path takes the same lock
        before checking shipment progress, so the two can never observe
        a half-applied version of each other: whichever gets here first
        is fully visible (committed) to the other before it proceeds.
        """
        if not settings.OMS_BOX_INVENTORY_AUTOMATION_ENABLED:
            return
        order = await self.orders.get_for_update(order_id)
        order_is_cancelled = order is not None and order.status == OrderStatus.CANCELLED
        if items is None:
            items = await self.order_items.list_for_order(order_id)
        for item in items:
            if item.quantity <= 0:
                continue

            variant = await self._resolve_variant(
                product_variant_id=item.product_variant_id, sku=item.sku
            )
            if variant is None:
                logger.warning(
                    "inventory_dispatch_unresolved_sku", order_id=str(order_id), sku=item.sku
                )
                continue
            # Row lock before the read-modify-write below (PostgreSQL), so two
            # concurrent dispatches for different orders cannot lose an update.
            locked = await self.variants.get_for_update(variant.id)
            if locked is not None:
                variant = locked
            # Captured up front: a SAVEPOINT rollback below expires every
            # attribute `begin_nested()` touched, `variant.id` included --
            # under `AsyncSession`, re-reading an expired attribute needs
            # an explicit awaited reload, so a plain `variant.id` access
            # AFTER that rollback (e.g. in the `except` block's log call)
            # raises `MissingGreenlet`. Everything after this point uses
            # `variant_id`, never `variant.id`.
            variant_id = variant.id

            already_moved = await self.movements.exists_for_order(
                order_id=order_id,
                product_variant_id=variant_id,
                movement_type=InventoryMovementType.DISPATCH,
            )
            if already_moved:
                continue

            boxes = _ceil_div(item.quantity * variant.pack_size, variant.packets_per_box)
            new_quantity = variant.available_quantity - boxes
            try:
                # SAVEPOINT, not a bare write: `exists_for_order` above is
                # only a snapshot-time check -- a concurrent transaction
                # (a second tracking event, a webhook racing a pull-sync
                # re-scan) can pass that same check before either commits.
                # The `inventory_movements` unique constraint on
                # (product_variant_id, order_id, movement_type) is the
                # real safety net; a nested transaction here means losing
                # that race only unwinds THIS item's attempted change,
                # never the whole method's already-processed items or the
                # caller's own transaction (see module docstring).
                async with self.session.begin_nested():
                    await self.variants.update(variant, available_quantity=new_quantity)
                    reason = "Shiprocket dispatch"
                    if order_is_cancelled:
                        reason = "Shiprocket dispatch (order already cancelled)"
                    await self.movements.create(
                        product_variant_id=variant_id,
                        movement_type=InventoryMovementType.DISPATCH,
                        quantity_delta=-boxes,
                        quantity_after=new_quantity,
                        order_id=order_id,
                        shipment_id=shipment_id,
                        reason=reason,
                    )
                    # The stock has now physically left: the legacy
                    # order-placement reservation (if one was taken at
                    # order creation -- Module 1 requirement 3) is
                    # consumed, so available-to-sell does not count it
                    # twice. `InventoryReservationService` (the dormant
                    # architecture's own reservation table) is ALSO
                    # consumed here -- unchanged from before this
                    # module's work -- since `apply_dispatch` is called
                    # with either a legacy `orders.id` or an
                    # `order_workflow.id` depending on caller (see
                    # `test_inventory_architecture.py`), and each
                    # service's `consume` is a no-op update that matches
                    # zero rows for an id from the other id-space.
                    await LegacyOrderReservationService(self.session).consume(
                        order_id, [variant_id]
                    )
                    await InventoryReservationService(self.session).consume(
                        order_id, [variant_id]
                    )
                    if order_is_cancelled:
                        # Flagged, never skipped -- see this method's
                        # docstring. Rolls back together with the movement
                        # above on a lost race (same SAVEPOINT); commits
                        # together with it otherwise.
                        logger.warning(
                            "inventory_dispatch_confirmed_after_cancellation",
                            order_id=str(order_id),
                            shipment_id=str(shipment_id),
                            product_variant_id=str(variant_id),
                        )
                        await self.audit.record(
                            user=None,
                            action="inventory.dispatch_after_cancellation",
                            entity_type="order",
                            entity_id=str(order_id),
                            new_value={
                                "shipment_id": str(shipment_id),
                                "product_variant_id": str(variant_id),
                                "boxes_deducted": boxes,
                            },
                            metadata={"reason": "confirmed_physical_dispatch_after_cancellation"},
                        )
            except IntegrityError:
                logger.info(
                    "inventory_dispatch_lost_race",
                    order_id=str(order_id),
                    product_variant_id=str(variant_id),
                )
                continue

        # Unconditional, even when nothing moved -- a read-only SELECT
        # (`order_items.list_for_order`) still opens a transaction, and
        # leaving it dangling open corrupts an unrelated shipment's error
        # handling elsewhere in the same `refresh_tracking` loop (a
        # sibling shipment's `session.rollback()` would then expire this
        # transaction's objects too). Matches the always-commit pattern
        # already used by `ShipmentService.update_shipment`/`RTOService.
        # update_rto`.
        await self.session.commit()

    async def apply_rto_restock(
        self,
        *,
        order_id: uuid.UUID,
        rto_id: uuid.UUID,
        only_variant_id: uuid.UUID | None = None,
        max_boxes: int | None = None,
        require_dispatch: bool = False,
    ) -> int:
        """Restocks a WAREHOUSE-VERIFIED RTO receipt -- never called
        directly off a courier status any more (Module 1 requirement 1):
        the only caller is `RTOService.verify_warehouse_receipt`, once
        warehouse staff have confirmed physical receipt of this specific
        `rto_id`. Mirror of `apply_dispatch`.

        Idempotency is RECEIPT-level (`rto_id`, via `exists_for_rto` +
        the `uq_inventory_movements_rto_restock_variant_rto` partial
        unique index) -- NOT order-level like `apply_dispatch`'s own
        DISPATCH idempotency. A single order can have more than one
        `RTO` row (one per shipment); each one restocks independently,
        and each is itself idempotent against being verified twice (see
        `InventoryMovement`'s module docstring).

        Restocks the box quantity this order+variant's own `DISPATCH`
        movement removed, read back from the ledger -- not a fresh
        `packets / packets_per_box` conversion (same reasoning as always:
        `packets_per_box` can change after dispatch and must never
        retroactively change what an already-recorded dispatch is
        worth), MINUS whatever earlier receipts on this same order+variant
        have already restocked (`restocked_boxes_for_order_variant`) --
        so two receipts on the same order/variant can never together
        restock more than was actually dispatched. Falls back to a fresh
        conversion only when no matching dispatch was ever recorded (a
        historical/edge case).

        `only_variant_id`/`max_boxes` (both or neither): restricts this
        call to a single order line and caps the boxes restocked at
        `max_boxes` (a PARTIAL accept -- the remainder reported rejected
        by the caller is simply never added back to stock here; rejected
        quantity never increases physical stock). Omitted entirely
        (the default): every order line is restocked in full, exactly as
        before Module 1's warehouse-verification requirement.

        Returns the total boxes actually restocked (0 if none, e.g. a
        replayed verification for an already-restocked receipt).
        """
        items = await self.order_items.list_for_order(order_id)
        if only_variant_id is not None:
            items = [
                item
                for item in items
                if item.product_variant_id == only_variant_id
                or (item.product_variant_id is None)
            ]
        total_restocked = 0
        for item in items:
            if item.quantity <= 0:
                continue

            variant = await self._resolve_variant(
                product_variant_id=item.product_variant_id, sku=item.sku
            )
            if variant is None:
                logger.warning(
                    "inventory_rto_restock_unresolved_sku", order_id=str(order_id), sku=item.sku
                )
                continue
            if only_variant_id is not None and variant.id != only_variant_id:
                continue
            locked = await self.variants.get_for_update(variant.id)
            if locked is not None:
                variant = locked
            # See the matching comment in `apply_dispatch` -- captured up
            # front so the `except` block never touches a possibly-expired
            # `variant`.
            variant_id = variant.id

            already_moved = await self.movements.exists_for_rto(
                rto_id=rto_id, product_variant_id=variant_id
            )
            if already_moved:
                continue

            dispatch_movement = await self.movements.get_for_order(
                order_id=order_id,
                product_variant_id=variant_id,
                movement_type=InventoryMovementType.DISPATCH,
            )
            if dispatch_movement is not None:
                dispatched_boxes = abs(dispatch_movement.quantity_delta)
            elif require_dispatch:
                continue  # this line never left the books
            else:
                dispatched_boxes = _ceil_div(
                    item.quantity * variant.pack_size, variant.packets_per_box
                )
            already_restocked = await self.movements.restocked_boxes_for_order_variant(
                order_id=order_id, product_variant_id=variant_id
            )
            outstanding = max(dispatched_boxes - already_restocked, 0)
            boxes = outstanding if max_boxes is None else min(max_boxes, outstanding)
            if boxes <= 0:
                continue

            new_quantity = variant.available_quantity + boxes
            try:
                # See the matching comment in `apply_dispatch` -- same
                # SAVEPOINT + unique-index race protection.
                async with self.session.begin_nested():
                    await self.variants.update(variant, available_quantity=new_quantity)
                    await self.movements.create(
                        product_variant_id=variant_id,
                        movement_type=InventoryMovementType.RTO_RESTOCK,
                        quantity_delta=boxes,
                        quantity_after=new_quantity,
                        order_id=order_id,
                        rto_id=rto_id,
                        reason="Warehouse-verified RTO receipt",
                    )
                total_restocked += boxes
            except IntegrityError:
                logger.info(
                    "inventory_rto_restock_lost_race",
                    order_id=str(order_id),
                    product_variant_id=str(variant_id),
                    rto_id=str(rto_id),
                )
                continue

        # See the matching comment in `apply_dispatch` -- always commit,
        # even on a no-op pass.
        await self.session.commit()
        return total_restocked

    async def has_dispatch(self, order_id: uuid.UUID) -> bool:
        """Whether any stock of this order was ever recorded as dispatched."""
        found = await self.session.execute(
            select(InventoryMovement.id)
            .where(
                InventoryMovement.order_id == order_id,
                InventoryMovement.movement_type == InventoryMovementType.DISPATCH,
            )
            .limit(1)
        )
        return found.first() is not None

    # --- staff-initiated writes ------------------------------------------

    async def add_stock(
        self, variant_id: uuid.UUID, *, quantity_to_add: int, reason: str, actor: User | None
    ) -> InventoryMovement:
        """Add-incoming-stock manual adjustment: staff enters ONLY the
        quantity being added (e.g. "+100 boxes"), never the resulting
        total -- the new total is computed and recorded here (current +
        quantity_to_add) so the movement ledger always shows both the
        addition and the resulting balance. Never decreases stock -- a
        downward correction is a different, not-yet-supported action.
        """
        if quantity_to_add <= 0:
            raise ValidationError("Quantity to add must be a positive number.")

        variant = await self.variants.get_for_update(variant_id)
        if variant is None:
            raise NotFoundError("Product variant not found.")

        previous_quantity = variant.available_quantity
        new_quantity = previous_quantity + quantity_to_add

        await self.variants.update(variant, available_quantity=new_quantity)
        movement = await self.movements.create(
            product_variant_id=variant.id,
            movement_type=InventoryMovementType.MANUAL_ADJUSTMENT,
            quantity_delta=quantity_to_add,
            quantity_after=new_quantity,
            reason=reason.strip(),
            actor_user_id=actor.id if actor else None,
        )
        await self.audit.record(
            user=actor,
            action="inventory.manual_adjustment",
            entity_type="product_variant",
            entity_id=str(variant.id),
            previous_value={"available_quantity": previous_quantity},
            new_value={"available_quantity": new_quantity},
            metadata={"reason": reason.strip()},
        )
        await self.session.commit()
        return movement

    async def add_product_stock(
        self, product_id: uuid.UUID, *, quantity_to_add: int, reason: str, actor: User | None
    ) -> InventoryMovement:
        """Product-level Add Stock convenience for a product that has
        exactly ONE underlying variant -- forwards to `add_stock` for that
        variant unchanged (same movement, same audit row).

        A product with more than one variant is rejected outright: there
        is no non-arbitrary way to split a single product-level addition
        across variants, and inventing one is explicitly out of scope.
        The client adds stock to each variant line individually via
        `add_stock` instead.
        """
        product = await self.session.get(Product, product_id)
        if product is None:
            raise NotFoundError("Product not found.")

        variants = await self.variants.list_for_product(product_id)
        if len(variants) == 0:
            raise NotFoundError("This product has no variants.")
        if len(variants) > 1:
            raise ValidationError(
                "This product has multiple variants; add stock to each variant "
                "individually rather than a single product-level total."
            )

        return await self.add_stock(
            variants[0].id, quantity_to_add=quantity_to_add, reason=reason, actor=actor
        )

    async def get_catalog_variant_total(self, catalog_variant_id: uuid.UUID) -> int:
        """The number shown as an OMS-visible variant's "Current Total
        Stock" -- SUM of every underlying `ProductVariant.available_quantity`
        plus every reconciliation adjustment ever recorded against this
        `CatalogVariant` (see `adjust_catalog_variant_to_target`). Always
        recomputed live from both sources; nothing is cached.
        """
        members = await self.variants.list_for_catalog_variant(catalog_variant_id)
        sku_total = sum(v.available_quantity for v in members)
        adjustment_total = await self.catalog_variant_adjustments.sum_for_catalog_variant(
            catalog_variant_id
        )
        return sku_total + adjustment_total

    async def add_catalog_variant_stock(
        self,
        catalog_variant_id: uuid.UUID,
        *,
        quantity_to_add: int,
        reason: str,
        actor: User | None,
    ) -> CatalogVariantStockAdjustment:
        """Add-incoming-stock manual adjustment against the OMS-visible
        CatalogVariant TOTAL (e.g. Blue Packet's combined 60/120/180
        stock) -- staff enters ONLY the quantity being added, never a
        per-SKU value, and never the resulting total directly.

        This intentionally does NOT touch any underlying `ProductVariant`
        row: there is no non-arbitrary way to decide which pack size a
        generic total change belongs to (the same reasoning
        `add_product_stock` already applies at the product level), so the
        addition is recorded on a separate, CatalogVariant-scoped ledger
        instead of being distributed across 60/120/180. Dispatch, RTO,
        and Shopify sync are completely unaware of this table and
        continue to move only real per-SKU `available_quantity` exactly
        as before -- this is a reconciliation total layered on top, not a
        new inventory source of truth for what can actually be dispatched
        against a specific SKU.
        """
        if quantity_to_add <= 0:
            raise ValidationError("Quantity to add must be a positive number.")

        cv = await self.catalog_variants.get_by_id(catalog_variant_id)
        if cv is None:
            raise NotFoundError("Catalog variant not found.")

        previous_total = await self.get_catalog_variant_total(catalog_variant_id)
        new_total = previous_total + quantity_to_add

        adjustment = await self.catalog_variant_adjustments.create(
            catalog_variant_id=cv.id,
            quantity_delta=quantity_to_add,
            quantity_after=new_total,
            reason=reason.strip(),
            actor_user_id=actor.id if actor else None,
        )
        await self.audit.record(
            user=actor,
            action="inventory.catalog_variant_total_adjustment",
            entity_type="catalog_variant",
            entity_id=str(cv.id),
            previous_value={"available_boxes": previous_total},
            new_value={"available_boxes": new_total},
            metadata={"reason": reason.strip()},
        )
        await self.session.commit()
        return adjustment

    async def get_product_total(self, product_id: uuid.UUID) -> int:
        """The product's OMS total stock, in boxes/outers: every real
        `ProductVariant.available_quantity` + every CatalogVariant-scoped
        ledger row + every product-scoped ledger row -- exactly what the
        product detail header shows. Recomputed live; nothing cached.
        """
        variants = await self.variants.list_for_product(product_id)
        cv_totals = await self.catalog_variant_adjustments.sum_by_product(product_id)
        product_level = await self.catalog_variant_adjustments.sum_product_level(product_id)
        return sum(v.available_quantity for v in variants) + sum(cv_totals.values()) + product_level

    async def apply_marketplace_stock_effect(
        self,
        *,
        product_id: uuid.UUID,
        quantity_delta: int,
        reason: str,
        actor: User | None,
        product_marketplace_movement_id: uuid.UUID,
        catalog_variant_id: uuid.UUID | None = None,
        product_level: bool = False,
    ) -> CatalogVariantStockAdjustment:
        """The OMS-total effect of ONE marketplace movement (negative /
        positive `quantity_delta`, in outers), recorded on the SAME
        ledger a manual CatalogVariant Edit Stock uses -- so the product's
        total changes without redistributing anything across the
        underlying SKUs, and there is no second source of truth.

        Scope is always deterministic, never chosen by this method:
          * `catalog_variant_id` given: the row attaches to exactly that
            OMS-visible variant (a variant-scoped product such as Herbal
            Masala -- Gold's movement moves Gold's card only).
          * `product_level=True`: forced product-scoped (used to reverse
            a row that was itself product-scoped).
          * neither: resolved from the product -- exactly ONE real
            `CatalogVariant` -> it; otherwise (an ungrouped product)
            attaching to any one would be an arbitrary allocation, so the
            row is PRODUCT-scoped and counts toward the product total only.

        Deliberately does NOT commit: `PlatformInventoryService` writes
        the `ProductMarketplaceMovement` and this row in ONE transaction
        and commits (or rolls back) both together. No `ProductVariant`
        row is read for a decision or written to.
        """
        cv_id: uuid.UUID | None
        if product_level:
            cv_id = None
        elif catalog_variant_id is not None:
            cv_id = catalog_variant_id
        else:
            _product, groups = await self.get_oms_variants_for_product(product_id)
            cv_id = (
                groups[0].catalog_variant_id
                if len(groups) == 1 and groups[0].catalog_variant_id is not None
                else None
            )
        if cv_id is not None:
            previous_total = await self.get_catalog_variant_total(cv_id)
        else:
            previous_total = await self.get_product_total(product_id)
        new_total = previous_total + quantity_delta

        adjustment = await self.catalog_variant_adjustments.create(
            catalog_variant_id=cv_id,
            product_id=None if cv_id is not None else product_id,
            product_marketplace_movement_id=product_marketplace_movement_id,
            quantity_delta=quantity_delta,
            quantity_after=new_total,
            reason=reason[:255],
            actor_user_id=actor.id if actor else None,
        )
        await self.audit.record(
            user=actor,
            action="inventory.marketplace_stock_effect",
            entity_type="catalog_variant" if cv_id is not None else "product",
            entity_id=str(cv_id if cv_id is not None else product_id),
            previous_value={"available_boxes": previous_total},
            new_value={"available_boxes": new_total},
            metadata={
                "product_marketplace_movement_id": str(product_marketplace_movement_id),
                "reason": reason,
            },
        )
        return adjustment

    async def update_packets_per_box(
        self, variant_id: uuid.UUID, *, packets_per_box: int, actor: User | None
    ) -> ProductVariant:
        """Changes ONLY the packets<->boxes conversion/display for this
        variant -- never touches `available_quantity`. A box count of 20
        stays 20 boxes before and after this call; only what "20 boxes"
        displays as in packets changes.
        """
        if packets_per_box <= 0:
            raise ValidationError("Packets per box must be a positive integer.")

        variant = await self.variants.get_by_id(variant_id)
        if variant is None:
            raise NotFoundError("Product variant not found.")

        previous = variant.packets_per_box
        if previous == packets_per_box:
            return variant

        await self.variants.update(variant, packets_per_box=packets_per_box)
        await self.audit.record(
            user=actor,
            action="inventory.packets_per_box_updated",
            entity_type="product_variant",
            entity_id=str(variant.id),
            previous_value={"packets_per_box": previous},
            new_value={"packets_per_box": packets_per_box},
        )
        await self.session.commit()
        return variant

    async def update_pack_size(
        self, variant_id: uuid.UUID, *, pack_size: int, actor: User | None
    ) -> ProductVariant:
        """Changes ONLY how many boxes one unit of this variant, as
        ordered, consumes on dispatch -- never touches `available_quantity`.
        Affects future dispatch/RTO box math only (see `apply_dispatch`);
        no past `InventoryMovement` row is ever rewritten.
        """
        if pack_size <= 0:
            raise ValidationError("Pack size must be a positive integer.")

        variant = await self.variants.get_by_id(variant_id)
        if variant is None:
            raise NotFoundError("Product variant not found.")

        previous = variant.pack_size
        if previous == pack_size:
            return variant

        await self.variants.update(variant, pack_size=pack_size)
        await self.audit.record(
            user=actor,
            action="inventory.pack_size_updated",
            entity_type="product_variant",
            entity_id=str(variant.id),
            previous_value={"pack_size": previous},
            new_value={"pack_size": pack_size},
        )
        await self.session.commit()
        return variant

    async def set_product_display_name(
        self, product_id: uuid.UUID, *, name: str | None, actor: User | None
    ) -> Product:
        """Set (`name` non-empty) or clear (`name` None/blank ->
        "Reset to Shopify Name") `Product.title_override` -- the custom
        display name the Inventory UI shows in place of the Shopify
        `title`. Touches ONLY `title_override`: never `title` (Shopify's
        own value), SKUs, quantities, prices, or any variant row. No
        `InventoryMovement` is written -- this is catalog/presentation
        data, not stock.
        """
        product = await self.session.get(Product, product_id)
        if product is None:
            raise NotFoundError("Product not found.")

        normalized = name.strip() if name and name.strip() else None
        previous = product.title_override
        if previous == normalized:
            return product

        await self.products.update(product, title_override=normalized)
        await self.audit.record(
            user=actor,
            action="inventory.product_name_override_updated",
            entity_type="product",
            entity_id=str(product.id),
            previous_value={"title_override": previous},
            new_value={"title_override": normalized},
        )
        await self.session.commit()
        return product

    async def set_variant_display_name(
        self, variant_id: uuid.UUID, *, name: str | None, actor: User | None
    ) -> ProductVariant:
        """Variant counterpart of `set_product_display_name` -- sets or
        clears `ProductVariant.title_override` and nothing else. Never
        touches `title`, `sku`, `available_quantity`, `inventory_quantity`,
        `packets_per_box`, `price`, or the movement ledger.
        """
        variant = await self.variants.get_by_id(variant_id)
        if variant is None:
            raise NotFoundError("Product variant not found.")

        normalized = name.strip() if name and name.strip() else None
        previous = variant.title_override
        if previous == normalized:
            return variant

        await self.variants.update(variant, title_override=normalized)
        await self.audit.record(
            user=actor,
            action="inventory.variant_name_override_updated",
            entity_type="product_variant",
            entity_id=str(variant.id),
            previous_value={"title_override": previous},
            new_value={"title_override": normalized},
        )
        await self.session.commit()
        return variant

    async def _resolve_variant(
        self, *, product_variant_id: uuid.UUID | None, sku: str
    ) -> ProductVariant | None:
        """`OrderItem.product_variant_id` is only populated once the
        variant it refers to has synced from Shopify (see
        `OrderService.upsert_synced_order`) -- for an order synced before
        its product, or a manually-created order, it stays `None` and the
        snapshot `sku` string is the only way back to a variant.
        """
        if product_variant_id is not None:
            variant = await self.variants.get_by_id(product_variant_id)
            if variant is not None:
                return variant
        return await self.variants.get_by_sku(sku)
