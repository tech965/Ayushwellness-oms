"""Delhivery integration (foundation + read-only tracking client).

Contains `DelhiveryClient` (HTTP, `Authorization: Token`), `DelhiveryConfig`
(env-var config, optional) and `DelhiveryAdapter` (`IntegrationAdapter`).
Fetch Waybill and Shipment Creation are intentionally not implemented.
Independent of the Shiprocket and NimbusPost packages.
"""

from __future__ import annotations

from app.integrations.delhivery.adapter import DelhiveryAdapter
from app.integrations.registry import register_adapter

__all__ = ["DelhiveryAdapter", "register"]


def register() -> None:
    """Registers a `DelhiveryAdapter` whether or not a token is configured."""
    register_adapter(DelhiveryAdapter())
