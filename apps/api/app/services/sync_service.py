"""SyncService — the only place that starts, tracks, and completes a
`SyncJob`, and the only place that updates `Integration` health fields as
a result of a sync (spec §12). Routes never touch this directly beyond
`run_sync`/`start_sync`; `app.tasks.sync_tasks` is the Celery entrypoint
that actually drives a job to completion off the request thread.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import ConflictError, IntegrationError, NotFoundError, OMSError
from app.core.logging import get_logger
from app.integrations.base import IntegrationAdapter
from app.integrations.entity_sync import ENTITY_UPSERT_HANDLERS, UpsertHandler
from app.integrations.nimbuspost.sync import (
    ENTITY_TYPE as NIMBUSPOST_ENTITY_TYPE,
)
from app.integrations.nimbuspost.sync import run_shipment_sync_job
from app.integrations.registry import get_adapter, registered_codes
from app.models.auth import User
from app.models.enums import IntegrationStatus, SyncJobStatus, SyncType
from app.models.integration import Integration, IntegrationCode, SyncError, SyncJob
from app.repositories.integration import IntegrationRepository
from app.repositories.sync_error import SyncErrorRepository
from app.repositories.sync_job import SyncJobRepository
from app.services.audit_service import AuditService

logger = get_logger(__name__)

# A single Celery task must not run unboundedly. Real production evidence
# this engagement: Shiprocket's list endpoints (`/shipments`, `/ndr`) have
# no genuine "since"/date filter — `ShiprocketAdapter.fetch_incremental`
# degrades to a full page-1-to-end crawl every time — so a large backlog
# (~23k+ historical shipments) can take hours to fully page through even
# once per-record matching is fully optimized, since the cost here is
# Shiprocket's own list-pagination latency, not our matching logic. Left
# unbounded, a single job either never finishes inside one Celery task's
# practical runtime, or — worse — occupies `start_sync`'s one-active-job-
# per-entity-type slot for hours, blocking every scheduled attempt behind
# it. Stopping after a bounded slice and resuming from a persisted cursor
# next run (`Integration.configuration["sync_cursors"]`) turns an
# unbounded single-job crawl into steady incremental progress across the
# scheduled cadence instead.
_MAX_ENTITY_SYNC_DURATION = timedelta(minutes=8)


class SyncService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.integrations = IntegrationRepository(session)
        self.sync_jobs = SyncJobRepository(session)
        self.sync_errors = SyncErrorRepository(session)
        self.audit = AuditService(session)

    async def _get_sync_job(self, sync_job_id: uuid.UUID) -> SyncJob:
        job = await self.sync_jobs.get_by_id(sync_job_id)
        if job is None:
            raise NotFoundError("Sync job not found.")
        return job

    async def _persist_sync_cursor(
        self, *, integration_id: uuid.UUID, entity_type: str, cursor: str | None
    ) -> None:
        """Cross-job resume point for one `(integration, entity_type)`
        pull, stored on `Integration.configuration` (not the `SyncJob`
        row, which is per-run) so the *next* scheduled job picks up where
        this one left off instead of restarting at page 1. Re-fetches
        `Integration` fresh rather than holding a reference across
        `_run_entity_sync`'s loop -- a per-record failure there calls
        `session.rollback()`, which expires every attribute on every
        object still attached to the session (see that method's
        docstring); a stale reference's `.configuration` access would
        raise `MissingGreenlet`.
        """
        integration = await self.integrations.get_by_id(integration_id)
        if integration is None:
            return
        configuration = dict(integration.configuration or {})
        cursors = dict(configuration.get("sync_cursors") or {})
        if cursor is None:
            cursors.pop(entity_type, None)
        else:
            cursors[entity_type] = cursor
        configuration["sync_cursors"] = cursors
        await self.integrations.update(integration, configuration=configuration)
        await self.session.commit()

    async def _mark_backlog_complete(
        self, *, integration_id: uuid.UUID, entity_type: str, complete: bool
    ) -> None:
        """Explicit, persisted "has this entity's historical backlog crawl
        ever genuinely finished" signal, alongside `sync_cursors` on the
        same `Integration.configuration` column.

        Real production incident this closes: inferring "backlog done"
        purely from "a job completed and left no resume cursor" is
        fragile — a job that merely ran out of its time budget mid-crawl
        still completes successfully with a real `completed_at`, so only
        `resume_cursor is None` stood between that and being mistaken for
        genuinely done; and a resume cursor can itself be cleared for a
        reason unrelated to real completion (e.g. `_run_entity_sync`'s
        stale-cursor recovery above, or Shopify's API silently returning
        `hasNextPage: false` at the edge of whatever order-history window
        the app's current access actually covers — see docs/integrations/
        shopify.md). Set `complete=True` only at the exact moment a crawl
        that wasn't already incremental observes `has_more=False` — never
        inferred. `complete=False` is used by an explicit, one-time
        recovery action (`scripts/reset_shopify_orders_backlog.py`) to
        force a genuinely fresh crawl regardless of what the legacy
        cursor-based signal would otherwise imply.
        """
        integration = await self.integrations.get_by_id(integration_id)
        if integration is None:
            return
        configuration = dict(integration.configuration or {})
        flags = dict(configuration.get("backlog_complete") or {})
        # `complete=False` must write an explicit `False`, never pop the
        # key back to absent/`None` -- `backlog_known_complete_for` reads
        # an *absent* entry as "no explicit signal yet, defer to the
        # legacy since/resume_cursor inference", which a pre-existing
        # completed `SyncJob` (exactly the state a reset is meant to
        # override) can immediately satisfy again on its own, silently
        # undoing the reset. Only an explicit `False` reliably wins.
        flags[entity_type] = complete
        configuration["backlog_complete"] = flags
        await self.integrations.update(integration, configuration=configuration)
        await self.session.commit()

    @staticmethod
    def backlog_known_complete_for(
        integration: Integration,
        *,
        entity_type: str,
        since: datetime | None,
        resume_cursor: str | None,
    ) -> bool:
        """The explicit `backlog_complete` flag wins whenever it's been
        set. Absent (`None` — never explicitly recorded for this entity)
        falls back to the legacy inference this codebase already relied
        on before this flag existed, so this doesn't force every
        already-correctly-syncing entity (Shiprocket shipments/NDR,
        Shopify customers/products) to redo a full crawl the first time
        this code runs somewhere. An explicit `False` (e.g. from
        `scripts/reset_shopify_orders_backlog.py`) always means "must
        crawl", regardless of what the legacy cursor-based signal alone
        would otherwise have implied.
        """
        explicit = (integration.configuration or {}).get("backlog_complete", {}).get(entity_type)
        if explicit is not None:
            return bool(explicit)
        return since is not None and resume_cursor is None

    async def reset_backlog(self, *, integration_id: uuid.UUID, entity_type: str) -> None:
        """Explicit, safe, idempotent reset of one `(integration,
        entity_type)`'s crawl checkpoint — clears any persisted resume
        cursor and the `backlog_complete` flag, so the next sync for this
        entity performs a genuine fresh backlog crawl from page 1
        regardless of what the legacy `since`/`resume_cursor` inference in
        `backlog_known_complete_for` would otherwise have concluded.

        Used by `scripts/reset_shopify_orders_backlog.py` for the
        historical-Shopify-orders recovery — the only supported way to
        recover a backlog that was incorrectly marked complete before its
        full history was actually imported. Never touches `SyncJob`
        history and never deletes, modifies, or fabricates any `Order`/
        `Customer`/`Product`/`Shipment`/`NDR` row — purely resets where
        the *next* crawl starts from. Idempotent: safe to call again even
        if already reset.
        """
        await self._persist_sync_cursor(
            integration_id=integration_id, entity_type=entity_type, cursor=None
        )
        await self._mark_backlog_complete(
            integration_id=integration_id, entity_type=entity_type, complete=False
        )

    async def start_sync(
        self,
        *,
        integration_id: uuid.UUID,
        sync_type: SyncType | str,
        entity_type: str,
        metadata: dict | None = None,
        actor: User | None = None,
    ) -> SyncJob:
        integration = await self.integrations.get_by_id(integration_id)
        if integration is None:
            raise NotFoundError("Integration not found.")

        existing = await self.sync_jobs.get_active_for_entity(
            integration_id=integration.id, entity_type=entity_type
        )
        if existing is not None:
            # Real production incident: nothing previously stopped the
            # scheduler (every 10 minutes) and manual/retry triggers from
            # all starting their own concurrent `shipments` sync -- 8 ended
            # up simultaneously "running" at once, several orphaned for
            # 18+ hours. One active job per (integration, entity_type) at
            # a time; see `run_sync` for how the scheduler path treats
            # this as "nothing to do" rather than an error.
            raise ConflictError(
                f"A {entity_type} sync is already {existing.status.value} for this integration.",
                details={"sync_job_id": str(existing.id), "status": existing.status.value},
            )

        try:
            job = await self.sync_jobs.create(
                integration_id=integration.id,
                sync_type=SyncType(sync_type),
                entity_type=entity_type,
                status=SyncJobStatus.QUEUED,
                job_metadata=metadata,
            )
        except IntegrityError as exc:
            # Race backstop: two near-simultaneous trigger requests can
            # both pass the `get_active_for_entity` check above before
            # either commits — `uq_sync_jobs_one_active_per_entity` (the
            # partial unique index on (integration_id, entity_type) WHERE
            # status IN ('queued','running')) then rejects the loser's
            # insert instead of silently creating a second concurrent
            # job. Surfaced as the exact same `ConflictError` the normal
            # check above raises, not a raw 500.
            await self.session.rollback()
            # `integration_id` (the plain UUID parameter), never
            # `integration.id` here -- `session.rollback()` just expired
            # every attribute on the `integration` ORM object loaded
            # earlier in this method, and a plain (non-awaited) attribute
            # access on an expired attribute raises `MissingGreenlet`
            # under `AsyncSession` (see `_persist_sync_cursor`'s docstring
            # above for the same caution elsewhere in this file).
            existing = await self.sync_jobs.get_active_for_entity(
                integration_id=integration_id, entity_type=entity_type
            )
            if existing is None:
                raise
            raise ConflictError(
                f"A {entity_type} sync is already {existing.status.value} for this integration.",
                details={"sync_job_id": str(existing.id), "status": existing.status.value},
            ) from exc
        await self.audit.record(
            user=actor,
            action="sync.started",
            entity_type="sync_job",
            entity_id=str(job.id),
            new_value={
                "integration": integration.code,
                "sync_type": job.sync_type.value,
                "entity_type": entity_type,
            },
        )
        await self.session.commit()
        return job

    async def mark_running(self, sync_job_id: uuid.UUID) -> SyncJob:
        job = await self._get_sync_job(sync_job_id)
        await self.sync_jobs.update(job, status=SyncJobStatus.RUNNING, started_at=datetime.now(UTC))
        integration = await self.integrations.get_by_id(job.integration_id)
        if integration is not None:
            await self.integrations.update(integration, status=IntegrationStatus.SYNCING)
        await self.session.commit()
        return job

    async def record_progress(
        self,
        sync_job_id: uuid.UUID,
        *,
        received: int = 0,
        created: int = 0,
        updated: int = 0,
        skipped: int = 0,
        failed: int = 0,
    ) -> SyncJob:
        job = await self._get_sync_job(sync_job_id)
        await self.sync_jobs.update(
            job,
            records_received=job.records_received + received,
            records_created=job.records_created + created,
            records_updated=job.records_updated + updated,
            records_skipped=job.records_skipped + skipped,
            records_failed=job.records_failed + failed,
        )
        await self.session.commit()
        return job

    async def record_error(
        self,
        sync_job_id: uuid.UUID,
        *,
        entity_type: str,
        error_type: str,
        error_message: str,
        external_id: str | None = None,
        payload_reference: str | None = None,
    ) -> SyncError:
        job = await self._get_sync_job(sync_job_id)
        error = await self.sync_errors.create(
            sync_job_id=job.id,
            integration_id=job.integration_id,
            entity_type=entity_type,
            external_id=external_id,
            error_type=error_type,
            # error_message is String(1000) — an oversized message here
            # must never itself crash the sync (it already did once: a
            # long duplicate-key error message overflowed the column,
            # and *that* INSERT failure took down the whole Celery task
            # instead of just recording one bad record and moving on).
            error_message=error_message[:1000],
            payload_reference=payload_reference,
        )
        await self.sync_jobs.update(job, error_count=job.error_count + 1)
        await self.session.commit()
        return error

    async def complete_sync(self, sync_job_id: uuid.UUID, *, success: bool) -> SyncJob:
        job = await self._get_sync_job(sync_job_id)
        now = datetime.now(UTC)

        if not success:
            status = SyncJobStatus.FAILED
        elif job.error_count > 0:
            status = SyncJobStatus.PARTIAL
        else:
            status = SyncJobStatus.COMPLETED

        await self.sync_jobs.update(job, status=status, completed_at=now)

        logger.info(
            "sync_completed",
            sync_job_id=str(job.id),
            entity_type=job.entity_type,
            status=status.value,
            records_received=job.records_received,
            records_created=job.records_created,
            records_updated=job.records_updated,
            records_failed=job.records_failed,
            error_count=job.error_count,
        )

        integration = await self.integrations.get_by_id(job.integration_id)
        if integration is not None:
            await self._update_integration_health(
                integration,
                status=status,
                now=now,
                failure_message=(
                    await self._failure_message(job) if status == SyncJobStatus.FAILED else None
                ),
            )

        await self.audit.record(
            user=None,
            action="sync.completed" if status != SyncJobStatus.FAILED else "sync.failed",
            entity_type="sync_job",
            entity_id=str(job.id),
            new_value={
                "status": status.value,
                "records_received": job.records_received,
                "records_created": job.records_created,
                "records_updated": job.records_updated,
                "records_failed": job.records_failed,
                "error_count": job.error_count,
            },
        )
        await self.session.commit()
        return job

    async def cancel_sync(self, sync_job_id: uuid.UUID) -> SyncJob:
        job = await self._get_sync_job(sync_job_id)
        await self.sync_jobs.update(
            job, status=SyncJobStatus.CANCELLED, completed_at=datetime.now(UTC)
        )
        await self.session.commit()
        return job

    async def _failure_message(self, job: SyncJob) -> str:
        """The failed job's own latest error, so the integration never shows a
        time from one failure next to the message of another."""
        latest = (
            await self.session.execute(
                select(SyncError)
                .where(SyncError.sync_job_id == job.id)
                .order_by(SyncError.created_at.desc(), SyncError.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        detail = (
            f"{latest.error_message} ({latest.error_type})"
            if latest is not None
            else "no error detail was recorded"
        )
        # `Integration.last_failure_message` is String(500).
        return f"{job.entity_type} sync failed: {detail}"[:500]

    async def _update_integration_health(
        self,
        integration: Integration,
        *,
        status: SyncJobStatus,
        now: datetime,
        failure_message: str | None = None,
    ) -> None:
        if status in (SyncJobStatus.COMPLETED, SyncJobStatus.PARTIAL):
            await self.integrations.update(
                integration,
                status=IntegrationStatus.CONNECTED,
                last_sync_at=now,
                last_successful_sync_at=now,
            )
        else:
            await self.integrations.update(
                integration,
                status=IntegrationStatus.ERROR,
                last_sync_at=now,
                last_failure_at=now,
                last_failure_message=failure_message,
            )

    async def execute_sync(self, sync_job_id: uuid.UUID) -> SyncJob:
        """Runs an already-created (QUEUED) `SyncJob` to completion — the
        Celery-side half of the FastAPI -> SyncJob -> Celery -> Adapter
        pipeline (spec §9). Looks up the adapter for the job's integration;
        in Phase 2.1 the registry is always empty, so every sync fails
        gracefully with a single recorded `SyncError` instead of attempting
        any network call.

        `since` (the incremental-sync boundary) is derived per entity
        type from sync-job history, not from `Integration.
        last_successful_sync_at` — that field is one shared timestamp per
        *integration*, so for a multi-entity integration (Shopify: orders,
        customers, products) it only reflects whichever entity type
        happened to sync most recently. Reading it as "since" for every
        entity type meant that once any one entity type's sync completed
        and bumped it, the *next* entity type's incremental sync — even on
        its own first-ever run — saw a `since` of moments ago instead of
        "never", and fetched almost nothing. Confirmed live: a first-ever
        orders+customers+products sync against the real Shopify store
        correctly pulled every order (orders ran first, `since=None`), but
        customers and products (which ran immediately after, in the same
        cycle) each received 0 records, because orders' completion had
        already set `Integration.last_successful_sync_at` to "just now".
        """
        job = await self._get_sync_job(sync_job_id)
        job_id = job.id
        entity_type = job.entity_type
        sync_type = job.sync_type
        await self.mark_running(job_id)

        integration = await self.integrations.get_by_id(job.integration_id)
        adapter = get_adapter(integration.code) if integration else None
        integration_code = integration.code if integration else str(job.integration_id)

        if settings.SHOPIFY_LIVE_MODE and integration_code in (
            IntegrationCode.SHOPIFY,
            IntegrationCode.SHIPROCKET,
            IntegrationCode.CASHFREE,
            IntegrationCode.NIMBUSPOST,
        ):
            # API-first mode: Shopify data is read live, never pulled into
            # PostgreSQL. Refuse before any fetch/upsert can run.
            await self.record_error(
                job_id,
                entity_type=entity_type,
                error_type="integration_error",
                error_message=(
                    f"{integration_code} pull-sync is disabled: live-data mode is on "
                    "(external data is not persisted)."
                ),
            )
            return await self.complete_sync(job_id, success=False)

        # Temporary diagnostic (see the "No adapter registered" production
        # incident this is investigating): if `adapter` is ever `None` here
        # for a provider that's supposed to have one, this line is the
        # only way to tell *from Render logs alone* whether this process
        # ever ran adapter registration at all, or registered a different
        # set of providers than expected — `os.getpid()` also lets two log
        # lines be correlated to "the same process" or ruled out as
        # different ones, which a manual shell session can never prove
        # about a real worker process it isn't.
        logger.info(
            "sync_adapter_lookup",
            pid=os.getpid(),
            sync_job_id=str(job_id),
            integration=integration_code,
            entity_type=entity_type,
            adapter_found=adapter is not None,
            registered_adapters=registered_codes(),
        )
        last_job_for_entity = (
            await self.sync_jobs.get_last_successful_for_entity(
                integration_id=job.integration_id, entity_type=entity_type
            )
            if integration
            else None
        )
        # If the last completed/partial job left any per-record failures
        # behind, its own `completed_at` is not a safe incremental floor --
        # advancing `since` to it would permanently skip every record that
        # failed during that run, since nothing else ever re-widens the
        # window for them (existing `sync.retry_failed` re-runs this same
        # `run_sync` with a freshly recomputed `since`, which would just
        # reproduce the gap). Falling back to that job's own `started_at`
        # instead re-covers its entire attempted window on the next
        # incremental run -- bounded by one job's duration, not a full
        # backlog crawl -- and upserts stay duplicate-safe by external_id
        # either way, so re-fetching already-succeeded records in that
        # window is harmless.
        since = (
            last_job_for_entity.started_at
            if last_job_for_entity
            and last_job_for_entity.records_failed > 0
            and last_job_for_entity.started_at is not None
            else (last_job_for_entity.completed_at if last_job_for_entity else None)
        )
        resume_cursor = (
            (integration.configuration or {}).get("sync_cursors", {}).get(entity_type)
            if integration
            else None
        )
        backlog_known_complete = (
            self.backlog_known_complete_for(
                integration, entity_type=entity_type, since=since, resume_cursor=resume_cursor
            )
            if integration
            else False
        )
        incremental_mode = (
            sync_type == SyncType.INCREMENTAL
            and since is not None
            and resume_cursor is None
            and backlog_known_complete
        )

        # Round 5: sync_service.py had zero structured logging, making
        # "is the scheduled sync actually running against real data, or
        # just returning HTTP 200 with nothing to show for it" impossible
        # to answer from Render logs alone. Never logs the raw payload,
        # tokens, or PII -- just which entity/job/boundary is running.
        logger.info(
            "sync_started",
            sync_job_id=str(job_id),
            integration=integration_code,
            entity_type=entity_type,
            sync_type=sync_type.value,
            mode="incremental" if incremental_mode else "backlog",
            since=since.isoformat() if since else None,
            resume_cursor=resume_cursor,
            backlog_known_complete=backlog_known_complete,
        )

        if adapter is None:
            await self.record_error(
                job_id,
                entity_type=entity_type,
                error_type="integration_error",
                error_message=f"No adapter registered for integration '{integration_code}'.",
            )
            return await self.complete_sync(job_id, success=False)
        assert integration is not None  # adapter is only non-None once integration is resolved

        # NimbusPost shipments have their own importer (matching rules and
        # counts the generic page-and-upsert loop does not have).
        nimbuspost_shipments = (
            integration_code == IntegrationCode.NIMBUSPOST
            and entity_type == NIMBUSPOST_ENTITY_TYPE
        )
        handler = ENTITY_UPSERT_HANDLERS.get(entity_type)
        if handler is None:
            await self.record_error(
                job_id,
                entity_type=entity_type,
                error_type="validation_error",
                error_message=f"No sync handler registered for entity_type '{entity_type}'.",
            )
            return await self.complete_sync(job_id, success=False)

        try:
            if nimbuspost_shipments:
                await run_shipment_sync_job(self, job_id, adapter.client())
            else:
                await self._run_entity_sync(
                    job_id=job_id,
                    integration_id=integration.id,
                    entity_type=entity_type,
                    sync_type=sync_type,
                    since=since,
                    adapter=adapter,
                    handler=handler,
                    resume_cursor=resume_cursor,
                    backlog_known_complete=backlog_known_complete,
                )
        except IntegrationError as exc:
            # A page-level failure (auth/permission/rate-limit/network) —
            # not a single bad record, which is instead caught inside
            # `_run_entity_sync` and recorded without aborting the job.
            await self.session.rollback()
            await self.record_error(
                job_id,
                entity_type=entity_type,
                error_type=exc.details.get("error_type", "integration_error"),
                error_message=exc.message,
            )
            return await self.complete_sync(job_id, success=False)
        except Exception as exc:  # noqa: BLE001 - see below
            # Real gap this closes: only `IntegrationError` was caught
            # above, so any *other* exception raised outside the
            # per-record loop (e.g. a malformed page response the
            # adapter didn't wrap — `_fetch_page` builds `nodes` from
            # `edge["node"]` before the per-record try/except ever runs)
            # propagated straight out of this method. `mark_running` had
            # already flipped the job to RUNNING, so with nothing left to
            # ever call `complete_sync`, the job stayed RUNNING
            # indefinitely — `start_sync`'s one-active-job guard then
            # blocked every later attempt to sync this entity type until
            # the 20-minute stale-job reaper eventually caught up. This
            # makes the lock release immediate instead of waiting on that
            # fallback, without weakening it — the reaper stays in place
            # for whatever this still can't catch (e.g. the worker
            # process itself being killed).
            await self.session.rollback()
            await self.record_error(
                job_id,
                entity_type=entity_type,
                error_type="unexpected_error",
                error_message=str(exc),
            )
            return await self.complete_sync(job_id, success=False)

        return await self.complete_sync(job_id, success=True)

    async def _run_entity_sync(
        self,
        *,
        job_id: uuid.UUID,
        integration_id: uuid.UUID,
        entity_type: str,
        sync_type: SyncType,
        since: datetime | None,
        adapter: IntegrationAdapter,
        handler: UpsertHandler,
        resume_cursor: str | None,
        backlog_known_complete: bool,
    ) -> None:
        """Pages through every record of `entity_type`, normalizing and
        upserting each one via `handler`. A single record's failure is
        caught, rolled back, and recorded as a `SyncError` — it never
        aborts the rest of the page or the job (spec §23: 998/1000 succeeding
        makes the job `PARTIAL`, not `FAILED`). A failure fetching a page
        itself (auth, permission, rate limit, network) propagates to the
        caller, which records one `SyncError` and fails the whole job —
        there's no partial data to salvage from a page that never arrived.

        Every identifier this loop needs (`job_id`, `entity_type`,
        `sync_type`, `since`) is passed in as a plain value rather than
        read off the `SyncJob`/`Integration` ORM objects — `session.rollback()`
        after a failed record expires every attribute on every object
        still attached to this session, and a later plain attribute
        access (not an `await`ed reload) on an expired attribute raises
        `MissingGreenlet` under `AsyncSession`.

        Two modes, chosen once up front:

        * **Backlog crawl** — a full sync, OR an incremental sync that has
          no completed baseline yet, OR one whose previous backlog crawl
          was interrupted (`resume_cursor` is set). Pages the provider list
          from the start (or `resume_cursor`) in provider order, persisting
          the cursor after every page so the next scheduled run resumes
          instead of restarting at page 1 — see `_MAX_ENTITY_SYNC_DURATION`.
          A worker crash mid-crawl then loses no more than one page.
        * **Incremental** — an incremental sync that *does* have a completed
          baseline and no interrupted backlog. Delegates recency bounding
          to `adapter.fetch_incremental` (e.g. Shiprocket asks for
          newest-first order and stops once a page is entirely older than
          `since`; Shopify uses a server-side `updated_at` filter). No
          cross-job cursor is persisted here — each run re-establishes the
          window from `since`, so a stuck cursor can never pin the crawl to
          stale pages. The time budget is still enforced as a safety valve.

        This split is what stops a huge Shiprocket backlog from being
        re-crawled end to end every 10 minutes (which starved the Celery
        worker and blocked Shopify order syncs): the historical crawl runs
        once, resumably, then every later run is a cheap newest-first slice.

        Real production incident this fixes: Shopify historical orders
        (anything before ~2026-03) never reached the OMS at all, even
        though `since is not None and resume_cursor is None` looked
        identical to "backlog genuinely finished" — a backlog crawl that
        exhausts `_MAX_ENTITY_SYNC_DURATION` mid-crawl still completes
        successfully with a real `completed_at`, and (per this
        codebase's own confirmed prior finding on Shopify's API access —
        see `entity_sync._upsert_shipment`'s Round 15/16 notes on the
        `read_orders` scope) a not-yet-fully-caught-up crawl can also see
        `hasNextPage: false` from the provider well short of true history.
        `backlog_known_complete` (`backlog_known_complete_for`, computed by
        the caller from the explicit, persisted `backlog_complete` flag —
        never inferred here) is now a required, independent condition:
        the implicit `since`/`resume_cursor` signals alone can never
        again be mistaken for a finished backlog.
        """
        incremental_mode = (
            sync_type == SyncType.INCREMENTAL
            and since is not None
            and resume_cursor is None
            and backlog_known_complete
        )
        cursor: str | None = None if incremental_mode else resume_cursor
        deadline = datetime.now(UTC) + _MAX_ENTITY_SYNC_DURATION
        is_first_page = True
        while True:
            try:
                if incremental_mode:
                    assert since is not None  # narrowed by `incremental_mode` above
                    page = await adapter.fetch_incremental(
                        entity_type, since=since, cursor=cursor, limit=50
                    )
                else:
                    page = await adapter.fetch(entity_type, cursor=cursor, limit=50)
            except IntegrationError as exc:
                # A resumed backlog crawl's persisted page number can go
                # stale (the account's total record count shrank since it
                # was recorded, or a prior crawl was interrupted far enough
                # in that the page no longer exists) -- the provider then
                # rejects that specific page with a validation error, which
                # would otherwise permanently strand every future sync for
                # this entity behind a page number nothing can ever fetch
                # again. Real production incident: a Shiprocket shipments
                # Full Sync failed immediately with records_received=0,
                # error_count=1, even though GET /shipments?page=1 worked
                # fine manually -- the job was silently resuming from a
                # stale page left over by an earlier interrupted crawl.
                # Only the very first fetch of this run is eligible (a
                # later page rejection is a genuine, currently-reachable
                # failure -- see this method's own docstring on why a
                # page-fetch failure otherwise correctly fails the whole
                # job), and only when a resume point was actually in play;
                # never triggers for a normal page-1 start.
                if (
                    is_first_page
                    and cursor is not None
                    and exc.details.get("error_type") == "validation_error"
                ):
                    logger.warning(
                        "sync_stale_resume_cursor_reset",
                        entity_type=entity_type,
                        stale_cursor=cursor,
                        error_message=exc.message,
                    )
                    await self._persist_sync_cursor(
                        integration_id=integration_id, entity_type=entity_type, cursor=None
                    )
                    cursor = None
                    if incremental_mode:
                        assert since is not None  # narrowed by `incremental_mode` above
                        page = await adapter.fetch_incremental(
                            entity_type, since=since, cursor=None, limit=50
                        )
                    else:
                        page = await adapter.fetch(entity_type, cursor=None, limit=50)
                else:
                    raise
            is_first_page = False

            created_count = 0
            updated_count = 0
            failed_count = 0

            for raw in page.nodes:
                external_id = raw.get("id")
                try:
                    normalized = adapter.normalize(entity_type, raw)
                    external_id = normalized.get("external_id", external_id)
                    _, created = await handler(self.session, normalized)
                    if created:
                        created_count += 1
                    else:
                        updated_count += 1
                except IntegrationError as exc:
                    # A per-record failure that couldn't even complete
                    # (auth/permission/network/timeout on a fallback live
                    # call, e.g. Shiprocket's `/orders/show`) — kept
                    # distinct from a genuine "checked, no match"
                    # `NotFoundError` (handled below) so a caller (e.g.
                    # `entity_sync._upsert_shipment`'s "already confirmed,
                    # don't recheck" cache) can tell "we couldn't check"
                    # apart from "we checked and there's nothing there" —
                    # the former must always be retried, the latter safely
                    # never needs to be re-attempted.
                    await self.session.rollback()
                    failed_count += 1
                    await self.record_error(
                        job_id,
                        entity_type=entity_type,
                        external_id=str(external_id) if external_id else None,
                        error_type=exc.details.get("error_type", "integration_error"),
                        error_message=exc.message,
                    )
                except OMSError as exc:
                    # A domain-level rejection (most commonly `NotFoundError`
                    # for an unresolved shipment/order dependency — e.g.
                    # `NDRService.upsert_synced_ndr` when the owning
                    # `Shipment` hasn't synced yet, per the real sequence
                    # documented on `entity_sync._upsert_shipment`: a
                    # Shiprocket shipment can be pulled in well after its
                    # NDR is generated). `exc.details["error_type"]` lets
                    # the raiser mark a specific case as transient/
                    # retryable (e.g. "dependency_not_ready", picked up by
                    # `app.tasks.retry_processing`'s scheduled retry once
                    # the dependency likely exists) instead of every
                    # `NotFoundError` being flattened into the same
                    # permanently-non-retryable bucket regardless of cause.
                    # Falls back to the exception's own `error_code`
                    # (`"not_found"`, `"validation_error"`, ...) when the
                    # raiser didn't set one explicitly.
                    await self.session.rollback()
                    failed_count += 1
                    await self.record_error(
                        job_id,
                        entity_type=entity_type,
                        external_id=str(external_id) if external_id else None,
                        error_type=exc.details.get("error_type", exc.error_code),
                        error_message=exc.message,
                    )
                except Exception as exc:  # noqa: BLE001 - one bad record must not kill the job
                    await self.session.rollback()
                    failed_count += 1
                    await self.record_error(
                        job_id,
                        entity_type=entity_type,
                        external_id=str(external_id) if external_id else None,
                        error_type="validation_error",
                        error_message=str(exc),
                    )

            await self.record_progress(
                job_id,
                received=len(page.nodes),
                created=created_count,
                updated=updated_count,
                failed=failed_count,
            )
            # A Shopify GraphQL call returning HTTP 200 only proves the
            # request succeeded -- it says nothing about how many nodes
            # came back or what happened when upserting them. Log the
            # real per-page outcome so a Render log line can answer that
            # without needing DB access.
            logger.info(
                "sync_page_processed",
                sync_job_id=str(job_id),
                entity_type=entity_type,
                mode="incremental" if incremental_mode else "backlog",
                nodes_received=len(page.nodes),
                created=created_count,
                updated=updated_count,
                failed=failed_count,
                has_more=page.has_more,
            )

            if not page.has_more:
                # A genuine, observed `has_more=False` means this fetch
                # (incremental or backlog) reached the real end of its
                # result set — any resume cursor persisted below for a
                # prior interrupted page is now stale and must be cleared,
                # regardless of mode. Production incident this closes: an
                # *incremental* run that was previously interrupted by the
                # time budget (see the per-page persist below) left a
                # resume cursor behind; without clearing it here on a
                # later, uninterrupted incremental completion, every
                # subsequent run would keep resuming from that stale point
                # via `backlog`-style cursor pagination forever instead of
                # returning to normal `since`-based incremental mode.
                await self._persist_sync_cursor(
                    integration_id=integration_id, entity_type=entity_type, cursor=None
                )
                if not incremental_mode:
                    # Backlog crawl finished a full pass — record the
                    # explicit completion flag so the next run switches to
                    # incremental mode. This is the ONLY place
                    # `backlog_complete` is ever set `True` — a genuine,
                    # observed `has_more=False` from a non-incremental
                    # fetch, never inferred.
                    await self._mark_backlog_complete(
                        integration_id=integration_id, entity_type=entity_type, complete=True
                    )
                    logger.info(
                        "sync_backlog_completed",
                        sync_job_id=str(job_id),
                        entity_type=entity_type,
                    )
                break

            cursor = page.next_cursor
            # Persisted regardless of mode — not just `not
            # incremental_mode` as before. Production incident this
            # closes: an *incremental* run (`since` set, no resume cursor)
            # that got cut off by the time budget below used to discard
            # `cursor` entirely once the page loop ended, because this
            # call was skipped in incremental mode. The next run then
            # recomputed `since` from this job's own `completed_at` (this
            # job *did* complete successfully — a time-budget stop is not
            # a failure) and silently never fetched the gap between where
            # this run actually stopped and when the next run started.
            # Persisting the cursor here means that gap is always
            # resumable: if present on the next run, `resume_cursor` is
            # no longer `None`, so `incremental_mode` naturally becomes
            # `False` and the next run resumes via cursor pagination
            # (persisting/advancing it per page, same as backlog mode)
            # instead of trusting a `since` boundary that can't account
            # for an in-progress interruption.
            await self._persist_sync_cursor(
                integration_id=integration_id, entity_type=entity_type, cursor=cursor
            )

            if datetime.now(UTC) >= deadline:
                logger.info(
                    "sync_time_budget_reached",
                    sync_job_id=str(job_id),
                    entity_type=entity_type,
                    next_cursor=cursor,
                    mode="incremental" if incremental_mode else "backlog",
                )
                break

    async def run_sync(
        self, *, integration_id: uuid.UUID, sync_type: SyncType | str, entity_type: str
    ) -> SyncJob:
        """Convenience wrapper: create a new `SyncJob` and run it
        end-to-end in one call. Used by `app.tasks.retry_processing` (which
        starts a fresh attempt rather than reusing the failed job's id),
        the scheduled-sync backstop, and by tests that don't need the
        intermediate QUEUED state.

        A `ConflictError` from `start_sync` (a sync for this entity type
        is already active) is treated as "nothing to do" here rather than
        an error — the scheduler calling this every 10 minutes must never
        pile up a second concurrent crawl on top of one already running;
        it returns the already-active job untouched instead.
        """
        try:
            job = await self.start_sync(
                integration_id=integration_id, sync_type=sync_type, entity_type=entity_type
            )
        except ConflictError:
            existing = await self.sync_jobs.get_active_for_entity(
                integration_id=integration_id, entity_type=entity_type
            )
            if existing is None:
                # Vanishingly rare race: the conflicting job finished
                # between start_sync's check and this lookup -- safe to
                # just try again rather than return None.
                return await self.run_sync(
                    integration_id=integration_id, sync_type=sync_type, entity_type=entity_type
                )
            logger.info(
                "sync_run_skipped_already_active",
                integration_id=str(integration_id),
                entity_type=entity_type,
                existing_sync_job_id=str(existing.id),
                existing_status=existing.status.value,
            )
            return existing
        return await self.execute_sync(job.id)
