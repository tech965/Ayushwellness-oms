"""Historical Order Recovery endpoints.

Mounted at `/shopify-recovery`. Discovery/scan is always read-only;
recovery execution is gated behind: (1) the scan this execution targets
must be `completed` with `coverage_verified=True` (independently
established full-history coverage -- see `ShopifyRecoveryScan.
coverage_verified`'s own docstring; NOT `scopes_verified`, which is
always `False` for a `csv_import` scan and would otherwise block every
CSV-sourced recovery), (2) every requested id
must already be in THAT SCAN's own stored `confirmed_safe` set (never
the client's own classification -- re-derived here from
`scan.result_report`), and (3) a literal confirmation-phrase match. All
mutation happens only inside the Celery tasks
(`app.tasks.shopify_recovery_tasks`) via `shopify_recovery_service` --
this router only ever creates `queued` rows and enqueues, matching the
convention `app/api/v1/endpoints/sync_jobs.py`'s own module docstring
states for `SyncJob` ("Mutating a sync job happens only through
`SyncService`... never via the API" -- the equivalent rule here is
"never directly from this router").

`CONFIRMATION_PHRASE` is a fixed literal the frontend's confirmation
dialog must have the user type out verbatim (plan §4/§5) -- not a
per-scan secret, just a deliberate second, explicit step beyond a single
click.
"""

from __future__ import annotations

import csv
import io
import json
import uuid
from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ValidationError
from app.core.logging import get_logger
from app.db.session import get_db
from app.dependencies.auth import require_permission
from app.dependencies.pagination import pagination_params
from app.models.auth import User
from app.models.integration import IntegrationCode
from app.models.shopify_recovery import (
    ShopifyRecoveryExecution,
    ShopifyRecoveryScan,
    ShopifyRecoveryScanSource,
    ShopifyRecoveryScanStatus,
)
from app.repositories.integration import IntegrationRepository
from app.repositories.shopify_recovery import (
    ShopifyRecoveryExecutionRepository,
    ShopifyRecoveryScanRepository,
)
from app.schemas.common import PageParams, build_pagination_meta
from app.schemas.response import ApiResponse, PaginatedResponse
from app.schemas.shopify_recovery import (
    CsvImportPreviewResponse,
    ExecutionCreateRequest,
    ExecutionResponse,
    ScanCreateRequest,
    ScanDetailResponse,
    ScanSummaryResponse,
)
from app.services import shopify_historical_csv_import as csv_import
from app.services.shopify_recovery_service import (
    DiscoveryResult,
    classify_against_oms,
    load_oms_earliest_shopify_order_date,
)
from app.tasks.shopify_recovery_tasks import (
    _scan_result_to_report,
    run_shopify_recovery_execution_task,
    run_shopify_recovery_scan_task,
)
from app.workers.celery_app import DEFAULT_QUEUE

logger = get_logger(__name__)

router = APIRouter()

CONFIRMATION_PHRASE = "RECOVER MISSING ORDERS"
MAX_UPLOAD_BYTES = csv_import.MAX_FILE_BYTES + 1


def _column_map(raw: str | None) -> dict[str, str] | None:
    if not raw or not raw.strip():
        return None
    try:
        value = json.loads(raw)
    except ValueError as exc:
        raise ValidationError("column_map must be valid JSON.") from exc
    if not isinstance(value, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in value.items()
    ):
        raise ValidationError("column_map must map field names to header text.")
    return value


