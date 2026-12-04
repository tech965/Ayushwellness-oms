"""Historical Order Recovery — CSV import fallback.

Modeled on `app.services.remittance_upload_parser`'s conventions (pure
functions, `MAX_FILE_BYTES`/`MAX_ROWS`/`ALLOWED_SUFFIXES`, strict column
recognition, `ValidationError` on structural problems -- never a guess).
Used when the Shopify access token lacks `read_all_orders` (see
`app.services.shopify_recovery_service.ShopifyScopeError`): the user
exports their complete order history from Shopify themselves and
uploads it here instead of a live full-history crawl.

Column recognition (nothing is guessed): a header is only auto-mapped if
it matches this module's own OMS template header or one of a small set
of common Shopify export synonyms (`order id`/`name` for order number,
etc. -- Shopify's own "Export orders" CSV uses `Name`/`Financial
Status`/`Cancelled at`, which are included). Two columns that could both
be the same field are reported as ambiguous and rejected rather than one
being picked arbitrarily -- a wrong column here is a wrong safety
classification, not just a wrong financial entry.

SAFETY: every parsed row is run through
`app.services.shopify_recovery_service.classify_missing_orders` (via
`rows_to_normalized_orders` + the same `build_order_detail`), so a CSV
row with a blank/unrecognized financial_status already lands in
`needs_review` through that function's own "unrecognized financial_status"
branch -- `normalize_payment_status`/`normalize_fulfillment_status`
default to `PENDING`/`UNFULFILLED` for exactly this reason. A row with no
usable cancellation signal at all is additionally, explicitly forced out
of `confirmed_safe` here (`forced_needs_review`), since defaulting an
unknown cancellation state to "not cancelled" would be a silent safety
assumption, not a classification this module is willing to make for the
caller.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from app.core.exceptions import ValidationError
from app.integrations.shopify.normalizer import (
    normalize_fulfillment_status,
    normalize_payment_status,
)

MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_ROWS = 50_000
ALLOWED_SUFFIXES = (".csv",)

# field -> (OMS template header, accepted synonyms incl. Shopify's own
# "Export orders" CSV headers)
FIELDS: dict[str, tuple[str, list[str]]] = {
    "external_id": ("Shopify Order ID", ["shopify_order_id", "order_id", "id"]),
    "order_number": ("Order Number", ["order_number", "name"]),
    "order_datetime": ("Order Date", ["order_date", "created_at", "createdat"]),
    "financial_status": (
        "Financial Status",
        ["financial_status", "paymentstatus", "payment_status"],
    ),
    "is_cancelled": ("Cancelled", ["cancelled", "is_cancelled", "cancelled_at", "cancelledat"]),
}
# Structural minimum: without this, the row cannot be used for anything.
REQUIRED_FIELDS = ("external_id",)
# Missing either of these on a row forces it out of `confirmed_safe`,
# regardless of what the rest of the row would otherwise classify to.
CLASSIFICATION_REQUIRED_FIELDS = ("financial_status", "is_cancelled")


def _n(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


def _header_text(cell: object) -> str:
    return str(cell).strip() if cell is not None else ""


def aliases() -> dict[str, list[str]]:
    return {f: [_n(template), *(_n(k) for k in keys)] for f, (template, keys) in FIELDS.items()}


def templates() -> list[str]:
    return [template for template, _keys in FIELDS.values()]


def field_label(field_name: str) -> str:
    return FIELDS[field_name][0]


@dataclass
class HeaderAnalysis:
    headers: list[str]
    header_row: int
    mapping: dict[str, int] = field(default_factory=dict)
    ambiguous: dict[str, list[str]] = field(default_factory=dict)
    missing: list[str] = field(default_factory=list)
    ignored: list[str] = field(default_factory=list)
    sample_rows: list[list[str]] = field(default_factory=list)

    @property
    def mapped_headers(self) -> dict[str, str]:
        return {f: self.headers[i] for f, i in self.mapping.items()}

    @property
    def problems(self) -> list[str]:
        out = []
        for f, names in self.ambiguous.items():
            out.append(
                f"Several columns could be '{field_label(f)}': "
                + ", ".join(f"'{n}'" for n in names)
                + ". Choose the right one in the column mapping."
            )
        for f in self.missing:
            out.append(f"No column was identified for required field '{field_label(f)}'.")
        return out


@dataclass
class ParsedRow:
    external_id: str
    order_number: str | None
    order_datetime: datetime | None
    external_updated_at: datetime | None
    payment_status: str
    fulfillment_status: str
    is_cancelled: bool
    date_malformed: bool
    forced_needs_review: bool
    forced_needs_review_reason: str | None

    @property
    def order_number_value(self) -> str:
        return self.order_number or f"#shopify-{self.external_id}"

    def as_normalized_order(self) -> dict[str, Any]:
        """Same dict shape `shopify_recovery_service.crawl_all_orders`
        produces -- the subset `build_order_detail`/`classify_missing_
        orders` actually read."""
        return {
            "external_id": self.external_id,
            "order_number": self.order_number_value,
            "order_datetime": self.order_datetime,
            "external_updated_at": self.external_updated_at,
            "payment_status": self.payment_status,
            "fulfillment_status": self.fulfillment_status,
            "is_cancelled": self.is_cancelled,
        }


@dataclass
class ParsedCsvImport:
    rows: list[ParsedRow] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)
    total_rows: int = 0
    forced_needs_review_count: int = 0
    column_mapping: dict[str, str] = field(default_factory=dict)
    ignored_columns: list[str] = field(default_factory=list)


def validate_file(filename: str, data: bytes) -> None:
    if not filename.lower().endswith(ALLOWED_SUFFIXES):
        raise ValidationError("Upload a .csv file.")
    if not data:
        raise ValidationError("The uploaded file is empty.")
    if len(data) > MAX_FILE_BYTES:
        raise ValidationError(f"The file is larger than {MAX_FILE_BYTES // (1024 * 1024)} MB.")


def _read_table(data: bytes) -> list[list[str]]:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("latin-1")
    return [list(r) for r in csv.reader(io.StringIO(text))]


_DATE_FORMATS = (
    "%Y-%m-%d",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d %H:%M:%S %z",
    "%d/%m/%Y",
    "%d-%m-%Y",
    "%d/%m/%Y %H:%M:%S",
)


def _parse_datetime(value: str | None) -> datetime | None:
    text = (value or "").strip()
    if not text:
        return None
    for fmt in _DATE_FORMATS:
        try:
            parsed = datetime.strptime(text, fmt)  # noqa: DTZ007 -- normalized below
        except ValueError:
            continue
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


_CANCELLED_TRUE = {"true", "yes", "1", "cancelled", "canceled"}
_CANCELLED_FALSE = {"false", "no", "0"}


def _parse_is_cancelled(field_name: str, value: str | None) -> tuple[bool | None, bool]:
    """Returns (is_cancelled, recognized). A "cancelled_at"-style column
    with any non-blank value means cancelled; a boolean-style column
    ("Cancelled") is matched against recognized true/false tokens only --
    anything else (blank, or unrecognized text) is reported unrecognized,
    never guessed."""
    text = (value or "").strip().lower()
    if not text:
        return None, False
    if "cancelled_at" in field_name or "cancelledat" in field_name:
        return True, True
    if text in _CANCELLED_TRUE:
        return True, True
    if text in _CANCELLED_FALSE:
        return False, True
    return None, False


def analyze_headers(
    filename: str, data: bytes, column_map: dict[str, str] | None = None
) -> tuple[HeaderAnalysis, list[list[str]]]:
    validate_file(filename, data)
    table = _read_table(data)
    alias_map = aliases()
    all_alias = {a for names in alias_map.values() for a in names}

    def recognised(row: list[str]) -> int:
        return sum(1 for c in row if _n(_header_text(c)) in all_alias)

    header_idx = next((i for i, row in enumerate(table[:25]) if recognised(row) > 0), None)
    if header_idx is None:
        header_idx = next(
            (i for i, row in enumerate(table[:25]) if any(_header_text(c) for c in row)), None
        )
    if header_idx is None:
        raise ValidationError("The file has no header row.")

    headers = [_header_text(c) for c in table[header_idx]]
    analysis = HeaderAnalysis(headers=headers, header_row=header_idx)
    body = table[header_idx + 1 :]
    analysis.sample_rows = [[_header_text(c) for c in r] for r in body[:3]]

    normalised = [_n(h) for h in headers]
    for f_name, names in alias_map.items():
        explicit = (column_map or {}).get(f_name)
        if explicit is not None:
            if explicit == "":
                continue
            matches = [
                i for i, h in enumerate(headers) if h.strip().lower() == explicit.strip().lower()
            ]
            if not matches:
                raise ValidationError(
                    f"The column '{explicit}' chosen for '{field_label(f_name)}' is not in the "
                    f"file. Columns found: {', '.join(h for h in headers if h) or 'none'}."
                )
            analysis.mapping[f_name] = matches[0]
            continue
        hits = [i for i, n in enumerate(normalised) if n and n in names]
        if len(hits) == 1:
            analysis.mapping[f_name] = hits[0]
        elif len(hits) > 1:
            analysis.ambiguous[f_name] = [headers[i] for i in hits]

    owner: dict[int, list[str]] = {}
    for f_name, idx in analysis.mapping.items():
        owner.setdefault(idx, []).append(f_name)
    for idx, fields_sharing in owner.items():
        if len(fields_sharing) > 1 and not any((column_map or {}).get(f) for f in fields_sharing):
            for f_name in fields_sharing:
                analysis.mapping.pop(f_name, None)
                analysis.ambiguous[f_name] = [headers[idx]]

    for f_name in REQUIRED_FIELDS:
        if f_name not in analysis.mapping:
            analysis.missing.append(f_name)

    used = set(analysis.mapping.values())
    analysis.ignored = [h for i, h in enumerate(headers) if h and i not in used]
    return analysis, table


def _raise_if_unusable(analysis: HeaderAnalysis) -> None:
    if not analysis.problems:
        return
    found = ", ".join(h for h in analysis.headers if h) or "none"
    accepted = ", ".join(f"{field_label(f)}" for f in FIELDS)
    raise ValidationError(
        " ".join(analysis.problems)
        + f" Columns found in the file: {found}. Accepted headers: {accepted} (the OMS template "
        "header, or a column you map explicitly)."
    )


def _get(row: list[str], idx: dict[str, int], name: str) -> str | None:
    i = idx.get(name)
    if i is None or i >= len(row):
        return None
    return row[i]


def parse_orders_csv(
    filename: str, data: bytes, column_map: dict[str, str] | None = None
) -> ParsedCsvImport:
    analysis, table = analyze_headers(filename, data, column_map)
    _raise_if_unusable(analysis)
    body = table[analysis.header_row + 1 :]
    if len(body) > MAX_ROWS:
        raise ValidationError(f"The file has more than {MAX_ROWS} rows.")

    out = ParsedCsvImport(column_mapping=analysis.mapped_headers, ignored_columns=analysis.ignored)
    idx = analysis.mapping
    seen: set[str] = set()

    for offset, row in enumerate(body):
        line_no = analysis.header_row + offset + 2
        if not any(str(c or "").strip() for c in row):
            continue
        out.total_rows += 1

        external_id = (_get(row, idx, "external_id") or "").strip()
        if not external_id:
            out.errors.append({"row": line_no, "error": "Shopify Order ID is missing."})
            continue
        if external_id in seen:
            out.errors.append({"row": line_no, "error": f"Duplicate Shopify Order ID '{external_id}'."})
            continue
        seen.add(external_id)

        order_number = (_get(row, idx, "order_number") or "").strip() or None
        raw_date_text = (_get(row, idx, "order_datetime") or "").strip()
        order_datetime = _parse_datetime(raw_date_text)
        # A non-blank date that still failed to parse is a malformed
        # value, not an absent one -- it must not silently vanish from
        # date-range/coverage math as if the column were simply empty;
        # force the row to needs_review instead (see `validate_coverage`
        # in this module and the model's own `coverage_verified` docs).
        date_malformed = bool(raw_date_text) and order_datetime is None

        forced_reasons: list[str] = []
        if date_malformed:
            forced_reasons.append(
                f"order date {raw_date_text!r} could not be parsed"
            )

        raw_financial_status = _get(row, idx, "financial_status")
        financial_status_text = (raw_financial_status or "").strip()
        if "financial_status" not in idx or not financial_status_text:
            forced_reasons.append("financial status is missing from the file")
        payment_status = str(normalize_payment_status(financial_status_text))
        fulfillment_status = str(normalize_fulfillment_status(None))

        is_cancelled_value = None
        if "is_cancelled" in idx:
            cancel_field_name = idx and analysis.headers[idx["is_cancelled"]]
            is_cancelled_value, recognized = _parse_is_cancelled(
                _n(cancel_field_name or ""), _get(row, idx, "is_cancelled")
            )
            if not recognized:
                forced_reasons.append("cancellation status is missing or not recognized")
        else:
            forced_reasons.append("cancellation status column is missing from the file")

        forced = bool(forced_reasons)
        if forced:
            out.forced_needs_review_count += 1

        parsed_row = ParsedRow(
            external_id=external_id,
            order_number=order_number,
            order_datetime=order_datetime,
            external_updated_at=order_datetime,
            payment_status=payment_status,
            fulfillment_status=fulfillment_status,
            is_cancelled=bool(is_cancelled_value),
            date_malformed=date_malformed,
            forced_needs_review=forced,
            forced_needs_review_reason="; ".join(forced_reasons) if forced_reasons else None,
        )
        out.rows.append(parsed_row)

    return out


def apply_forced_needs_review(
    classification: dict[str, list[dict[str, Any]]], rows: list[ParsedRow]
) -> dict[str, list[dict[str, Any]]]:
    """Force-moves any row with a missing required classification field
    out of `confirmed_safe`/`excluded` into `needs_review` -- never
    silently assumed safe just because the rest of the row happened to
    look safe. Used both standalone (`classify_csv_rows`, for a pure
    CSV-only classification with no OMS diff) and by the CSV-import API
    endpoint, which runs `classification` through the real
    `app.services.shopify_recovery_service.classify_against_oms` OMS
    diff first and then applies this same override to its result.
    """
    forced_by_id = {row.external_id: row for row in rows if row.forced_needs_review}
    final: dict[str, list[dict[str, Any]]] = {"confirmed_safe": [], "needs_review": [], "excluded": []}
    for bucket, items in classification.items():
        for detail in items:
            forced_row = forced_by_id.get(detail["external_id"])
            if forced_row is not None and bucket != "needs_review":
                final["needs_review"].append(
                    {
                        **detail,
                        "reason": (
                            "Forced to needs_review by CSV import: "
                            f"{forced_row.forced_needs_review_reason}."
                        ),
                    }
                )
            else:
                final[bucket].append(detail)
    return final


def parse_declared_date(value: str | None) -> datetime | None:
    """Parses a user-declared `expected_start_date`/`expected_end_date`
    form value (see `app.api.v1.endpoints.shopify_recovery.
    import_csv_scan`) using the same date formats `_parse_datetime`
    accepts for a CSV cell. Unlike `_parse_datetime` -- where a blank CSV
    cell is routine and silently returning `None` is correct -- a
    non-blank value here that fails to parse is a user input error and
    is raised as one, never silently dropped to "not declared" (which
    would wrongly make `validate_coverage` report "cannot verify" for a
    typo instead of surfacing the typo itself)."""
    text = (value or "").strip()
    if not text:
        return None
    parsed = _parse_datetime(text)
    if parsed is None:
        raise ValidationError(f"'{value}' is not a recognized date (expected e.g. 2024-01-31).")
    return parsed


# How many days short of "now" an export's latest order date can be
# before it's reported as (possibly) stale, when the user has declared
# an expected end date at or near "now" -- orders aren't created every
# day, so this is deliberately generous and is only ever consulted when
# the user's own declared end date implies "up to the present".
STALE_EXPORT_THRESHOLD_DAYS = 7
# How close a declared end date has to be to "now" for the staleness
# check above to even apply -- otherwise a deliberately historical
# `expected_end_date` (e.g. "give me 2023 only") would be wrongly flagged.
DECLARED_END_NEAR_NOW_DAYS = 2


@dataclass
class CoverageResult:
    """Output of `validate_coverage`. `coverage_verified` is the only
    value `app.api.v1.endpoints.shopify_recovery.import_csv_scan` stores
    on the resulting scan's `coverage_verified` column; `reason` is
    stored verbatim (truncated to the column's length) as
    `coverage_note`. `coverage_verified` is NEVER defaulted to `True` --
    every branch that cannot positively establish coverage returns
    `False` with a `reason` explaining why verification itself could not
    be performed (not an error)."""

    coverage_verified: bool
    reason: str
    min_order_date: datetime | None = None
    max_order_date: datetime | None = None
    dated_row_count: int = 0
    unparseable_date_row_count: int = 0
    # This parser's recognized columns (`FIELDS`) include nothing like a
    # Shopify "export type/filter" column, so this is always
    # "not_checked" today -- kept as a field (rather than folded only
    # into prose) so a future column could flip it to "clean"/"filtered"
    # without changing this dataclass's shape.
    filtered_subset_signal: str = "not_checked"


def validate_coverage(
    parsed: ParsedCsvImport,
    *,
    user_declared_start: datetime | None,
    user_declared_end: datetime | None,
    oms_earliest_shopify_order_date: datetime | None,
    oms_watermark_last_successful_sync_at: datetime | None,
    now: datetime | None = None,
) -> CoverageResult:
    """File-level completeness check for a CSV historical-recovery
    import -- independent of, and never duplicating, the per-row
    structural/classification checks `parse_orders_csv` already performs
    (required columns, valid/unique order ids, forced needs_review on a
    missing/malformed field). This only ever asks: "does this file's own
    date range plausibly cover what it claims to cover?"

    Coverage CAN be verified only when ALL of these hold:
      - the file is non-empty and at least one row parsed successfully
        and has a usable (non-malformed) order date;
      - the caller declared BOTH `user_declared_start` and
        `user_declared_end` (if either is `None`, this function has
        nothing to compare the file's dates against and says so --
        `coverage_verified=False`, never `True` by default);
      - the file's own [min_order_date, max_order_date] reaches back to
        `user_declared_start` and forward to `user_declared_end`;
      - the file isn't "stale" (its latest date isn't suspiciously far
        before "now" when the declared end date implies "up to now");
      - the file's earliest date reaches back at least as far as the
        OMS's own earliest known Shopify order
        (`oms_earliest_shopify_order_date`) and the OMS's last
        successful Shopify sync watermark
        (`oms_watermark_last_successful_sync_at`), when either is known.

    Coverage CANNOT be verified -- and this always returns
    `coverage_verified=False` with a `reason` saying exactly which of the
    above failed, never defaulting to `True` -- when: the export is
    empty; every row failed to parse; no row has a usable order date; no
    declared start/end was supplied; or any of the range/staleness/
    watermark comparisons above finds a real gap. This deliberately does
    NOT check for a day-by-day gap inside an otherwise-covered range --
    orders are not created every day, so the absence of a single day's
    orders is not evidence of missing data.

    This also never claims "this is not a filtered/partial export" --
    this module's known Shopify CSV columns (`FIELDS`) include no
    export-type/filter signal, so `filtered_subset_signal` is always
    reported as `"not_checked"`, and the `reason` text says so whenever
    coverage is otherwise verified.
    """
    now = now or datetime.now(UTC)
    unparseable = sum(1 for r in parsed.rows if r.date_malformed)

    if parsed.total_rows == 0:
        return CoverageResult(
            coverage_verified=False,
            reason="The uploaded export has no data rows -- coverage cannot be verified.",
            unparseable_date_row_count=unparseable,
        )
    if not parsed.rows:
        return CoverageResult(
            coverage_verified=False,
            reason=(
                f"Every row in the export failed to parse ({len(parsed.errors)} error(s)) -- "
                "coverage cannot be verified."
            ),
            unparseable_date_row_count=unparseable,
        )

    dated_rows = [r for r in parsed.rows if r.order_datetime is not None]
    min_date = min((r.order_datetime for r in dated_rows), default=None)
    max_date = max((r.order_datetime for r in dated_rows), default=None)

    if user_declared_start is None or user_declared_end is None:
        return CoverageResult(
            coverage_verified=False,
            reason=(
                "No expected_start_date/expected_end_date was declared for this export, so its "
                "date range cannot be compared against an expectation -- coverage cannot be "
                "verified. Supply both to enable this check."
            ),
            min_order_date=min_date,
            max_order_date=max_date,
            dated_row_count=len(dated_rows),
            unparseable_date_row_count=unparseable,
        )

    if min_date is None or max_date is None:
        return CoverageResult(
            coverage_verified=False,
            reason=(
                "No row in the export has a usable (non-malformed) order date -- coverage cannot "
                "be verified."
            ),
            dated_row_count=0,
            unparseable_date_row_count=unparseable,
        )

    gaps: list[str] = []

    if min_date.date() > user_declared_start.date():
        gaps.append(
            f"the file's earliest order date ({min_date.date()}) is after the declared start "
            f"date ({user_declared_start.date()}) -- orders between those dates are not covered"
        )

    if max_date.date() < user_declared_end.date():
        gaps.append(
            f"the file's latest order date ({max_date.date()}) is before the declared end date "
            f"({user_declared_end.date()}) -- orders between those dates are not covered"
        )

    declares_up_to_now = user_declared_end.date() >= (now - timedelta(days=DECLARED_END_NEAR_NOW_DAYS)).date()
    if declares_up_to_now and max_date.date() < (now - timedelta(days=STALE_EXPORT_THRESHOLD_DAYS)).date():
        gaps.append(
            f"the export looks stale -- its latest order date ({max_date.date()}) is more than "
            f"{STALE_EXPORT_THRESHOLD_DAYS} days before today ({now.date()}), even though the "
            "declared end date implies coverage up to approximately now"
        )

    if (
        oms_earliest_shopify_order_date is not None
        and min_date.date() > oms_earliest_shopify_order_date.date()
    ):
        gaps.append(
            "the OMS already has a Shopify order dated "
            f"{oms_earliest_shopify_order_date.date()}, earlier than this file's earliest date "
            f"({min_date.date()}) -- this export does not reach back far enough to cover the "
            "OMS's own known history"
        )

    if (
        oms_watermark_last_successful_sync_at is not None
        and max_date.date() < oms_watermark_last_successful_sync_at.date()
    ):
        gaps.append(
            "the OMS's last successful Shopify sync was "
            f"{oms_watermark_last_successful_sync_at.date()}, after this file's latest order "
            f"date ({max_date.date()}) -- there is an uncovered gap between them"
        )

    if gaps:
        return CoverageResult(
            coverage_verified=False,
            reason="Coverage gap(s) detected: " + "; ".join(gaps) + ".",
            min_order_date=min_date,
            max_order_date=max_date,
            dated_row_count=len(dated_rows),
            unparseable_date_row_count=unparseable,
        )

    return CoverageResult(
        coverage_verified=True,
        reason=(
            f"The export's date range ({min_date.date()} to {max_date.date()}) covers the "
            f"declared start/end dates ({user_declared_start.date()} to "
            f"{user_declared_end.date()}), is not stale, and reaches back at least as far as the "
            "OMS's own earliest known Shopify order and last successful sync watermark where "
            "known. Note: this parser recognizes no Shopify export-type/filter column, so "
            "whether this export is a filtered subset could not be independently confirmed from "
            "the file's own metadata."
        ),
        min_order_date=min_date,
        max_order_date=max_date,
        dated_row_count=len(dated_rows),
        unparseable_date_row_count=unparseable,
    )


def classify_csv_rows(rows: list[ParsedRow]) -> dict[str, list[dict[str, Any]]]:
    """Runs every parsed row through the exact same
    `app.services.shopify_recovery_service.classify_missing_orders`
    heuristic the Shopify-API discovery path uses (`oms_order=None` --
    treats every row as a standalone recovery candidate, with no OMS
    diff), then applies `apply_forced_needs_review`. A pure, DB-free
    classification of the CSV's own content; the CSV-import API endpoint
    additionally diffs against the OMS before classifying (see
    `apply_forced_needs_review`'s docstring).
    """
    from app.services.shopify_recovery_service import build_order_detail, classify_missing_orders

    details_by_id = {
        row.external_id: build_order_detail(row.external_id, row.as_normalized_order(), None, [])
        for row in rows
    }
    classification = classify_missing_orders(list(details_by_id.values()))
    return apply_forced_needs_review(classification, rows)
