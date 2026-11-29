"""Shiprocket COD remittance + settlement-report sync (GET, limit/offset).

Contract (Shiprocket Support): `GET /v1/cod/remittance` -> remittance_id, awb,
order_id, cod_amount, status (Initiated / PENDING / SUCCESS / Failed);
`GET /v1/cod/settlement_report` -> remittance_id, awb, settlement_date,
bank_amount (+ transaction_type); max limit 500. Both: Bearer token + X-API-KEY.
Mocked transport only -- no live Shiprocket request is ever made.

Rules under test:
  Initiated -> Payment Initiated      PENDING -> Payment in Transit (not outstanding)
  SUCCESS   -> Success ONLY with matching settlement evidence (else still Initiated)
  Failed    -> reopened into outstanding (Pending)
  bank_amount = exact NET credit; reversals are negative rows; one remittance's
  net is split once across its AWBs in proportion to their COD amounts.
"""

from __future__ import annotations

from decimal import Decimal

import httpx
import pytest
from app.core.exceptions import IntegrationError, ValidationError
from app.main import app
from app.models.remittance_reconciliation import CodRemittanceLine, GatewaySyncState
from app.services import cod_reconciliation_service as svc_module
from app.services.cod_reconciliation_service import CodReconciliationService
from sqlalchemy import func, select

from tests.test_cod_crf_sync_flow import _adapter, _page_of, _Shiprocket
from tests.test_crf_line_bank_link import _amt, _credit
from tests.test_remittance_drilldowns import BASE, _admin, _client, _walk
from tests.test_remittance_manual_match_and_uploads import _dp, _order

pytestmark = pytest.mark.asyncio
D = Decimal
SETTLE_URL = "https://api.shiprocket.in/v1/cod/settlement_report"


@pytest.fixture(autouse=True)
def _clear_override():
    yield
    app.dependency_overrides.clear()


def _rem(rid: str, awb: str, amount, status: str, order_id: str = "SR1") -> dict:
    return {
        "remittance_id": rid,
        "awb": awb,
        "order_id": order_id,
        "cod_amount": amount,
        "status": status,
    }


def _set(rid: str, awb: str, bank_amount, date: str = "2026-11-20", kind: str = "payout") -> dict:
    return {
        "remittance_id": rid,
        "awb": awb,
        "settlement_date": date,
        "bank_amount": bank_amount,
        "transaction_type": kind,
    }


