"""Production-shaped synthetic data for the prepaid dashboard: Shopify payments
carrying Cashfree transaction mappings, API settlement lines with "Sh..."
references, completed and pending Cashfree settlements, bank credits, an
uploaded copy of an API line and a part-paid COD order. No real data.

Expected totals are written out by hand in `EXPECTED`, not computed here.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal

from app.models.cashfree_settlement import CashfreeSettlement
from app.models.enums import PaymentStatus, PaymentType, RefundStatus
from app.models.payment import Payment, PaymentTransaction
from app.models.refund import Refund
from app.models.remittance_reconciliation import (
    BankCredit,
    BankCreditLink,
    GatewaySettlementLine,
)

from tests.telecalling_test_utils import make_order
from tests.test_prepaid_remittance_reconciliation import NOW

EXPECTED = {
    # all gateways, last 60 days
    "gross_collection": "8100.00",
    "reported_settlement": "4479.64",
    "pending": "3000.00",
    "gateway_charges": "102.00",
    "gst": "18.36",
    "refunds": "500.00",
    "expected_net": "7479.64",
    "bank_settlement": "1562.24",
    "awaiting_bank": "2917.40",
    "unsettled": "2000.00",
    "unsettled_unknown": "700.00",
    "upcoming": "1171.68",
    "unmatched": "657.49",
    "cod_advances": "119.45",
}
# The same with the gateway filter "Cashfree": only the Razorpay order leaves.
EXPECTED_CASHFREE = {
    **EXPECTED,
    "gross_collection": "7800.00",
    "pending": "2700.00",
    "expected_net": "7179.64",
}


def _ago(days: float):
    return NOW - timedelta(days=days)


async def _order(
    db,
    number,
    amount,
    *,
    days,
    cf_id=None,
    provider="shopify",
    payment_type=PaymentType.PREPAID,
    cf_amount=None,
    refund=None,
):
    order = await make_order(
        db,
        order_number=number,
        payment_type=payment_type,
        total_amount=Decimal(amount),
        order_datetime=_ago(days),
    )
    order.source_system, order.external_id = "shopify", f"ext-{number}"
    payment = Payment(
        order_id=order.id,
        payment_type=payment_type,
        status=PaymentStatus.PAID,
        amount=Decimal(amount),
        provider=provider,
        source_system=provider,
        external_id=f"pay-{number}",
        external_transaction_id=f"txn-{number}",
        paid_at=_ago(days),
    )
    db.add(payment)
    await db.flush()
    if cf_id:
        db.add(
            PaymentTransaction(
                payment_id=payment.id,
                gateway="cashfree",
                gateway_transaction_id=cf_id,
                status=PaymentStatus.PAID,
                amount=Decimal(cf_amount or amount),
            )
        )
    if refund:
        db.add(
            Refund(
                order_id=order.id,
                amount=Decimal(refund),
                status=RefundStatus.COMPLETED,
                source_system="shopify",
            )
        )
    return order


def _line(
    db,
    cf_id,
    *,
    gross,
    fee,
    gst,
    net,
    lot,
    utr,
    days,
    order=None,
    status="success",
    event="PAYMENT",
    source="api",
    ref=None,
    refund="0",
):
    db.add(
        GatewaySettlementLine(
            gateway="Cashfree",
            source=source,
            event_type=event if source == "api" else None,
            gateway_transaction_id=cf_id,
            order_ref=ref or f"ShSYNTH{cf_id}",
            cf_settlement_id=lot,
            settlement_reference=utr,
            gross_amount=Decimal(gross) if gross else None,
            gateway_charges=Decimal(fee),
            gst_amount=Decimal(gst),
            refund_amount=Decimal(refund),
            net_amount=Decimal(net),
            line_status=status,
            transaction_date=_ago(days),
            settlement_date=_ago(2),
            matched_order_id=order.id if order else None,
            match_method="txn_id" if order else None,
            dedupe_key=str(uuid.uuid4()),
        )
    )


def _lot(db, lot, status, amount, *, utr, days):
    db.add(
        CashfreeSettlement(
            cf_settlement_id=lot,
            status=status,
            settlement_utr=utr,
            amount_settled=Decimal(amount),
            settlement_initiated_on=_ago(days),
            settlement_processed_on=_ago(days - 0.2) if status == "SUCCESS" else None,
        )
    )


async def seed_production_shaped(db) -> dict:
    p1 = await _order(db, "#AWL9001", "1000.00", days=9, cf_id="700001")
    p2 = await _order(db, "#AWL9002", "2000.00", days=7, cf_id="700002")
    p3 = await _order(db, "#AWL9003", "1500.00", days=7, cf_id="700003", refund="500.00")
    await _order(db, "#AWL9004", "800.00", days=3, cf_id="700004")  # not in any settlement
    p5 = await _order(db, "#AWL9005", "1200.00", days=2, cf_id="700005")  # pending settlement
    await _order(db, "#AWL9006", "700.00", days=40, cf_id="700006")  # before synced history
    p7 = await _order(db, "#AWL9007", "600.00", days=8, cf_id="700007")  # uploaded twice
    await _order(db, "#AWL9008", "300.00", days=5, provider="razorpay")
    await _order(
        db,
        "#AWL9100",
        "649.00",
        days=6,
        cf_id="700100",
        cf_amount="119.80",
        payment_type=PaymentType.COD,
    )

    s1, s2 = {"lot": "S1", "utr": "UTR-S1"}, {"lot": "S2", "utr": "UTR-S2"}
    _line(
        db, "700001", gross="1000.00", fee="20.00", gst="3.60", net="976.40", days=9, order=p1, **s1
    )
    _line(
        db, "700007", gross="600.00", fee="12.00", gst="2.16", net="585.84", days=8, order=p7, **s1
    )
    _line(
        db,
        "700007",
        gross="600.00",
        fee="12.00",
        gst="2.16",
        net="585.84",
        days=8,
        order=p7,
        source="upload",
        lot=None,
        utr="utr-s1",
    )
    _line(
        db,
        "700002",
        gross="2000.00",
        fee="40.00",
        gst="7.20",
        net="1952.80",
        days=7,
        order=p2,
        **s2,
    )
    _line(
        db,
        "700003",
        gross="1500.00",
        fee="30.00",
        gst="5.40",
        net="1464.60",
        days=7,
        order=p3,
        **s2,
    )
    _line(
        db,
        "700003",
        gross=None,
        fee="0",
        gst="0",
        net="-500.00",
        refund="500.00",
        days=6,
        order=p3,
        event="REFUND",
        **s2,
    )
    _line(db, "700100", gross="119.80", fee="0.30", gst="0.05", net="119.45", days=6, **s2)
    _line(
        db,
        "700900",
        gross="549.00",
        fee="9.29",
        gst="1.67",
        net="538.04",
        days=6,
        ref="CFPay_synthetic_1",
        **s2,
    )
    _line(
        db,
        "700005",
        gross="1200.00",
        fee="24.00",
        gst="4.32",
        net="1171.68",
        days=2,
        order=p5,
        status="pending",
        lot="S3",
        utr=None,
    )

    _lot(db, "S1", "SUCCESS", "1562.24", utr="UTR-S1", days=5)
    _lot(db, "S2", "SUCCESS", "3574.89", utr="UTR-S2", days=3)
    _lot(db, "S3", "PENDING", "1171.68", utr=None, days=1)

    credit = BankCredit(
        credit_date=_ago(4),
        amount=Decimal("1562.24"),
        reference="UTR-S1",
        dedupe_key=str(uuid.uuid4()),
    )
    db.add(credit)
    await db.flush()
    db.add(
        BankCreditLink(
            bank_credit_id=credit.id,
            module="prepaid",
            reference="utr-s1",
            amount=Decimal("1562.24"),
            method="auto",
        )
    )
    await db.commit()
    return {"p7": p7}
