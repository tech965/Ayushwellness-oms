"""The synthetic staging replay: it shows what it promises, changes no stock and
cannot be pointed at production or at a database with real orders."""

from __future__ import annotations

import pytest
from app.core.config import Settings, settings
from app.models.integration import Integration, IntegrationCode, IntegrationType
from app.models.order import Order
from scripts import staging_tracking_replay as replay
from sqlalchemy.ext.asyncio import AsyncSession

SECRET = "replay-test-secret"


async def test_the_replay_appears_in_activity_and_changes_no_stock(
    db_session: AsyncSession, make_authenticated_client, monkeypatch
) -> None:
    for name in ("OMS_BOX_INVENTORY_AUTOMATION_ENABLED", "IMS_SHIPMENT_STOCK_ENABLED"):
        monkeypatch.setattr(settings, name, Settings.model_fields[name].default)
    monkeypatch.setattr(settings, "SHIPROCKET_WEBHOOK_SECRET", SECRET)
    db_session.add(
        Integration(
            code=IntegrationCode.SHIPROCKET,
            name="Shiprocket",
            type=IntegrationType.COURIER,
            enabled=True,
        )
    )
    await db_session.commit()
    assert len(await replay.prepare(db_session)) == 3
    assert await replay.prepare(db_session) == []  # safe to repeat
    before = await replay.snapshot(db_session)
    assert before["product_variants"] == [1, 100]

    client = await make_authenticated_client(db_session, permission_codes=["ims.read"])

    async def post(body):
        response = await client.post(replay.WEBHOOK_PATH, json=body, headers={"X-Api-Key": SECRET})
        return response.status_code

    results = await replay.send(post)
    assert {code for *_, code in results} == {200}
    data = (await client.get("/api/v1/ims/shipment-stock/activity")).json()["data"]
    assert len(data["courier_events"]) == replay.EXPECTED["courier_events"]
    assert data["counts"]["unmatched"] == replay.EXPECTED["unmatched_awbs"]
    assert data["counts"]["duplicates_7_days"] == replay.EXPECTED["repeats_ignored"]
    assert {u["awb"] for u in data["unmatched"]} == {"STG-AWB-1003B", "STG-AWB-9999"}
    assert await replay.snapshot(db_session) == before


async def test_prepare_refuses_a_database_with_other_orders(db_session: AsyncSession) -> None:
    from datetime import UTC, datetime

    db_session.add(
        Order(order_number="#41531", order_datetime=datetime.now(UTC), source_system="manual")
    )
    await db_session.commit()
    with pytest.raises(SystemExit, match="REFUSED"):
        await replay.prepare(db_session)


@pytest.mark.parametrize(
    "url,confirm",
    [
        ("https://ayushwellness-oms.onrender.com", "ayushwellness-oms.onrender.com"),
        ("https://staging.example.test", None),
        ("https://staging.example.test", "other.example.test"),
        ("http://staging.example.test", "staging.example.test"),
    ],
)
def test_unsafe_targets_are_refused(url, confirm) -> None:
    with pytest.raises(SystemExit, match="REFUSED"):
        replay.check_target(url, confirm)


@pytest.mark.parametrize(
    "name,value",
    [
        ("ENVIRONMENT", "production"),
        ("OMS_BOX_INVENTORY_AUTOMATION_ENABLED", True),
        ("IMS_SHIPMENT_STOCK_ENABLED", True),
        ("SHOPIFY_LIVE_MODE", True),
    ],
)
def test_database_commands_refuse_unsafe_settings(monkeypatch, name, value) -> None:
    monkeypatch.setattr(settings, "OMS_BOX_INVENTORY_AUTOMATION_ENABLED", False)
    monkeypatch.setattr(settings, name, value)
    with pytest.raises(SystemExit, match="REFUSED"):
        replay.check_environment()
