"""FastAPI application factory and entrypoint.

Run locally with:
    uvicorn app.main:app --reload
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded

from app.api.health import router as health_router
from app.api.v1.router import api_router
from app.core.config import settings
from app.core.logging import configure_logging, get_logger
from app.core.rate_limit import limiter
from app.db.session import AsyncSessionLocal
from app.integrations.bootstrap import register_all_adapters
from app.middleware.error_handler import UnhandledExceptionMiddleware, register_exception_handlers
from app.middleware.request_logging import RequestContextMiddleware, SecurityHeadersMiddleware
from app.services.ims_activation_service import HEARTBEAT_SECONDS
from app.services.ims_shipment_stock_service import courier_controls, publish_own_state

configure_logging()
logger = get_logger(__name__)


async def _report_stock_settings() -> None:
    """The API's own report of its warehouse 402 stock settings, on start and
    regularly. If it cannot be saved, courier stock simply does not move."""
    while True:
        try:
            async with AsyncSessionLocal() as session:
                await publish_own_state(session)
        except Exception:  # noqa: BLE001 - never stop the API for this
            logger.exception("ims_activation_report_failed")
        await asyncio.sleep(HEARTBEAT_SECONDS)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("app_startup", environment=settings.ENVIRONMENT)
    register_all_adapters()
    logger.info("courier_controls", **courier_controls())
    heartbeat = asyncio.create_task(_report_stock_settings())
    yield
    heartbeat.cancel()
    logger.info("app_shutdown")


def create_app() -> FastAPI:
    app = FastAPI(
        title=settings.APP_NAME,
        version="0.1.0",
        description="Operations Intelligence Platform for AyushWellness — API",
        docs_url="/docs" if not settings.is_production else None,
        redoc_url="/redoc" if not settings.is_production else None,
        openapi_url="/openapi.json" if not settings.is_production else None,
        lifespan=lifespan,
    )

    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)  # type: ignore[arg-type]

    # UnhandledExceptionMiddleware must be added *before* CORSMiddleware
    # (Starlette builds the stack so the middleware added last wraps
    # everything added before it) so CORSMiddleware ends up wrapping it
    # and can add CORS headers to the JSON error response it returns —
    # see UnhandledExceptionMiddleware's docstring for the full "why".
    app.add_middleware(UnhandledExceptionMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.CORS_ORIGINS,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(RequestContextMiddleware)

    register_exception_handlers(app)

    app.include_router(health_router)
    app.include_router(api_router, prefix=settings.API_V1_PREFIX)

    return app


app = create_app()
