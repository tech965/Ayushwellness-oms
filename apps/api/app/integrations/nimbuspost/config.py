"""NimbusPost configuration — reads `NIMBUSPOST_*` settings only, never
hardcoded. `NimbusPostConfig.from_settings()` returns `None` when the
account isn't configured (missing key/secret) so the adapter can report
"not configured" instead of attempting a request with empty credentials
— mirrors `ShiprocketConfig.from_settings()`.

Partner API v2 (confirmed, official docs: api-v2.nimbuspost.com/docs/
reference/v2, 2026-11-26): authentication is a static `x-api-key` /
`x-api-secret` header pair, sent on every request -- no login step, no
token, no expiry. Replaces the earlier v1 email+password -> bearer-token
scheme this module used before (`NimbusPostClient` no longer logs in at
all -- see that module).
"""

from __future__ import annotations

from dataclasses import dataclass

from app.core.config import settings


@dataclass(frozen=True)
class NimbusPostConfig:
    api_key: str
    api_secret: str
    base_url: str

    @classmethod
    def from_settings(cls) -> NimbusPostConfig | None:
        if not settings.NIMBUSPOST_API_KEY or not settings.NIMBUSPOST_API_SECRET:
            return None
        return cls(
            api_key=settings.NIMBUSPOST_API_KEY,
            api_secret=settings.NIMBUSPOST_API_SECRET,
            base_url=settings.NIMBUSPOST_BASE_URL,
        )
