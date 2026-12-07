"""Linking a courier's separate return-leg AWB to the original shipment.

Only the courier's own declaration is recorded; nothing is inferred. The
shipment's own AWB is never replaced."""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.db.tables import table_exists
from app.models.mixins import SourceSystem
from app.models.rto import RTO
from app.models.shipment import Shipment
from app.models.shipment_return_awb import ShipmentReturnAwb

logger = get_logger(__name__)

MAX_AWB_LENGTH = 64


async def record(
    session: AsyncSession, shipment: Shipment, return_awb: str | None, *, source: str
) -> bool:
    """Remembers that `return_awb` is the return leg of `shipment`. Idempotent.
    Commits. False when there is nothing safe to record."""
    value = str(return_awb or "").strip()
    if not value or not shipment.awb or value == shipment.awb or len(value) > MAX_AWB_LENGTH:
        return False
    shipment_id = shipment.id
    other = await session.scalar(select(Shipment.id).where(Shipment.awb == value))
    if other is not None and other != shipment_id:
        logger.warning(
            "return_awb_is_another_shipments_awb",
            shipment_id=str(shipment_id),
            other_shipment_id=str(other),
        )
        return False
    if not await table_exists(session, ShipmentReturnAwb.id):
        logger.warning("return_awb_table_missing", shipment_id=str(shipment_id))
        return False
    dialect = session.get_bind().dialect.name
    insert = (postgresql if dialect == "postgresql" else sqlite).insert(ShipmentReturnAwb)
    await session.execute(
        insert.values(
            id=uuid.uuid4(), shipment_id=shipment_id, return_awb=value, source=source
        ).on_conflict_do_nothing(index_elements=["shipment_id", "return_awb"])
    )
    await session.commit()
    return True


async def shipments_for(session: AsyncSession, return_awb: str) -> set[uuid.UUID]:
    """Every NimbusPost shipment recorded as having this return AWB. More than
    one means the courier's data conflicts and nothing may be matched."""
    found: set[uuid.UUID] = set()
    if await table_exists(session, ShipmentReturnAwb.id):
        found.update(
            (
                await session.execute(
                    select(ShipmentReturnAwb.shipment_id).where(
                        ShipmentReturnAwb.return_awb == return_awb
                    )
                )
            ).scalars()
        )
    # Links stored on an OMS RTO record before the table existed.
    found.update(
        (
            await session.execute(
                select(RTO.shipment_id).where(
                    RTO.source_system == SourceSystem.NIMBUSPOST,
                    RTO.rto_metadata["rto_awb"].as_string() == return_awb,
                )
            )
        ).scalars()
    )
    return found
