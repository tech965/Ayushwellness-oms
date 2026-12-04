"""Historical Order Recovery — request/response schemas."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class ScanCreateRequest(BaseModel):
    """`date_from`/`date_to` are informational only -- the crawl itself
    is always full-history regardless of what's recorded here (see
    `ShopifyRecoveryScan.date_from`/`date_to`'s own docstring)."""

    date_from: datetime | None = None
    date_to: datetime | None = None


class ScanSummaryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    integration_id: uuid.UUID
    status: str
    source: str
    date_from: datetime | None
    date_to: datetime | None
    started_at: datetime | None
    completed_at: datetime | None
    scopes_verified: bool
    coverage_verified: bool
    coverage_note: str | None
    scan_incomplete: bool
    shopify_total_orders_scanned: int
    oms_total_shopify_orders: int
    missing_count: int
    confirmed_safe_count: int
    needs_review_count: int
    excluded_count: int
    error_message: str | None
    csv_upload_filename: str | None
    created_at: datetime
    updated_at: datetime


class ScanDetailResponse(ScanSummaryResponse):
    granted_scopes: list[str] | None
    missing_by_month: dict[str, Any] | None
    duplicate_order_number_candidates: dict[str, Any] | None
    result_report: dict[str, Any] | None


class CsvImportPreviewResponse(BaseModel):
    headers: list[str]
    suggested_mapping: dict[str, str]
    fields: list[dict[str, Any]]
    missing: list[str]
    ambiguous: dict[str, list[str]]
    ignored: list[str]
    sample_rows: list[list[str]]
    can_import: bool
    problems: list[str]
    total_rows: int
    forced_needs_review_count: int


class CsvImportRequest(BaseModel):
    """Not bound directly to the multipart `csv-import` endpoint (which
    takes `Form(...)` fields -- see `app.api.v1.endpoints.
    shopify_recovery.import_csv_scan`); kept for schema documentation
    parity with that endpoint's actual form fields."""

    column_map: dict[str, str] | None = None
    expected_start_date: datetime | None = None
    expected_end_date: datetime | None = None


class ExecutionCreateRequest(BaseModel):
    external_ids: list[str] = Field(min_length=1)
    confirm: bool
    confirmation_phrase: str


class ExecutionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    scan_id: uuid.UUID
    integration_id: uuid.UUID
    status: str
    requested_external_ids: list[str]
    started_at: datetime | None
    completed_at: datetime | None
    created_count: int
    updated_count: int
    failed_count: int
    skipped_already_present_count: int
    recovered_ids: list[str] | None
    still_missing_ids: list[str] | None
    already_present_ids: list[str] | None
    failures: list[Any] | None
    confirmation_phrase_matched: bool
    error_message: str | None
    created_at: datetime
    updated_at: datetime
