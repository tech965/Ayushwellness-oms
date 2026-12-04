"""Delhivery payload -> OMS tracking-event normalization.

Pure functions: no database, no network. Both ingestion paths — the Scan
Push webhook and the Shipment Tracking API poll — reduce what they receive
to the same flat "scan" (`Status`, `StatusType`, `StatusDateTime`,
`StatusLocation`, `Instructions`, `NSLCode`, plus the shipment's `AWB` and
`ReferenceNo`) and then to the same normalized event, so one physical scan
gets one `external_event_id` whichever path delivers it first.

UNVERIFIED — to be confirmed against real Delhivery samples before staging:
  * the status table below (StatusType/Status combinations),
  * that webhook `Status` text matches the tracking API's `Scan` text for the
    same scan (the event key includes it),
  * that timestamps are IST (see `parse_delhivery_datetime`).
Anything not in the table is recorded as a tracking event but never moves a
shipment's state (like NimbusPost's unmapped codes).
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

from app.models.enums import ShipmentStatus

COURIER_NAME = "Delhivery"
WEBHOOK_SOURCE = "delhivery_webhook"
SYNC_SOURCE = "delhivery_sync"

# Delhivery timestamps carry no time zone and are treated as IST.
IST = timezone(timedelta(hours=5, minutes=30), name="IST")

# Never drive a state transition: recorded only (no OMS concept for them).
UNSUPPORTED_STATUSES = frozenset({"lost", "damaged", "destroyed"})

_DESCRIPTION_MAX = 2000
_LOCATION_MAX = 255
_STATUS_MAX = 100


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def parse_delhivery_datetime(value: Any) -> datetime | None:
    """Aware UTC datetime. A value with no zone is read as IST; one that
    carries an explicit offset (or `Z`) keeps it. `None` when unparseable."""
    raw = _text(value)
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00").replace(" ", "T", 1))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=IST)
    return parsed.astimezone(UTC)


def normalize_status(status: str, status_type: str) -> ShipmentStatus | None:
    """`None` when the combination is unknown/unsupported — the caller records
    the scan and changes no state. See the module docstring (UNVERIFIED)."""
    s = status.strip().lower()
    t = status_type.strip().upper()
    if s in UNSUPPORTED_STATUSES:
        return None
    if s in {"cancelled", "canceled"} or t == "CN":
        return ShipmentStatus.CANCELLED
    if t == "DL":
        if s == "delivered":
            return ShipmentStatus.DELIVERED
        if s == "rto":
            return ShipmentStatus.RTO_DELIVERED
        return None
    if t == "RT":
        return ShipmentStatus.RTO_INITIATED
    if t == "PU":
        return ShipmentStatus.PICKED_UP
    if t == "PP":
        return ShipmentStatus.PENDING
    if t == "UD":
        if s in {"manifested", "not picked"}:
            return ShipmentStatus.PENDING
        if s == "in transit":
            return ShipmentStatus.IN_TRANSIT
        if s == "dispatched":
            return ShipmentStatus.OUT_FOR_DELIVERY
    return None


def event_key(*, awb: str, status: str, status_type: str, event_time: datetime) -> str:
    """Deterministic id of one scan, identical for the webhook and the poll.

    Built only from fields both feeds carry (AWB, status text, status type,
    timestamp to the second in UTC). `NSLCode`, location and instructions are
    left out on purpose: the poll may not carry them, and including them would
    store the same scan twice."""
    when = event_time.astimezone(UTC).replace(microsecond=0).isoformat()
    canonical = "|".join(
        (awb.strip().lower(), status.strip().lower(), status_type.strip().upper(), when)
    )
    return "delhivery:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def normalize_scan(awb: str, scan: dict[str, Any], *, reference_no: str | None = None):
    """One flat scan -> the dict `apply_delhivery_tracking_event` consumes, or
    `None` when it has no AWB, status or usable timestamp (nothing safe to
    record or key)."""
    awb = _text(awb)
    status = _text(scan.get("Status"))[:_STATUS_MAX]
    status_type = _text(scan.get("StatusType"))
    when = parse_delhivery_datetime(scan.get("StatusDateTime"))
    if not awb or not status or when is None:
        return None

    nsl_code = _text(scan.get("NSLCode")) or None
    instructions = _text(scan.get("Instructions"))
    return {
        "external_event_id": event_key(
            awb=awb, status=status, status_type=status_type, event_time=when
        ),
        "awb": awb,
        "status": status,
        "status_type": status_type,
        "status_code": _text(scan.get("StatusCode")) or None,
        "nsl_code": nsl_code,
        "mapped_status": normalize_status(status, status_type),
        "location": _text(scan.get("StatusLocation"))[:_LOCATION_MAX] or None,
        "event_timestamp": when,
        "description": (instructions or status)[:_DESCRIPTION_MAX],
        "courier_name": COURIER_NAME,
        "expected_delivery_date": None,
        # A whitelist, never the whole payload: it can carry consignee details.
        "raw_payload": {
            k: v
            for k, v in {
                "AWB": awb,
                "ReferenceNo": reference_no or _text(scan.get("ReferenceNo")) or None,
                "Status": status,
                "StatusType": status_type,
                "StatusCode": _text(scan.get("StatusCode")) or None,
                "StatusDateTime": _text(scan.get("StatusDateTime")),
                "StatusLocation": _text(scan.get("StatusLocation")) or None,
                "Instructions": instructions or None,
                "NSLCode": nsl_code,
            }.items()
            if v is not None
        },
    }


# --- webhook (Scan Push) ---------------------------------------------------


def extract_webhook_identifiers(payload: dict[str, Any]) -> dict[str, str | None]:
    shipment = payload.get("Shipment") if isinstance(payload.get("Shipment"), dict) else payload
    return {
        "awb": _text(shipment.get("AWB")) or _text(shipment.get("Waybill")) or None,
        "reference_no": _text(shipment.get("ReferenceNo")) or None,
    }


def webhook_scan(payload: dict[str, Any]) -> dict[str, Any]:
    """Flatten a Scan Push body into one scan dict. Accepts the documented shape
    where `Shipment.Status` is an object, and a flat shape where the scan
    fields sit directly on `Shipment`."""
    shipment = payload.get("Shipment") if isinstance(payload.get("Shipment"), dict) else payload
    status = shipment.get("Status")
    scan: dict[str, Any] = {}
    if isinstance(status, dict):
        scan.update(status)
    else:
        scan["Status"] = status
    for key in ("StatusType", "StatusDateTime", "StatusLocation", "Instructions", "StatusCode"):
        scan.setdefault(key, shipment.get(key))
    scan["NSLCode"] = shipment.get("NSLCode") or scan.get("NSLCode")
    return scan


def normalize_webhook(payload: dict[str, Any]):
    """Scan Push body -> normalized event, or `None` when it is unusable."""
    ids = extract_webhook_identifiers(payload)
    if not ids["awb"]:
        return None
    return normalize_scan(ids["awb"], webhook_scan(payload), reference_no=ids["reference_no"])


def sanitize_webhook_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """The body that is stored as `WebhookEvent.payload`: the scan fields only,
    in the documented nested shape, so `normalize_webhook(stored)` yields the
    same event key as the original. Consignee name, phone and address are never
    persisted."""
    ids = extract_webhook_identifiers(payload)
    scan = webhook_scan(payload)
    shipment = payload.get("Shipment") if isinstance(payload.get("Shipment"), dict) else payload
    status: dict[str, Any] = {
        key: _text(scan.get(key))
        for key in (
            "Status",
            "StatusType",
            "StatusDateTime",
            "StatusLocation",
            "Instructions",
            "StatusCode",
        )
        if _text(scan.get(key))
    }
    body: dict[str, Any] = {
        "AWB": ids["awb"],
        "ReferenceNo": ids["reference_no"],
        "NSLCode": _text(shipment.get("NSLCode")) or None,
        "Status": status,
    }
    return {"Shipment": {k: v for k, v in body.items() if v not in (None, "")}}


# --- Shipment Tracking API ---------------------------------------------------


def normalize_tracking_response(body: dict[str, Any]) -> list[dict[str, Any]]:
    """Tracking API response -> every usable scan of every shipment in it,
    oldest first within a shipment. Unusable scans are skipped."""
    events: list[dict[str, Any]] = []
    for item in body.get("ShipmentData") or []:
        shipment = item.get("Shipment") if isinstance(item, dict) else None
        if not isinstance(shipment, dict):
            continue
        awb = _text(shipment.get("AWB"))
        reference_no = _text(shipment.get("ReferenceNo")) or None
        scans: list[dict[str, Any]] = []
        for entry in shipment.get("Scans") or []:
            detail = entry.get("ScanDetail") if isinstance(entry, dict) else None
            if isinstance(detail, dict):
                scans.append(
                    {
                        "Status": detail.get("Scan"),
                        "StatusType": detail.get("ScanType"),
                        "StatusDateTime": detail.get("ScanDateTime")
                        or detail.get("StatusDateTime"),
                        "StatusLocation": detail.get("ScannedLocation")
                        or detail.get("StatusLocation"),
                        "Instructions": detail.get("Instructions"),
                        "StatusCode": detail.get("StatusCode"),
                    }
                )
        current = shipment.get("Status")
        if isinstance(current, dict):
            scans.append(current)
        shipment_events = [
            e
            for e in (normalize_scan(awb, s, reference_no=reference_no) for s in scans)
            if e is not None
        ]
        seen: set[str] = set()
        for event in sorted(shipment_events, key=lambda e: e["event_timestamp"]):
            if event["external_event_id"] not in seen:
                seen.add(event["external_event_id"])
                events.append(event)
    return events
