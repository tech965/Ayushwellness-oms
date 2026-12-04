"""Tests for `app.services.shopify_historical_csv_import` -- the CSV
fallback for Historical Order Recovery when `read_all_orders` is not
granted. Modeled on `app.services.remittance_upload_parser`'s own test
coverage style: recognized/unrecognized columns, oversized file/row-count
rejection, forced needs_review on a missing required field, and ambiguous
columns rejected rather than guessed.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from app.core.exceptions import ValidationError
from app.services import shopify_historical_csv_import as csv_import

HEADER = "Shopify Order ID,Order Number,Order Date,Financial Status,Cancelled\n"


def _csv(*rows: str) -> bytes:
    return (HEADER + "\n".join(rows) + "\n").encode("utf-8")


def _row(order_id: str, date_str: str, *, status: str = "paid", cancelled: str = "false") -> str:
    return f"{order_id},#{order_id},{date_str},{status},{cancelled}"


# --- Recognized / unrecognized columns ---------------------------------------


def test_analyze_headers_recognizes_template_headers() -> None:
    data = _csv("1001,#1001,2024-01-01,paid,false")
    analysis, _table = csv_import.analyze_headers("orders.csv", data)

    assert analysis.mapping.keys() == set(csv_import.FIELDS.keys())
    assert not analysis.problems


def test_analyze_headers_recognizes_shopify_export_synonyms() -> None:
    data = (
        b"Name,Financial Status,Created at\n"
        b"#2001,paid,2024-01-01\n"
    )
    analysis, _table = csv_import.analyze_headers("orders.csv", data)

    assert "order_number" in analysis.mapping
    assert "financial_status" in analysis.mapping
    assert "order_datetime" in analysis.mapping
    # external_id has no synonym in this header row -- required field missing.
    assert "external_id" in analysis.missing


def test_analyze_headers_reports_unrecognized_columns_as_ignored() -> None:
    data = (
        b"Shopify Order ID,Some Unrelated Column\n"
        b"1001,whatever\n"
    )
    analysis, _table = csv_import.analyze_headers("orders.csv", data)

    assert "Some Unrelated Column" in analysis.ignored


# --- Ambiguous columns are rejected, never guessed ---------------------------


def test_ambiguous_columns_are_rejected_not_guessed() -> None:
    data = (
        b"Shopify Order ID,Financial Status,Payment Status\n"
        b"1001,paid,paid\n"
    )
    analysis, _table = csv_import.analyze_headers("orders.csv", data)

    assert "financial_status" in analysis.ambiguous
    with pytest.raises(ValidationError):
        csv_import.parse_orders_csv("orders.csv", data)


def test_ambiguous_column_resolved_by_explicit_column_map() -> None:
    data = (
        b"Shopify Order ID,Financial Status,Payment Status,Order Date,Cancelled\n"
        b"1001,paid,paid,2024-01-01,false\n"
    )
    parsed = csv_import.parse_orders_csv(
        "orders.csv", data, column_map={"financial_status": "Financial Status"}
    )
    assert parsed.total_rows == 1
    assert parsed.rows[0].external_id == "1001"


# --- Oversized file / row-count rejection ------------------------------------


def test_oversized_file_is_rejected() -> None:
    oversized = b"x" * (csv_import.MAX_FILE_BYTES + 1)
    with pytest.raises(ValidationError, match="larger than"):
        csv_import.validate_file("orders.csv", oversized)


def test_too_many_rows_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(csv_import, "MAX_ROWS", 2)
    rows = [f"{i},#${i},2024-01-01,paid,false" for i in range(5)]
    data = _csv(*rows)

    with pytest.raises(ValidationError, match="more than"):
        csv_import.parse_orders_csv("orders.csv", data)


def test_wrong_file_extension_is_rejected() -> None:
    with pytest.raises(ValidationError, match=r"\.csv"):
        csv_import.validate_file("orders.xlsx", b"not,relevant")


def test_empty_file_is_rejected() -> None:
    with pytest.raises(ValidationError, match="empty"):
        csv_import.validate_file("orders.csv", b"")


# --- Forced needs_review on a missing required field -------------------------


def test_row_missing_financial_status_is_forced_to_needs_review() -> None:
    data = _csv("1001,#1001,2024-01-01,,false")
    parsed = csv_import.parse_orders_csv("orders.csv", data)

    assert parsed.forced_needs_review_count == 1
    row = parsed.rows[0]
    assert row.forced_needs_review is True

    classification = csv_import.classify_csv_rows(parsed.rows)
    assert classification["confirmed_safe"] == []
    assert [d["external_id"] for d in classification["needs_review"]] == ["1001"]


def test_row_missing_cancellation_signal_is_forced_to_needs_review() -> None:
    data = _csv("1002,#1002,2024-01-01,paid,")
    parsed = csv_import.parse_orders_csv("orders.csv", data)

    assert parsed.forced_needs_review_count == 1
    classification = csv_import.classify_csv_rows(parsed.rows)
    assert classification["confirmed_safe"] == []
    assert [d["external_id"] for d in classification["needs_review"]] == ["1002"]


def test_row_missing_cancellation_column_entirely_is_forced_to_needs_review() -> None:
    data = b"Shopify Order ID,Financial Status\n1003,paid\n"
    parsed = csv_import.parse_orders_csv("orders.csv", data)

    assert parsed.forced_needs_review_count == 1
    classification = csv_import.classify_csv_rows(parsed.rows)
    assert [d["external_id"] for d in classification["needs_review"]] == ["1003"]


def test_row_with_every_required_field_can_be_confirmed_safe() -> None:
    data = _csv("1004,#1004,2024-01-01,paid,false")
    parsed = csv_import.parse_orders_csv("orders.csv", data)

    assert parsed.forced_needs_review_count == 0
    classification = csv_import.classify_csv_rows(parsed.rows)
    assert [d["external_id"] for d in classification["confirmed_safe"]] == ["1004"]


def test_row_with_missing_shopify_order_id_is_rejected_as_an_error() -> None:
    data = _csv(",#1005,2024-01-01,paid,false")
    parsed = csv_import.parse_orders_csv("orders.csv", data)

    assert parsed.rows == []
    assert len(parsed.errors) == 1


def test_duplicate_shopify_order_id_is_rejected_as_an_error() -> None:
    data = _csv(
        "1006,#1006,2024-01-01,paid,false",
        "1006,#1006-dup,2024-01-02,paid,false",
    )
    parsed = csv_import.parse_orders_csv("orders.csv", data)

    assert len(parsed.rows) == 1
    assert len(parsed.errors) == 1


def test_cancelled_row_is_excluded_not_needs_review() -> None:
    data = _csv("1007,#1007,2024-01-01,paid,true")
    parsed = csv_import.parse_orders_csv("orders.csv", data)

    assert parsed.forced_needs_review_count == 0
    classification = csv_import.classify_csv_rows(parsed.rows)
    assert [d["external_id"] for d in classification["excluded"]] == ["1007"]


# --- Malformed dates: forced to needs_review, never silently dropped --------


def test_malformed_date_is_forced_to_needs_review_not_dropped() -> None:
    data = _csv("3001,#3001,not-a-date,paid,false")
    parsed = csv_import.parse_orders_csv("orders.csv", data)

    assert len(parsed.rows) == 1
    row = parsed.rows[0]
    assert row.order_datetime is None
    assert row.date_malformed is True
    assert row.forced_needs_review is True

    classification = csv_import.classify_csv_rows(parsed.rows)
    assert classification["confirmed_safe"] == []
    assert [d["external_id"] for d in classification["needs_review"]] == ["3001"]


def test_blank_date_is_not_treated_as_malformed() -> None:
    """A genuinely blank date cell is routine (not every export includes
    one) -- only a non-blank, unparseable value is "malformed"."""
    data = _csv("3002,#3002,,paid,false")
    parsed = csv_import.parse_orders_csv("orders.csv", data)

    row = parsed.rows[0]
    assert row.order_datetime is None
    assert row.date_malformed is False


# --- parse_declared_date ------------------------------------------------------


def test_parse_declared_date_blank_is_none() -> None:
    assert csv_import.parse_declared_date(None) is None
    assert csv_import.parse_declared_date("") is None
    assert csv_import.parse_declared_date("   ") is None


def test_parse_declared_date_rejects_unparseable_value() -> None:
    with pytest.raises(ValidationError):
        csv_import.parse_declared_date("not-a-date")


def test_parse_declared_date_parses_recognized_format() -> None:
    parsed = csv_import.parse_declared_date("2024-01-31")
    assert parsed == datetime(2024, 1, 31, tzinfo=UTC)


# --- validate_coverage --------------------------------------------------------


def test_validate_coverage_false_when_no_dates_declared() -> None:
    data = _csv(_row("2001", "2024-01-01"))
    parsed = csv_import.parse_orders_csv("orders.csv", data)

    result = csv_import.validate_coverage(
        parsed,
        user_declared_start=None,
        user_declared_end=None,
        oms_earliest_shopify_order_date=None,
        oms_watermark_last_successful_sync_at=None,
    )

    assert result.coverage_verified is False
    assert "expected_start_date" in result.reason or "expected_end_date" in result.reason


def test_validate_coverage_true_for_full_matching_range() -> None:
    now = datetime(2026, 12, 4, tzinfo=UTC)
    data = _csv(
        _row("2010", "2024-01-01"),
        _row("2011", now.strftime("%Y-%m-%d")),
    )
    parsed = csv_import.parse_orders_csv("orders.csv", data)

    result = csv_import.validate_coverage(
        parsed,
        user_declared_start=datetime(2024, 1, 1, tzinfo=UTC),
        user_declared_end=now,
        oms_earliest_shopify_order_date=datetime(2024, 1, 1, tzinfo=UTC),
        oms_watermark_last_successful_sync_at=datetime(2024, 2, 1, tzinfo=UTC),
        now=now,
    )

    assert result.coverage_verified is True
    # Never silently claims the export isn't a filtered subset -- this
    # parser recognizes no such column, and says so explicitly.
    assert "export-type/filter" in result.reason or "filter" in result.reason.lower()
    assert result.filtered_subset_signal == "not_checked"


def test_validate_coverage_false_when_file_does_not_reach_declared_end() -> None:
    now = datetime(2026, 12, 4, tzinfo=UTC)
    data = _csv(_row("2020", "2024-01-01"), _row("2021", "2024-03-01"))
    parsed = csv_import.parse_orders_csv("orders.csv", data)

    result = csv_import.validate_coverage(
        parsed,
        user_declared_start=datetime(2024, 1, 1, tzinfo=UTC),
        user_declared_end=now,
        oms_earliest_shopify_order_date=None,
        oms_watermark_last_successful_sync_at=None,
        now=now,
    )

    assert result.coverage_verified is False
    assert "before the declared end date" in result.reason


def test_validate_coverage_flags_stale_export() -> None:
    now = datetime(2026, 12, 4, tzinfo=UTC)
    data = _csv(_row("2030", "2024-01-01"), _row("2031", "2024-01-15"))
    parsed = csv_import.parse_orders_csv("orders.csv", data)

    result = csv_import.validate_coverage(
        parsed,
        user_declared_start=datetime(2024, 1, 1, tzinfo=UTC),
        user_declared_end=now - timedelta(days=1),  # "near now"
        oms_earliest_shopify_order_date=None,
        oms_watermark_last_successful_sync_at=None,
        now=now,
    )

    assert result.coverage_verified is False
    assert "stale" in result.reason.lower()


def test_validate_coverage_detects_gap_vs_oms_earliest_order_and_watermark() -> None:
    now = datetime(2026, 12, 4, tzinfo=UTC)
    data = _csv(_row("2040", "2024-06-01"), _row("2041", now.strftime("%Y-%m-%d")))
    parsed = csv_import.parse_orders_csv("orders.csv", data)

    result = csv_import.validate_coverage(
        parsed,
        user_declared_start=datetime(2024, 6, 1, tzinfo=UTC),
        user_declared_end=now,
        # The OMS already has a Shopify order older than this file's earliest row.
        oms_earliest_shopify_order_date=datetime(2024, 1, 1, tzinfo=UTC),
        oms_watermark_last_successful_sync_at=datetime(2024, 2, 1, tzinfo=UTC),
        now=now,
    )

    assert result.coverage_verified is False
    assert "oms" in result.reason.lower()


def test_validate_coverage_empty_export_is_explicitly_incomplete() -> None:
    parsed = csv_import.parse_orders_csv("orders.csv", HEADER.encode("utf-8"))
    assert parsed.total_rows == 0

    result = csv_import.validate_coverage(
        parsed,
        user_declared_start=datetime(2024, 1, 1, tzinfo=UTC),
        user_declared_end=datetime(2024, 2, 1, tzinfo=UTC),
        oms_earliest_shopify_order_date=None,
        oms_watermark_last_successful_sync_at=None,
    )

    assert result.coverage_verified is False
    assert "no data rows" in result.reason.lower()


def test_validate_coverage_every_row_failed_is_explicitly_incomplete() -> None:
    data = _csv(",#x,2024-01-01,paid,false")  # missing external_id -> parse error, not a row
    parsed = csv_import.parse_orders_csv("orders.csv", data)
    assert parsed.rows == []
    assert parsed.total_rows == 1

    result = csv_import.validate_coverage(
        parsed,
        user_declared_start=datetime(2024, 1, 1, tzinfo=UTC),
        user_declared_end=datetime(2024, 2, 1, tzinfo=UTC),
        oms_earliest_shopify_order_date=None,
        oms_watermark_last_successful_sync_at=None,
    )

    assert result.coverage_verified is False
    assert "failed to parse" in result.reason.lower()


def test_validate_coverage_does_not_crash_with_malformed_date_rows_present() -> None:
    """A row with a malformed date is excluded from min/max date math (it
    never silently contributes a bogus date) but must not crash the
    computation, and the file's other, valid-dated rows still establish
    coverage normally."""
    now = datetime(2026, 12, 4, tzinfo=UTC)
    data = _csv(
        _row("2050", "2024-01-01"),
        "2051,#2051,not-a-date,paid,false",
        _row("2052", now.strftime("%Y-%m-%d")),
    )
    parsed = csv_import.parse_orders_csv("orders.csv", data)

    result = csv_import.validate_coverage(
        parsed,
        user_declared_start=datetime(2024, 1, 1, tzinfo=UTC),
        user_declared_end=now,
        oms_earliest_shopify_order_date=None,
        oms_watermark_last_successful_sync_at=None,
        now=now,
    )

    assert result.coverage_verified is True
    assert result.unparseable_date_row_count == 1
    assert result.dated_row_count == 2
