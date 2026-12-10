"""The review list is grouped in the database, not in the application.

On the live data 47,609 deliveries needed review; reading each one into Python
to count them made the Courier Stock Automation page take over 30 seconds. The
database now returns one row per courier and AWB (the newest delivery, and how
many there are) plus three counts, whatever the number of deliveries."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from app.models.enums import IntegrationType, WebhookEventStatus
from app.models.integration import Integration, WebhookEvent
from app.services import courier_activity_service as svc
from app.services.courier_recovery_service import UNMATCHED
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

NOW = datetime.now(UTC)


async def _integration(db: AsyncSession, code: str) -> Integration:
    row = Integration(name=code, code=code, type=IntegrationType.COURIER, enabled=True)
    db.add(row)
    await db.flush()
    return row


def _event(
    integration: Integration,
    n: int,
    *,
    resource: str | None,
    status,
    age_minutes: int,
    message: str | None = None,
    updated_minutes_ago: int = 0,
) -> WebhookEvent:
    return WebhookEvent(
        integration_id=integration.id,
        event_type="tracking",
        external_event_id=f"evt-{integration.code}-{n}",
        external_resource_id=resource,
        received_at=NOW - timedelta(minutes=age_minutes),
        status=status,
        payload={"awb": resource},
        error_message=message,
        updated_at=NOW - timedelta(minutes=updated_minutes_ago),
    )


async def test_groups_counts_and_pages_match_the_per_awb_rules(db_session: AsyncSession) -> None:
    sr = await _integration(db_session, "shiprocket")
    nimbus = await _integration(db_session, "nimbuspost")
    other = await _integration(db_session, "shopify")  # never a courier
    events = []
    n = 0

    def add(integration, **kw):
        nonlocal n
        n += 1
        events.append(_event(integration, n, **kw))

    # AWB-A: three failed deliveries -> ONE group of 3, newest is failed.
    for age in (50, 40, 30):
        add(sr, resource="AWB-A", status=WebhookEventStatus.FAILED, age_minutes=age)
    # AWB-B: an older failure, then a newer unmatched one -> one group of 2, newest unmatched.
    add(sr, resource="AWB-B", status=WebhookEventStatus.FAILED, age_minutes=80)
    add(
        sr,
        resource="AWB-B",
        status=WebhookEventStatus.IGNORED,
        age_minutes=20,
        message=f"{UNMATCHED}AWB-B",
    )
    # Same AWB at another courier is a different group.
    add(nimbus, resource="AWB-A", status=WebhookEventStatus.FAILED, age_minutes=10)
    # Interrupted (stale) delivery.
    add(
        sr,
        resource="AWB-C",
        status=WebhookEventStatus.PROCESSING,
        age_minutes=15,
        updated_minutes_ago=60,
    )
    # No AWB: each delivery stands alone.
    add(sr, resource=None, status=WebhookEventStatus.FAILED, age_minutes=5)
    add(sr, resource="", status=WebhookEventStatus.FAILED, age_minutes=4)
    # Not needing action: processed, ignored for another reason, recently started,
    # and a delivery of another (non-courier) integration.
    add(sr, resource="AWB-D", status=WebhookEventStatus.PROCESSED, age_minutes=3)
    add(sr, resource="AWB-E", status=WebhookEventStatus.IGNORED, age_minutes=3, message="dismissed")
    add(sr, resource="AWB-F", status=WebhookEventStatus.PROCESSING, age_minutes=1)
    add(other, resource="AWB-G", status=WebhookEventStatus.FAILED, age_minutes=2)
    db_session.add_all(events)
    await db_session.commit()

    page, counts = await svc._open_groups(db_session, 1)  # noqa: SLF001

    # 6 groups: shiprocket A and B, nimbuspost A, shiprocket C, and the two deliveries with no AWB.
    assert counts == {"groups": 6, "failed": 4, "stale": 1}
    sizes = sorted(g["deliveries"] for g in page)
    assert sizes == [1, 1, 1, 1, 2, 3]
    # Newest group first: the "" resource event (4 min), then None (5), nimbus A (10),
    # C (15), B (20), A (30).
    newest_first = [g["deliveries"] for g in page]
    assert newest_first == [1, 1, 1, 1, 2, 3]
    ordered = [g["id"] for g in page]
    assert len(set(ordered)) == 6


async def test_paging_returns_the_requested_slice_and_the_same_totals(
    db_session: AsyncSession,
) -> None:
    sr = await _integration(db_session, "shiprocket")
    db_session.add_all(
        _event(sr, i, resource=f"AWB-{i:03d}", status=WebhookEventStatus.FAILED, age_minutes=i)
        for i in range(1, 31)  # 30 groups, newest first = AWB-001
    )
    await db_session.commit()

    first, counts1 = await svc._open_groups(db_session, 1)  # noqa: SLF001
    second, counts2 = await svc._open_groups(db_session, 2)  # noqa: SLF001
    third, _ = await svc._open_groups(db_session, 3)  # noqa: SLF001

    assert counts1 == counts2 == {"groups": 30, "failed": 30, "stale": 0}
    assert (len(first), len(second), third) == (25, 5, [])
    assert not {g["id"] for g in first} & {g["id"] for g in second}
