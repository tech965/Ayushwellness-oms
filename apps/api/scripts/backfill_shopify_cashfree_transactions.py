"""Backfill Cashfree payment ids onto already-synced Shopify orders.

The Shopify sync now persists `receiptJson.payment_id` of Cashfree sale
transactions as `PaymentTransaction(gateway="cashfree")` for every order it
syncs. Orders synced BEFORE that change have no such row; this script reads
their Shopify transactions (read-only against Shopify) and fills them in so the
prepaid reconciliation can match settlement lines by exact `cf_payment_id`.

DRY RUN IS THE DEFAULT. Without `--execute` the script performs SELECTs only (on
PostgreSQL the transaction is additionally set READ ONLY) and never commits.

    python scripts/backfill_shopify_cashfree_transactions.py            # dry run
    python scripts/backfill_shopify_cashfree_transactions.py --execute  # writes

Only successful Cashfree sale/capture transactions with a valid
`receiptJson.payment_id` are persisted. The receipt, other transaction fields
and customer data are never stored, logged or printed. Orders older than the
Shopify access window (60 days without `read_all_orders`) are counted and
skipped. The run is idempotent: existing rows are left alone and re-running
inserts nothing new.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

API_DIR = Path(__file__).resolve().parents[1]
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))

from app.integrations.shopify.errors import ShopifyApiError  # noqa: E402
from app.integrations.shopify.normalizer import (  # noqa: E402
    CashfreeTxnOutcome,
    extract_cashfree_transactions,
    extracted_cashfree_payments,
)
from app.integrations.shopify.queries import ORDER_TRANSACTIONS_BY_IDS_QUERY  # noqa: E402
from app.models.enums import PaymentType  # noqa: E402
from app.models.mixins import SourceSystem  # noqa: E402
from app.models.order import Order  # noqa: E402
from app.models.payment import Payment, PaymentTransaction  # noqa: E402
from app.services.shopify_cashfree_transactions import (  # noqa: E402
    CASHFREE_GATEWAY,
    PersistState,
    inspect_cashfree_payment,
    persist_cashfree_payment,
)
from sqlalchemy import exists, select, text  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession  # noqa: E402

MAX_WINDOW_DAYS = 60  # Shopify returns older orders only with `read_all_orders`
MAX_BATCH_SIZE = 50
MAX_CONSECUTIVE_API_ERRORS = 5


@dataclass
class BackfillSummary:
    mode: str = "dry_run"
    orders_inspected: int = 0
    orders_outside_window: int = 0
    orders_skipped_already_resolved: int = 0
    orders_not_returned_by_shopify: int = 0
    cashfree_transactions_found: int = 0
    payment_ids_extracted: int = 0
    already_present: int = 0
    eligible_for_insertion: int = 0
    inserted: int = 0
    conflicts: int = 0
    missing_payment_ids: int = 0
    unsupported_transactions: int = 0
    invalid_status: int = 0
    invalid_receipt_json: int = 0
    invalid_payment_ids: int = 0
    invalid_amounts: int = 0
    shopify_api_errors: int = 0
    aborted_after_repeated_api_errors: bool = False


async def _candidate_orders(
    session: AsyncSession,
) -> list[tuple[str, datetime | None, Any, bool]]:
    """`(shopify_order_id, order_datetime, payment_row_id, resolved)` for every
    Shopify PREPAID order that has a Shopify payment row, newest first."""
    resolved = exists(
        select(1)
        .select_from(PaymentTransaction)
        .join(Payment, Payment.id == PaymentTransaction.payment_id)
        .where(
            Payment.order_id == Order.id,
            PaymentTransaction.gateway == CASHFREE_GATEWAY,
        )
    )
    stmt = (
        select(Order.external_id, Order.order_datetime, Payment.id, resolved)
        .join(Payment, Payment.order_id == Order.id)
        .where(
            Order.source_system == SourceSystem.SHOPIFY,
            Order.payment_type == PaymentType.PREPAID,
            Payment.provider == "shopify",
            Payment.source_system == SourceSystem.SHOPIFY,
            Order.external_id.is_not(None),
        )
        .order_by(Order.order_datetime.desc())
    )
    return [tuple(r) for r in (await session.execute(stmt)).all()]


async def run_backfill(
    session_factory: Callable[[], AsyncSession],
    client: Any,
    *,
    execute: bool = False,
    window_days: int = MAX_WINDOW_DAYS,
    batch_size: int = MAX_BATCH_SIZE,
    limit: int | None = None,
    sleep_seconds: float = 0.5,
    include_resolved: bool = False,
    now: datetime | None = None,
) -> BackfillSummary:
    """Core of the backfill. `client` needs `execute(query, variables)` and
    raises `ShopifyApiError` on failure (the existing `ShopifyClient`)."""
    summary = BackfillSummary(mode="execute" if execute else "dry_run")
    window = min(max(window_days, 1), MAX_WINDOW_DAYS)
    batch_size = min(max(batch_size, 1), MAX_BATCH_SIZE)
    cutoff = (now or datetime.now(UTC)) - timedelta(days=window)

    async with session_factory() as session:
        if not execute and session.bind is not None and session.bind.dialect.name == "postgresql":
            await session.execute(text("SET TRANSACTION READ ONLY"))

        candidates: list[tuple[str, Any]] = []
        for external_id, order_dt, payment_row_id, resolved in await _candidate_orders(session):
            if order_dt is not None and order_dt.tzinfo is None:
                order_dt = order_dt.replace(tzinfo=UTC)
            if order_dt is None or order_dt < cutoff:
                summary.orders_outside_window += 1
                continue
            if resolved and not include_resolved:
                summary.orders_skipped_already_resolved += 1
                continue
            candidates.append((external_id, payment_row_id))
        if limit:
            candidates = candidates[:limit]

        consecutive_errors = 0
        for start in range(0, len(candidates), batch_size):
            batch = candidates[start : start + batch_size]
            payment_by_gid = {f"gid://shopify/Order/{ext}": pid for ext, pid in batch}
            try:
                data = await client.execute(
                    ORDER_TRANSACTIONS_BY_IDS_QUERY, {"ids": list(payment_by_gid)}
                )
            except ShopifyApiError:
                summary.shopify_api_errors += 1
                consecutive_errors += 1
                if consecutive_errors >= MAX_CONSECUTIVE_API_ERRORS:
                    summary.aborted_after_repeated_api_errors = True
                    break
                continue
            consecutive_errors = 0

            nodes = [n for n in (data.get("nodes") or []) if isinstance(n, dict) and n.get("id")]
            summary.orders_not_returned_by_shopify += len(batch) - len(nodes)
            for node in nodes:
                payment_row_id = payment_by_gid.get(node["id"])
                if payment_row_id is None:
                    continue
                summary.orders_inspected += 1
                results = extract_cashfree_transactions(node.get("transactions"))
                for result in results:
                    outcome = result.outcome
                    if outcome is not CashfreeTxnOutcome.UNSUPPORTED:
                        summary.cashfree_transactions_found += 1
                    if outcome is CashfreeTxnOutcome.UNSUPPORTED:
                        summary.unsupported_transactions += 1
                    elif outcome is CashfreeTxnOutcome.MISSING_PAYMENT_ID:
                        summary.missing_payment_ids += 1
                    elif outcome is CashfreeTxnOutcome.INVALID_STATUS:
                        summary.invalid_status += 1
                    elif outcome is CashfreeTxnOutcome.INVALID_RECEIPT:
                        summary.invalid_receipt_json += 1
                    elif outcome is CashfreeTxnOutcome.INVALID_PAYMENT_ID:
                        summary.invalid_payment_ids += 1
                    elif outcome is CashfreeTxnOutcome.INVALID_AMOUNT:
                        summary.invalid_amounts += 1
                for gateway_txn_id, amount in extracted_cashfree_payments(results):
                    summary.payment_ids_extracted += 1
                    if execute:
                        payment = await session.get(Payment, payment_row_id)
                        state = await persist_cashfree_payment(
                            session, payment, gateway_txn_id, amount
                        )
                    else:
                        state = await inspect_cashfree_payment(
                            session, payment_row_id, gateway_txn_id
                        )
                    if state is PersistState.INSERTED:
                        summary.inserted += 1
                    elif state is PersistState.ALREADY_PRESENT:
                        summary.already_present += 1
                    elif state is PersistState.CONFLICT:
                        summary.conflicts += 1
                    else:
                        summary.eligible_for_insertion += 1
            if execute:
                await session.commit()
            else:
                await session.rollback()
            if sleep_seconds:
                await asyncio.sleep(sleep_seconds)
        if not execute:
            await session.rollback()
    return summary


def _render(summary: BackfillSummary) -> str:
    rows = asdict(summary)
    width = max(len(k) for k in rows)
    return "\n".join(f"{k.ljust(width)}  {v}" for k, v in rows.items())


async def _main(args: argparse.Namespace) -> int:
    from app.db.session import AsyncSessionLocal
    from app.integrations.shopify.client import ShopifyClient
    from app.integrations.shopify.config import ShopifyConfig

    config = ShopifyConfig.from_settings()
    if config is None:
        print("Shopify is not configured (SHOPIFY_STORE_DOMAIN and a credential are required).")
        return 2
    client = ShopifyClient(config)
    try:
        summary = await run_backfill(
            AsyncSessionLocal,
            client,
            execute=args.execute,
            window_days=args.window_days,
            batch_size=args.batch_size,
            limit=args.limit,
            sleep_seconds=args.sleep,
            include_resolved=args.include_resolved,
        )
    finally:
        await client.aclose()
    print(json.dumps(asdict(summary), indent=2) if args.json else _render(summary))
    if summary.mode == "dry_run":
        print("\nDRY RUN: nothing was written. Re-run with --execute to persist.")
    return 1 if summary.aborted_after_repeated_api_errors else 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--execute", action="store_true", help="write (default: dry run)")
    parser.add_argument("--window-days", type=int, default=MAX_WINDOW_DAYS)
    parser.add_argument("--batch-size", type=int, default=MAX_BATCH_SIZE)
    parser.add_argument("--limit", type=int, default=None, help="max orders to inspect")
    parser.add_argument("--sleep", type=float, default=0.5, help="seconds between batches")
    parser.add_argument(
        "--include-resolved",
        action="store_true",
        help="also re-check orders that already have a Cashfree transaction row",
    )
    parser.add_argument("--json", action="store_true")
    raise SystemExit(asyncio.run(_main(parser.parse_args())))


if __name__ == "__main__":
    main()
