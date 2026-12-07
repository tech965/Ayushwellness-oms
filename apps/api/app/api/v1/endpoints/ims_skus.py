"""IMS SKU Management API: read with `ims.read`, change with `ims.manage`."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_db
from app.dependencies.auth import require_permission
from app.models.auth import User
from app.schemas.ims import SkuCreateRequest, SkuStatusRequest
from app.schemas.response import ApiResponse
from app.services.ims_sku_service import ImsSkuService, require_table

READ = "ims.read"
MANAGE = "ims.manage"


async def _ready(
    session: AsyncSession = Depends(get_db), _: User = Depends(require_permission(READ))
) -> None:
    await require_table(session)


router = APIRouter(dependencies=[Depends(_ready)])


@router.get("", response_model=ApiResponse[dict])
async def list_skus(
    q: str | None = Query(default=None, max_length=120),
    source: str | None = None,
    status: str | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=200),
    session: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission(READ)),
) -> ApiResponse[dict]:
    data = await ImsSkuService(session, user).list(
        q=q, source=source, status=status, page=page, page_size=page_size
    )
    return ApiResponse(data=data)


@router.post("", response_model=ApiResponse[dict], status_code=201)
async def create_sku(
    body: SkuCreateRequest,
    session: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission(MANAGE)),
) -> ApiResponse[dict]:
    data = await ImsSkuService(session, user).create(body.sku, body.name, body.category)
    return ApiResponse(data=data)


@router.post("/sync", response_model=ApiResponse[dict])
async def sync_skus(
    session: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission(MANAGE)),
) -> ApiResponse[dict]:
    """Fetch the OMS catalogue's active SKUs. Adds and links; never changes status."""
    return ApiResponse(data=await ImsSkuService(session, user).sync())


@router.patch("/{sku_id}/status", response_model=ApiResponse[dict])
async def set_sku_status(
    sku_id: uuid.UUID,
    body: SkuStatusRequest,
    session: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission(MANAGE)),
) -> ApiResponse[dict]:
    data = await ImsSkuService(session, user).set_status(
        sku_id, is_active=body.is_active, reason=body.reason
    )
    return ApiResponse(data=data)
