"""Merge the IMS SKU registry and Historical Order Recovery branches

Revision ID: c3a7e9f1b5d2
Revises: a1f4c7e9b3d8, d2f6b8a1c4e7
Create Date: 2026-12-05 13:00:00.000000

Both parents follow b6d8f0a2c4e6 and touch different tables. This revision
only joins them: it changes no schema and no data.
"""

from __future__ import annotations

from collections.abc import Sequence

revision: str = "c3a7e9f1b5d2"
down_revision: str | Sequence[str] | None = ("a1f4c7e9b3d8", "d2f6b8a1c4e7")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
