"""The IMS product catalogue -- sourced from the OMS's own `products` /
`product_variants` tables (Phase 1, 2026-11-28: replaces the earlier live
Shopify fetch below this docstring's history). The result is held in a
short-lived *in-process* cache (never a second PostgreSQL copy): it makes
search / category filters / pagination cheap without keeping a parallel
catalogue in sync. A manual refresh clears it.

Everything below `get_catalog`/`_fetch_all` -- `CURATED_CATALOG`, the
category buckets, `product_key`/`product_name`/`pack_rank` -- is the
existing, hand-confirmed product-grouping logic and is UNCHANGED by this
swap: it operates on the same `CatalogSnapshot.products` shape regardless
of where that snapshot's rows came from, so every caller (`stock_overview`,
`categories_overview`, the Add Stock picker, ...) keeps working unmodified.

Nothing here writes to any stock table; `sync_item_labels` only refreshes
descriptive labels (name/SKU/category) of items already registered.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field, replace
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.db.tables import table_exists
from app.models.ims import KIND_FINISHED, ImsItem
from app.models.ims_sku import SOURCE_MANUAL, ImsSku
from app.models.product import Product, ProductVariant

PAGE_SIZE = 100
MAX_PAGES = 50  # 5,000 products; `truncated` is reported beyond this.
UNCATEGORISED = "Uncategorised"

# IMS-level cat egory buckets (independent of Shopify's `product_type`,
# which doesn't carve the catalogue this way). Herbal Masala already has
# its own Shopify product_type and needs no override. The three products
# below have no Shopify category matching their real-world classification
# as Ayurvedic -- confirmed with the business on 2026-11-17 (Vajrashakti,
# Himalayan Shilajit Drops, Arjuna Plus -- 3 products / 8 SKUs exactly).
# Mardshakti Kit and Gut & Detox Bundle are their own fourth bucket, Kits
# & Combos -- approved 2026-11-17, after first being excluded from the
# other three pending that confirmation. Every other active product falls
# into Nutraceutical Products. Keyed by Shopify product id (stable across
# title/variant edits, unlike title matching).
HERBAL_MASALA = "Herbal Masala"
AYURVEDIC_PRODUCTS = "Ayurvedic Products"
NUTRACEUTICAL_PRODUCTS = "Nutraceutical Products"

_AYURVEDIC_PRODUCT_IDS = {
    "8471325999293",  # Vajrashakti
    "8475914043581",  # Arjuna Plus
    "8310135521469",  # Himalayan Shilajit Drops
}

# Bundles/kits (e.g. Mardshakti Kit, Gut & Detox Bundle, Mind & Lifestyle
# Balance Bundle) are combinations of other single products, not a product
# in their own right -- excluded outright from Categories and Products
# (`_is_bundle_or_kit`, applied in `_fetch_all`) per business request
# 2026-11-28, rather than given their own bucket. Their underlying ImsItem/
# ledger rows are untouched; they just no longer appear in the catalogue.
_BUNDLE_OR_KIT_WORDS = ("kit", "bundle", "combo")


def _is_bundle_or_kit(title: str) -> bool:
    lowered = title.lower()
    return any(word in lowered for word in _BUNDLE_OR_KIT_WORDS)


def _ims_bucket(product_id: str | None, shopify_product_type: str) -> str:
    if product_id in _AYURVEDIC_PRODUCT_IDS:
        return AYURVEDIC_PRODUCTS
    if shopify_product_type == HERBAL_MASALA:
        return HERBAL_MASALA
    return NUTRACEUTICAL_PRODUCTS


# Exact, hand-confirmed hierarchy for the IMS Categories page (Category ->
# group -> SKU). A "group" is a flavour for Herbal Masala (one Shopify
# product, three flavours encoded in its variants) and a product for
# Ayurvedic/Nutraceutical. Packaging text is preserved exactly as supplied
# by the business, not reinterpreted from Shopify's own variant titles
# (e.g. Beauty Gummies' second SKU is "2 Jars" here even though
# Shopify's variant title says "2 Jars+2 Free" -- same SKU, business's own
# wording). Every SKU below was confirmed live against Shopify on
# 2026-11-17: all 43 exist with these exact codes, nothing invented.
CURATED_CATALOG: dict[str, list[dict[str, Any]]] = {
    HERBAL_MASALA: [
        {
            "name": "Paan Flavour",
            "skus": [("AW-HM-PN-60", "1 Outer"), ("AW-HM-PN-120", "2 Outers"), ("AW-HM-PN-180", "3 Outers")],
        },
        {
            "name": "Gutka Flavour",
            "skus": [("AW-HM-CR-60", "1 Outer"), ("AW-HM-CR-120", "2 Outers"), ("AW-HM-CR-180", "3 Outers")],
        },
        {
            "name": "Royal Tobacco Flavour",
            "skus": [("AW-HM-RG-60", "1 Outer"), ("AW-HM-RG-120", "2 Outers"), ("AW-HM-RG-180", "3 Outers")],
        },
    ],
    AYURVEDIC_PRODUCTS: [
        {
            "name": "Arjuna Plus Tablets",
            "skus": [("ARJ-PLS-30", "1 Bottle"), ("ARJ-PLS-60", "2 Bottles"), ("ARJ-PLS-90", "3 Bottles")],
        },
        {
            "name": "Vajrashakti Capsules",
            "skus": [("VJR-SKT-30", "1 Bottle"), ("VJR-SKT-60", "2 Bottles"), ("VJR-SKT-90", "3 Bottles")],
        },
        {
            "name": "Himalayan Shilajit Drops",
            "skus": [("AW-HS-DP-30", "1 Bottle"), ("AW-HS-DP-60", "2 Bottles")],
        },
    ],
    NUTRACEUTICAL_PRODUCTS: [
        {"name": "Sleep Gummies (30)", "skus": [("AW-SG-GM-30", "1 Jar")]},
        {"name": "Sleep Gummies (100)", "skus": [("AW-SG-GM-100", "1 Jar")]},
        {
            "name": "Beauty Gummies",
            "skus": [("AW-BV-GM-30", "1 Jar"), ("AW-BV-GM-60", "2 Jars")],
        },
        {
            "name": "Lung Care Tablets",
            "skus": [("AW-LC-TB-30", "1 Bottle"), ("AW-LC-TB-60", "2 Bottles"), ("AW-LC-TB-90", "3 Bottles")],
        },
        {
            "name": "Liver Care Tablets",
            "skus": [("AW-LD-TB-30", "1 Bottle"), ("AW-LD-TB-60", "2 Bottles"), ("AW-LD-TB-90", "3 Bottles")],
        },
        {
            "name": "Immune Care Tablets",
            "skus": [("AW-IC-TB-30", "1 Bottle"), ("AW-IC-TB-60", "2 Bottles"), ("AW-IC-TB-90", "3 Bottles")],
        },
        {
            "name": "Gut Fuel Capsules",
            "skus": [("AW-GF-CP-30", "1 Bottle"), ("AW-GF-CP-60", "2 Bottles"), ("AW-GF-CP-90", "3 Bottles")],
        },
        {
            "name": "Dia Shield Tablets",
            "skus": [("AW-DS-TB-20", "1 Bottle"), ("AW-DS-TB-40", "2 Bottles"), ("AW-DS-TB-60", "3 Bottles")],
        },
        {
            "name": "Calcium + Vitamins",
            "skus": [("AW-CV-TB-30", "1 Bottle"), ("AW-CV-TB-60", "2 Bottles"), ("AW-CV-TB-90", "3 Bottles")],
        },
        {
            "name": "Brain Fuel Capsules",
            "skus": [("AW-BF-CP-30", "1 Bottle"), ("AW-BF-CP-60", "2 Bottles"), ("AW-BF-CP-90", "3 Bottles")],
        },
    ],
}

# Hand-confirmed exclusions from the three curated buckets above, reported
# by the Categories page separately rather than guessed into a bucket.
# Bundles/kits are excluded entirely (see `_is_bundle_or_kit`), not listed
# here -- kept as a mechanism in case a future single-SKU product needs
# the same "don't guess, ask" treatment.
UNCLASSIFIED_SKUS: dict[str, str] = {}

# Bundles and kits are not products of the IMS: they are not in the curated
# catalogue and are not stocked as such, so they are left out of the stock
# overview, pickers, dashboard and history (their rows stay in the database).
BUNDLE_SKUS = frozenset({"GTDT-BDL1", "SHJT-VJR-1"})


# SKUs no longer listed as a pack size but still belonging to a product, so old
# orders and any stock held on them keep their product: SKU -> (listed SKU of
# that product, sort rank, packaging label).
RETIRED_SKUS: dict[str, tuple[str, int, str]] = {
    "AW-SG-GM-60": ("AW-SG-GM-30", 1, "2 Jars"),
    "AW-SG-GM-90": ("AW-SG-GM-30", 2, "3 Jars"),
}


def flavour_skus() -> frozenset[str]:
    """SKUs of the three Herbal Masala flavours."""
    return frozenset(
        sku for group in CURATED_CATALOG[HERBAL_MASALA] for sku, _ in group["skus"]
    )


def is_bundle(name: str | None, sku: str | None = None, category: str | None = None) -> bool:
    """True for a listing the IMS does not stock: a bundle / kit / combo (the
    catalogue's own title rule `_is_bundle_or_kit`, the known bundle SKUs and
    the Kits & Combos category), or a Herbal Masala listing that is not one of
    the three flavours (the generic listing and "Bulk Order"). SQL form:
    `ims_service.bundle_condition`."""
    if "herbal masala" in (name or "").lower() and (sku or "") not in flavour_skus():
        return True
    return bool(
        (sku or "").strip().upper() in BUNDLE_SKUS
        or _is_bundle_or_kit(name or "")
        or "combo" in (category or "").lower()
    )


# ------------------------------------------------------------ product grouping
# Stock is stored per Shopify variant, but the IMS shows and counts it per
# PRODUCT: every pack size of a product is one line with one quantity. A
# "product" is the curated group above (so Herbal Masala flavours stay apart);
# anything not curated is its whole Shopify product.
_CURATED_BY_SKU: dict[str, tuple[str, int]] = {
    sku: (f"{HERBAL_MASALA} — {group['name']}" if category == HERBAL_MASALA else group["name"], rank)
    for category, groups in CURATED_CATALOG.items()
    for group in groups
    for rank, (sku, _) in enumerate(group["skus"])
}
for _sku, (_anchor, _rank, _) in RETIRED_SKUS.items():
    _CURATED_BY_SKU[_sku] = (_CURATED_BY_SKU[_anchor][0], _rank)


def product_name(label: str, sku: str | None) -> str:
    """The pack-free product name for a stored variant label."""
    curated = _CURATED_BY_SKU.get(sku or "")
    return curated[0] if curated else label.split(" — ")[0]


def product_key(shopify_product_id: str | None, sku: str | None) -> str:
    curated = _CURATED_BY_SKU.get(sku or "")
    return f"curated:{curated[0]}" if curated else f"shopify:{shopify_product_id}"


def pack_rank(sku: str | None) -> int:
    """Sort order inside one product; the lowest rank represents it."""
    curated = _CURATED_BY_SKU.get(sku or "")
    return curated[1] if curated else len(_CURATED_BY_SKU)


def curated_skus_matching(needle: str) -> list[str]:
    """SKUs whose curated product name contains `needle` (that name is not
    stored on the item, so a database search cannot see it)."""
    needle = needle.strip().lower()
    return [sku for sku, (name, _) in _CURATED_BY_SKU.items() if needle in name.lower()]


def product_choices(products: list[dict[str, Any]], q: str | None = None) -> list[dict[str, Any]]:
    """One pickable entry per product. `variant_id` is the variant new stock is
    recorded against; `variant_ids` are all of the product's variants."""
    grouped: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = {}
    for p in products:
        for v in p["variants"]:
            grouped.setdefault(product_key(p["product_id"], v["sku"]), []).append((p, v))
    needle = (q or "").strip().lower()
    out = []
    for key, members in grouped.items():
        members.sort(key=lambda m: pack_rank(m[1]["sku"]))
        product, variant = members[0]
        name = product_name(product["title"] or "", variant["sku"])
        if needle:
            hay = [name, product["category"]] + [
                f"{p['title'] or ''} {v['sku'] or ''} {v['title'] or ''} {v['barcode'] or ''}"
                for p, v in members
            ]
            if not any(needle in h.lower() for h in hay):
                continue
        out.append(
            {
                "product_key": key,
                "product_id": product["product_id"],
                "variant_id": variant["variant_id"],
                "variant_ids": [v["variant_id"] for _, v in members],
                "label": name,
                "sku": variant["sku"],
                "sku_missing": variant["sku_missing"],
                "category": product["category"],
                "image_url": variant["image_url"],
                "barcode": variant["barcode"],
            }
        )
    return out


