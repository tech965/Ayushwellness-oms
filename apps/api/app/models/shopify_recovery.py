"""Historical Order Recovery — `ShopifyRecoveryScan`, `ShopifyRecoveryExecution`.

Deliberately NOT a reuse of `SyncJob`/`SyncError` (see
`app/models/integration.py`): those are keyed to a fixed `entity_type`
enumeration and a "one active job per (integration, entity_type)" unique
index that a scan/recovery job would either violate or have to work
around with a fake entity type. These two tables are purpose-built for
the discovery-scan / gated-recovery-execution workflow described in
`app/services/shopify_recovery_service.py`.

Every write to either table happens only through the Celery tasks in
`app/tasks/shopify_recovery_tasks.py` (via `ShopifyRecoveryScanRepository`/
`ShopifyRecoveryExecutionRepository`) -- never directly from the API layer,
matching the same convention `sync_jobs.py`'s own module docstring states
for `SyncJob`.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import Boolean, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import AwareDateTime, Base, JSONType, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.enums import sa_enum


class ShopifyRecoveryScanStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    SCOPE_DENIED = "scope_denied"


class ShopifyRecoveryScanSource(StrEnum):
    SHOPIFY_API = "shopify_api"
    CSV_IMPORT = "csv_import"


class ShopifyRecoveryExecutionStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class ShopifyRecoveryScan(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One discovery scan run -- always read-only (see
    `shopify_recovery_service.run_discovery_scan`/`classify_against_oms`).
    `date_from`/`date_to` are informational only: the crawl itself is
    always full-history regardless of what's recorded here.
    """

    __tablename__ = "shopify_recovery_scans"

    integration_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("integrations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    status: Mapped[ShopifyRecoveryScanStatus] = mapped_column(
        sa_enum(ShopifyRecoveryScanStatus, "shopify_recovery_scan_status"),
        nullable=False,
        default=ShopifyRecoveryScanStatus.QUEUED,
        server_default=ShopifyRecoveryScanStatus.QUEUED.value,
        index=True,
    )
    source: Mapped[ShopifyRecoveryScanSource] = mapped_column(
        sa_enum(ShopifyRecoveryScanSource, "shopify_recovery_scan_source"),
        nullable=False,
        default=ShopifyRecoveryScanSource.SHOPIFY_API,
        server_default=ShopifyRecoveryScanSource.SHOPIFY_API.value,
    )
    date_from: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    date_to: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    # True ONLY when the Shopify `currentAppInstallation` OAuth scope
    # check (`shopify_recovery_service.verify_shopify_scopes`) actually
    # ran and confirmed both `read_orders`/`read_all_orders` present. A
    # CSV-imported scan (`source=csv_import`) makes no Shopify API call
    # at all and must ALWAYS leave this False -- see
    # `app.api.v1.endpoints.shopify_recovery.import_csv_scan`.
    scopes_verified: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    # True ONLY when full-history coverage was independently established:
    # for `shopify_api`, a passing scope check plus a crawl that paginated
    # to the real end (`not scan_incomplete`); for `csv_import`, a passing
    # `shopify_historical_csv_import.validate_coverage` file-level check
    # (never set True by the per-row parser alone, and never defaulted to
    # True just because verification could not be performed -- see that
    # function's own docstring). This is the field the recovery-execution
    # endpoint gates on (`POST .../scans/{scan_id}/executions`), not
    # `scopes_verified` (which, for a CSV scan, is always False and would
    # otherwise never allow a CSV-sourced recovery at all).
    coverage_verified: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    # Human-readable reason coverage could or could not be verified --
    # e.g. "no expected_start_date/expected_end_date was declared" or
    # "the export's latest order date is N days before the declared end
    # date". Always set alongside `coverage_verified`, for both sources,
    # so the UI/report can show *why*, not just the boolean.
    coverage_note: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    granted_scopes: Mapped[list[str] | None] = mapped_column(JSONType, nullable=True)
    # True if MAX_PAGES was exhausted (see `shopify_recovery_service.
    # crawl_all_orders`) or a CSV import had gaps -- the scan is a lower
    # bound, never silently reported as complete.
    scan_incomplete: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    shopify_total_orders_scanned: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    oms_total_shopify_orders: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    missing_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    confirmed_safe_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    needs_review_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    excluded_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    missing_by_month: Mapped[dict[str, Any] | None] = mapped_column(JSONType, nullable=True)
    duplicate_order_number_candidates: Mapped[dict[str, Any] | None] = mapped_column(
        JSONType, nullable=True
    )
    # Same shape as the scripts' own `--output-json` report -- see
    # `shopify_recovery_service.ScanResult`. Never a Shopify token or DB
    # credential; see that module's own docstring.
    result_report: Mapped[dict[str, Any] | None] = mapped_column(JSONType, nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    # Filename only -- never the uploaded content or a filesystem path.
    csv_upload_filename: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    executions: Mapped[list[ShopifyRecoveryExecution]] = relationship(
        back_populates="scan", cascade="all, delete-orphan"
    )


class ShopifyRecoveryExecution(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One gated recovery-execution run against a specific
    `ShopifyRecoveryScan`. `requested_external_ids` is frozen at creation
    time to that scan's own `confirmed_safe` ids as of scan time -- the
    only ids this execution may ever touch (see
    `app/api/v1/endpoints/shopify_recovery.py`'s server-side
    re-validation and `shopify_recovery_service.run_recovery_execution`'s
    defensive re-check immediately before every write).
    """

    __tablename__ = "shopify_recovery_executions"

    scan_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("shopify_recovery_scans.id", ondelete="CASCADE"), nullable=False, index=True
    )
    integration_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("integrations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    status: Mapped[ShopifyRecoveryExecutionStatus] = mapped_column(
        sa_enum(ShopifyRecoveryExecutionStatus, "shopify_recovery_execution_status"),
        nullable=False,
        default=ShopifyRecoveryExecutionStatus.QUEUED,
        server_default=ShopifyRecoveryExecutionStatus.QUEUED.value,
        index=True,
    )
    requested_external_ids: Mapped[list[str]] = mapped_column(JSONType, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    created_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    updated_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    failed_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    skipped_already_present_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    recovered_ids: Mapped[list[str] | None] = mapped_column(JSONType, nullable=True)
    still_missing_ids: Mapped[list[str] | None] = mapped_column(JSONType, nullable=True)
    already_present_ids: Mapped[list[str] | None] = mapped_column(JSONType, nullable=True)
    # Never includes the raw payload -- mirrors `SyncError.error_message`'s
    # own rule (see app/models/integration.py).
    failures: Mapped[list[Any] | None] = mapped_column(JSONType, nullable=True)
    confirmed_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    confirmation_phrase_matched: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    error_message: Mapped[str | None] = mapped_column(String(1000), nullable=True)

    scan: Mapped[ShopifyRecoveryScan] = relationship(back_populates="executions")
