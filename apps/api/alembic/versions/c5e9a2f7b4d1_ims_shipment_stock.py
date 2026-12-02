"""warehouse 402 shipment stock (Shiprocket)

Revision ID: c5e9a2f7b4d1
Revises: a8c4e6f0b2d9
Create Date: 2026-11-30 18:00:00.000000

Additive only: five new tables, one nullable column on `ims_ledger`, and two
more allowed `ims_ledger.movement_type` values. No existing row is changed and
no stock is moved. Applying it does NOT activate anything.

Downgrade refuses to run once any shipment stock has moved: the ledger is
append-only and those rows could not be kept.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "c5e9a2f7b4d1"
down_revision: str | Sequence[str] | None = "a8c4e6f0b2d9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OLD_TYPES = (
    "opening_balance",
    "inward",
    "outward",
    "transfer_out",
    "transfer_in",
    "return_in",
    "adjustment_in",
    "adjustment_out",
    "damaged",
    "missing",
)
_NEW_TYPES = ("shipment_out", "shipment_return_in")
_STATUSES = (
    "awaiting_trigger",
    "blocked",
    "needs_review",
    "deducted",
    "awaiting_return_verification",
    "return_confirmed",
    "cancelled",
    "not_eligible",
)


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _uuid() -> postgresql.UUID:
    return postgresql.UUID(as_uuid=True)


def _id() -> sa.Column:
    return sa.Column("id", _uuid(), primary_key=True, nullable=False)


def _ts(name: str, *, nullable: bool = True, now: bool = False) -> sa.Column:
    return sa.Column(
        name,
        sa.DateTime(timezone=True),
        nullable=nullable,
        server_default=sa.func.now() if now else None,
    )


def _fk(name: str, target: str, *, nullable: bool = False) -> sa.Column:
    return sa.Column(
        name, _uuid(), sa.ForeignKey(target, ondelete="RESTRICT"), nullable=nullable
    )


def upgrade() -> None:
    op.create_table(
        "ims_sku_unit_rules",
        _id(),
        sa.Column("sku", sa.String(120), nullable=False),
        _fk("ims_item_id", "ims_items.id"),
        sa.Column("count_unit", sa.String(40), nullable=False),
        sa.Column("units_per_sale", sa.Integer(), nullable=False),
        sa.Column("note", sa.String(500), nullable=True),
        _fk("approved_by", "users.id"),
        _ts("approved_at", nullable=False),
        _fk("revoked_by", "users.id", nullable=True),
        _ts("revoked_at"),
        sa.CheckConstraint("units_per_sale > 0", name="ck_ims_sku_unit_rules_units"),
        sa.CheckConstraint("length(sku) > 0", name="ck_ims_sku_unit_rules_sku"),
        sa.CheckConstraint("length(count_unit) > 0", name="ck_ims_sku_unit_rules_count_unit"),
    )
    op.create_index("ix_ims_sku_unit_rules_sku", "ims_sku_unit_rules", ["sku"])
    op.create_index("ix_ims_sku_unit_rules_ims_item_id", "ims_sku_unit_rules", ["ims_item_id"])
    op.create_index(
        "uq_ims_sku_unit_rules_active",
        "ims_sku_unit_rules",
        ["sku", "ims_item_id"],
        unique=True,
        postgresql_where=sa.text("revoked_at IS NULL"),
    )

    op.create_table(
        "ims_shipment_stock",
        _id(),
        _ts("created_at", nullable=False, now=True),
        _ts("updated_at", nullable=False, now=True),
        sa.Column("shipment_id", _uuid(), nullable=False),
        sa.Column("order_id", _uuid(), nullable=False),
        sa.Column("awb", sa.String(64), nullable=True),
        sa.Column("status", sa.String(40), nullable=False),
        sa.Column("reason_code", sa.String(60), nullable=True),
        sa.Column("reason_detail", postgresql.JSONB(), nullable=True),
        _ts("ofd_at"),
        _ts("rto_delivered_at"),
        _fk("contents_confirmed_by", "users.id", nullable=True),
        _ts("contents_confirmed_at"),
        _ts("deducted_at"),
        _fk("return_confirmed_by", "users.id", nullable=True),
        _ts("return_confirmed_at"),
        sa.Column("return_notes", sa.Text(), nullable=True),
        _ts("last_evaluated_at"),
        sa.Column("scan_count", sa.Integer(), nullable=False, server_default="0"),
        _fk("manual_handled_by", "users.id", nullable=True),
        _ts("manual_handled_at"),
        sa.Column("manual_note", sa.Text(), nullable=True),
        sa.UniqueConstraint("shipment_id", name="uq_ims_shipment_stock_shipment"),
        sa.CheckConstraint(_in("status", _STATUSES), name="ck_ims_shipment_stock_status"),
    )
    for column in ("order_id", "awb", "status", "last_evaluated_at"):
        op.create_index(f"ix_ims_shipment_stock_{column}", "ims_shipment_stock", [column])

    op.create_table(
        "ims_shipment_allocation_lines",
        _id(),
        sa.Column("shipment_id", _uuid(), nullable=False),
        sa.Column("order_id", _uuid(), nullable=False),
        sa.Column("order_item_id", _uuid(), nullable=False),
        sa.Column("sku", sa.String(120), nullable=False),
        sa.Column("quantity", sa.Integer(), nullable=False),
        _ts("created_at", nullable=False, now=True),
        sa.UniqueConstraint(
            "shipment_id", "order_item_id", name="uq_ims_shipment_allocation_shipment_item"
        ),
        sa.CheckConstraint("quantity > 0", name="ck_ims_shipment_allocation_qty"),
    )
    for column in ("shipment_id", "order_id", "order_item_id"):
        op.create_index(
            f"ix_ims_shipment_allocation_lines_{column}",
            "ims_shipment_allocation_lines",
            [column],
        )

    op.create_table(
        "ims_shipment_movements",
        _id(),
        sa.Column("idempotency_key", sa.String(500), nullable=False),
        sa.Column("movement_kind", sa.String(20), nullable=False),
        sa.Column("shipment_id", _uuid(), nullable=False),
        sa.Column("order_id", _uuid(), nullable=False),
        sa.Column("awb", sa.String(64), nullable=True),
        _fk("warehouse_id", "warehouses.id"),
        sa.Column("product_key", sa.String(400), nullable=False),
        _fk("ims_item_id", "ims_items.id"),
        sa.Column("quantity", sa.BigInteger(), nullable=False),
        sa.Column("count_unit", sa.String(40), nullable=False),
        sa.Column("sku_breakdown", postgresql.JSONB(), nullable=False),
        _fk("original_movement_id", "ims_shipment_movements.id", nullable=True),
        sa.Column("trigger_event_id", _uuid(), nullable=True),
        _ts("courier_event_at"),
        _fk("actor_user_id", "users.id", nullable=True),
        _ts("created_at", nullable=False, now=True),
        sa.UniqueConstraint("idempotency_key", name="uq_ims_shipment_movements_key"),
        sa.UniqueConstraint(
            "shipment_id",
            "product_key",
            "warehouse_id",
            "movement_kind",
            name="uq_ims_shipment_movements_once",
        ),
        sa.CheckConstraint("quantity > 0", name="ck_ims_shipment_movements_qty"),
        sa.CheckConstraint(
            "movement_kind IN ('deduction', 'restoration')",
            name="ck_ims_shipment_movements_kind",
        ),
        sa.CheckConstraint(
            "(movement_kind = 'restoration') = (original_movement_id IS NOT NULL)",
            name="ck_ims_shipment_movements_original",
        ),
    )
    for column in ("shipment_id", "order_id"):
        op.create_index(
            f"ix_ims_shipment_movements_{column}", "ims_shipment_movements", [column]
        )

    op.create_table(
        "ims_shipment_return_lines",
        _id(),
        sa.Column("shipment_id", _uuid(), nullable=False),
        _fk("deduction_movement_id", "ims_shipment_movements.id"),
        sa.Column("sellable_quantity", sa.BigInteger(), nullable=False),
        sa.Column("damaged_quantity", sa.BigInteger(), nullable=False),
        sa.Column("not_received_quantity", sa.BigInteger(), nullable=False),
        _fk("confirmed_by", "users.id"),
        _ts("confirmed_at", nullable=False),
        sa.UniqueConstraint("deduction_movement_id", name="uq_ims_shipment_return_deduction"),
        sa.CheckConstraint(
            "sellable_quantity >= 0 AND damaged_quantity >= 0 AND not_received_quantity >= 0",
            name="ck_ims_shipment_return_non_negative",
        ),
    )
    op.create_index(
        "ix_ims_shipment_return_lines_shipment_id", "ims_shipment_return_lines", ["shipment_id"]
    )

    op.add_column("ims_ledger", sa.Column("shipment_movement_id", _uuid(), nullable=True))
    op.create_foreign_key(
        "fk_ims_ledger_shipment_movement",
        "ims_ledger",
        "ims_shipment_movements",
        ["shipment_movement_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_index(
        "ix_ims_ledger_shipment_movement_id", "ims_ledger", ["shipment_movement_id"]
    )
    op.drop_constraint("ck_ims_ledger_type", "ims_ledger", type_="check")
    op.create_check_constraint(
        "ck_ims_ledger_type", "ims_ledger", _in("movement_type", _OLD_TYPES + _NEW_TYPES)
    )


def downgrade() -> None:
    moved = (
        op.get_bind()
        .execute(sa.text("SELECT count(*) FROM ims_shipment_movements"))
        .scalar_one()
    )
    if moved:
        raise RuntimeError(
            f"Refusing to downgrade: {moved} shipment stock movement(s) exist. "
            "Disable IMS_SHIPMENT_STOCK_ENABLED instead; the tables can stay."
        )
    op.drop_constraint("ck_ims_ledger_type", "ims_ledger", type_="check")
    op.create_check_constraint("ck_ims_ledger_type", "ims_ledger", _in("movement_type", _OLD_TYPES))
    op.drop_index("ix_ims_ledger_shipment_movement_id", table_name="ims_ledger")
    op.drop_constraint("fk_ims_ledger_shipment_movement", "ims_ledger", type_="foreignkey")
    op.drop_column("ims_ledger", "shipment_movement_id")
    for table in (
        "ims_shipment_return_lines",
        "ims_shipment_movements",
        "ims_shipment_allocation_lines",
        "ims_shipment_stock",
        "ims_sku_unit_rules",
    ):
        op.drop_table(table)
