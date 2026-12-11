"""Direct Distributor Dispatch API.

Read with `ims.read`; record with `ims.stock.write`. Recording a dispatch deducts
the stock from the source warehouse (rejected, with nothing saved, if any product
is short). It is not a transfer and never touches courier integrations.
"""

from __future__ import annotations

import uuid
from datetime import date
from urllib.parse import quote

import pydantic
from fastapi import APIRouter, Depends, File, Form, Query, UploadFile
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ValidationError
from app.db.session import get_db
from app.dependencies.auth import require_permission
from app.models.auth import User
from app.schemas.ims_dispatch import DispatchCreate
from app.schemas.response import ApiResponse
from app.services.ims_dispatch_service import (
    MAX_INVOICE_BYTES,
    DispatchService,
    require_table,
)

READ = "ims.read"
WRITE = "ims.stock.write"


async def _ready(
    session: AsyncSession = Depends(get_db), _: User = Depends(require_permission(READ))
) -> None:
    await require_table(session)


router = APIRouter(dependencies=[Depends(_ready)])


async def _read_invoice(file: UploadFile | None) -> tuple[str | None, bytes] | None:
    if file is None or not file.filename:
        return None
    # One byte over the limit is enough to reject it without reading a huge upload.
    return file.filename, await file.read(MAX_INVOICE_BYTES + 1)


@router.get("", response_model=ApiResponse[dict])
async def list_dispatches(
    q: str | None = Query(default=None, max_length=120),
    warehouse_id: uuid.UUID | None = None,
    distributor: str | None = Query(default=None, max_length=255),
    date_from: date | None = None,
    date_to: date | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=200),
    session: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission(READ)),
) -> ApiResponse[dict]:
    data = await DispatchService(session, user).list(
        q=q, warehouse_id=warehouse_id, distributor=distributor,
        date_from=date_from, date_to=date_to, page=page, page_size=page_size,
    )
    return ApiResponse(data=data)


@router.post("", response_model=ApiResponse[dict], status_code=201)
async def create_dispatch(
    payload: str = Form(..., description="The dispatch as JSON (DispatchCreate)."),
    invoice: UploadFile | None = File(default=None),
    session: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission(WRITE)),
) -> ApiResponse[dict]:
    """Multipart: `payload` (JSON) and an optional `invoice` file (PDF/JPG/PNG/WEBP)."""
    try:
        body = DispatchCreate.model_validate_json(payload)
    except pydantic.ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(p) for p in first.get("loc", ()))
        message = f"{where}: {first.get('msg')}" if where else first.get("msg")
        raise ValidationError(message) from None
    data = await DispatchService(session, user).create(
        body.model_dump(), await _read_invoice(invoice)
    )
    return ApiResponse(data=data)


@router.get("/distributors", response_model=ApiResponse[dict])
async def distributor_options(
    session: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission(READ)),
) -> ApiResponse[dict]:
    return ApiResponse(data={"items": await DispatchService(session, user).distributors()})


@router.get("/export")
async def export_dispatches(
    q: str | None = Query(default=None, max_length=120),
    warehouse_id: uuid.UUID | None = None,
    distributor: str | None = Query(default=None, max_length=255),
    date_from: date | None = None,
    date_to: date | None = None,
    session: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission(READ)),
) -> Response:
    content = await DispatchService(session, user).export_xlsx(
        q=q, warehouse_id=warehouse_id, distributor=distributor,
        date_from=date_from, date_to=date_to,
    )
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="ims-distributor-history.xlsx"'},
    )


@router.get("/{dispatch_id}", response_model=ApiResponse[dict])
async def get_dispatch(
    dispatch_id: uuid.UUID,
    session: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission(READ)),
) -> ApiResponse[dict]:
    return ApiResponse(data=await DispatchService(session, user).get(dispatch_id))


@router.get("/{dispatch_id}/invoice")
async def view_invoice(
    dispatch_id: uuid.UUID,
    session: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission(READ)),
) -> Response:
    inv = await DispatchService(session, user).invoice_file(dispatch_id)
    return Response(
        content=inv.content,
        media_type=inv.content_type,
        headers={
            "Content-Disposition": f"inline; filename*=UTF-8''{quote(inv.filename)}",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": (
                "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'"
            ),
            "Cache-Control": "private, no-store",
        },
    )


@router.post("/{dispatch_id}/invoice", response_model=ApiResponse[dict])
async def attach_invoice(
    dispatch_id: uuid.UUID,
    invoice: UploadFile = File(...),
    session: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission(WRITE)),
) -> ApiResponse[dict]:
    """Add the invoice to a dispatch saved without one (never replaces one)."""
    upload = await _read_invoice(invoice)
    if upload is None:
        raise ValidationError("Choose an invoice file to upload.")
    return ApiResponse(
        data=await DispatchService(session, user).attach_invoice(dispatch_id, *upload)
    )
