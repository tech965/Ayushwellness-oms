"""Warehouse 402 shipment stock: the staff review API.

Permissions: `ims.read` (view), `ims.stock.write` (confirm parcel contents and
returns, retry) and `ims.manage` (approve or revoke SKU conversions, reconcile
a NimbusPost return received without a deduction).

Nothing here turns the automation on; that is configuration only. While it is
off, contents and conversions can be prepared and no stock is deducted.
"""

from __future__ import annotations

import uuid
from datetime import date

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ValidationError
from app.core.timezone import ist_today
from app.db.session import get_db
from app.dependencies.auth import require_permission
from app.models.auth import User
from app.schemas import ims_shipment_stock as s
from app.schemas.response import ApiResponse
from app.services import (
    courier_activity_service,
    courier_day_service,
    courier_link_service,
    courier_monitoring_service,
)
from app.services.ims_rto_receipt_service import RtoReceiptService
from app.services.ims_shipment_stock_service import ShipmentStockService, activation_status

router = APIRouter()

READ = "ims.read"
WRITE = "ims.stock.write"
MANAGE = "ims.manage"


@router.get("/status", response_model=ApiResponse[dict])
async def status(
    session: AsyncSession = Depends(get_db),
    _: User = Depends(require_permission(READ)),
) -> ApiResponse[dict]:
    return ApiResponse(data=await activation_status(session))


@router.get("/activity", response_model=ApiResponse[dict])
async def activity(
    unmatched_page: int = Query(default=1, ge=1),
    contents_page: int = Query(default=1, ge=1),
    returns_page: int = Query(default=1, ge=1),
    session: AsyncSession = Depends(get_db),
    _: User = Depends(require_permission(READ)),
) -> ApiResponse[dict]:
    """Recent courier events, deliveries needing review, work waiting for staff
    and ignored repeats. Read-only."""
    return ApiResponse(
        data=await courier_activity_service.activity(
            session,
            unmatched_page=unmatched_page,
            contents_page=contents_page,
            returns_page=returns_page,
        )
    )


@router.post("/webhooks/{webhook_event_id}/retry", response_model=ApiResponse[dict])
async def retry_webhook(
    webhook_event_id: uuid.UUID,
    session: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission(WRITE)),
) -> ApiResponse[dict]:
    """Apply the stored deliveries of this AWB that still need review."""
    data = await courier_activity_service.replay(session, webhook_event_id, user)
    return ApiResponse(data=data)


@router.post("/webhooks/{webhook_event_id}/dismiss", response_model=ApiResponse[dict])
async def dismiss_webhook(
    webhook_event_id: uuid.UUID,
    body: s.ReasonRequest,
    session: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission(MANAGE)),
) -> ApiResponse[dict]:
    data = await courier_activity_service.dismiss(session, webhook_event_id, body.reason, user)
    return ApiResponse(data=data)


@router.get("/webhooks/{webhook_event_id}/link-candidates", response_model=ApiResponse[dict])
async def link_candidates(
    webhook_event_id: uuid.UUID,
    order_number: str = Query(min_length=1, max_length=100),
    session: AsyncSession = Depends(get_db),
    _: User = Depends(require_permission(MANAGE)),
) -> ApiResponse[dict]:
    """The order's shipments and their contents, for staff to choose one."""
    data = await courier_link_service.candidates(session, webhook_event_id, order_number)
    return ApiResponse(data=data)


@router.post("/webhooks/{webhook_event_id}/link", response_model=ApiResponse[dict])
async def link_awb(
    webhook_event_id: uuid.UUID,
    body: s.LinkAwbRequest,
    session: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission(MANAGE)),
) -> ApiResponse[dict]:
    """Staff choose the shipment an unmatched Shiprocket AWB belongs to. No stock
    moves: the parcel contents must then be confirmed."""
    if not body.confirmed:
        raise ValidationError("Confirm that you checked this AWB belongs to that parcel.")
    data = await courier_link_service.link(
        session,
        webhook_event_id,
        body.order_number,
        shipment_id=body.shipment_id,
        new_parcel=body.new_parcel,
        actor=user,
    )
    return ApiResponse(data=data)