@dataclass
class CatalogSnapshot:
    products: list[dict[str, Any]]
    fetched_at: float
    truncated: bool = False
    pages: int = 0


@dataclass
class _Cache:
    snapshot: CatalogSnapshot | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


_cache = _Cache()


def clear_cache() -> None:
    _cache.snapshot = None


def _status(product: dict[str, Any]) -> str:
    status = product.get("status")
    return str(getattr(status, "value", status) or "").lower()


def is_placeholder_sku(variant: dict[str, Any]) -> bool:
    """An OMS `ProductVariant` always has a real, non-null SKU (it's a
    NOT NULL, unique DB column) -- unlike a raw Shopify variant payload,
    there is no "missing SKU" case to detect here. Kept (always False) so
    every existing caller of the `sku_missing` field keeps working."""
    return False


def _slim_product(product: Product) -> dict[str, Any]:
    variants = [
        {
            "variant_id": pv.shopify_variant_id or f"pv:{pv.id}",
            "sku": pv.sku,
            "sku_missing": False,
            "title": pv.title_override or pv.title,
            "barcode": None,
            "image_url": None,
            "price": str(pv.price) if pv.price is not None else None,
        }
        for pv in product.variants
    ]
    product_id = product.shopify_product_id or str(product.id)
    return {
        "product_id": product_id,
        "title": product.title_override or product.title,
        "category": _ims_bucket(product_id, (product.product_type or "").strip()),
        "vendor": None,
        "status": _status({"status": product.status}),
        "image_url": product.image_url,
        "variants": variants,
    }


