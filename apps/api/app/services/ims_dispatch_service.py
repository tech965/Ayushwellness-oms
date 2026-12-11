"""Direct Distributor Dispatch: goods sent straight to distributors.

Recording a dispatch DEDUCTS the quantities from the source warehouse, exactly
as Stock Overview's "Remove stock" does: the same product-wide draw over its pack
records, the same row locks and the same never-below-zero rule, written to
`ims_ledger` as `outward` movements that carry the dispatch reference. The
dispatch record and its deductions are one transaction: if any product lacks
stock, nothing is saved. It is NOT a transfer, creates no shipment, and never
touches the Warehouse 402 courier automation or any courier integration.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, date, datetime, time, timedelta
from io import BytesIO
from typing import Any

from openpyxl import Workbook
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.exceptions import (
    ConflictError,
    NotFoundError,
    OMSError,
    ServiceUnavailableError,
    ValidationError,
)
from app.core.timezone import IST_OFFSET, ist_today
from app.db.tables import table_exists
from app.models.auth import User
from app.models.ims import ImsExternalParty, ImsItem
from app.models.ims_dispatch import (
    ImsDistributorDispatch,
    ImsDistributorDispatchInvoice,
    ImsDistributorDispatchLine,
)
from app.models.inventory_architecture import Warehouse
from app.services.audit_service import AuditService
from app.services.ims_reports import _write_sheet
from app.services.ims_service import IMSService

EXPORT_CAP = 5000
# A dispatch can be recorded slightly ahead of the server clock (device clock
# drift), but not for a future day.
FUTURE_SLACK = timedelta(minutes=10)
MAX_INVOICE_BYTES = 10 * 1024 * 1024
INVOICE_TYPES = "PDF, JPG, PNG or WEBP"
DEFAULT_UNIT = "Units"


def _key(name: str | None) -> str:
    return " ".join((name or "").split()).casefold()


def _clean(value: str | None) -> str | None:
    value = " ".join((value or "").split())
    return value or None


def _ist_day_start_utc(day: date) -> datetime:
    return datetime.combine(day, time.min, tzinfo=UTC) - IST_OFFSET


def _as_utc(value: datetime) -> datetime:
    """A time without a zone is what the user saw on an IST clock."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC) - IST_OFFSET
    return value.astimezone(UTC)


def _new_reference() -> str:
    return f"DDH-{ist_today():%Y%m%d}-{uuid.uuid4().hex[:8].upper()}"


def invoice_type(content: bytes) -> str | None:
    """The file's real type from its first bytes (the browser's claim is ignored)."""
    if content.startswith(b"%PDF-"):
        return "application/pdf"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"
    return None


def safe_filename(name: str | None, content_type: str) -> str:
    ext = {"application/pdf": ".pdf", "image/png": ".png", "image/jpeg": ".jpg",
           "image/webp": ".webp"}[content_type]
    stem = re.sub(r"[^A-Za-z0-9._ -]+", "_", (name or "").rsplit("/", 1)[-1].rsplit("\\", 1)[-1])
    stem = stem.strip(" ._")[:120] or "invoice"
    lower = stem.lower()
    if lower.endswith(ext) or (ext == ".jpg" and lower.endswith(".jpeg")):
        return stem
    return f"{stem}{ext}"


def check_invoice(filename: str | None, content: bytes) -> tuple[str, str]:
    """(safe filename, content type) of an acceptable invoice file, else a 422."""
    if not content:
        raise ValidationError("The invoice file is empty.")
    if len(content) > MAX_INVOICE_BYTES:
        raise ValidationError("The invoice file is larger than 10 MB.")
    kind = invoice_type(content)
    if kind is None:
        raise ValidationError(f"Upload the invoice as a {INVOICE_TYPES} file.")
    return safe_filename(filename, kind), kind


async def require_table(session: AsyncSession) -> None:
    if not await table_exists(session, ImsDistributorDispatchInvoice.id):
        raise ServiceUnavailableError(
            "Direct Distributor Dispatch has not been set up on this database yet. "
            "Run the database migrations (up to c7f1a3e5b9d2)."
        )