@router.post(
    "/{integration_id}/scans", response_model=ApiResponse[ScanSummaryResponse], status_code=202
)
async def start_scan(
    integration_id: uuid.UUID,
    payload: ScanCreateRequest | None = None,
    session: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("shopify_recovery.execute")),
) -> ApiResponse[ScanSummaryResponse]:
    payload = payload or ScanCreateRequest()
    repo = ShopifyRecoveryScanRepository(session)
    scan = await repo.create(
        integration_id=integration_id,
        status=ShopifyRecoveryScanStatus.QUEUED,
        source=ShopifyRecoveryScanSource.SHOPIFY_API,
        date_from=payload.date_from,
        date_to=payload.date_to,
        created_by_user_id=current_user.id,
    )
    await session.commit()

    try:
        run_shopify_recovery_scan_task.apply_async(args=[str(scan.id)], queue=DEFAULT_QUEUE)
    except Exception as exc:  # noqa: BLE001 - broker outage must not 500 an already-persisted row
        logger.warning("shopify_recovery_scan_enqueue_failed", scan_id=str(scan.id), error=str(exc))
        return ApiResponse(
            data=ScanSummaryResponse.model_validate(scan),
            message="Scan created but could not be queued — background worker unreachable.",
        )
    return ApiResponse(data=ScanSummaryResponse.model_validate(scan), message="Scan queued.")


@router.get("/scans", response_model=PaginatedResponse[ScanSummaryResponse])
async def list_scans(
    page_params: PageParams = Depends(pagination_params),
    session: AsyncSession = Depends(get_db),
    _: User = Depends(require_permission("shopify_recovery.read")),
) -> PaginatedResponse[ScanSummaryResponse]:
    items, total = await ShopifyRecoveryScanRepository(session).list(page_params=page_params)
    return PaginatedResponse(
        data=[ScanSummaryResponse.model_validate(s) for s in items],
        meta=build_pagination_meta(total_items=total, page_params=page_params),
    )


@router.get("/scans/{scan_id}", response_model=ApiResponse[ScanDetailResponse])
async def get_scan(
    scan_id: uuid.UUID,
    session: AsyncSession = Depends(get_db),
    _: User = Depends(require_permission("shopify_recovery.read")),
) -> ApiResponse[ScanDetailResponse]:
    scan = await ShopifyRecoveryScanRepository(session).get_by_id(scan_id)
    if scan is None:
        raise ValidationError("Scan not found.")
    return ApiResponse(data=ScanDetailResponse.model_validate(scan))


@router.post(
    "/{integration_id}/scans/csv-import/preview",
    response_model=ApiResponse[CsvImportPreviewResponse],
)
async def preview_csv_import(
    integration_id: uuid.UUID,  # noqa: ARG001 - kept for URL symmetry with the import endpoint
    column_map: str | None = Form(default=None),
    file: UploadFile = File(...),
    _: User = Depends(require_permission("shopify_recovery.execute")),
) -> ApiResponse[CsvImportPreviewResponse]:
    """Parses + validates only -- commits nothing."""
    data = await file.read(MAX_UPLOAD_BYTES)
    analysis, _table = csv_import.analyze_headers(
        file.filename or "orders.csv", data, _column_map(column_map)
    )
    forced_count = 0
    total_rows = 0
    if not analysis.problems:
        parsed = csv_import.parse_orders_csv(
            file.filename or "orders.csv", data, _column_map(column_map)
        )
        forced_count = parsed.forced_needs_review_count
        total_rows = parsed.total_rows

    return ApiResponse(
        data=CsvImportPreviewResponse(
            headers=[h for h in analysis.headers if h],
            suggested_mapping=analysis.mapped_headers,
            fields=[
                {"field": f, "label": template, "template_header": template}
                for f, (template, _keys) in csv_import.FIELDS.items()
            ],
            missing=analysis.missing,
            ambiguous=analysis.ambiguous,
            ignored=analysis.ignored,
            sample_rows=analysis.sample_rows,
            can_import=not analysis.problems,
            problems=analysis.problems,
            total_rows=total_rows,
            forced_needs_review_count=forced_count,
        )
    )


