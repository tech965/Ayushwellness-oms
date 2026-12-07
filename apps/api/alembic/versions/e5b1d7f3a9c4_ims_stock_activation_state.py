"""Shared activation state for warehouse 402 shipment stock

Revision ID: e5b1d7f3a9c4
Revises: c3a7e9f1b5d2
Create Date: 2026-12-05 13:05:00.000000

Additive only: one new table, `ims_stock_activation_state`, holding what the API
and the worker each report about their own settings. No existing table, column
or row is changed. Without this table no courier stock moves.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e5b1d7f3a9c4"
down_revision: str | Sequence[str] | None = "c3a7e9f1b5d2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "ims_stock_activation_state",
        sa.Column("role", sa.String(10), primary_key=True, nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("enabled_since", sa.DateTime(timezone=True), nullable=True),
        sa.Column("seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("role IN ('api', 'worker')", name="ck_ims_stock_activation_role"),
    )


def downgrade() -> None:
    op.drop_table("ims_stock_activation_state")
