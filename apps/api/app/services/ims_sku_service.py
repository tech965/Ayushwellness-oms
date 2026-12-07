"""IMS SKU Management: the registry of SKUs the IMS works with.

* Fetching copies the OMS catalogue's active SKUs into the registry. It adds
  what is missing and refreshes the label of SKUs it fetched before, but it
  NEVER changes whether a SKU is active, never deletes a row and never touches
  stock, orders or the catalogue.
* A manual SKU that later shows up in the catalogue is linked to it, not
  duplicated, and keeps the name it was given.
* Deactivating stops new stock being recorded for the SKU and removes it from
  active reports. History is untouched.
* A SKU that is not in the registry at all is NOT blocked: only an explicit
  deactivation blocks, so nothing stops working before the first fetch.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    ConflictError,
    NotFoundError,
    ServiceUnavailableError,
    ValidationError,
)
from app.db.tables import table_exists
from app.models.auth import User
from app.models.ims_sku import SOURCE_MANUAL, SOURCE_SYNCED, ImsSku
from app.services import ims_catalog
from app.services.audit_service import AuditService

SKU_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/\-]{0,119}$")
MAX_NAME = 300


def sku_key(value: str | None) -> str:
    return (value or "").strip().casefold()


def sku_dict(row: ImsSku) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "sku": row.sku,
        "name": row.name,
        "category": row.category,
        "source": row.source,
        "is_active": row.is_active,
        "in_catalogue": row.catalog_variant_id is not None,
        "last_synced_at": row.last_synced_at.isoformat() if row.last_synced_at else None,
        "status_changed_at": row.status_changed_at.isoformat() if row.status_changed_at else None,
        "status_reason": row.status_reason,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


async def table_ready(session: AsyncSession) -> bool:
    """False when the SKU registry migration has not been applied to this database.
    Any other database error is raised, so a stock restriction is never skipped
    just because it could not be read."""
    return await table_exists(session, ImsSku.id)


async def require_table(session: AsyncSession) -> None:
    if not await table_ready(session):
        raise ServiceUnavailableError(
            "SKU Management has not been set up on this database yet. "
            "Run the database migrations (up to d2f6b8a1c4e7)."
        )


async def registry(session: AsyncSession) -> dict[str, ImsSku]:
    """Every registered SKU by lower-case code (empty before the migration)."""
    if not await table_ready(session):
        return {}
    rows = (await session.execute(select(ImsSku))).scalars().all()
    return {r.sku_key: r for r in rows}


async def inactive_keys(session: AsyncSession) -> frozenset[str]:
    """Lower-case codes of deactivated SKUs: the only ones that are blocked.
    Empty before the migration, so stock and reports work as they did."""
    if not await table_ready(session):
        return frozenset()
    rows = await session.execute(select(ImsSku.sku_key).where(ImsSku.is_active.is_(False)))
    return frozenset(rows.scalars())


class ImsSkuService:
    def __init__(self, session: AsyncSession, actor: User | None = None) -> None:
        self.session = session
        self.actor = actor

    async def _audit(self, action: str, row_id: Any, data: dict[str, Any]) -> None:
        await AuditService(self.session).record(
            user=self.actor,
            action=action,
            entity_type="ims_sku",
            entity_id=str(row_id),
            new_value=data,
        )

    # ---------------------------------------------------------------- read
    async def list(
        self,
        *,
        q: str | None = None,
        source: str | None = None,
        status: str | None = None,
        page: int = 1,
        page_size: int = 25,
    ) -> dict[str, Any]:
        if source not in (None, SOURCE_SYNCED, SOURCE_MANUAL):
            raise ValidationError("source must be 'synced' or 'manual'.")
        if status not in (None, "active", "inactive"):
            raise ValidationError("status must be 'active' or 'inactive'.")
        conditions = []
        if source:
            conditions.append(ImsSku.source == source)
        if status:
            conditions.append(ImsSku.is_active.is_(status == "active"))
        if q and q.strip():
            like = f"%{q.strip()}%"
            conditions.append(or_(ImsSku.sku.ilike(like), ImsSku.name.ilike(like)))
        total = await self.session.scalar(
            select(func.count()).select_from(ImsSku).where(*conditions)
        )
        rows = (
            await self.session.execute(
                select(ImsSku)
                .where(*conditions)
                .order_by(ImsSku.sku_key)
                .limit(page_size)
                .offset((page - 1) * page_size)
            )
        ).scalars()
        counts = dict(
            (
                await self.session.execute(
                    select(ImsSku.is_active, func.count()).group_by(ImsSku.is_active)
                )
            ).all()
        )
        last = await self.session.scalar(select(func.max(ImsSku.last_synced_at)))
        return {
            "items": [sku_dict(r) for r in rows],
            "total_items": total or 0,
            "page": page,
            "page_size": page_size,
            "summary": {
                "active": counts.get(True, 0),
                "inactive": counts.get(False, 0),
                "last_synced_at": last.isoformat() if last else None,
            },
        }

    # --------------------------------------------------------------- write
    @staticmethod
    def validate_code(raw: str) -> str:
        code = (raw or "").strip()
        if not SKU_PATTERN.match(code):
            raise ValidationError(
                "A SKU code must start with a letter or number and use only letters, "
                "numbers, '-', '_', '.' or '/' (up to 120 characters, no spaces)."
            )
        return code

    async def _catalogue(self) -> dict[str, tuple[dict[str, Any], dict[str, Any]]]:
        snap = await ims_catalog.get_catalog(self.session, include_manual=False)
        found: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
        for product in ims_catalog.filter_products(snap.products, status="active"):
            for variant in product["variants"]:
                key = sku_key(variant.get("sku"))
                if key and not variant.get("sku_missing"):
                    found.setdefault(key, (product, variant))
        return found

    async def create(self, sku: str, name: str, category: str | None = None) -> dict[str, Any]:
        code = self.validate_code(sku)
        label = (name or "").strip()
        if not label or len(label) > MAX_NAME:
            raise ValidationError(f"A product name of 1 to {MAX_NAME} characters is required.")
        existing = (
            await self.session.execute(select(ImsSku).where(ImsSku.sku_key == sku_key(code)))
        ).scalar_one_or_none()
        if existing is not None:
            raise ConflictError(f"SKU {existing.sku} is already registered.")
        now = datetime.now(UTC)
        hit = (await self._catalogue()).get(sku_key(code))
        if hit is not None:
            # It is already a catalogue SKU: register it as one rather than as
            # a second, manual copy with a different name.
            product, variant = hit
            row = ImsSku(
                sku=variant["sku"],
                sku_key=sku_key(variant["sku"]),
                name=ims_catalog.variant_label(product, variant),
                category=product["category"],
                source=SOURCE_SYNCED,
                catalog_product_id=product["product_id"],
                catalog_variant_id=variant["variant_id"],
                last_synced_at=now,
                created_by=self.actor.id if self.actor else None,
                updated_by=self.actor.id if self.actor else None,
            )
        else:
            if ims_catalog.is_bundle(label, code):
                raise ValidationError(
                    "Bundles, kits, combos and new Herbal Masala listings are not stocked "
                    "in the IMS, so a product with this name would be hidden."
                )
            taken = ims_catalog.product_choices([p for p, _ in (await self._catalogue()).values()])
            if any(c["label"].casefold() == label.casefold() for c in taken):
                raise ConflictError(f"{label} is already a product. Pick it in Add / Remove stock.")
            row = ImsSku(
                sku=code,
                sku_key=sku_key(code),
                name=label,
                category=(category or "").strip() or None,
                source=SOURCE_MANUAL,
                created_by=self.actor.id if self.actor else None,
                updated_by=self.actor.id if self.actor else None,
            )
        self.session.add(row)
        try:
            await self.session.flush()
        except IntegrityError:
            await self.session.rollback()
            raise ConflictError(f"SKU {code} is already registered.") from None
        await self._audit(
            "ims.sku_created",
            row.id,
            {"sku": row.sku, "name": row.name, "source": row.source},
        )
        await self.session.commit()
        return {**sku_dict(row), "matched_catalogue": hit is not None}

    async def set_status(
        self, sku_id: uuid.UUID, *, is_active: bool, reason: str | None = None
    ) -> dict[str, Any]:
        row = await self.session.get(ImsSku, sku_id)
        if row is None:
            raise NotFoundError("SKU not found.")
        if row.is_active == is_active:
            return {**sku_dict(row), "changed": False}
        row.is_active = is_active
        row.status_changed_at = datetime.now(UTC)
        row.status_reason = (reason or "").strip()[:500] or None
        row.updated_by = self.actor.id if self.actor else None
        await self._audit(
            "ims.sku_activated" if is_active else "ims.sku_deactivated",
            row.id,
            {"sku": row.sku, "is_active": is_active, "reason": row.status_reason},
        )
        await self.session.commit()
        return {**sku_dict(row), "changed": True}

    async def sync(self) -> dict[str, Any]:
        """Fetch the catalogue's active SKUs into the registry. Safe to repeat."""
        catalogue = await self._catalogue()
        known = await registry(self.session)
        now = datetime.now(UTC)
        counts = {"created": 0, "linked": 0, "updated": 0, "unchanged": 0}
        for key, (product, variant) in catalogue.items():
            label = ims_catalog.variant_label(product, variant)
            row = known.get(key)
            if row is None:
                row = ImsSku(
                    sku=variant["sku"],
                    sku_key=key,
                    name=label,
                    category=product["category"],
                    source=SOURCE_SYNCED,
                    catalog_product_id=product["product_id"],
                    catalog_variant_id=variant["variant_id"],
                    last_synced_at=now,
                    created_by=self.actor.id if self.actor else None,
                    updated_by=self.actor.id if self.actor else None,
                )
                self.session.add(row)
                counts["created"] += 1
                continue
            row.last_synced_at = now
            if row.source == SOURCE_MANUAL:
                # A manual SKU found in the catalogue: link it, keep its name.
                if row.catalog_variant_id is None:
                    row.catalog_product_id = product["product_id"]
                    row.catalog_variant_id = variant["variant_id"]
                    counts["linked"] += 1
                else:
                    counts["unchanged"] += 1
                continue
            changed = (row.name, row.category, row.catalog_product_id, row.catalog_variant_id) != (
                label,
                product["category"],
                product["product_id"],
                variant["variant_id"],
            )
            if changed:
                row.name, row.category = label, product["category"]
                row.catalog_product_id = product["product_id"]
                row.catalog_variant_id = variant["variant_id"]
                row.updated_by = self.actor.id if self.actor else None
                counts["updated"] += 1
            else:
                counts["unchanged"] += 1
        # Registered synced SKUs the catalogue no longer lists are left as they are.
        counts["not_in_catalogue"] = sum(
            1 for k, r in known.items() if r.source == SOURCE_SYNCED and k not in catalogue
        )
        await self._audit("ims.skus_synced", "catalogue", counts)
        await self.session.commit()
        return {**counts, "catalogue_skus": len(catalogue), "synced_at": now.isoformat()}