@router.post("/{integration_id}/scans/csv-import", response_model=ApiResponse[ScanSummaryResponse])
async def import_csv_scan(
    integration_id: uuid.UUID,
    column_map: str | None = Form(default=None),
    expected_start_date: str | None = Form(default=None),
    expected_end_date: str | None = Form(default=None),
    file: UploadFile = File(...),
    session: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("shopify_recovery.execute")),
) -> ApiResponse[ScanSummaryResponse]:
    """Synchronous (no Celery needed -- CSV parsing is fast). Creates a
    `completed`, `source="csv_import"` scan. `scopes_verified` is ALWAYS
    `False` here -- there is no Shopify API call at all for a CSV
    import, so there is nothing to have verified an OAuth scope against.
    Full-history coverage is instead independently established (or not)
    by `shopify_historical_csv_import.validate_coverage` against the
    caller-declared `expected_start_date`/`expected_end_date` and the
    OMS's own earliest known Shopify order / last successful sync
    watermark, and stored as `coverage_verified`/`coverage_note` -- see
    that function's docstring for exactly when it can and cannot
    conclude coverage is complete. A gap in the export itself (any row
    failing to parse) is separately reflected in `scan_incomplete`.
    """
    declared_start = csv_import.parse_declared_date(expected_start_date)
    declared_end = csv_import.parse_declared_date(expected_end_date)

    data = await file.read(MAX_UPLOAD_BYTES)
    filename = file.filename or "orders.csv"
    parsed = csv_import.parse_orders_csv(filename, data, _column_map(column_map))

    oms_earliest_shopify_order_date = await load_oms_earliest_shopify_order_date(session)
    shopify_integration = await IntegrationRepository(session).get_by_code(IntegrationCode.SHOPIFY)
    oms_watermark = shopify_integration.last_successful_sync_at if shopify_integration else None

    coverage = csv_import.validate_coverage(
        parsed,
        user_declared_start=declared_start,
        user_declared_end=declared_end,
        oms_earliest_shopify_order_date=oms_earliest_shopify_order_date,
        oms_watermark_last_successful_sync_at=oms_watermark,
    )

    discovery = DiscoveryResult(
        orders=[row.as_normalized_order() for row in parsed.rows],
        incomplete=bool(parsed.errors),
        granted_scopes=set(),
        query_filter=None,
    )
    scan_result = await classify_against_oms(session, discovery)
    scan_result.classification = csv_import.apply_forced_needs_review(
        scan_result.classification, parsed.rows
    )

    repo = ShopifyRecoveryScanRepository(session)
    scan = await repo.create(
        integration_id=integration_id,
        status=ShopifyRecoveryScanStatus.COMPLETED,
        source=ShopifyRecoveryScanSource.CSV_IMPORT,
        started_at=None,
        completed_at=None,
        scopes_verified=False,
        coverage_verified=coverage.coverage_verified,
        coverage_note=coverage.reason[:1000],
        granted_scopes=[],
        scan_incomplete=scan_result.scan_incomplete,
        shopify_total_orders_scanned=scan_result.shopify_total_orders_scanned,
        oms_total_shopify_orders=scan_result.oms_total_shopify_orders,
        missing_count=len(scan_result.missing_ids),
        confirmed_safe_count=len(scan_result.classification["confirmed_safe"]),
        needs_review_count=len(scan_result.classification["needs_review"]),
        excluded_count=len(scan_result.classification["excluded"]),
        missing_by_month=scan_result.missing_by_month,
        duplicate_order_number_candidates=scan_result.duplicate_order_number_candidates,
        result_report=_scan_result_to_report(scan_result),
        csv_upload_filename=filename,
        created_by_user_id=current_user.id,
    )
    scan.started_at = datetime.now(UTC)
    scan.completed_at = datetime.now(UTC)
    await session.commit()

    return ApiResponse(data=ScanSummaryResponse.model_validate(scan), message="CSV import scan completed.")


