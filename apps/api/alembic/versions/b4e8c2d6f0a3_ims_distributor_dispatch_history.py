"""IMS Direct Distributor Dispatch history

Revision ID: b4e8c2d6f0a3
Revises: a9d3f5b7c1e2
Create Date: 2026-12-11

Additive only: three new tables, `ims_distributor_dispatches` (one row per
manual dispatch), `ims_distributor_dispatch_lines` (its product rows: the IMS
product picked plus a snapshot of name, SKU and unit) and
`ims_distributor_dispatch_invoices` (the optional uploaded invoice/challan
file). They are a HISTORY record: no foreign key to the stock ledger, balances,
transfers or shipments, nothing is back-filled and no stock moves. Downgrade
drops only these three tables.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "b4e8c2d6f0a3"
down_revision: str | None = "a9d3f5b7c1e2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "ims_distributor_dispatches",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("reference_no", sa.String(40), nullable=False),
        sa.Column("idempotency_key", sa.String(100), nullable=False),
        sa.Column("dispatched_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "source_warehouse_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("warehouses.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("distributor_name", sa.String(255), nullable=False),
        sa.Column("distributor_key", sa.String(255), nullable=False),
        sa.Column("document_no", sa.String(120), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column(
            "created_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.UniqueConstraint("reference_no", name="uq_ims_distributor_dispatches_reference_no"),
        sa.UniqueConstraint(
            "idempotency_key", name="uq_ims_distributor_dispatches_idempotency_key"
        ),
        sa.CheckConstraint("length(distributor_name) > 0", name="ck_ims_dd_distributor"),
    )
    op.create_index("ix_ims_dd_dispatched_at", "ims_distributor_dispatches", ["dispatched_at"])
    op.create_index("ix_ims_dd_distributor_key", "ims_distributor_dispatches", ["distributor_key"])
    op.create_index(
        "ix_ims_distributor_dispatches_source_warehouse_id",
        "ims_distributor_dispatches",
        ["source_warehouse_id"],
    )

    op.create_table(
        "ims_distributor_dispatch_lines",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "dispatch_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("ims_distributor_dispatches.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("line_no", sa.Integer(), nullable=False),
        sa.Column(
            "item_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("ims_items.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("product_name", sa.String(500), nullable=False),
        sa.Column("sku", sa.String(120), nullable=True),
        sa.Column("unit", sa.String(30), nullable=False),
        sa.Column("quantity", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("quantity > 0", name="ck_ims_ddl_qty"),
        sa.CheckConstraint("length(product_name) > 0", name="ck_ims_ddl_product"),
        sa.CheckConstraint("length(unit) > 0", name="ck_ims_ddl_unit"),
    )
    op.create_index(
        "ix_ims_distributor_dispatch_lines_dispatch_id",
        "ims_distributor_dispatch_lines",
        ["dispatch_id"],
    )
    op.create_index(
        "ix_ims_distributor_dispatch_lines_sku", "ims_distributor_dispatch_lines", ["sku"]
    )
    op.create_index(
        "ix_ims_distributor_dispatch_lines_item_id", "ims_distributor_dispatch_lines", ["item_id"]
    )

    op.create_table(
        "ims_distributor_dispatch_invoices",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "dispatch_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("ims_distributor_dispatches.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("filename", sa.String(255), nullable=False),
        sa.Column("content_type", sa.String(100), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("content", sa.LargeBinary(), nullable=False),
        sa.Column(
            "uploaded_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "uploaded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("dispatch_id", name="uq_ims_distributor_dispatch_invoices_dispatch"),
        sa.CheckConstraint("size_bytes > 0", name="ck_ims_ddi_size"),
    )


def downgrade() -> None:
    op.drop_table("ims_distributor_dispatch_invoices")
    op.drop_table("ims_distributor_dispatch_lines")
    op.drop_table("ims_distributor_dispatches")