class _Both:
    """One mock transport serving both endpoints from their own page lists."""

    def __init__(self, remittances=None, settlements=None, *, settlement_status=200, meta=None):
        self.remittances = remittances or []
        self.settlements = settlements or []
        self.settlement_status = settlement_status
        self.meta = meta
        self.shiprocket = _Shiprocket(remittance=self._route)

    def _route(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/settlement_report"):
            if self.settlement_status != 200:
                return httpx.Response(self.settlement_status, json={"message": "no"})
            pages = self.settlements
        else:
            pages = self.remittances
        page = _page_of(request)
        body = {"data": pages[page - 1] if page <= len(pages) else []}
        if self.meta:
            body.update(self.meta(page, len(pages)))
        return httpx.Response(200, json=body)

    def adapter(self):
        return _adapter(self.shiprocket)


async def _link_ref(client, credit, remittance_id: str, amount: str):
    """Manual, person-verified bank evidence for a remittance (existing reference link)."""
    return await client.post(
        f"{BASE}/cod/bank-links",
        json={
            "bank_credit_id": str(credit.id),
            "reference": remittance_id,
            "bank_reference": credit.reference,
            "amount": amount,
            "reason": "Checked statement",
        },
    )


async def _lines(db) -> list[CodRemittanceLine]:
    return list((await db.execute(select(CodRemittanceLine))).scalars().all())


async def _line_row(db, rid: str, awb: str) -> CodRemittanceLine:
    return (
        await db.execute(
            select(CodRemittanceLine).where(
                CodRemittanceLine.remittance_reference == rid, CodRemittanceLine.awb == awb
            )
        )
    ).scalar_one()


async def _seed(db, rems, settlements=None):
    svc = CodReconciliationService(db)
    await svc.sync_remittances(_Both([rems]).adapter())
    if settlements is not None:
        await svc.sync_settlements(_Both(settlements=[settlements]).adapter())


async def _cards(db, params=None, admin=None):
    async with _client(db, admin or await _admin(db)) as client:
        res = await client.get(f"{BASE}/cod/summary", params=params or _dp())
        assert res.status_code == 200, res.text
        data = res.json()["data"]
        return data["kpis"], data["data_coverage"]


# ------------------------------------------------------------ endpoints


async def test_both_endpoints_are_gets_with_bearer_api_key_and_offset_paging():
    full = [_rem(f"R{i}", f"A{i}", 1, "PENDING") for i in range(500)]
    both = _Both([full, [_rem("R500", "A500", 1, "PENDING")]], [[_set("R1", "A1", 5)]])
    adapter = both.adapter()

    rec1, more1 = await adapter.fetch_cod_remittances(page=1)
    rec2, more2 = await adapter.fetch_cod_remittances(page=2)
    settle, _ = await adapter.fetch_cod_settlements(page=1)

    assert (len(rec1), more1, len(rec2), more2, len(settle)) == (500, True, 1, False, 1)
    calls = both.shiprocket.remittance_calls
    assert [c.method for c in calls] == ["GET"] * 3
    assert [dict(c.url.params) for c in calls] == [
        {"limit": "500", "offset": "0"},  # remittances: limit + offset
        {"limit": "500", "offset": "500"},
        {"page": "1", "limit": "500"},  # settlement report: page + limit
    ]
    assert calls[2].url.copy_with(query=None) == httpx.URL(SETTLE_URL)
    for call in calls:
        assert call.headers["authorization"] == "Bearer tok-secret"
        assert call.headers["x-api-key"] == "key-123"


async def test_limit_is_never_sent_above_the_documented_500():
    both = _Both([[_rem("R1", "A1", 1, "PENDING")]])
    await both.adapter().fetch_cod_remittances(limit=5000)
    assert both.shiprocket.remittance_calls[0].url.params["limit"] == "500"


async def test_settlement_pages_first_middle_final_empty_use_page_and_the_response_flags():
    pages = [[_set(f"R{p}", f"A{p}", 1)] for p in (1, 2, 3)]
    both = _Both(
        settlements=pages,
        meta=lambda page, n: {"page": page, "total_pages": n, "has_more": page < n},
    )
    adapter = both.adapter()
    got = [await adapter.fetch_cod_settlements(page=p) for p in (1, 2, 3, 4)]
    assert [(len(rows), more) for rows, more in got] == [
        (1, True),
        (1, True),
        (1, False),
        (0, False),
    ]
    params = [dict(c.url.params) for c in both.shiprocket.remittance_calls]
    assert params == [{"page": str(p), "limit": "500"} for p in (1, 2, 3, 4)]  # never `offset`


async def test_settlement_total_pages_decides_when_has_more_is_absent():
    both = _Both(
        settlements=[[_set("R1", "A1", 1)]] * 3,
        meta=lambda p, n: {"page": p, "total_pages": 3},
    )
    adapter = both.adapter()
    assert (await adapter.fetch_cod_settlements(page=2))[1] is True
    assert (await adapter.fetch_cod_settlements(page=3))[1] is False


async def test_settlement_response_for_a_different_page_is_refused():
    both = _Both(settlements=[[_set("R1", "A1", 1)]], meta=lambda p, n: {"page": 9})
    with pytest.raises(IntegrationError, match="returned page 9 for requested page 1"):
        await both.adapter().fetch_cod_settlements(page=1)


async def test_remittance_first_middle_final_and_empty_pages_use_limit_and_offset():
    full = [_rem(f"R{i}", f"A{i}", 1, "PENDING") for i in range(500)]
    both = _Both([full, full, [_rem("RZ", "AZ", 1, "PENDING")]])
    adapter = both.adapter()
    got = [await adapter.fetch_cod_remittances(page=p) for p in (1, 2, 3, 4)]
    assert [(len(rows), more) for rows, more in got] == [
        (500, True),
        (500, True),
        (1, False),
        (0, False),
    ]
    params = [dict(c.url.params) for c in both.shiprocket.remittance_calls]
    assert params == [{"limit": "500", "offset": str(o)} for o in (0, 500, 1000, 1500)]


async def test_empty_first_page_is_a_complete_empty_sync(db_session):
    svc = CodReconciliationService(db_session)
    assert (await svc.sync_remittances(_Both([[]]).adapter()))["lines_created"] == 0
    assert (await svc.sync_settlements(_Both(settlements=[[]]).adapter()))["settlements_seen"] == 0


async def test_remittance_repeated_page_is_an_error_but_keeps_what_was_read(db_session):
    full = [_rem(f"R{i}", f"A{i}", 1, "PENDING") for i in range(500)]
    both = _Both([full, full, full])  # the API ignores offset: page 2 repeats page 1
    with pytest.raises(ValidationError, match="same page twice"):
        await CodReconciliationService(db_session).sync_remittances(both.adapter())
    assert len(await _lines(db_session)) == 500  # kept, but never reported as complete


@pytest.mark.parametrize("what", ["remittance", "settlement"])
async def test_a_truncated_sync_is_never_reported_successful(db_session, monkeypatch, what):
    monkeypatch.setattr(svc_module, "SYNC_MAX_PAGES", 1)
    both = _Both(
        [[_rem(f"R{i}", f"A{i}", 1, "PENDING") for i in range(500)]] * 2,
        [[_set(f"R{i}", f"A{i}", 1)] for i in range(3)],
        meta=lambda p, n: {"page": p, "has_more": True} if what == "settlement" else {},
    )
    svc = CodReconciliationService(db_session)
    run = svc.sync_remittances if what == "remittance" else svc.sync_settlements
    with pytest.raises(ValidationError, match="incomplete"):
        await run(both.adapter())


@pytest.mark.parametrize("what", ["remittance", "settlement"])
async def test_403_names_the_missing_scope_and_api_key(what):
    mock = _Shiprocket(remittance=lambda _r: httpx.Response(403, json={"message": "no"}))
    adapter = _adapter(mock)
    call = adapter.fetch_cod_remittances if what == "remittance" else adapter.fetch_cod_settlements
    with pytest.raises(IntegrationError) as exc:
        await call()
    assert exc.value.details["status_code"] == 403
    assert "cod_remittance_read" in exc.value.message and "403" in exc.value.message


async def test_full_history_is_read_across_pages_and_truncation_is_an_error(
    db_session, monkeypatch
):
    pages = [[_rem(f"R{p}-{i}", f"A{p}-{i}", 1, "PENDING") for i in range(500)] for p in range(3)]
    result = await CodReconciliationService(db_session).sync_remittances(_Both(pages).adapter())
    assert result["lines_created"] == 1500  # every page, nothing dropped

    monkeypatch.setattr(svc_module, "SYNC_MAX_PAGES", 2)
    with pytest.raises(ValidationError, match="incomplete"):
        await CodReconciliationService(db_session).sync_remittances(_Both(pages).adapter())


async def test_settlement_walk_that_repeats_a_page_is_an_error_not_a_quiet_stop(db_session):
    same = [[_set("R1", "A1", 1)]]
    both = _Both(settlements=same * 3, meta=lambda page, n: {"has_more": True})
    # every page reports more, and page 2 equals page 1 -> the history cannot be completed
    with pytest.raises(ValidationError, match="same page twice"):
        await CodReconciliationService(db_session).sync_settlements(both.adapter())


# ------------------------------------------------- all four statuses


async def test_each_status_is_stored_by_remittance_id_and_awb_without_raw_payloads(db_session):
    await _seed(
        db_session,
        [
            _rem("R1", "A1", 100, "Initiated"),
            _rem("R2", "A2", 200, "PENDING"),
            _rem("R3", "A3", 300, "SUCCESS"),
            _rem("R4", "A4", 400, "Failed"),
        ],
    )
    got = {ln.dedupe_key: ln for ln in await _lines(db_session)}
    assert {k: v.raw_row["status"] for k, v in got.items()} == {
        "shiprocket_crf:R1:A1": "initiated",
        "shiprocket_crf:R2:A2": "pending",
        "shiprocket_crf:R3:A3": "success",
        "shiprocket_crf:R4:A4": "failed",
    }
    assert set(got["shiprocket_crf:R1:A1"].raw_row) == {
        "remittance_id",
        "awb",
        "order_id",
        "cod_amount",
        "status",
    }


async def test_unknown_status_is_skipped_never_guessed(db_session):
    out = await CodReconciliationService(db_session).sync_remittances(
        _Both([[_rem("R1", "A1", 5, "Teleported"), _rem("R2", "A2", 5, "PENDING")]]).adapter()
    )
    assert out["skipped"] == 1 and len(await _lines(db_session)) == 1


async def test_transitions_update_the_same_remittance_never_a_second_payout(db_session):
    svc = CodReconciliationService(db_session)
    for status in ("Initiated", "PENDING", "SUCCESS"):
        await svc.sync_remittances(_Both([[_rem("R1", "AWB-1", 800, status)]]).adapter())
        (line,) = await _lines(db_session)
        assert line.raw_row["status"] == status.lower()
    assert line.remittance_amount == D("800")

    await svc.sync_remittances(_Both([[_rem("R2", "AWB-2", 500, "PENDING")]]).adapter())
    await svc.sync_remittances(_Both([[_rem("R2", "AWB-2", 500, "Failed")]]).adapter())
    assert (await _line_row(db_session, "R2", "AWB-2")).raw_row["status"] == "failed"
    assert len(await _lines(db_session)) == 2


async def test_a_resync_keeps_the_settlement_already_attached(db_session):
    await _seed(db_session, [_rem("R1", "A1", 100, "SUCCESS")], [_set("R1", "A1", 90)])
    await CodReconciliationService(db_session).sync_remittances(
        _Both([[_rem("R1", "A1", 100, "SUCCESS")]]).adapter()
    )
    assert D((await _line_row(db_session, "R1", "A1")).raw_row["bank_amount"]) == D("90")


async def test_duplicate_records_and_repeat_syncs_never_duplicate(db_session):
    svc = CodReconciliationService(db_session)
    pages = [[_rem("R7", "A7", 100, "SUCCESS"), _rem("R7", "A7", 100, "SUCCESS")]]
    await svc.sync_remittances(_Both(pages).adapter())
    await svc.sync_remittances(_Both(pages).adapter())
    assert (await db_session.execute(select(func.count(CodRemittanceLine.id)))).scalar_one() == 1


async def test_partial_payouts_for_one_order_are_separate_remittances(db_session):
    await _seed(
        db_session,
        [_rem("R5", "AWB-5", 300, "SUCCESS"), _rem("R6", "AWB-5", 300, "Initiated")],
    )
    assert len(await _lines(db_session)) == 2


# ------------------------------------------------------ settlement


async def test_one_remittance_over_several_awbs_uses_each_awb_row_as_given(db_session):
    """Shiprocket already split the credit by COD amount and took the fees off: each
    row is that AWB's own share. Rows 290 / 90 stay 290 / 90 (a proportional re-split of
    380 by COD 300:100 would wrongly give 285 / 95)."""
    await _seed(
        db_session,
        [_rem("R9", "AWB-A", 300, "SUCCESS"), _rem("R9", "AWB-B", 100, "SUCCESS")],
        [_set("R9", "AWB-A", 290), _set("R9", "AWB-B", 90)],
    )
    a = await _line_row(db_session, "R9", "AWB-A")
    b = await _line_row(db_session, "R9", "AWB-B")
    assert (D(a.raw_row["bank_amount"]), D(b.raw_row["bank_amount"])) == (D("290"), D("90"))
    # and a repeat sync neither adds nor redistributes anything
    await CodReconciliationService(db_session).sync_settlements(
        _Both(settlements=[[_set("R9", "AWB-A", 290), _set("R9", "AWB-B", 90)]]).adapter()
    )
    a = await _line_row(db_session, "R9", "AWB-A")
    assert D(a.raw_row["bank_amount"]) == D("290")


async def test_multi_awb_remittance_reaches_the_dashboard_per_order(db_session):
    await _order(db_session, "MA1", "300", awb="AWB-A")
    await _order(db_session, "MA2", "100", awb="AWB-B")
    await _seed(
        db_session,
        [_rem("R9", "AWB-A", 300, "SUCCESS"), _rem("R9", "AWB-B", 100, "SUCCESS")],
        [_set("R9", "AWB-A", 290), _set("R9", "AWB-B", 90)],
    )
    k, _ = await _cards(db_session)
    assert _amt(k, "payment_success") == D("380")  # 290 + 90, exactly the supplied rows
    assert k["payment_success"]["count"] == 2
    assert _amt(k, "payment_pending") == D("0")
    assert _amt(k, "payment_awaiting_settlement") == D("0")


async def test_reversal_rows_are_negative_net_off_and_resyncs_do_not_double_count(db_session):
    await _seed(db_session, [_rem("R1", "A1", 1000, "SUCCESS")])
    rows = [
        _set("R1", "A1", 1000, "2026-11-20"),
        _set("R1", "A1", -300, "2026-11-25", "reversal"),
    ]
    svc = CodReconciliationService(db_session)
    out = await svc.sync_settlements(_Both(settlements=[rows]).adapter())
    assert out["settlements_reversals"] == 1 and out["settlements_matched"] == 2
    await svc.sync_settlements(_Both(settlements=[rows]).adapter())  # duplicate synchronisation
    line = await _line_row(db_session, "R1", "A1")
    assert D(line.raw_row["bank_amount"]) == D("700")
    assert line.remittance_date.date().isoformat() == "2026-11-25"


async def test_settlement_needs_the_same_remittance_id_and_awb(db_session):
    await _seed(db_session, [_rem("R8", "AWB-8", 1000, "SUCCESS")])
    out = await CodReconciliationService(db_session).sync_settlements(
        _Both(
            settlements=[
                [
                    _set("R8", "AWB-OTHER", 500),  # right remittance, AWB not on it
                    _set("RX", "AWB-X", 50),  # no such remittance
                    {"remittance_id": "R8", "awb": "AWB-8"},  # no bank_amount
                ]
            ]
        ).adapter()
    )
    assert (out["settlements_mismatched"], out["settlements_unmatched"]) == (1, 1)
    assert out["settlements_skipped"] == 1 and out["settlements_matched"] == 0
    assert "bank_amount" not in (await _line_row(db_session, "R8", "AWB-8")).raw_row


async def test_failed_lines_receive_no_settlement_share(db_session):
    await _seed(
        db_session,
        [_rem("R1", "A1", 100, "SUCCESS"), _rem("R1", "A2", 100, "Failed")],
        [_set("R1", "A1", 90), _set("R1", "A2", 50)],
    )
    assert D((await _line_row(db_session, "R1", "A1")).raw_row["bank_amount"]) == D("90")
    assert "bank_amount" not in (await _line_row(db_session, "R1", "A2")).raw_row


# --------------------------------------------- sync state / error exposure


async def test_sync_all_records_success_partial_and_failure_for_the_dashboard(db_session):
    await _order(db_session, "ST1", "1000", awb="AWB-ST1")
    admin = await _admin(db_session)
    svc = CodReconciliationService(db_session)
    ok = _Both([[_rem("R1", "AWB-ST1", 100, "SUCCESS")]], [[_set("R1", "AWB-ST1", 100)]])
    await svc.sync_all(ok.adapter(), trigger="manual")
    _, cov = await _cards(db_session, admin=admin)
    assert (cov["last_sync_status"], cov["last_sync_error"]) == ("success", None)
    assert cov["last_api_sync_at"] is not None

    partial = _Both([[_rem("R1", "AWB-ST1", 100, "SUCCESS")]], settlement_status=403)
    out = await svc.sync_all(partial.adapter())
    assert "cod_remittance_read" in out["settlement_error"]
    _, cov = await _cards(db_session, admin=admin)
    assert cov["last_sync_status"] == "partial" and "Settlement report" in cov["last_sync_error"]
    assert await _line_row(db_session, "R1", "AWB-ST1") is not None  # data kept

    denied = _Shiprocket(remittance=lambda _r: httpx.Response(403, json={}))
    with pytest.raises(IntegrationError):
        await svc.sync_all(_adapter(denied))
    state = (await db_session.execute(select(GatewaySyncState))).scalar_one()
    assert state.last_status == "failed" and "cod_remittance_read" in state.last_error
    assert state.last_success_at is not None  # the earlier success is still remembered


async def test_missing_credentials_surface_as_a_clear_error(db_session, monkeypatch):
    from app.core.config import settings
    from app.integrations.shiprocket.adapter import ShiprocketAdapter

    monkeypatch.setattr(settings, "SHIPROCKET_EMAIL", None)
    monkeypatch.setattr(settings, "SHIPROCKET_PASSWORD", None)
    with pytest.raises(IntegrationError):
        await CodReconciliationService(db_session).sync_all(ShiprocketAdapter())


# ------------------------------------------- the four dashboard amounts


async def _scenario(db):
    """Eight delivered COD orders of 1,000:
    O1 SUCCESS 1000, settled net 950 (charges)   -> Success 950
    O2 SUCCESS 1000, no settlement row            -> Awaiting settlement 1000 (not Initiated)
    O3 Initiated 400 (partial)                    -> Initiated 400, Pending 600
    O4 PENDING 1000                               -> In Transit 1000
    O5 Failed 1000                                -> Pending 1000 (reopened)
    O6 SUCCESS 600 settled 600 + Initiated 400    -> Success 600, Initiated 400
    O7 nothing reported                           -> Pending 1000
    O8 SUCCESS 1000, settled 1000, then reversed 400 -> Success 600
    """
    for n in range(1, 9):
        await _order(db, f"FN{n}", "1000", awb=f"AWB-F{n}")
    await _seed(
        db,
        [
            _rem("F1", "AWB-F1", 1000, "SUCCESS"),
            _rem("F2", "AWB-F2", 1000, "SUCCESS"),
            _rem("F3", "AWB-F3", 400, "Initiated"),
            _rem("F4", "AWB-F4", 1000, "PENDING"),
            _rem("F5", "AWB-F5", 1000, "Failed"),
            _rem("F6", "AWB-F6", 600, "SUCCESS"),
            _rem("F6B", "AWB-F6", 400, "Initiated"),
            _rem("F8", "AWB-F8", 1000, "SUCCESS"),
        ],
        [
            _set("F1", "AWB-F1", 950),
            _set("F6", "AWB-F6", 600),
            _set("F8", "AWB-F8", 1000),
            _set("F8", "AWB-F8", -400, "2026-11-25", "reversal"),
        ],
    )


async def test_the_four_amounts_follow_the_confirmed_rules_and_never_overlap(db_session):
    await _scenario(db_session)
    k, cov = await _cards(db_session)
    assert _amt(k, "payment_success") == D("2150")  # 950 + 600 + 600
    assert _amt(k, "payment_initiated") == D("800")  # Initiated only: O3 400 + O6 400
    assert _amt(k, "payment_awaiting_settlement") == D("1000")  # O2: SUCCESS, no settlement
    assert _amt(k, "payment_in_transit") == D("1000")  # O4
    assert _amt(k, "payment_pending") == D("2600")  # O3 600 + O5 1000 + O7 1000
    assert k["payment_in_transit"]["count"] == 1
    assert k["payment_success"]["count"] == 3 and k["payment_initiated"]["count"] == 2
    assert k["payment_awaiting_settlement"]["count"] == 1
    # Failed stays informational: the part of Pending on failed payouts.
    assert _amt(k, "payment_failed") == D("1000")
    # SUCCESS lines still lacking a settlement row (F2 only) -- the dashboard warns.
    assert cov["crf_lines_without_settlement"] == 1


async def test_cards_equal_their_drilldowns_and_respect_the_date_filter(db_session):
    await _scenario(db_session)
    far = {"date_from": "2090-01-01T00:00:00Z", "date_to": "2091-01-01T00:00:00Z"}
    async with _client(db_session, await _admin(db_session)) as client:
        for params in (_dp(), far):
            summary = (await client.get(f"{BASE}/cod/summary", params=params)).json()["data"][
                "kpis"
            ]
            for kpi in (
                "payment_success",
                "payment_initiated",
                "payment_in_transit",
                "payment_awaiting_settlement",
                "payment_pending",
            ):
                rows, totals, total_items = await _walk(client, "cod", kpi, params)
                assert total_items == len(rows) == summary[kpi]["count"], (kpi, params)
                assert D(totals["amount"]) == D(summary[kpi]["amount"]), (kpi, params)
    assert D(summary["payment_in_transit"]["amount"]) == D("0")  # far range excludes all


async def test_missing_settlement_is_not_presented_as_bank_payment(db_session):
    await _order(db_session, "MS1", "1000", awb="AWB-M1")
    await _seed(db_session, [_rem("M1", "AWB-M1", 1000, "SUCCESS")])
    k, cov = await _cards(db_session)
    assert _amt(k, "payment_success") == D("0")
    assert _amt(k, "payment_initiated") == D("0")  # SUCCESS is not Initiated
    assert _amt(k, "payment_pending") == D("0")  # and it is no longer outstanding either
    assert _amt(k, "payment_awaiting_settlement") == D("1000")  # exposed, with a warning
    assert k["payment_awaiting_settlement"]["count"] == 1
    assert cov["crf_lines_without_settlement"] == 1


# ------------------------------- manual bank evidence vs settlement: no double count


async def test_manual_verified_credit_counts_for_success_without_a_settlement_row(db_session):
    await _order(db_session, "MV1", "1000", awb="AWB-V1")
    await _seed(db_session, [_rem("V1", "AWB-V1", 1000, "SUCCESS")])
    credit = await _credit(db_session, "1000", "NEFT AWB-V1", "mv1")
    admin = await _admin(db_session)
    async with _client(db_session, admin) as client:
        assert (await _link_ref(client, credit, "V1", "1000")).status_code == 201
    k, _ = await _cards(db_session, admin=admin)
    assert _amt(k, "payment_success") == D("1000")  # a person verified the bank credit
    assert _amt(k, "payment_awaiting_settlement") == D("0")


async def test_a_partly_verified_success_leaves_only_the_rest_awaiting(db_session):
    await _order(db_session, "MV2", "1000", awb="AWB-V2")
    await _seed(db_session, [_rem("V2", "AWB-V2", 1000, "SUCCESS")])
    credit = await _credit(db_session, "400", "NEFT AWB-V2", "mv2")
    admin = await _admin(db_session)
    async with _client(db_session, admin) as client:
        assert (await _link_ref(client, credit, "V2", "400")).status_code == 201
    k, _ = await _cards(db_session, admin=admin)
    assert (_amt(k, "payment_success"), _amt(k, "payment_awaiting_settlement")) == (
        D("400"),
        D("600"),
    )


async def test_settlement_and_manual_link_on_the_same_line_count_once(db_session):
    await _order(db_session, "MV3", "1000", awb="AWB-V3")
    await _seed(db_session, [_rem("V3", "AWB-V3", 1000, "SUCCESS")])
    credit = await _credit(db_session, "1000", "NEFT AWB-V3", "mv3")
    admin = await _admin(db_session)
    async with _client(db_session, admin) as client:
        assert (await _link_ref(client, credit, "V3", "1000")).status_code == 201
    # the settlement report arrives later and says 970 was credited (fees taken off)
    await CodReconciliationService(db_session).sync_settlements(
        _Both(settlements=[[_set("V3", "AWB-V3", 970)]]).adapter()
    )
    k, _ = await _cards(db_session, admin=admin)
    assert _amt(k, "payment_success") == D("970")  # the settlement figure, not 970 + 1000
    assert _amt(k, "payment_awaiting_settlement") == D("0")
    assert _amt(k, "payment_initiated") == D("0")
    # the manual evidence is preserved (still linked), just not counted a second time
    from app.models.remittance_reconciliation import BankCreditLink

    links = (await db_session.execute(select(BankCreditLink))).scalars().all()
    assert len(links) == 1 and links[0].reversed_at is None
