"""Courier Stock Automation page: indexes for "latest first" reads

Revision ID: a9d3f5b7c1e2
Revises: f7a2c9e4b1d8
Create Date: 2026-12-10

The Courier Stock Automation page timed out on the live data (hosted: 457,041
`webhook_events` rows, 274,864 `shipment_events` rows). Two of its reads are
"the newest 50", which cost about 6 seconds each because neither table had an
index in that order, so PostgreSQL sorted every row:

* `webhook_events ORDER BY received_at DESC, id LIMIT 50`
* `shipment_events ORDER BY created_at DESC, event_timestamp DESC LIMIT 50`

Additive only: two indexes, no data or column change. On PostgreSQL they are
built CONCURRENTLY (no write lock on tables that receive webhooks); that cannot
run inside a transaction, so each one is created in an autocommit block, and
`IF NOT EXISTS` makes a re-run after an interrupted build safe. An interrupted
CONCURRENTLY build leaves an INVALID index: drop it and run the migration again.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "a9d3f5b7c1e2"
down_revision: str | None = "f7a2c9e4b1d8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_INDEXES = (
    ("ix_webhook_events_received_at_id", "webhook_events", "received_at DESC, id"),
    (
        "ix_shipment_events_created_at_event_timestamp",
        "shipment_events",
        "created_at DESC, event_timestamp DESC",
    ),
)


def upgrade() -> None:
    postgres = op.get_bind().dialect.name == "postgresql"
    for name, table, columns in _INDEXES:
        if postgres:
            with op.get_context().autocommit_block():
                op.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON {table} ({columns})")
        else:
            op.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {table} ({columns})")


def downgrade() -> None:
    postgres = op.get_bind().dialect.name == "postgresql"
    for name, _table, _columns in reversed(_INDEXES):
        if postgres:
            with op.get_context().autocommit_block():
                op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
        else:
            op.execute(f"DROP INDEX IF EXISTS {name}")