@router.post("/shipments/{shipment_id}/unlink", response_model=ApiResponse[dict])
async def unlink_awb(
    shipment_id: uuid.UUID,
    body: s.ReasonRequest,
    session: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission(MANAGE)),
) -> ApiResponse[dict]:
    """Remove a staff link. Refused once warehouse stock has moved."""
    data = await courier_link_service.unlink(session, shipment_id, body.reason, user)
    return ApiResponse(data=data)


@router.get("/shipments", response_model=ApiResponse[dict])
async def shipments(
    view: str = Query(
        default="action",
        pattern="^(action|all|awaiting_trigger|blocked|needs_review|deducted"
        "|awaiting_return_verification|return_confirmed|cancelled|not_eligible)$",
    ),
    q: str | None = Query(default=None, max_length=120),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    session: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission(READ)),
) -> ApiResponse[dict]:
    data = await ShipmentStockService(session, user).list_shipments(
        view=view, q=q, page=page, page_size=page_size
    )
    return ApiResponse(data=data)


@router.get("/courier-alerts", response_model=ApiResponse[dict])
async def courier_alerts(
    session: AsyncSession = Depends(get_db),
    _: User = Depends(require_permission(READ)),
) -> ApiResponse[dict]:
    """Damaged or lost NimbusPost parcels, and NimbusPost shipments with no
    recent update. Read-only."""
    return ApiResponse(data=await courier_monitoring_service.alerts(session))


@router.get("/courier-setup", response_model=ApiResponse[dict])
async def courier_setup(
    session: AsyncSession = Depends(get_db),
    _: User = Depends(require_permission(READ)),
) -> ApiResponse[dict]:
    """Courier integration setup checks. Reports whether secrets are set,
    never their values."""
    return ApiResponse(data=await courier_monitoring_service.setup_status(session))


@router.get("/summary", response_model=ApiResponse[dict])
async def summary(
    session: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission(READ)),
) -> ApiResponse[dict]:
    """Totals for the summary box: units deducted, units added back by confirmed
    RTO receipts, returns awaiting a receipt, and today's (IST) courier shipments
    with Out for Delivery / RTO Delivered scans. Read-only, warehouse 402."""
    data = await ShipmentStockService(session, user).history_summary()
    data["today"] = await courier_day_service.day_summary(session, ist_today())
    return ApiResponse(data=data)


@router.get("/warehouse-stock", response_model=ApiResponse[dict])
async def warehouse_stock(
    day: date | None = None,
    session: AsyncSession = Depends(get_db),
    _: User = Depends(require_permission(READ)),
) -> ApiResponse[dict]:
    """Warehouse 402 balances (Outers) and the courier stock moved on one IST day
    (default today), per stock record. Read-only."""
    day = day or ist_today()
    if day > ist_today():
        raise ValidationError("Pick today or an earlier day.")
    return ApiResponse(data=await courier_day_service.warehouse_stock(session, day))


@router.get("/courier-day", response_model=ApiResponse[dict])
async def courier_day(
    day: date | None = None,
    status: str | None = Query(default=None, pattern="^(ofd|rto_delivered)$"),
    q: str | None = Query(default=None, max_length=120),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=200),
    session: AsyncSession = Depends(get_db),
    _: User = Depends(require_permission(READ)),
) -> ApiResponse[dict]:
    """Every shipment (AWB) with an Out for Delivery or RTO Delivered courier scan
    on one IST day (default today), one row per AWB, with the warehouse 402 stock
    actually moved for it. Courier status never implies a stock movement. Also
    lists deliveries for AWBs the OMS does not have. Read-only."""
    day = day or ist_today()
    if day > ist_today():
        raise ValidationError("Pick today or an earlier day.")
    data = await courier_day_service.day_shipments(
        session, day, status=status, q=q, page=page, page_size=page_size
    )
    data["summary"] = await courier_day_service.day_summary(session, day)
    return ApiResponse(data=data)