async def _fetch_all(session: AsyncSession) -> CatalogSnapshot:
    products = (
        (
            await session.execute(
                select(Product).options(selectinload(Product.variants)).order_by(Product.title)
            )
        )
        .scalars()
        .all()
    )
    return CatalogSnapshot(
        products=[
            _slim_product(p) for p in products if not _is_bundle_or_kit(p.title_override or p.title)
        ],
        fetched_at=time.time(),
        truncated=False,
        pages=1,
    )


async def _manual_products(session: AsyncSession) -> list[dict[str, Any]]:
    """Products added by hand in the IMS (manual SKUs the OMS catalogue does not
    have). SKUs entered under one product name are one product."""
    if not await table_exists(session, ImsSku.id):
        return []
    rows = await session.execute(
        select(ImsSku)
        .where(ImsSku.source == SOURCE_MANUAL, ImsSku.catalog_variant_id.is_(None))
        .order_by(ImsSku.created_at, ImsSku.sku_key)
    )
    products: dict[str, dict[str, Any]] = {}
    for row in rows.scalars():
        product_id = f"ims:{row.name.strip().casefold()}"[:255]
        product = products.setdefault(
            product_id,
            {
                "product_id": product_id,
                "title": row.name.strip(),
                "category": row.category or NUTRACEUTICAL_PRODUCTS,
                "vendor": None,
                "status": "active",
                "image_url": None,
                "variants": [],
            },
        )
        product["variants"].append(
            {
                "variant_id": f"ims:{row.sku_key}",
                "sku": row.sku,
                "sku_missing": False,
                "title": "",
                "barcode": None,
                "image_url": None,
                "price": None,
            }
        )
    return list(products.values())


