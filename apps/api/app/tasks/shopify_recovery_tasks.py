"""Historical Order Recovery — Celery tasks.

Registered on the DEFAULT queue (see `app.workers.celery_app`) --
deliberately never added to `app.tasks.sync_tasks._SCHEDULED_SYNC_ENTITIES`
or any `beat_schedule` entry, since discovery scans and recovery
executions are always user-initiated (`POST /shopify-recovery/...`),
never run on a schedule.

Every actual read/write happens inside `app.services.
shopify_recovery_service` -- this module only owns task-level
bookkeeping (status transitions on `ShopifyRecoveryScan`/
`ShopifyRecoveryExecution`) and the one-event-loop-per-task /
`adapter.aclose()`-same-loop discipline `ShopifyAdapter.aclose`'s own
docstring documents (see `app.db.session.run_with_cleanup`, which has
the identical constraint for the DB engine).
"""

from __future__ import annotations

import asyncio
import uuid

from app.core.logging import get_logger
from app.db.session import AsyncSessionLocal, run_with_cleanup
from app.integrations.shopify.adapter import ShopifyAdapter
from app.integrations.shopify.config import ShopifyConfig
from app.repositories.shopify_recovery import (
    ShopifyRecoveryExecutionRepository,
    ShopifyRecoveryScanRepository,
)
from app.services.shopify_recovery_service import (
    ShopifyScopeError,
    classify_against_oms,
    run_discovery_scan,
    run_recovery_execution,
)
from app.workers.celery_app import celery_app

logger = get_logger(__name__)


def _rehydrate_order(data: dict) -> dict:
    """`ShopifyRecoveryScan.result_report`'s `all_orders_by_external_id`
    is stored as plain JSON (via `json.dumps(..., default=str)` — see
    `_scan_result_to_report`), so every datetime field round-trips as an
    ISO string. `OrderService.upsert_synced_order` (reached via
    `ENTITY_UPSERT_HANDLERS["orders"]`) needs real `datetime` objects for
    `order_datetime`/`external_created_at`/`external_updated_at` — this
    re-parses exactly those three keys and leaves everything else (ids,
    amounts already stored as strings, address dicts, `items`) untouched.
    """
    from datetime import datetime

    rehydrated = dict(data)
    for key in ("order_datetime", "external_created_at", "external_updated_at"):
        value = rehydrated.get(key)
        if isinstance(value, str):
            rehydrated[key] = datetime.fromisoformat(value)
    return rehydrated


def _scan_result_to_report(scan) -> dict:  # noqa: ANN001 - app.services.shopify_recovery_service.ScanResult
    import json as _json

    return _json.loads(
        _json.dumps(
            {
                "shopify_total_orders_scanned": scan.shopify_total_orders_scanned,
                "scan_incomplete": scan.scan_incomplete,
                "oms_total_shopify_orders": scan.oms_total_shopify_orders,
                "missing_ids": scan.missing_ids,
                "missing_by_month": scan.missing_by_month,
                "missing_order_details": scan.missing_order_details,
                "classification": scan.classification,
                "duplicate_order_number_candidates": scan.duplicate_order_number_candidates,
                "oms_only_ids": scan.oms_only_ids,
                "all_orders_by_external_id": scan.all_orders_by_external_id,
            },
            default=str,
        )
    )


