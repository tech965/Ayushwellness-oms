"""Delivered and RTO Products API (the report in use) and the earlier,
paused Delivered & RTO report. Read-only; `ims.read`.

Delivered Products come from Shopify only (`ims_shopify_delivered`); RTO
Products from `ims_delivered_products`."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date

from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response
from sqlalchemy import inspect
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ServiceUnavailableError
from app.db.session import get_db
from app.dependencies.auth import require_permission
from app.models.auth import User
from app.schemas.response import ApiResponse
from app.services import ims_delivered_products, ims_order_cohort, ims_shopify_delivered
from app.services.ims_delivery_report import DeliveryReport, to_xlsx

READ = "ims.read"

# Tables added by migrations d7a1c3e5f9b2, e8b2d4f6a1c3 and f1a9c7d3b5e2.
REPORT_TABLES = (
    "commerce_order_snapshots",
    "commerce_variant_snapshots",
    "courier_fetch_runs",
    "courier_shipment_snapshots",
    "ims_rto_receipt_lines",
    "ims_rto_receipts",
    "ims_rto_reconciliations",
)
_schema_ready = False


async def report_schema_ready(
    session: AsyncSession = Depends(get_db),
    _: User = Depends(require_permission(READ)),
) -> None:
    """A clear 503, not a 500, when the database has not been migrated for the
    report (checked after authentication; remembered once it passes)."""
    global _schema_ready
    if _schema_ready:
        return
    have = await session.run_sync(lambda sync: set(inspect(sync.connection()).get_table_names()))
    missing = [t for t in REPORT_TABLES if t not in have]
    if missing:
        raise ServiceUnavailableError(
            "This database has not been migrated for the Delivered & RTO report. "
            "Run the database migrations (up to f1a9c7d3b5e2) or use the report database.",
            details={"missing_tables": missing},
        )
    _schema_ready = True


router = APIRouter(dependencies=[Depends(report_schema_ready)])

_heavy_report = asyncio.Lock()


@asynccontextmanager
async def one_at_a_time(session: AsyncSession) -> AsyncIterator[None]:
    """The product reports read large tables. Several at once (each date change
    asks again) can exhaust the server's memory, so they queue."""
    await session.commit()  # hold no database connection while waiting
    async with _heavy_report:
        yield


@router.get("", response_model=ApiResponse[dict])
async def delivery_report(
    date_from: date | None = None,
    date_to: date | None = None,
    session: AsyncSession = Depends(get_db),
    _: User = Depends(require_permission(READ)),
) -> ApiResponse[dict]:
    """SKU-wise delivered and RTO quantities for warehouse 402 (default: the
    current IST month)."""
    data = await DeliveryReport(session).build(date_from=date_from, date_to=date_to)
    return ApiResponse(data=data)


