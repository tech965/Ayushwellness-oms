"""IMS Direct Distributor Dispatch: records whether stock was deducted

Revision ID: c7f1a3e5b9d2
Revises: b4e8c2d6f0a3
Create Date: 2026-12-12

Dispatches now deduct stock from the source warehouse (through the stock
ledger, in application code). This adds one flag to the dispatch table so a
record saved earlier, while the feature was history only, is not mistaken for
one that moved stock. Existing rows get false and are never back-filled; no
stock moves in this migration. Downgrade drops only the column.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c7f1a3e5b9d2"
down_revision: str | None = "b4e8c2d6f0a3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "ims_distributor_dispatches",
        sa.Column("stock_deducted", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("ims_distributor_dispatches", "stock_deducted")