async def get_catalog(
    session: AsyncSession, *, refresh: bool = False, include_manual: bool = True
) -> CatalogSnapshot:
    """The OMS catalogue (cached) plus, unless `include_manual` is off, the
    products added in the IMS (read every time, so a new one shows at once)."""
    snap = await _oms_catalog(session, refresh=refresh)
    manual = await _manual_products(session) if include_manual else []
    return replace(snap, products=[*snap.products, *manual]) if manual else snap


async def _oms_catalog(session: AsyncSession, *, refresh: bool) -> CatalogSnapshot:
    ttl = settings.IMS_CATALOG_CACHE_SECONDS
    snap = _cache.snapshot
    if not refresh and snap is not None and time.time() - snap.fetched_at < ttl:
        return snap
    async with _cache.lock:
        snap = _cache.snapshot
        if not refresh and snap is not None and time.time() - snap.fetched_at < ttl:
            return snap
        _cache.snapshot = await _fetch_all(session)
        return _cache.snapshot


def filter_products(
    products: list[dict[str, Any]],
    *,
    q: str | None = None,
    category: str | None = None,
    status: str | None = None,
    missing_sku: bool | None = None,
) -> list[dict[str, Any]]:
    needle = (q or "").strip().lower()
    out = []
    for p in products:
        if category and p["category"] != category:
            continue
        if status and p["status"] != status.lower():
            continue
        if missing_sku is True and not any(v["sku_missing"] for v in p["variants"]):
            continue
        if missing_sku is False and any(v["sku_missing"] for v in p["variants"]):
            continue
        if needle:
            hay = [p["title"] or "", p["category"]] + [
                f"{v['sku'] or ''} {v['title'] or ''} {v['barcode'] or ''}" for v in p["variants"]
            ]
            if not any(needle in h.lower() for h in hay):
                continue
        out.append(p)
    return out


