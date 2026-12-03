"""Index Shopify order snapshots by creation time, for the monthly order cohort report

Revision ID: b6d8f0a2c4e6
Revises: a3c5e7b9d1f2
Create Date: 2026-12-02 18:00:00.000000

Additive only: one non-unique btree index on `commerce_order_snapshots`
(`provider`, `order_created_at`). No table, column or row is changed, nothing is
back-filled and no stock is moved. The monthly cohort report selects every order
placed in an IST month with a range filter on `order_created_at`; without this
index that is a scan of the whole snapshot table.

Downgrade drops only this index.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "b6d8f0a2c4e6"
down_revision: str | Sequence[str] | None = "a3c5e7b9d1f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEX = "ix_commerce_order_snapshots_provider_created"


def upgrade() -> None:
    op.create_index(INDEX, "commerce_order_snapshots", ["provider", "order_created_at"])


def downgrade() -> None:
    op.drop_index(INDEX, table_name="commerce_order_snapshots")