@router.get("/export")
async def export_delivery_report(
    date_from: date | None = None,
    date_to: date | None = None,
    include_audit: bool = False,
    session: AsyncSession = Depends(get_db),
    _: User = Depends(require_permission(READ)),
) -> Response:
    data = await DeliveryReport(session).build(
        date_from=date_from,
        date_to=date_to,
        include_audit=include_audit,
        full_exceptions=True,
    )
    f = data["filters"]
    name = f"delivered-rto-report_{f['date_from']}_to_{f['date_to']}.xlsx"
    return Response(
        content=to_xlsx(data),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


@router.get("/delivered-products", response_model=ApiResponse[dict])
async def delivered_products(
    date_from: date | None = None,
    date_to: date | None = None,
    session: AsyncSession = Depends(get_db),
    _: User = Depends(require_permission(READ)),
) -> ApiResponse[dict]:
    """Delivered products (from Shopify) and RTO products by IMS category and
    product (default: the current IST month)."""
    async with one_at_a_time(session):
        data = await ims_delivered_products.DeliveredProducts(session).build(
            date_from=date_from, date_to=date_to
        )
        shopify = await ims_shopify_delivered.build(session, date_from=date_from, date_to=date_to)
    data["delivered"] = {k: v for k, v in shopify.items() if k not in ("filters", "generated_at")}
    return ApiResponse(data=data)


async def _export(
    kind: str, date_from: date | None, date_to: date | None, session: AsyncSession
) -> Response:
    async with one_at_a_time(session):
        if kind == "delivered":
            data = await ims_shopify_delivered.build(
                session, date_from=date_from, date_to=date_to, full=True
            )
            content = ims_shopify_delivered.to_xlsx(data)
        else:
            data = await ims_delivered_products.DeliveredProducts(session).build(
                date_from=date_from, date_to=date_to, full=True
            )
            content = ims_delivered_products.rto_xlsx(data)
    f = data["filters"]
    name = f"{kind}-products_{f['date_from']}_to_{f['date_to']}.xlsx"
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


@router.get("/delivered-products/export")
async def export_delivered_products(
    date_from: date | None = None,
    date_to: date | None = None,
    session: AsyncSession = Depends(get_db),
    _: User = Depends(require_permission(READ)),
) -> Response:
    return await _export("delivered", date_from, date_to, session)


@router.get("/rto-products/export")
async def export_rto_products(
    date_from: date | None = None,
    date_to: date | None = None,
    session: AsyncSession = Depends(get_db),
    _: User = Depends(require_permission(READ)),
) -> Response:
    return await _export("rto", date_from, date_to, session)


# ------------------------------------------------------------- monthly order cohort
@router.get("/order-cohort/months", response_model=ApiResponse[dict])
async def order_cohort_months(
    session: AsyncSession = Depends(get_db),
    _: User = Depends(require_permission(READ)),
) -> ApiResponse[dict]:
    """The IST months that have stored Shopify orders (newest first), for the month picker."""
    return ApiResponse(data={"months": await ims_order_cohort.available_months(session)})


@router.get("/order-cohort", response_model=ApiResponse[dict])
async def order_cohort(
    month: str | None = Query(default=None, description="IST month, e.g. 2026-11"),
    q: str | None = Query(default=None, max_length=64, description="Order number contains"),
    product: str | None = Query(default=None, max_length=120),
    sku: str | None = Query(default=None, max_length=64),
    status: str | None = Query(default=None, max_length=32),
    order_date: date | None = Query(default=None, alias="date", description="IST order date"),
    exception_q: str | None = Query(default=None, max_length=120),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    session: AsyncSession = Depends(get_db),
    _: User = Depends(require_permission(READ)),
) -> ApiResponse[dict]:
    """Every order placed in an IST month (the cohort stays fixed by order creation time), with
    its current delivery status and product-wise IMS quantities. Read only."""
    return ApiResponse(
        data=await ims_order_cohort.build(
            session,
            month,
            q=q,
            product=product,
            sku=sku,
            status=status,
            day=order_date,
            exception_q=exception_q,
            page=page,
            page_size=page_size,
        )
    )


@router.get("/order-cohort/export")
async def export_order_cohort(
    month: str | None = None,
    q: str | None = Query(default=None, max_length=64),
    product: str | None = Query(default=None, max_length=120),
    sku: str | None = Query(default=None, max_length=64),
    status: str | None = Query(default=None, max_length=32),
    order_date: date | None = Query(default=None, alias="date"),
    exception_q: str | None = Query(default=None, max_length=120),
    session: AsyncSession = Depends(get_db),
    _: User = Depends(require_permission(READ)),
) -> Response:
    """The six-sheet Excel of the same report, with the same filters applied to the order and
    exception sheets."""
    data = await ims_order_cohort.build(
        session,
        month,
        q=q,
        product=product,
        sku=sku,
        status=status,
        day=order_date,
        exception_q=exception_q,
        full=True,
    )
    return Response(
        content=ims_order_cohort.to_xlsx(data),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f'attachment; filename="order-cohort_{data["month"]}.xlsx"'
        },
    )
