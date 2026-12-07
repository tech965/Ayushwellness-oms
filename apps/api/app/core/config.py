"""Application settings loaded from environment variables.

Every external integration is OPTIONAL at the settings level — a missing
Shopify/Shiprocket/courier credential must never prevent the API from
starting. Integration modules check for their own required settings and
report themselves as DISCONNECTED when credentials are absent.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


def _env_file() -> str:
    """`.env` in the working directory, unless `OMS_ENV_FILE` names another file
    (e.g. a staging one). Then ONLY that file is read, and it must exist: a typo
    must never fall back to `.env`, which may point at another database and hold
    live third-party credentials.
    """
    chosen = os.environ.get("OMS_ENV_FILE")
    if chosen is None:
        return ".env"
    if not Path(chosen).is_file():
        raise RuntimeError("OMS_ENV_FILE is set but that file does not exist. Refusing to start.")
    return chosen


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=_env_file(),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # --- Application ---
    APP_NAME: str = "AyushWellness OMS API"
    ENVIRONMENT: Literal["development", "staging", "production", "test"] = "development"
    DEBUG: bool = True
    API_V1_PREFIX: str = "/api/v1"

    # --- Server ---
    HOST: str = "0.0.0.0"
    PORT: int = 8000

    # --- CORS ---
    # NoDecode: without it, pydantic-settings tries to JSON-decode this env
    # var before the comma-split validator below ever runs, so a plain
    # comma-separated value (the format the validator is written for)
    # crashes app startup with a JSON parse error.
    CORS_ORIGINS: Annotated[list[str], NoDecode] = ["http://localhost:3000"]

    # --- Database ---
    DATABASE_URL: str = (
        "postgresql+asyncpg://oms_user:oms_password@localhost:5432/ayushwellness_oms"
    )
    DATABASE_ECHO: bool = False
    DATABASE_POOL_SIZE: int = 10
    DATABASE_MAX_OVERFLOW: int = 20

    # --- Redis / Celery ---
    REDIS_URL: str = "redis://localhost:6379/0"
    CELERY_BROKER_URL: str | None = None
    CELERY_RESULT_BACKEND: str | None = None

    # --- Auth / JWT ---
    JWT_SECRET: str = "CHANGE_ME_IN_PRODUCTION"
    JWT_ALGORITHM: str = "HS256"
    JWT_ACCESS_TOKEN_EXPIRE: int = 900  # seconds (15 min)
    JWT_REFRESH_TOKEN_EXPIRE: int = 1209600  # seconds (14 days)

    # --- Rate limiting ---
    RATE_LIMIT_ENABLED: bool = True
    RATE_LIMIT_DEFAULT: str = "100/minute"

    # --- Logging ---
    LOG_LEVEL: str = "INFO"
    LOG_JSON: bool = True

    # --- OMS AI Assistant / chatbot (optional — the `/api/v1/chat`
    # endpoint reports "not configured" and returns a friendly message
    # when GROQ_API_KEY is absent; the API never fails to start without
    # it). Groq exposes an OpenAI-compatible Chat Completions API with
    # tool calling — the assistant talks to it server-side only and never
    # exposes the key to the browser. Every number in an answer comes
    # from a controlled tool that reads the OMS database (which already
    # mirrors Shopify + Shiprocket); the model never queries data
    # directly. ---
    CHAT_ENABLED: bool = True
    GROQ_API_KEY: str | None = None
    GROQ_API_BASE: str = "https://api.groq.com/openai/v1"
    # A Groq-hosted model that supports tool/function calling. Override
    # via env without a code change if Groq deprecates/renames it.
    CHAT_LLM_MODEL: str = "openai/gpt-oss-120b"
    # Hard ceiling on LLM<->tool round trips for one question, so a
    # confused model can never loop forever (and run up cost/latency).
    CHAT_MAX_TOOL_ITERATIONS: int = 6
    CHAT_LLM_TIMEOUT_SECONDS: float = 45.0
    # How many prior turns (user+assistant messages) the frontend may
    # replay into a follow-up request — capped server-side regardless.
    CHAT_HISTORY_MAX_MESSAGES: int = 20

    # --- Amazon SP-API (optional, read-only sales analytics; the API never
    # fails to start without them) ---
    AMAZON_SP_API_APP_ID: str | None = None
    AMAZON_SP_API_CLIENT_ID: str | None = None
    AMAZON_SP_API_CLIENT_SECRET: str | None = None
    AMAZON_SP_API_REFRESH_TOKEN: str | None = None
    AMAZON_SP_API_SELLING_PARTNER_ID: str | None = None
    AMAZON_SP_API_MARKETPLACE_ID: str | None = None
    AMAZON_SP_API_REGION: str | None = None  # na | eu | fe
    AMAZON_SP_API_TIMEZONE: str = "Asia/Kolkata"
    AMAZON_SP_API_MAX_RANGE_DAYS: int = 90

    # --- Flipkart Seller API (optional, read-only order sync; the API
    # never fails to start without them). Only APP_ID/APP_SECRET are
    # required by Flipkart's documented OAuth2 client_credentials flow
    # (https://seller.flipkart.com/api-docs/FMSAPI.html) -- no other
    # credential is documented there.
    FLIPKART_APP_ID: str | None = None
    FLIPKART_APP_SECRET: str | None = None

    # --- Shopify (optional — connected starting Phase 2.2 when credentials
    # are present; the API never fails to start without them) ---
    SHOPIFY_API_KEY: str | None = None
    SHOPIFY_API_SECRET: str | None = None
    # Client Credentials Grant (Shopify's current Dev Dashboard app model)
    # — preferred over SHOPIFY_ACCESS_TOKEN whenever both are configured;
    # see app.integrations.shopify.config.ShopifyConfig.from_settings.
    SHOPIFY_CLIENT_ID: str | None = None
    SHOPIFY_CLIENT_SECRET: str | None = None
    # Legacy: a manually-generated, permanent custom-app access token.
    # Kept for backward compatibility — used only when CLIENT_ID/SECRET
    # above are not configured.
    SHOPIFY_ACCESS_TOKEN: str | None = None
    SHOPIFY_WEBHOOK_SECRET: str | None = None
    # Temporary, optional: during a Shopify Client Secret rotation,
    # Shopify signs webhooks with the OLDEST unrevoked secret until the
    # old one is explicitly revoked (their documented behavior, not an
    # OMS assumption). Set this to the previous secret for the duration
    # of a rotation, then remove it once the old secret is revoked in
    # Shopify — see app.integrations.shopify.webhooks.
    SHOPIFY_WEBHOOK_SECRET_OLD: str | None = None
    SHOPIFY_STORE_DOMAIN: str | None = None
    # IMS: finished-goods items without their own threshold are "low stock"
    # at or below this total quantity.
    IMS_DEFAULT_LOW_STOCK_THRESHOLD: int = 10
    IMS_CATALOG_CACHE_SECONDS: int = 300
    # --- Courier tracking: three separate controls ---
    # 1. Store and apply courier tracking (webhooks and refresh). Off: webhook
    #    deliveries are kept for review but nothing is applied.
    COURIER_TRACKING_INGESTION_ENABLED: bool = True
    # 2. OMS box inventory: courier tracking deducts dispatched boxes and opens
    #    RTO records. OFF by default (tracking-only). To restore the earlier
    #    automatic behaviour, set true on the API AND the worker.
    OMS_BOX_INVENTORY_AUTOMATION_ENABLED: bool = False
    # 3. IMS warehouse 402 stock is IMS_SHIPMENT_STOCK_ENABLED below.
    # Scheduled Shiprocket tracking refresh. Calls Shiprocket; off by default.
    SHIPROCKET_TRACKING_SCHEDULE_ENABLED: bool = False
    # --- Automatic warehouse 402 stock from Shiprocket shipments ---
    # OFF by default. Stock moves only when ALL of these are satisfied (and
    # SHOPIFY_LIVE_MODE is off, and warehouse 402 is active); otherwise the
    # tracking pipeline does not even query the new tables. Set the same
    # values on the API and on the worker. See
    # docs/inventory/warehouse-402-shipment-stock.md.
    IMS_SHIPMENT_STOCK_ENABLED: bool = False
    # ISO-8601 WITH a time zone, e.g. 2026-12-05T09:00:00+05:30 -- the moment
    # of the physical warehouse 402 count. Blank or invalid keeps it off.
    IMS_SHIPMENT_STOCK_START_AT: str = ""
    # ISO-8601 WITH a time zone: when the physical count was finished. The start
    # time may not be earlier than this.
    IMS_SHIPMENT_STOCK_COUNT_AT: str = ""
    # Reference of the approved physical stock count taken at the start time.
    IMS_SHIPMENT_STOCK_COUNT_REFERENCE: str = ""
    # Set true only after checking SHOPIFY_LIVE_MODE on the API AND the worker.
    IMS_SHIPMENT_STOCK_TRACKING_MODE_VERIFIED: bool = False
    # Courier alerts: an unfinished NimbusPost shipment with no update for this
    # many days is listed for staff.
    COURIER_STALE_UPDATE_DAYS: int = 7
    # GraphQL Admin API — REST is legacy as of April 2025; new integrations
    # must use GraphQL. Quarterly release, e.g. "2026-01". Verify against
    # https://shopify.dev/docs/api/admin-graphql before bumping.
    SHOPIFY_API_VERSION: str = "2026-01"
    # This deployment's own public URL for `POST /api/v1/webhooks/shopify`
    # (e.g. "https://oms.example.com/api/v1/webhooks/shopify") — read only
    # by scripts/register_shopify_webhooks.py, never by the running API
    # itself, to register/verify Shopify's webhook subscriptions point at
    # this environment and not a stale one (a previous deploy's URL, or a
    # developer's local tunnel).
    SHOPIFY_WEBHOOK_CALLBACK_URL: str | None = None
    # API-first mode (no external data persistence): when True, Shopify is
    # read live and the OMS never writes Shopify-sourced records or raw
    # Shopify webhook payloads to PostgreSQL. Pull-sync and the scheduled
    # backstop are refused. Defaults to False so production keeps working
    # until every live read path (orders list, telecalling, dashboard,
    # exports) has been cut over; flip only when that is done.
    SHOPIFY_LIVE_MODE: bool = False

    # --- Shiprocket (optional — connected starting Phase 2.3 when
    # credentials are present; the API never fails to start without them) ---
    SHIPROCKET_EMAIL: str | None = None
    SHIPROCKET_PASSWORD: str | None = None
    SHIPROCKET_API_URL: str = "https://apiv2.shiprocket.in/v1/external"
    SHIPROCKET_WEBHOOK_SECRET: str | None = None
    # Tracking refresh works in small batches, resuming where the last batch
    # stopped, so one run always finishes inside the worker's 11-minute limit.
    SHIPROCKET_TRACKING_BATCH_SIZE: int = 100
    SHIPROCKET_TRACKING_PAUSE_SECONDS: float = 0.5
    SHIPROCKET_TRACKING_TIME_BUDGET_SECONDS: int = 420
    # Outbound `X-API-KEY` header, sent ONLY on the COD remittance and COD
    # settlement-report calls (Shiprocket Support: both take Bearer token +
    # X-API-KEY). No such key existed in this codebase before; blank = the
    # header is simply not sent.
    SHIPROCKET_API_KEY: str | None = None
    # DEPRECATED / UNUSED by the COD remittance sync. The endpoint is now the
    # confirmed constant `POST https://api.shiprocket.in/v1/cod/remittance`
    # and the sync is no longer gated on this value. Kept only so existing
    # env files / the shiprocket-probe report keep loading.
    SHIPROCKET_REMITTANCE_PATH: str = ""
    # --- Shiprocket wallet ---
    # Wallet balance endpoint (given by the product owner; response shape not
    # independently verified -- see integrations/shiprocket/wallet.py).
    SHIPROCKET_WALLET_BALANCE_PATH: str = "/account/details/wallet-balance"
    # Wallet transaction-history (passbook/statement) endpoint. EMPTY =
    # ledger sync disabled: Shiprocket's statement API path/fields are not
    # verified, so none is guessed. Set only after the wallet probe confirms it.
    SHIPROCKET_WALLET_STATEMENT_PATH: str = ""
    # Pre-assignment wallet protection. Blocks AWB assignment only when a
    # numeric balance AND a numeric charge estimate prove a shortfall; if
    # either cannot be read the shipment is allowed (and the check is logged
    # as unverified) so a parsing problem never halts shipping.
    SHIPROCKET_WALLET_GUARD_ENABLED: bool = False
    SHIPROCKET_WALLET_SAFETY_BUFFER: float = 50.0
    # Charge assumed when no estimate can be read. 0 = no assumption.
    SHIPROCKET_WALLET_FALLBACK_CHARGE: float = 0.0
    SHIPROCKET_WALLET_LOW_BALANCE_THRESHOLD: float = 500.0
    # Optional: only used to estimate rates by pincode when the order-id based
    # serviceability lookup returns nothing.
    SHIPROCKET_PICKUP_PINCODE: str | None = None
    # Pickup location nickname exactly as configured in the Shiprocket
    # dashboard — required by the order-create API, not guessable/optional.
    SHIPROCKET_PICKUP_LOCATION: str | None = None

    # --- Blue Dart (optional) ---
    BLUE_DART_API_URL: str | None = None
    BLUE_DART_API_KEY: str | None = None
    BLUE_DART_CLIENT_ID: str | None = None
    BLUE_DART_CLIENT_SECRET: str | None = None

    # --- NimbusPost (optional — connected when NIMBUSPOST_API_KEY/
    # NIMBUSPOST_API_SECRET are present; the API never fails to start
    # without them). Migrated to NimbusPost's official Partner API v2
    # (confirmed via NimbusPost support + official v2 docs,
    # api-v2.nimbuspost.com/docs/reference/v2, 2026-11-26): no login
    # step -- every request carries `x-api-key`/`x-api-secret` headers
    # directly against NIMBUSPOST_BASE_URL. Replaces the old v1
    # email+password -> bearer-token scheme (NIMBUSPOST_EMAIL/
    # NIMBUSPOST_PASSWORD/NIMBUSPOST_API_URL), now removed -- nothing
    # else in the codebase referenced them (confirmed by grep before
    # removal). ---
    NIMBUSPOST_API_KEY: str | None = None
    NIMBUSPOST_API_SECRET: str | None = None
    NIMBUSPOST_BASE_URL: str = "https://api-v2.nimbuspost.com"
    # Webhook subscription signing secret (New/v2 format, `x-nimbus-
    # signature: sha256=<hex HMAC-SHA256>`) -- shown once in the
    # `POST /v2/webhooks` response when the subscription is created, and
    # again on a `PATCH .../secret` rotation. NOT the same value as
    # NIMBUSPOST_PASSWORD/NIMBUSPOST_API_KEY above. Unset means the
    # webhook receiver rejects every delivery (see
    # `app.integrations.nimbuspost.webhooks.verify_webhook_signature`,
    # which never treats an absent secret as "skip verification").
    NIMBUSPOST_WEBHOOK_SECRET: str | None = None
    # Shipment/tracking import (`app.integrations.nimbuspost.sync`). A manual
    # sync from the Integrations page always works; this only lets the worker's
    # 10-minute schedule run it. Read by the worker.
    NIMBUSPOST_SYNC_ENABLED: bool = False
    # Incremental syncs re-check orders created within this many days.
    NIMBUSPOST_SYNC_LOOKBACK_DAYS: int = 60

    # --- Delhivery (optional — connected when DELHIVERY_API_TOKEN is present;
    # the API never fails to start without it). Tracking only: Fetch Waybill and
    # Shipment Creation are not implemented. Auth is `Authorization: Token <token>`.
    # Everything that runs automatically is off by default. ---
    DELHIVERY_API_TOKEN: str | None = None
    DELHIVERY_BASE_URL: str = "https://track.delhivery.com"
    # Scan Push webhook authentication. Delhivery's supported mechanism is to be
    # confirmed; until DELHIVERY_WEBHOOK_SECRET is set the receiver (added in a
    # later phase) rejects every delivery. The secret is read from the request
    # header named here (a custom authorization header).
    DELHIVERY_WEBHOOK_SECRET: str | None = None
    DELHIVERY_WEBHOOK_AUTH_HEADER: str = "X-Delhivery-Webhook-Secret"
    # Master switch for processing received Scan Push webhooks.
    DELHIVERY_WEBHOOK_ENABLED: bool = False
    # Scheduled tracking poll (worker). Off by default.
    DELHIVERY_SYNC_ENABLED: bool = False
    # AWBs per tracking call (conservative until the documented limit is confirmed).
    DELHIVERY_TRACKING_BATCH_SIZE: int = 25
    # Incremental polls re-check shipments created within this many days.
    DELHIVERY_SYNC_LOOKBACK_DAYS: int = 60

    # --- Cashfree (optional — connected when credentials are present; the
    # API never fails to start without them). Payments API version
    # 2025-01-01; base URL defaults to sandbox so a missing/unset value
    # can never accidentally point at production. Named CASHFREE_API_URL
    # (not *_BASE_URL) to match the naming convention SHIPROCKET_API_URL
    # already established above, and the exact env var name provisioned
    # in Render. ---
    CASHFREE_CLIENT_ID: str | None = None
    CASHFREE_CLIENT_SECRET: str | None = None
    CASHFREE_API_VERSION: str = "2025-01-01"
    CASHFREE_API_URL: str = "https://sandbox.cashfree.com/pg"
    # Optional override for webhook signature verification. Cashfree's
    # documented webhook signing key IS the Payment Gateway client secret
    # (CASHFREE_CLIENT_SECRET) — no separate key is issued for most
    # accounts — so this is only needed if a specific Cashfree account
    # is configured with a distinct webhook secret; see
    # app.integrations.cashfree.webhooks.
    CASHFREE_WEBHOOK_SECRET: str | None = None
    # order_meta.return_url sent to Cashfree on order creation — a
    # {order_id} placeholder is substituted with the OMS order id. Falls
    # back to a same-origin-safe default (no redirect) when unset, since
    # a wrong/unset return_url must never break checkout creation.
    CASHFREE_RETURN_URL: str | None = None
    # Scheduled settlement/transaction synchronisation (Module 7). It only
    # ever runs when the credentials above are present; with none it is a
    # no-op and the UI shows "Not Configured". Cashfree rate-limits Get
    # Settlements (30/min in production), so the default is hourly.
    CASHFREE_SYNC_ENABLED: bool = True
    CASHFREE_SYNC_INTERVAL_MINUTES: int = 60
    CASHFREE_SYNC_INITIAL_DAYS: int = 30
    # Each sync re-reads this many days before the last successful sync so
    # a settlement that changed status since is refreshed (idempotent).
    CASHFREE_SYNC_LOOKBACK_DAYS: int = 7

    # --- Address Validation ---
    # Primary/real provider: Google's Address Validation API
    # (https://developers.google.com/maps/documentation/address-validation).
    # Setting GOOGLE_ADDRESS_VALIDATION_API_KEY makes this the active
    # provider — see app.integrations.address_validation.config.
    # get_address_validation_provider() for the full priority order.
    # GOOGLE_ADDRESS_VALIDATION_API_URL defaults to Google's real,
    # documented endpoint; only override it for testing against a stub.
    GOOGLE_ADDRESS_VALIDATION_API_KEY: str | None = None
    GOOGLE_ADDRESS_VALIDATION_API_URL: str = (
        "https://addressvalidation.googleapis.com/v1:validateAddress"
    )
    # Secondary provider slot: a generic, configurable HTTP provider
    # (POSTs each address, expects a JSON {status, score, reason} back —
    # no specific vendor hardcoded) for a non-Google vendor account.
    # Never used once GOOGLE_ADDRESS_VALIDATION_API_KEY is set.
    ADDRESS_VALIDATION_API_URL: str | None = None
    ADDRESS_VALIDATION_API_KEY: str | None = None
    # Deterministic, no-credentials fallback (app.integrations.
    # address_validation.heuristic_provider) — runs only when neither
    # provider above is configured, so the feature still works with zero
    # setup (e.g. local development).
    # How long a stored validation result stays trusted before it's
    # treated as stale and re-validated on next access, independent of
    # whether the address itself changed (addresses can become stale for
    # reasons outside this OMS, e.g. a postal boundary change) — see
    # `AddressValidationService.is_stale`.
    ADDRESS_VALIDATION_STALE_DAYS: int = 90

    # --- WhatsApp Cloud API (optional, read-only until configured; the
    # API never fails to start without them). Verified against Meta's
    # official Cloud API docs (developers.facebook.com/docs/whatsapp/
    # cloud-api) -- base host is always graph.facebook.com, version is
    # a path segment Meta deprecates over time so it's configurable
    # rather than hardcoded. `WHATSAPP_API_URL` above is an older,
    # unused stub -- left as-is, not read by the new client below.
    WHATSAPP_ACCESS_TOKEN: str | None = None
    WHATSAPP_PHONE_NUMBER_ID: str | None = None
    WHATSAPP_BUSINESS_ACCOUNT_ID: str | None = None
    WHATSAPP_API_VERSION: str = "v21.0"
    # Arbitrary string this app picks and Meta echoes back on webhook
    # subscription (`hub.verify_token`) -- standard Meta Graph API
    # webhook-verification handshake, not specific to WhatsApp.
    WHATSAPP_WEBHOOK_VERIFY_TOKEN: str | None = None
    WHATSAPP_API_URL: str | None = None

    # --- Meta (optional, V3) ---
    META_APP_ID: str | None = None
    # Used here to verify the `X-Hub-Signature-256` header Meta signs
    # every webhook delivery with (HMAC-SHA256 over the raw body) -- see
    # `app.integrations.whatsapp.webhook_security`.
    META_APP_SECRET: str | None = None
    META_ACCESS_TOKEN: str | None = None

    # --- Sales CRM -> OMS internal WhatsApp webhook forwarding ---
    # Dedicated shared secret for POST /api/v1/internal/whatsapp/forwarded-event
    # only -- never META_APP_SECRET/WHATSAPP_ACCESS_TOKEN/any AiSensy
    # credential. Same randomly-generated value must be set in Sales
    # CRM's own backend .env (SALES_CRM_FORWARD_SECRET there too).
    SALES_CRM_FORWARD_SECRET: str | None = None

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def _split_cors_origins(cls, v: str | list[str]) -> list[str]:
        if isinstance(v, str):
            return [origin.strip() for origin in v.split(",") if origin.strip()]
        return v

    @property
    def celery_broker_url(self) -> str:
        return self.CELERY_BROKER_URL or self.REDIS_URL

    @property
    def celery_result_backend(self) -> str:
        return self.CELERY_RESULT_BACKEND or self.REDIS_URL

    @property
    def is_production(self) -> bool:
        return self.ENVIRONMENT == "production"


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