def catalog_stats(products: list[dict[str, Any]]) -> dict[str, Any]:
    active = [p for p in products if p["status"] == "active"]
    return {
        "active_products": len(active),
        "total_products": len(products),
        "categories": len({p["category"] for p in active}),
        "total_skus": sum(len(p["variants"]) for p in active),
        "missing_sku_variants": sum(
            1 for p in products for v in p["variants"] if v["sku_missing"]
        ),
    }


def find_variant(
    products: list[dict[str, Any]], variant_id: str
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    for p in products:
        for v in p["variants"]:
            if v["variant_id"] == variant_id:
                return p, v
    return None


def variant_label(product: dict[str, Any], variant: dict[str, Any]) -> str:
    title = (variant.get("title") or "").strip()
    if not title or title.lower() == "default title":
        return product["title"] or ""
    return f"{product['title']} — {title}"


async def sync_item_labels(session: AsyncSession) -> dict[str, Any]:
    """Refresh the catalogue, then update only the descriptive labels of
    already-registered finished-goods items. Quantities are never touched."""
    snap = await get_catalog(session, refresh=True)
    index = {v["variant_id"]: (p, v) for p in snap.products for v in p["variants"]}
    items = (
        (await session.execute(select(ImsItem).where(ImsItem.kind == KIND_FINISHED)))
        .scalars()
        .all()
    )
    updated = missing = 0
    for item in items:
        hit = index.get(item.shopify_variant_id or "")
        if hit is None:
            missing += 1
            continue
        product, variant = hit
        label, sku, category = variant_label(product, variant), variant["sku"], product["category"]
        if (item.name, item.sku, item.category) != (label, sku, category):
            item.name, item.sku, item.category = label, sku, category
            updated += 1
    await session.commit()
    return {
        "products": len(snap.products),
        "registered_items": len(items),
        "labels_updated": updated,
        "not_found_in_shopify": missing,
        "truncated": snap.truncated,
        "pages": snap.pages,
    }