@router.get("/history", response_model=ApiResponse[dict])
async def history(
    shipment_id: uuid.UUID | None = None,
    q: str | None = Query(default=None, max_length=120),
    kind: str | None = Query(default=None, pattern="^(deduction|restoration)$"),
    date_from: date | None = None,
    date_to: date | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    session: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission(READ)),
) -> ApiResponse[dict]:
    """Inventory history: every deduction and confirmed RTO addition in warehouse
    402 in one list, newest first. Filter by kind, IST dates, and order / AWB /
    product / SKU text."""
    data = await ShipmentStockService(session, user).movement_history(
        shipment_id=shipment_id,
        q=q,
        kind=kind,
        date_from=date_from,
        date_to=date_to,
        page=page,
        page_size=page_size,
    )
    return ApiResponse(data=data)


@router.get("/lookup", response_model=ApiResponse[dict])
async def lookup(
    q: str = Query(min_length=3, max_length=120),
    session: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission(READ)),
) -> ApiResponse[dict]:
    return ApiResponse(data={"items": await ShipmentStockService(session, user).lookup(q)})


@router.get("/shipments/{shipment_id}", response_model=ApiResponse[dict])
async def shipment_detail(
    shipment_id: uuid.UUID,
    session: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission(READ)),
) -> ApiResponse[dict]:
    data = await ShipmentStockService(session, user).detail(shipment_id)
    data["rto"] = await RtoReceiptService(session, user).shipment_block(shipment_id)
    return ApiResponse(data=data)


@router.get("/rto-returns", response_model=ApiResponse[dict])
async def rto_returns(
    view: str = Query(default="awaiting", pattern="^(awaiting|unreconciled|reconciled)$"),
    q: str | None = Query(default=None, max_length=120),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    session: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission(READ)),
) -> ApiResponse[dict]:
    """NimbusPost returns awaiting receipt, awaiting a stock decision, or settled."""
    data = await RtoReceiptService(session, user).list_returns(
        view=view, q=q, page=page, page_size=page_size
    )
    return ApiResponse(data=data)


@router.post("/shipments/{shipment_id}/rto-receipt", response_model=ApiResponse[dict])
async def receive_rto(
    shipment_id: uuid.UUID,
    body: s.RtoReceiptRequest,
    session: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission(WRITE)),
) -> ApiResponse[dict]:
    """Record what physically came back from a NimbusPost parcel that has no
    deduction. Changes no stock."""
    if not body.physically_received:
        raise ValidationError("Confirm that you counted what physically arrived.")
    data = await RtoReceiptService(session, user).receive(
        shipment_id, [line.model_dump() for line in body.lines], body.notes
    )
    return ApiResponse(data=data)


@router.get("/rto-receipts/{receipt_id}", response_model=ApiResponse[dict])
async def rto_receipt(
    receipt_id: uuid.UUID,
    session: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission(READ)),
) -> ApiResponse[dict]:
    return ApiResponse(data=await RtoReceiptService(session, user).receipt_detail(receipt_id))


@router.post("/rto-receipts/{receipt_id}/reconcile", response_model=ApiResponse[dict])
async def reconcile_rto(
    receipt_id: uuid.UUID,
    body: s.RtoReconcileRequest,
    session: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission(MANAGE)),
) -> ApiResponse[dict]:
    """Apply the chosen stock decision once. The only step that can change stock."""
    if not body.confirmed:
        raise ValidationError("Confirm the stock change you are about to make.")
    data = await RtoReceiptService(session, user).reconcile(receipt_id, body.decision, body.note)
    return ApiResponse(data=data)


