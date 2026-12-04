"""Delhivery configuration — reads `DELHIVERY_*` settings only, never
hardcoded. `DelhiveryConfig.from_settings()` returns `None` when no API
token is configured, so the adapter reports "not configured" instead of
sending a request with an empty credential (mirrors
`NimbusPostConfig.from_settings`).

Delhivery's Shipment Tracking API authenticates with a static
`Authorization: Token <API_TOKEN>` header. The token lives only in
backend environment variables.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.core.config import settings


@dataclass(frozen=True)
class DelhiveryConfig:
    api_token: str
    base_url: str

    def __repr__(self) -> str:  # never leak the token via repr/logging of the object
        return f"DelhiveryConfig(base_url={self.base_url!r}, api_token='***')"

    @classmethod
    def from_settings(cls) -> DelhiveryConfig | None:
        token = (settings.DELHIVERY_API_TOKEN or "").strip()
        if not token:
            return None
        return cls(api_token=token, base_url=settings.DELHIVERY_BASE_URL)
