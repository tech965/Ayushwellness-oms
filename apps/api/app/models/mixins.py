"""Reusable mixins for models that mirror an external system's record.

Applied to every model `docs/database/schema.md` documents as externally
sourced (Customer, CustomerAddress, Product, ProductVariant, Order,
Payment, Shipment, NDR, RTO, Return, Refund). Phase 1 only defines the
columns; Phase 2's sync adapters are what actually populate them via
`BaseRepository.upsert_by_external_id`.

Each concrete model is expected to add its own
`UniqueConstraint("source_system", "external_id", name=...)` in
`__table_args__` — deliberately not auto-generated here, since several
models also need other table-level constraints and a declared_attr
`__table_args__` on the mixin would just be shadowed by the subclass's
own `__table_args__` rather than merged with it.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import AwareDateTime, JSONType


class SyncMetadataMixin:
    """Source-system provenance for a locally-synchronized external record."""

    source_system: Mapped[str | None] = mapped_column(String(50), nullable=True, index=True)
    external_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    external_created_at: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    external_updated_at: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    last_synced_at: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    sync_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    raw_external_payload: Mapped[dict[str, Any] | None] = mapped_column(JSONType, nullable=True)


class SourceSystem:
    """Known `source_system` values. Deliberately plain strings, not a DB
    enum — new commerce/courier platforms are added without a migration.
    """

    SHOPIFY = "shopify"
    SHIPROCKET = "shiprocket"
    NIMBUSPOST = "nimbuspost"
    DELHIVERY = "delhivery"
    BLUE_DART = "blue_dart"
    CASHFREE = "cashfree"
    MANUAL = "manual"
    # Marketplace Orders module (review meeting, 2026-11-05) — a real
    # `Order` row ingested directly from the marketplace's own seller API
    # (Amazon SP-API / Flipkart Seller API / Meesho), never to be confused
    # with `OrderChannel.AMAZON`/`FLIPKART`/`MEESHO` below (a TAG on a
    # still-`source_system="shopify"` order, inferred from Shopify-side
    # tags) or `InventoryPlatform` in `app.models.platform_inventory` (a
    # warehouse stock ledger, not an order source).
    AMAZON = "amazon"
    FLIPKART = "flipkart"
    MEESHO = "meesho"


class OrderChannel:
    """Known order-channel/source classifications, for the "which channel
    did this order come from" Shopify tag (review-meeting Requirement 2 —
    see `app.services.shopify_fulfillment_service.resolve_order_channel`).

    Deliberately plain strings, not a DB enum or a new `Order` column —
    mirrors `SourceSystem`'s own "add a value without a migration"
    convention exactly. `Order` has no dedicated channel field today (an
    order is only ever `source_system` `"shopify"` or `"manual"` — see
    that mixin above); this class is a normalized TAG vocabulary derived
    from existing data (`Order.source_system` + `Order.shopify_tags`,
    Shopify's own already-synced tags), never a new fact stored on the
    order itself. `DISTRIBUTOR`/`INFLUENCER_SAMPLE`/`AMAZON`/`FLIPKART`/
    `BLINKIT`/`MEESHO` are only ever detected via a keyword already
    present in `Order.shopify_tags` (i.e. Shopify's own store/app-side
    tagging already says so) — the OMS never invents/guesses which of
    these an order belongs to.
    """

    SHOPIFY = "shopify"
    MANUAL = "manual"
    DISTRIBUTOR = "distributor"
    INFLUENCER_SAMPLE = "influencer_sample"
    AMAZON = "amazon"
    FLIPKART = "flipkart"
    BLINKIT = "blinkit"
    MEESHO = "meesho"

    LABELS: dict[str, str] = {
        SHOPIFY: "Shopify Order",
        MANUAL: "Manual Order",
        DISTRIBUTOR: "Distributor Order",
        INFLUENCER_SAMPLE: "Influencer Sample",
        AMAZON: "Amazon Order",
        FLIPKART: "Flipkart Order",
        BLINKIT: "Blinkit Order",
        MEESHO: "Meesho Order",
    }
