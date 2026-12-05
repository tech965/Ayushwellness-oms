"""Regression tests: /sources, /cod/summary and /cod/reports/partners.

Production returned an opaque HTTP 500 for these three endpoints when the
database schema was behind the deployed code (reconciliation tables or
`cod_remittances.bank_verification_reason` not migrated). Covered here:

* fully migrated schema: 200 with empty data and with Shiprocket unconfigured
  (missing configuration is reported, not an error);
* bank credits present: real values are returned;
* schema behind the code: an explicit 503 `schema_out_of_date` -- never a fake
  empty/zero payload and never an opaque 500.

Synthetic data only.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from app.core.config import settings
from app.db.session import get_db
from app.main import app
from app.models.remittance_reconciliation import BankCredit
from sqlalchemy import text

from tests.telecalling_test_utils import bearer_client, make_role, make_user

pytestmark = pytest.mark.asyncio

BASE = "/api/v1/remittance-reconciliation"
PATHS = [f"{BASE}/sources", f"{BASE}/cod/summary", f"{BASE}/cod/reports/partners"]
RANGE = {"date_from": "2026-11-01T00:00:00Z", "date_to": "2026-11-30T23:59:59Z"}


@pytest.fixture(autouse=True)
def _clear_override():
    yield
    app.dependency_overrides.clear()


async def _user(db):
    role = await make_role(db, name="R-sch", permission_codes=["reconciliation.read"])
    return await make_user(db, email="sch@example.com", role=role)


@pytest.mark.parametrize("path", PATHS)
async def test_endpoints_return_200_on_empty_migrated_schema(db_session, monkeypatch, path):
    monkeypatch.setattr(settings, "SHIPROCKET_EMAIL", "", raising=False)
    monkeypatch.setattr(settings, "SHIPROCKET_PASSWORD", "", raising=False)
    user = await _user(db_session)
    async with bearer_client(app, get_db, db_session, user.id) as client:
        r = await client.get(path, params=RANGE)
    assert r.status_code == 200, r.text


async def test_sources_reports_shiprocket_as_not_configured(db_session, monkeypatch):
    monkeypatch.setattr(settings, "SHIPROCKET_EMAIL", "", raising=False)
    monkeypatch.setattr(settings, "SHIPROCKET_PASSWORD", "", raising=False)
    user = await _user(db_session)
    async with bearer_client(app, get_db, db_session, user.id) as client:
        r = await client.get(f"{BASE}/sources")
    cod = {s["key"]: s for s in r.json()["data"]["cod"]}
    assert cod["shiprocket"]["api_configured"] is False


async def test_bank_credits_are_reflected_not_zeroed(db_session):
    user = await _user(db_session)
    db_session.add(
        BankCredit(
            amount=Decimal("250.00"),
            credit_date=datetime(2026, 11, 10, 9, 0, tzinfo=UTC),
            reference="SYN-REF-1",
            dedupe_key=uuid.uuid4().hex,
        )
    )
    await db_session.flush()
    async with bearer_client(app, get_db, db_session, user.id) as client:
        r = await client.get(f"{BASE}/cod/summary", params=RANGE)
    assert r.status_code == 200, r.text
    kpi = r.json()["data"]["kpis"]["unmatched_bank_credits"]
    assert kpi["count"] == 1 and Decimal(kpi["amount"]) == Decimal("250.00")


async def _assert_explicit_schema_error(client, path):
    r = await client.get(path, params=RANGE)
    assert r.status_code == 503, r.text
    body = r.json()
    assert body["success"] is False
    assert body["error"]["details"] == {"reason": "schema_out_of_date"}
    assert "migration" in body["error"]["message"].lower()
    assert "select" not in r.text.lower()  # no SQL leaked


@pytest.mark.parametrize("path", [PATHS[0]])
async def test_sources_missing_reconciliation_tables_is_explicit_503(db_session, path):
    user = await _user(db_session)
    await db_session.execute(text("DROP TABLE gateway_sync_states"))
    async with bearer_client(app, get_db, db_session, user.id) as client:
        await _assert_explicit_schema_error(client, path)


@pytest.mark.parametrize("path", PATHS[1:])
async def test_cod_reports_missing_bank_credits_table_is_explicit_503(db_session, path):
    user = await _user(db_session)
    await db_session.execute(text("DROP TABLE bank_credit_links"))
    await db_session.execute(text("DROP TABLE bank_credits"))
    async with bearer_client(app, get_db, db_session, user.id) as client:
        await _assert_explicit_schema_error(client, path)


@pytest.mark.parametrize("path", PATHS[1:])
async def test_cod_reports_missing_new_column_is_explicit_503(db_session, path):
    user = await _user(db_session)
    await db_session.execute(
        text("ALTER TABLE cod_remittances DROP COLUMN bank_verification_reason")
    )
    async with bearer_client(app, get_db, db_session, user.id) as client:
        await _assert_explicit_schema_error(client, path)