class DispatchService:
    def __init__(self, session: AsyncSession, actor: User | None = None) -> None:
        self.session = session
        self.actor = actor

    # ------------------------------------------------------------ helpers
    async def _warehouses(self) -> dict[uuid.UUID, Warehouse]:
        rows = (await self.session.execute(select(Warehouse))).scalars()
        return {w.id: w for w in rows}

    async def _names(self, ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
        if not ids:
            return {}
        rows = await self.session.execute(select(User.id, User.name).where(User.id.in_(ids)))
        return dict(rows.all())

    async def _invoices(self, ids: list[uuid.UUID]) -> dict[uuid.UUID, dict[str, Any]]:
        """Invoice details (never the file itself) for these dispatches."""
        if not ids:
            return {}
        inv = ImsDistributorDispatchInvoice
        rows = await self.session.execute(
            select(
                inv.dispatch_id, inv.filename, inv.content_type, inv.size_bytes, inv.uploaded_at
            ).where(inv.dispatch_id.in_(ids))
        )
        return {
            r.dispatch_id: {
                "filename": r.filename,
                "content_type": r.content_type,
                "size_bytes": r.size_bytes,
                "uploaded_at": r.uploaded_at.isoformat() if r.uploaded_at else None,
            }
            for r in rows
        }

    @staticmethod
    def _dict(
        d: ImsDistributorDispatch,
        whs: dict[uuid.UUID, Warehouse],
        names: dict[uuid.UUID, str],
        invoices: dict[uuid.UUID, dict[str, Any]],
    ) -> dict[str, Any]:
        w = whs.get(d.source_warehouse_id)
        return {
            "id": str(d.id),
            "reference_no": d.reference_no,
            "dispatched_at": _as_utc(d.dispatched_at).isoformat(),
            "source_warehouse": {
                "id": str(d.source_warehouse_id),
                "code": w.code if w else None,
                "name": w.name if w else None,
            },
            "distributor_name": d.distributor_name,
            "document_no": d.document_no,
            # False only for records saved before dispatches deducted stock.
            "stock_deducted": d.stock_deducted,
            "invoice": invoices.get(d.id),
            "notes": d.notes,
            "created_by": names.get(d.created_by) if d.created_by else None,
            "created_at": d.created_at.isoformat() if d.created_at else None,
            "updated_at": d.updated_at.isoformat() if d.updated_at else None,
            "product_count": len(d.lines),
            "total_quantity": sum(line.quantity for line in d.lines),
            "lines": [
                {
                    "line_no": line.line_no,
                    "item_id": str(line.item_id) if line.item_id else None,
                    "product_name": line.product_name,
                    "sku": line.sku,
                    "unit": line.unit,
                    "quantity": line.quantity,
                }
                for line in d.lines
            ],
        }

    async def _render(self, rows: list[ImsDistributorDispatch]) -> list[dict[str, Any]]:
        whs = await self._warehouses()
        names = await self._names({r.created_by for r in rows if r.created_by})
        invoices = await self._invoices([r.id for r in rows])
        return [self._dict(r, whs, names, invoices) for r in rows]

    def _conditions(
        self,
        *,
        q: str | None,
        warehouse_id: uuid.UUID | None,
        distributor: str | None,
        date_from: date | None,
        date_to: date | None,
    ) -> list[Any]:
        if date_from and date_to and date_from > date_to:
            raise ValidationError("The start date must be on or before the end date.")
        D, L = ImsDistributorDispatch, ImsDistributorDispatchLine
        conds: list[Any] = []
        if warehouse_id:
            conds.append(D.source_warehouse_id == warehouse_id)
        if distributor and _key(distributor):
            conds.append(D.distributor_key == _key(distributor))
        if date_from:
            conds.append(D.dispatched_at >= _ist_day_start_utc(date_from))
        if date_to:
            conds.append(D.dispatched_at < _ist_day_start_utc(date_to + timedelta(days=1)))
        if q and q.strip():
            like = f"%{q.strip()}%"
            conds.append(
                or_(
                    D.reference_no.ilike(like),
                    D.document_no.ilike(like),
                    D.distributor_name.ilike(like),
                    D.id.in_(
                        select(L.dispatch_id).where(
                            or_(L.product_name.ilike(like), L.sku.ilike(like))
                        )
                    ),
                )
            )
        return conds

    async def _load(self, dispatch_id: uuid.UUID) -> ImsDistributorDispatch:
        row = (
            await self.session.execute(
                select(ImsDistributorDispatch)
                .where(ImsDistributorDispatch.id == dispatch_id)
                .options(selectinload(ImsDistributorDispatch.lines))
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if row is None:
            raise NotFoundError("Dispatch not found.")
        return row

    # --------------------------------------------------------------- write
    async def create(
        self, data: dict[str, Any], invoice: tuple[str | None, bytes] | None = None
    ) -> dict[str, Any]:
        existing = (
            await self.session.execute(
                select(ImsDistributorDispatch.id).where(
                    ImsDistributorDispatch.idempotency_key == data["idempotency_key"]
                )
            )
        ).scalar_one_or_none()
        if existing is not None:  # a retry or double-click: same record, not a second one
            return await self.get(existing)

        file: tuple[str, str, bytes] | None = None
        if invoice is not None:
            name, kind = check_invoice(*invoice)
            file = (name, kind, invoice[1])

        dispatched_at = _as_utc(data["dispatched_at"])
        if dispatched_at > datetime.now(UTC) + FUTURE_SLACK:
            raise ValidationError("The dispatch date and time cannot be in the future.")

        wh = await self.session.get(Warehouse, data["source_warehouse_id"])
        if wh is None or not wh.is_ims:
            raise ValidationError("Select a valid source warehouse.")
        if not wh.is_active:
            raise ValidationError(f"Warehouse {wh.name} ({wh.code}) is not active.")

        distributor = _clean(data.get("distributor_name"))
        if not distributor:
            raise ValidationError("Distributor name is required.")

        lines = data.get("lines") or []
        if not lines:
            raise ValidationError("Add at least one product.")
        ids = {raw["item_id"] for raw in lines}
        items = {
            i.id: i
            for i in (
                await self.session.execute(select(ImsItem).where(ImsItem.id.in_(ids)))
            ).scalars()
        }
        built: list[ImsDistributorDispatchLine] = []
        for i, raw in enumerate(lines, start=1):
            item = items.get(raw["item_id"])
            if item is None:
                raise ValidationError(f"Row {i}: select a product from the list.")
            unit, qty = _clean(raw.get("unit")) or DEFAULT_UNIT, raw.get("quantity")
            if not isinstance(qty, int) or isinstance(qty, bool) or qty <= 0:
                raise ValidationError(f"Row {i}: quantity must be a whole number above zero.")
            built.append(
                ImsDistributorDispatchLine(
                    line_no=i,
                    item_id=item.id,
                    product_name=item.name,
                    sku=item.sku,
                    unit=unit,
                    quantity=qty,
                )
            )

        row = ImsDistributorDispatch(
            reference_no=_new_reference(),
            idempotency_key=data["idempotency_key"],
            dispatched_at=dispatched_at,
            source_warehouse_id=wh.id,
            distributor_name=distributor,
            distributor_key=_key(distributor),
            document_no=_clean(data.get("document_no")),
            notes=(data.get("notes") or "").strip() or None,
            created_by=self.actor.id if self.actor else None,
            stock_deducted=True,
            lines=built,
        )
        self.session.add(row)
        try:
            await self.session.flush()
            if file:
                self._add_invoice(row.id, *file)
                await self.session.flush()
            moves = await self._deduct_stock(wh, row, items, built)
            await AuditService(self.session).record(
                user=self.actor,
                action="ims.distributor_dispatch_recorded",
                entity_type="ims_distributor_dispatch",
                entity_id=str(row.id),
                new_value={
                    "reference_no": row.reference_no,
                    "warehouse": wh.code,
                    "distributor": distributor,
                    "lines": len(built),
                    "total_quantity": sum(line.quantity for line in built),
                    "invoice": file[0] if file else None,
                    "stock_deducted": moves,
                },
            )
            await self.session.commit()
        except IntegrityError:
            await self.session.rollback()
            raise ValidationError(
                "This dispatch could not be saved. Check the product rows and try again."
            ) from None
        except (OMSError, ValueError):
            # e.g. not enough stock: nothing is saved, no stock moves.
            await self.session.rollback()
            raise
        return await self.get(row.id)

    async def _deduct_stock(
        self,
        wh: Warehouse,
        row: ImsDistributorDispatch,
        items: dict[uuid.UUID, ImsItem],
        lines: list[ImsDistributorDispatchLine],
    ) -> list[dict[str, Any]]:
        """Take each line out of the source warehouse the way Stock Overview's
        "Remove stock" does. Raises ConflictError (nothing saved) when short."""
        ims = IMSService(self.session, self.actor)
        # `_product_items` etc. are the same helpers the stock adjustments use.
        members = {
            item_id: await ims._product_items(items[item_id], include_inactive=True)  # noqa: SLF001
            for item_id in {line.item_id for line in lines}
        }
        locked = await ims._lock_balances(  # noqa: SLF001
            (wh.id, m.id) for ms in members.values() for m in ms
        )
        when = (_as_utc(row.dispatched_at) + IST_OFFSET).strftime("%d-%m-%Y %H:%M")
        note = " · ".join(
            filter(
                None,
                (
                    f"Direct distributor dispatch to {row.distributor_name}",
                    f"doc {row.document_no}" if row.document_no else None,
                    f"dispatched {when} IST",
                ),
            )
        )
        now = datetime.now(UTC)
        moves: list[dict[str, Any]] = []
        for line in lines:
            for part, amount in ims._draw(  # noqa: SLF001
                locked, wh.id, members[line.item_id], line.quantity
            ):
                ims._move(  # noqa: SLF001
                    locked[(wh.id, part.id)], -amount, "outward",
                    item=part, reference_no=row.reference_no, occurred_at=now, notes=note,
                )
                moves.append({"sku": part.sku, "quantity": amount})
        return moves

    def _add_invoice(
        self, dispatch_id: uuid.UUID, filename: str, content_type: str, content: bytes
    ) -> None:
        self.session.add(
            ImsDistributorDispatchInvoice(
                dispatch_id=dispatch_id,
                filename=filename,
                content_type=content_type,
                size_bytes=len(content),
                content=content,
                uploaded_by=self.actor.id if self.actor else None,
            )
        )

    async def attach_invoice(
        self, dispatch_id: uuid.UUID, filename: str | None, content: bytes
    ) -> dict[str, Any]:
        """Add the invoice to a dispatch saved without one. An invoice already
        on file is never replaced, so the history cannot be rewritten."""
        row = await self._load(dispatch_id)
        if await self._invoices([row.id]):
            raise ConflictError("This dispatch already has an invoice.")
        name, kind = check_invoice(filename, content)
        self._add_invoice(row.id, name, kind, content)
        try:
            await self.session.flush()
        except IntegrityError:
            await self.session.rollback()
            raise ConflictError("This dispatch already has an invoice.") from None
        await AuditService(self.session).record(
            user=self.actor,
            action="ims.distributor_dispatch_invoice_added",
            entity_type="ims_distributor_dispatch",
            entity_id=str(row.id),
            new_value={"reference_no": row.reference_no, "invoice": name},
        )
        await self.session.commit()
        return await self.get(row.id)

    # ---------------------------------------------------------------- read
    async def get(self, dispatch_id: uuid.UUID) -> dict[str, Any]:
        return (await self._render([await self._load(dispatch_id)]))[0]

    async def invoice_file(self, dispatch_id: uuid.UUID) -> ImsDistributorDispatchInvoice:
        inv = (
            await self.session.execute(
                select(ImsDistributorDispatchInvoice).where(
                    ImsDistributorDispatchInvoice.dispatch_id == dispatch_id
                )
            )
        ).scalar_one_or_none()
        if inv is None:
            raise NotFoundError("No invoice was uploaded for this dispatch.")
        return inv

    async def list(
        self,
        *,
        q: str | None = None,
        warehouse_id: uuid.UUID | None = None,
        distributor: str | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        page: int = 1,
        page_size: int = 25,
    ) -> dict[str, Any]:
        conds = self._conditions(
            q=q, warehouse_id=warehouse_id, distributor=distributor,
            date_from=date_from, date_to=date_to,
        )
        total = await self.session.scalar(
            select(func.count()).select_from(ImsDistributorDispatch).where(*conds)
        )
        rows = (
            (
                await self.session.execute(
                    select(ImsDistributorDispatch)
                    .where(*conds)
                    .options(selectinload(ImsDistributorDispatch.lines))
                    .order_by(
                        ImsDistributorDispatch.dispatched_at.desc(),
                        ImsDistributorDispatch.created_at.desc(),
                    )
                    .offset((page - 1) * page_size)
                    .limit(page_size)
                )
            )
            .scalars()
            .all()
        )
        return {
            "items": await self._render(list(rows)),
            "total_items": total or 0,
            "page": page,
            "page_size": page_size,
        }

    async def distributors(self) -> list[dict[str, str]]:
        """Names already used on dispatches, plus the IMS external parties, for
        the distributor picker. A new name can always be typed instead."""
        D = ImsDistributorDispatch
        latest = (
            await self.session.execute(
                select(D.distributor_key, D.distributor_name).order_by(D.dispatched_at.desc())
            )
        ).all()
        out: dict[str, dict[str, str]] = {}
        for key, name in latest:
            out.setdefault(key, {"name": name, "source": "dispatch"})
        parties = (
            await self.session.execute(
                select(ImsExternalParty.name).where(ImsExternalParty.is_active.is_(True))
            )
        ).scalars()
        for name in parties:
            out.setdefault(_key(name), {"name": name, "source": "party"})
        return sorted(out.values(), key=lambda r: r["name"].casefold())

    async def export_xlsx(self, **filters: Any) -> bytes:
        conds = self._conditions(**filters)
        rows = (
            (
                await self.session.execute(
                    select(ImsDistributorDispatch)
                    .where(*conds)
                    .options(selectinload(ImsDistributorDispatch.lines))
                    .order_by(ImsDistributorDispatch.dispatched_at.desc())
                    .limit(EXPORT_CAP)
                )
            )
            .scalars()
            .all()
        )
        items = await self._render(list(rows))

        def ist(iso: str) -> str:
            return (datetime.fromisoformat(iso) + IST_OFFSET).strftime("%d-%m-%Y %H:%M")

        def wh(d: dict[str, Any]) -> str:
            w = d["source_warehouse"]
            return f"{w['name']} ({w['code']})" if w["code"] else ""

        lo = f"{filters['date_from']:%d-%m-%Y}" if filters.get("date_from") else "start"
        hi = f"{filters['date_to']:%d-%m-%Y}" if filters.get("date_to") else "today"
        subtitle = (
            f"{lo} to {hi} · Direct distributor dispatches (stock deducted from the warehouse)"
            + (f" · first {EXPORT_CAP} only" if len(items) >= EXPORT_CAP else "")
        )
        wb = Workbook()
        ws = wb.active
        ws.title = "Distributor history"
        _write_sheet(
            ws,
            "Distributor History",
            subtitle,
            ["Dispatched (IST)", "Distributor", "Products", "Total quantity", "Invoice / challan",
             "Invoice file", "Warehouse", "Reference", "Recorded by", "Notes"],
            [
                [ist(d["dispatched_at"]), d["distributor_name"],
                 ", ".join(
                     f"{x['product_name']} × {x['quantity']}" for x in d["lines"]
                 ),
                 d["total_quantity"], d["document_no"] or "",
                 d["invoice"]["filename"] if d["invoice"] else "", wh(d), d["reference_no"],
                 d["created_by"] or "", d["notes"] or ""]
                for d in items
            ],
        )
        _write_sheet(
            wb.create_sheet("Products"),
            "Dispatched products",
            subtitle,
            ["Dispatched (IST)", "Distributor", "Product", "SKU", "Quantity",
             "Warehouse", "Invoice / challan", "Reference"],
            [
                [ist(d["dispatched_at"]), d["distributor_name"], line["product_name"],
                 line["sku"] or "", line["quantity"], wh(d),
                 d["document_no"] or "", d["reference_no"]]
                for d in items
                for line in d["lines"]
            ],
        )
        buf = BytesIO()
        wb.save(buf)
        return buf.getvalue()