@router.post(
    "/scans/{scan_id}/executions", response_model=ApiResponse[ExecutionResponse], status_code=202
)
async def start_execution(
    scan_id: uuid.UUID,
    payload: ExecutionCreateRequest,
    session: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("shopify_recovery.execute")),
) -> ApiResponse[ExecutionResponse]:
    scan_repo = ShopifyRecoveryScanRepository(session)
    scan: ShopifyRecoveryScan | None = await scan_repo.get_by_id(scan_id)
    if scan is None:
        raise ValidationError("Scan not found.")
    if not payload.confirm:
        raise ValidationError("Recovery execution requires confirm=true.")
    if payload.confirmation_phrase != CONFIRMATION_PHRASE:
        raise ValidationError(f"Confirmation phrase did not match. Expected: '{CONFIRMATION_PHRASE}'.")
    if scan.status != ShopifyRecoveryScanStatus.COMPLETED:
        raise ValidationError("Recovery execution requires a completed scan.")
    if not scan.coverage_verified:
        note_suffix = f" ({scan.coverage_note})" if scan.coverage_note else ""
        raise ValidationError(
            "Recovery execution requires a scan whose full-history coverage was verified."
            f"{note_suffix}"
        )

    report = scan.result_report or {}
    confirmed_safe_ids = {
        detail["external_id"]
        for detail in (report.get("classification") or {}).get("confirmed_safe", [])
    }
    requested_ids = list(dict.fromkeys(payload.external_ids))  # de-dupe, preserve order
    not_confirmed_safe = [eid for eid in requested_ids if eid not in confirmed_safe_ids]
    if not_confirmed_safe:
        raise ValidationError(
            "These ids are not in this scan's confirmed_safe set and cannot be recovered: "
            f"{not_confirmed_safe}"
        )

    exec_repo = ShopifyRecoveryExecutionRepository(session)
    execution = await exec_repo.create(
        scan_id=scan.id,
        integration_id=scan.integration_id,
        requested_external_ids=requested_ids,
        confirmed_by_user_id=current_user.id,
        confirmation_phrase_matched=True,
    )
    await session.commit()

    try:
        run_shopify_recovery_execution_task.apply_async(
            args=[str(execution.id)], queue=DEFAULT_QUEUE
        )
    except Exception as exc:  # noqa: BLE001 - broker outage must not 500 an already-persisted row
        logger.warning(
            "shopify_recovery_execution_enqueue_failed", execution_id=str(execution.id), error=str(exc)
        )
        return ApiResponse(
            data=ExecutionResponse.model_validate(execution),
            message="Execution created but could not be queued — background worker unreachable.",
        )
    return ApiResponse(data=ExecutionResponse.model_validate(execution), message="Execution queued.")


@router.get("/executions/{execution_id}", response_model=ApiResponse[ExecutionResponse])
async def get_execution(
    execution_id: uuid.UUID,
    session: AsyncSession = Depends(get_db),
    _: User = Depends(require_permission("shopify_recovery.read")),
) -> ApiResponse[ExecutionResponse]:
    execution: ShopifyRecoveryExecution | None = await ShopifyRecoveryExecutionRepository(
        session
    ).get_by_id(execution_id)
    if execution is None:
        raise ValidationError("Execution not found.")
    return ApiResponse(data=ExecutionResponse.model_validate(execution))


def _report_csv(report: dict) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["external_id", "order_number", "bucket", "financial_status", "is_cancelled"])
    classification = report.get("classification") or {}
    for bucket, details in classification.items():
        for detail in details:
            writer.writerow(
                [
                    detail.get("external_id"),
                    detail.get("order_number"),
                    bucket,
                    detail.get("financial_status"),
                    detail.get("is_cancelled"),
                ]
            )
    return buffer.getvalue().encode("utf-8")


@router.get("/scans/{scan_id}/report")
async def download_scan_report(
    scan_id: uuid.UUID,
    format: Literal["json", "csv"] = Query(default="json"),  # noqa: A002 - matches querystring name
    session: AsyncSession = Depends(get_db),
    _: User = Depends(require_permission("shopify_recovery.read")),
) -> StreamingResponse:
    scan = await ShopifyRecoveryScanRepository(session).get_by_id(scan_id)
    if scan is None:
        raise ValidationError("Scan not found.")
    report = scan.result_report or {}

    if format == "csv":
        data = _report_csv(report)
        media_type = "text/csv"
        filename = f"shopify-recovery-scan-{scan_id}.csv"
    else:
        data = json.dumps(report, indent=2, default=str).encode("utf-8")
        media_type = "application/json"
        filename = f"shopify-recovery-scan-{scan_id}.json"

    return StreamingResponse(
        iter([data]),
        media_type=media_type,
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )
