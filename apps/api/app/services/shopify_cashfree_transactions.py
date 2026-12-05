"""Persist Cashfree payment ids found on Shopify orders.

A Shopify order paid through Cashfree keeps its `Payment` row with
`provider="shopify"` (and Shopify's own ids). The Cashfree `cf_payment_id`
read from Shopify's transaction receipt is attached to that same payment as a
`PaymentTransaction(gateway="cashfree", gateway_transaction_id=<cf_payment_id>)`,
which is what the prepaid reconciliation matcher joins settlement lines to.

Guarantees:
* the Payment row is never modified (provider, ids, amount, status);
* nothing is stored except the id and the transaction amount -- no receipt, no
  payload, no customer data;
* idempotent: an existing `(cashfree, id)` row is left alone, and a concurrent
  insert is resolved by the existing `uq_payment_transactions_gateway_txn`
  unique constraint (inside a SAVEPOINT, so the surrounding order sync is not
  rolled back);
* an id already recorded against a *different* payment is reported as a
  conflict and is never moved or duplicated.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.models.enums import PaymentStatus
from app.models.payment import Payment, PaymentTransaction

logger = get_logger(__name__)

CASHFREE_GATEWAY = "cashfree"


class PersistState(StrEnum):
    INSERTED = "inserted"
    ALREADY_PRESENT = "already_present"  # same payment, same id
    CONFLICT = "conflict"  # id belongs to a different payment
    ELIGIBLE = "eligible"  # dry-run only: would be inserted


@dataclass
class PersistSummary:
    inserted: int = 0
    already_present: int = 0
    conflicts: int = 0
    eligible: int = 0

    def add(self, state: PersistState) -> None:
        if state is PersistState.INSERTED:
            self.inserted += 1
        elif state is PersistState.ALREADY_PRESENT:
            self.already_present += 1
        elif state is PersistState.CONFLICT:
            self.conflicts += 1
        else:
            self.eligible += 1


async def _existing(
    session: AsyncSession, gateway_transaction_id: str
) -> PaymentTransaction | None:
    return (
        await session.execute(
            select(PaymentTransaction).where(
                PaymentTransaction.gateway == CASHFREE_GATEWAY,
                PaymentTransaction.gateway_transaction_id == gateway_transaction_id,
            )
        )
    ).scalar_one_or_none()


def _classify(existing: PaymentTransaction | None, payment_id: uuid.UUID) -> PersistState | None:
    if existing is None:
        return None
    return (
        PersistState.ALREADY_PRESENT if existing.payment_id == payment_id else PersistState.CONFLICT
    )


async def inspect_cashfree_payment(
    session: AsyncSession, payment_id: uuid.UUID, gateway_transaction_id: str
) -> PersistState:
    """Read-only: what persisting this id against `payment_id` would do."""
    return _classify(await _existing(session, gateway_transaction_id), payment_id) or (
        PersistState.ELIGIBLE
    )


async def persist_cashfree_payment(
    session: AsyncSession,
    payment: Payment,
    gateway_transaction_id: str,
    amount: Decimal,
) -> PersistState:
    state = _classify(await _existing(session, gateway_transaction_id), payment.id)
    if state is not None:
        if state is PersistState.CONFLICT:
            logger.warning("shopify_cashfree_txn_conflict", payment_row_id=str(payment.id))
        return state
    try:
        async with session.begin_nested():
            session.add(
                PaymentTransaction(
                    payment_id=payment.id,
                    gateway=CASHFREE_GATEWAY,
                    gateway_transaction_id=gateway_transaction_id,
                    status=PaymentStatus.PAID,
                    amount=amount,
                )
            )
            await session.flush()
    except IntegrityError:
        # Lost a race with a concurrent writer: the unique constraint held.
        state = _classify(await _existing(session, gateway_transaction_id), payment.id)
        if state is None:
            raise
        return state
    return PersistState.INSERTED


async def persist_cashfree_payments(
    session: AsyncSession, payment: Payment, items: list[tuple[str, Decimal]]
) -> PersistSummary:
    summary = PersistSummary()
    for gateway_transaction_id, amount in items:
        summary.add(
            await persist_cashfree_payment(session, payment, gateway_transaction_id, amount)
        )
    return summary
