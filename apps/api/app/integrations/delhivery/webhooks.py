"""Delhivery Scan Push webhook authentication.

UNVERIFIED with Delhivery: no signature scheme is assumed. Until Delhivery
confirms what it supports, the receiver authenticates with a shared secret sent
in a configurable custom header (`DELHIVERY_WEBHOOK_AUTH_HEADER`, compared with
`DELHIVERY_WEBHOOK_SECRET`). The whole header value must equal the secret, so
an `Authorization`-style header can be used by storing the full value, e.g.
`Token abc`, as the secret.

An unset secret never means "skip verification": every delivery is rejected.
"""

from __future__ import annotations

import hmac


def verify_webhook_secret(*, provided: str | None, secret: str) -> bool:
    """Constant-time compare. False (never raises) when either side is empty."""
    if not secret or not provided:
        return False
    return hmac.compare_digest(provided.strip().encode("utf-8"), secret.encode("utf-8"))
