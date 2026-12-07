"""Whether an optional table exists yet (its migration has been applied)."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

_UNDEFINED_TABLE = "42P01"  # PostgreSQL


def _is_missing_table(exc: DBAPIError) -> bool:
    original = exc.orig
    state = getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)
    return state == _UNDEFINED_TABLE or "no such table" in str(original).lower()


async def table_exists(session: AsyncSession, column: Any) -> bool:
    """False only when the table is missing. Any other database error is raised:
    a safety check must never pass because it could not be run."""
    try:
        async with session.begin_nested():
            await session.execute(select(column).limit(1))
        return True
    except DBAPIError as exc:
        if _is_missing_table(exc):
            return False
        raise