@router.put("/shipments/{shipment_id}/contents", response_model=ApiResponse[dict])
async def confirm_contents(
    shipment_id: uuid.UUID,
    body: s.ConfirmContentsRequest,
    session: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission(WRITE)),
) -> ApiResponse[dict]:
    if not body.parcel_checked:
        raise ValidationError("Confirm that you checked the contents of this parcel.")
    data = await ShipmentStockService(session, user).confirm_contents(
        shipment_id, [line.model_dump() for line in body.lines], warehouse_id=body.warehouse_id
    )
    return ApiResponse(data=data)


@router.post("/shipments/{shipment_id}/return-receipt", response_model=ApiResponse[dict])
async def confirm_return(
    shipment_id: uuid.UUID,
    body: s.ConfirmReturnRequest,
    session: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission(WRITE)),
) -> ApiResponse[dict]:
    if not body.physically_received:
        raise ValidationError("Confirm that you counted what physically arrived.")
    data = await ShipmentStockService(session, user).confirm_return(
        shipment_id, [line.model_dump() for line in body.lines], body.notes,
        warehouse_id=body.warehouse_id,
    )
    return ApiResponse(data=data)


@router.post("/shipments/{shipment_id}/manual", response_model=ApiResponse[dict])
async def handled_manually(
    shipment_id: uuid.UUID,
    body: s.ManualHandlingRequest,
    session: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission(WRITE)),
) -> ApiResponse[dict]:
    """Permanently take a not-yet-deducted shipment out of the automation."""
    data = await ShipmentStockService(session, user).mark_handled_manually(shipment_id, body.note)
    return ApiResponse(data=data)


@router.post("/shipments/{shipment_id}/retry", response_model=ApiResponse[dict])
async def retry(
    shipment_id: uuid.UUID,
    session: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission(WRITE)),
) -> ApiResponse[dict]:
    """Re-check one shipment now. Applies exactly the automatic rules."""
    service = ShipmentStockService(session, user)
    await service.reconcile(shipment_id)
    return ApiResponse(data=await service.detail(shipment_id))


@router.get("/sku-rules", response_model=ApiResponse[dict])
async def sku_rules(
    session: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission(READ)),
) -> ApiResponse[dict]:
    return ApiResponse(data={"items": await ShipmentStockService(session, user).list_sku_rules()})


@router.put("/sku-rules", response_model=ApiResponse[dict])
async def approve_sku_rule(
    body: s.ApproveSkuRuleRequest,
    session: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission(MANAGE)),
) -> ApiResponse[dict]:
    await ShipmentStockService(session, user).approve_sku_rule(
        body.sku, [c.model_dump() for c in body.components], body.note
    )
    return ApiResponse(data={"sku": body.sku.strip()})


@router.get("/sku-rules/verified-table", response_model=ApiResponse[dict])
async def verified_table(
    session: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission(READ)),
) -> ApiResponse[dict]:
    """The business-verified SKU table and what applying it would approve. Read-only."""
    return ApiResponse(data=await ShipmentStockService(session, user).verified_table_plan())


@router.post("/sku-rules/verified-table", response_model=ApiResponse[dict])
async def apply_verified_table(
    body: s.ApplyVerifiedTableRequest,
    session: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission(MANAGE)),
) -> ApiResponse[dict]:
    """Approve the verified table's conversions for products whose stock unit is
    unambiguous. Held products and existing rules are not changed."""
    if not body.confirmed:
        raise ValidationError("Confirm that the verified SKU table should be applied.")
    return ApiResponse(data=await ShipmentStockService(session, user).apply_verified_table())


@router.post("/sku-rules/revoke", response_model=ApiResponse[dict])
async def revoke_sku_rule(
    body: s.RevokeSkuRuleRequest,
    session: AsyncSession = Depends(get_db),
    user: User = Depends(require_permission(MANAGE)),
) -> ApiResponse[dict]:
    await ShipmentStockService(session, user).revoke_sku_rule(body.sku)
    return ApiResponse(data={"sku": body.sku.strip()})
