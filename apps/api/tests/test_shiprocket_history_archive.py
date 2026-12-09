"""Local Shiprocket history: complete paging, no personal data, reconciliation."""

from __future__ import annotations

import pytest
from app.integrations.shiprocket import history_archive as archive

pytestmark = pytest.mark.asyncio


def order(n: int, status: str = "DELIVERED") -> dict:
    return {
        "id": n,
        "channel_order_id": f"A{n}",
        "status": status,
        "customer_name": "SECRET PERSON",
        "customer_phone": "9999999999",
        "shipments": [{"awb": f"AWB{n}"}],
        "products": [{"channel_sku": "SKU-1", "quantity": 2, "name": "x"}],
    }


class Client:
    """Like the live API for old orders: `total` is 0 although rows come back."""

    def __init__(self, orders, tracks=None):
        self.orders, self.tracks, self.calls = orders, tracks or {}, []

    async def request(self, method, path, params=None):
        self.calls.append(method)
        if path == "/orders":
            first = (params["page"] - 1) * params["per_page"]
            return {
                "data": self.orders[first : first + params["per_page"]],
                "meta": {"pagination": {"total": 0}},
            }
        return {"tracking_data": {"shipment_track_activities": self.tracks[path.split("/")[-1]]}}


def test_months_use_the_date_format_the_api_accepts():
    assert list(archive.months("2025-12", "2026-01")) == [
        ("2025-12", "01-Dec-2025", "31-Dec-2025"),
        ("2026-01", "01-Jan-2026", "31-Jan-2026"),
    ]


async def test_pages_to_the_end_and_stores_no_personal_data(tmp_path):
    path = tmp_path / "h.sqlite3"
    store = archive.open_store(str(path))
    client = Client([order(n) for n in range(250)])
    for _ in range(2):  # repeating changes nothing
        assert await archive.sync_month(client, store, "2025-12", "a", "b", pause=0) == (250, True)
    assert archive.report(store)["orders"] == 250
    assert set(client.calls) == {"GET"}
    store.close()
    assert b"SECRET PERSON" not in path.read_bytes()
    assert b"9999999999" not in path.read_bytes()


async def test_an_error_body_is_not_a_complete_month(tmp_path):
    class Broken:
        async def request(self, *a, **k):
            return {"message": "Failed to parse from date"}

    store = archive.open_store(str(tmp_path / "h.sqlite3"))
    assert await archive.sync_month(Broken(), store, "2025-12", "a", "b", pause=0) == (0, False)
    assert archive.report(store)["incomplete_months"] == ["2025-12"]


async def test_tracking_is_compared_with_the_status(tmp_path):
    def scan(label, hour):
        return {"sr-status-label": label, "date": f"2026-10-01 {hour:02d}:00:00"}

    store = archive.open_store(str(tmp_path / "h.sqlite3"))
    client = Client(
        [order(1), order(2, "RTO DELIVERED")],
        {"AWB1": [scan("PICKED UP", 1), scan("DELIVERED", 2)], "AWB2": [scan("PICKED UP", 1)]},
    )
    await archive.sync_month(client, store, "2026-10", "a", "b", pause=0)
    assert await archive.sync_tracking(client, store, limit=10, pause=0) == (2, 0)
    assert await archive.sync_tracking(client, store, limit=10, pause=0) == (0, 0)
    assert archive.report(store)["tracking_issues"] == {"rto_delivered_without_return_scan": 1}


async def test_a_month_without_orders_is_complete_and_archived_statuses_are_normalised(tmp_path):
    class Empty:
        async def request(self, *a, **k):
            return {"data": None, "meta": {}}

    store = archive.open_store(str(tmp_path / "h.sqlite3"))
    assert await archive.sync_month(Empty(), store, "2024-04", "a", "b", pause=0) == (0, True)
    assert archive.minimal({"id": 1, "status": "RTO_DELIVERED"})[3] == "RTO DELIVERED"


def test_comparison_with_the_oms_reports_counts_only(tmp_path):
    from datetime import UTC, datetime

    store = archive.open_store(str(tmp_path / "h.sqlite3"))
    rows = [
        (1, "A1", "AWB1", "DELIVERED", None, None, "01-10-2026 10:00:00", "[]"),
        (2, "A2", "AWB2", "RTO DELIVERED", None, None, None, "[]"),
        (3, "A3", "AWB3", "DELIVERED", None, None, None, "[]"),
        (4, "A4", "AWB4", "LOST", None, None, None, "[]"),
    ]
    store.executemany("INSERT INTO orders VALUES (?,?,?,?,?,?,?,?)", rows)
    oms = [
        ("AWB1", "delivered", datetime(2026, 10, 5, tzinfo=UTC)),
        ("AWB2", "in_transit", None),
        ("AWB4", "in_transit", None),
        ("AWB9", "delivered", None),
    ]
    result = archive.compare(store, iter(oms))
    assert result["counts"] == {
        "shiprocket_only": 1,
        "shiprocket_only_final": 1,
        "in_both": 3,
        "shiprocket_status_unmapped": 1,
        "delivered_date_differs": 1,
        "oms_only": 1,
    }
    assert result["status_disagreements"] == {"shiprocket rto_delivered / oms in_transit": 1}
