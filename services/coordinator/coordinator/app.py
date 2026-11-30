from __future__ import annotations

from contextlib import asynccontextmanager
from typing import AsyncIterator

import sentry_sdk
import structlog
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from coordinator.config import get_settings
from coordinator.db.database import close_db, init_db
from coordinator.routers import health, mesh

_BASE_CORS_ORIGINS: list[str] = ["app://.", "file://"]
_DEV_CORS_ORIGINS: list[str] = ["http://localhost:5173", "http://127.0.0.1:5173"]


def resolve_cors_origins(settings) -> list[str]:
    """Effective CORS allowlist for the current environment."""
    origins = list(_BASE_CORS_ORIGINS)
    if settings.env == "development":
        origins += _DEV_CORS_ORIGINS
    origins += [o.strip() for o in settings.cors_origins.split(",") if o.strip()]
    seen: set[str] = set()
    out: list[str] = []
    for o in origins:
        if o not in seen:
            seen.add(o)
            out.append(o)
    return out


logger = structlog.get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()

    if settings.sentry_dsn:
        sentry_sdk.init(
            dsn=settings.sentry_dsn,
            traces_sample_rate=0.1,
            environment=settings.env,
        )
        logger.info("sentry_initialized", dsn_prefix=settings.sentry_dsn[:20])

    from coordinator.services.preflight import enforce_preflight

    enforce_preflight(settings)

    await init_db()
    logger.info("database_pool_initialized")

    yield

    await close_db()
    logger.info("database_pool_closed")


def create_app() -> FastAPI:
    settings = get_settings()

    app = FastAPI(
        title="Potluck Coordinator",
        version="0.1.0",
        description="WireGuard mesh control plane for Potluck households. Never sees prompt content.",
        lifespan=lifespan,
        docs_url="/docs" if settings.env == "development" else None,
        redoc_url="/redoc" if settings.env == "development" else None,
        openapi_url="/openapi.json" if settings.env == "development" else None,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=resolve_cors_origins(settings),
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.include_router(health.router)
    app.include_router(mesh.router)

    return app
