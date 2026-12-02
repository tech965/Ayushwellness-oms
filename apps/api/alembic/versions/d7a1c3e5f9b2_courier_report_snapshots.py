"""courier shipment snapshots for the Delivered & RTO Report

Revision ID: d7a1c3e5f9b2
Revises: c5e9a2f7b4d1
Create Date: 2026-12-01 18:00:00.000000

Additive only: two new reporting tables. No existing table or row is changed
and no stock is moved. Downgrade drops only these two tables, which can be
filled again from the courier.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "d7a1c3e5f9b2"
down_revision: str | Sequence[str] | None = "c5e9a2f7b4d1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SNAPSHOT_INDEXES = (
    ("awb", "awb"),
    ("created", "order_created_at"),
    ("delivered", "delivered_at"),
    ("tracking_delivered", "tracking_delivered_at"),
    ("rto_delivered", "rto_delivered_at"),
    ("tracking_rto", "tracking_rto_delivered_at"),
    ("rto_initiated", "rto_initiated_at"),
)


def _id() -> sa.Column:
    return sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False)


def _ts(name: str, *, nullable: bool = True) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def upgrade() -> None:
    op.create_table(
        "courier_shipment_snapshots",
        _id(),
        sa.Column("provider", sa.String(20), nullable=False),
        sa.Column("external_shipment_id", sa.String(64), nullable=False),
        sa.Column("external_order_id", sa.String(64), nullable=True),
        sa.Column("channel_order_id", sa.String(120), nullable=True),
        sa.Column("awb", sa.String(64), nullable=True),
        sa.Column("order_status", sa.String(60), nullable=False),
        sa.Column("shipments_in_order", sa.Integer(), nullable=False),
        sa.Column("is_return", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("lines", postgresql.JSONB(), nullable=False),
        _ts("order_created_at"),
        _ts("delivered_at"),
        _ts("rto_initiated_at"),
        _ts("rto_delivered_at"),
        _ts("tracking_delivered_at"),
        _ts("tracking_rto_delivered_at"),
        _ts("tracking_checked_at"),
        _ts("fetched_at", nullable=False),
        sa.UniqueConstraint(
            "provider", "external_shipment_id", name="uq_courier_snapshot_shipment"
        ),
    )
    for name, column in _SNAPSHOT_INDEXES:
        op.create_index(f"ix_courier_snapshot_{name}", "courier_shipment_snapshots", [column])

    op.create_table(
        "courier_fetch_runs",
        _id(),
        sa.Column("provider", sa.String(20), nullable=False),
        sa.Column("created_from", sa.Date(), nullable=False),
        sa.Column("created_to", sa.Date(), nullable=False),
        _ts("started_at", nullable=False),
        _ts("finished_at"),
        sa.Column("pages", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("total_pages", sa.Integer(), nullable=True),
        sa.Column("orders_reported", sa.Integer(), nullable=True),
        sa.Column("orders_read", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("shipments_saved", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("complete", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("stopped_reason", sa.String(300), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("courier_fetch_runs")
    op.drop_table("courier_shipment_snapshots")