async def _run_scan(scan_id: str) -> None:
    async with AsyncSessionLocal() as session:
        repo = ShopifyRecoveryScanRepository(session)
        scan = await repo.get_by_id(uuid.UUID(scan_id))
        if scan is None:
            logger.warning("shopify_recovery_scan_not_found", scan_id=scan_id)
            return
        await repo.mark_running(scan)
        await session.commit()

    config = ShopifyConfig.from_settings()
    if config is None:
        async with AsyncSessionLocal() as session:
            repo = ShopifyRecoveryScanRepository(session)
            scan = await repo.get_by_id(uuid.UUID(scan_id))
            await repo.mark_failed(
                scan,
                error_message=(
                    "Shopify is not configured (missing SHOPIFY_STORE_DOMAIN and either "
                    "SHOPIFY_CLIENT_ID/SHOPIFY_CLIENT_SECRET or SHOPIFY_ACCESS_TOKEN)."
                ),
            )
            await session.commit()
        return

    adapter = ShopifyAdapter()
    try:
        discovery = await run_discovery_scan(adapter, query_filter="status:any")
    except ShopifyScopeError as exc:
        # Fail-closed: zero DB queries beyond the status transitions
        # above/below -- no order page was ever fetched (see
        # `ShopifyScopeError`'s own docstring).
        async with AsyncSessionLocal() as session:
            repo = ShopifyRecoveryScanRepository(session)
            scan = await repo.get_by_id(uuid.UUID(scan_id))
            await repo.mark_scope_denied(
                scan, error_message=exc.message, granted_scopes=sorted(exc.granted_scopes)
            )
            await session.commit()
        return
    except Exception as exc:  # noqa: BLE001 - any other failure must still mark the row failed
        async with AsyncSessionLocal() as session:
            repo = ShopifyRecoveryScanRepository(session)
            scan = await repo.get_by_id(uuid.UUID(scan_id))
            await repo.mark_failed(scan, error_message=f"{type(exc).__name__}: {exc}")
            await session.commit()
        return
    finally:
        # Same loop as the crawl above -- `ShopifyAdapter.aclose`'s own
        # docstring requires this (see module docstring).
        await adapter.aclose()

    async with AsyncSessionLocal() as session:
        repo = ShopifyRecoveryScanRepository(session)
        scan_row = await repo.get_by_id(uuid.UUID(scan_id))
        try:
            scan_result = await classify_against_oms(session, discovery)
        except Exception as exc:  # noqa: BLE001 - never leave the row stuck RUNNING
            await repo.mark_failed(scan_row, error_message=f"{type(exc).__name__}: {exc}")
            await session.commit()
            return

        # Scopes were already confirmed present -- `run_discovery_scan`
        # would have raised `ShopifyScopeError` (handled above) before
        # ever reaching this point otherwise. Coverage additionally
        # requires the crawl itself to have paginated to the real end
        # (`not scan_incomplete`) -- a scan that hit `MAX_PAGES` is only
        # ever a lower bound and must not be reported as verified
        # coverage (see `ShopifyRecoveryScan.coverage_verified`'s own
        # docstring).
        coverage_verified = not scan_result.scan_incomplete
        coverage_note = (
            "Full-history Shopify crawl completed without hitting the page cap, and the "
            "read_orders/read_all_orders OAuth scopes were confirmed present."
            if coverage_verified
            else (
                "The Shopify order crawl hit its page cap (MAX_PAGES) before reaching the end of "
                "the store's order history, so this scan is only a lower bound -- coverage "
                "cannot be verified complete."
            )
        )
        await repo.mark_completed(
            scan_row,
            scopes_verified=True,
            coverage_verified=coverage_verified,
            coverage_note=coverage_note,
            granted_scopes=sorted(discovery.granted_scopes),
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
        )
        await session.commit()


@celery_app.task(name="shopify_recovery.run_scan")
def run_shopify_recovery_scan_task(scan_id: str) -> None:
    logger.info("shopify_recovery_scan_task_started", scan_id=scan_id)
    asyncio.run(run_with_cleanup(_run_scan(scan_id)))


async def _run_execution(execution_id: str) -> None:
    async with AsyncSessionLocal() as session:
        exec_repo = ShopifyRecoveryExecutionRepository(session)
        scan_repo = ShopifyRecoveryScanRepository(session)

        execution = await exec_repo.get_by_id(uuid.UUID(execution_id))
        if execution is None:
            logger.warning("shopify_recovery_execution_not_found", execution_id=execution_id)
            return
        await exec_repo.mark_running(execution)
        await session.commit()

        scan = await scan_repo.get_by_id(execution.scan_id)
        try:
            if scan is None or not scan.result_report:
                raise ValueError("Parent scan has no stored result_report to recover from.")

            # Never re-crawls Shopify at execute time -- re-derives order
            # payloads from the scan's own already-stored result_report.
            all_orders_by_external_id = {
                eid: _rehydrate_order(data)
                for eid, data in (scan.result_report.get("all_orders_by_external_id") or {}).items()
            }

            recovery = await run_recovery_execution(
                session,
                recovery_candidate_ids=list(execution.requested_external_ids or []),
                all_orders_by_external_id=all_orders_by_external_id,
            )
        except Exception as exc:  # noqa: BLE001 - a per-order failure is isolated inside
            # process_orders already; this only catches something that
            # went wrong around it (e.g. a missing result_report).
            await session.rollback()
            execution = await exec_repo.get_by_id(uuid.UUID(execution_id))
            await exec_repo.mark_failed(execution, error_message=f"{type(exc).__name__}: {exc}")
            await session.commit()
            return

        execution = await exec_repo.get_by_id(uuid.UUID(execution_id))
        process_result = recovery.process_result
        await exec_repo.mark_completed(
            execution,
            created_count=process_result["created"],
            updated_count=process_result["updated"],
            failed_count=process_result["failed"],
            skipped_already_present_count=len(recovery.already_present_ids),
            recovered_ids=recovery.recovered_ids,
            still_missing_ids=recovery.still_missing_ids,
            already_present_ids=recovery.already_present_ids,
            failures=[list(item) for item in process_result["failures"]],
        )
        await session.commit()


@celery_app.task(name="shopify_recovery.run_execution")
def run_shopify_recovery_execution_task(execution_id: str) -> None:
    logger.info("shopify_recovery_execution_task_started", execution_id=execution_id)
    asyncio.run(run_with_cleanup(_run_execution(execution_id)))
