"""Repositories for `ShopifyRecoveryScan`/`ShopifyRecoveryExecution` --
same shape as `SyncJobRepository` (see `app/repositories/sync_job.py`).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Select, select

from app.models.shopify_recovery import (
    ShopifyRecoveryExecution,
    ShopifyRecoveryExecutionStatus,
    ShopifyRecoveryScan,
    ShopifyRecoveryScanStatus,
)
from app.repositories.base import BaseRepository


class ShopifyRecoveryScanRepository(BaseRepository[ShopifyRecoveryScan]):
    model = ShopifyRecoveryScan

    def for_integration(self, integration_id: uuid.UUID) -> Select:
        return select(ShopifyRecoveryScan).where(
            ShopifyRecoveryScan.integration_id == integration_id
        )

    async def mark_running(self, scan: ShopifyRecoveryScan) -> ShopifyRecoveryScan:
        return await self.update(
            scan,
            status=ShopifyRecoveryScanStatus.RUNNING,
            started_at=datetime.now(UTC),
        )

    async def mark_completed(self, scan: ShopifyRecoveryScan, **fields: Any) -> ShopifyRecoveryScan:
        return await self.update(
            scan,
            status=ShopifyRecoveryScanStatus.COMPLETED,
            completed_at=datetime.now(UTC),
            **fields,
        )

    async def mark_failed(self, scan: ShopifyRecoveryScan, *, error_message: str) -> ShopifyRecoveryScan:
        return await self.update(
            scan,
            status=ShopifyRecoveryScanStatus.FAILED,
            completed_at=datetime.now(UTC),
            error_message=error_message[:1000],
        )

    async def mark_scope_denied(
        self, scan: ShopifyRecoveryScan, *, error_message: str, granted_scopes: list[str] | None = None
    ) -> ShopifyRecoveryScan:
        """Zero order pages and zero OMS queries were made (see
        `shopify_recovery_service.ShopifyScopeError`) -- a distinct
        terminal status from `failed`, so the UI can render the
        verbatim "Historical coverage incomplete..." banner rather than
        a generic error.
        """
        return await self.update(
            scan,
            status=ShopifyRecoveryScanStatus.SCOPE_DENIED,
            completed_at=datetime.now(UTC),
            scopes_verified=False,
            coverage_verified=False,
            coverage_note=(
                "Historical coverage could not be verified: the OAuth scope check failed, so no "
                f"order crawl was ever run ({error_message[:850]})."
            ),
            granted_scopes=granted_scopes or [],
            error_message=error_message[:1000],
        )


class ShopifyRecoveryExecutionRepository(BaseRepository[ShopifyRecoveryExecution]):
    model = ShopifyRecoveryExecution

    def for_scan(self, scan_id: uuid.UUID) -> Select:
        return select(ShopifyRecoveryExecution).where(ShopifyRecoveryExecution.scan_id == scan_id)

    async def mark_running(self, execution: ShopifyRecoveryExecution) -> ShopifyRecoveryExecution:
        return await self.update(
            execution,
            status=ShopifyRecoveryExecutionStatus.RUNNING,
            started_at=datetime.now(UTC),
        )

    async def mark_completed(
        self, execution: ShopifyRecoveryExecution, **fields: Any
    ) -> ShopifyRecoveryExecution:
        return await self.update(
            execution,
            status=ShopifyRecoveryExecutionStatus.COMPLETED,
            completed_at=datetime.now(UTC),
            **fields,
        )

    async def mark_failed(
        self, execution: ShopifyRecoveryExecution, *, error_message: str
    ) -> ShopifyRecoveryExecution:
        return await self.update(
            execution,
            status=ShopifyRecoveryExecutionStatus.FAILED,
            completed_at=datetime.now(UTC),
            error_message=error_message[:1000],
        )
