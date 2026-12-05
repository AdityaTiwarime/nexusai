"""FastAPI application factory."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from redis.asyncio import Redis

import app.db.models  # noqa: F401  (registers all ORM models before first use)
from app import __version__
from app.api import health, metrics
from app.core import observability as obs
from app.core.config import Settings, get_settings
from app.core.logging import configure_logging
from app.core.mailer import build_mailer
from app.core.middleware import RequestContextMiddleware
from app.core.rate_limit import build_rate_limiter
from app.db.session import Database
from app.llm.embeddings import build_embedder
from app.modules.agents.planner import build_planner
from app.modules.agents.router import router as agents_router
from app.modules.audit.router import router as audit_router
from app.modules.auth.router import router as auth_router
from app.modules.documents.router import router as documents_router
from app.modules.documents.storage import LocalStorage
from app.modules.events.router import router as events_router
from app.modules.incidents.analysis import build_analyzer
from app.modules.incidents.router import router as incidents_router
from app.modules.integrations.router import router as integrations_router
from app.modules.integrations.runtime import IntegrationRuntime
from app.modules.observability.router import router as observability_router
from app.modules.organizations.router import router as organizations_router
from app.modules.rag.answer import build_answerer
from app.modules.rag.router import router as rag_router
from app.modules.users.router import router as users_router

logger = logging.getLogger("nexusai")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level, settings.log_json)
    obs.set_prices(settings.llm_prices_usd_per_million)
    obs.configure_tracing(
        service_name=settings.otel_service_name,
        endpoint=settings.otel_exporter_otlp_endpoint,
        sample_ratio=settings.otel_sample_ratio,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.settings = settings
        app.state.mailer = build_mailer(settings)
        # Tests set this to reach the mock identity provider in-process.
        app.state.sso_transport = None
        app.state.db = Database(settings)
        obs.instrument_engine(app.state.db.engine)
        app.state.storage = LocalStorage(settings.storage_dir)
        app.state.rate_limiter = build_rate_limiter(settings.redis_url, settings.rate_limit_enabled)
        app.state.embedder = build_embedder(settings)  # embeds search queries
        app.state.answerer = build_answerer(settings)
        app.state.planner = build_planner(settings)
        app.state.incident_analyzer = build_analyzer(settings)
        app.state.integrations = IntegrationRuntime(settings, app.state.db.session_factory)
        # Read-only use by the Events API (pipeline status); connects lazily.
        app.state.event_redis = Redis.from_url(
            settings.redis_url, decode_responses=True, socket_timeout=2, socket_connect_timeout=2
        )
        logger.info("startup", extra={"environment": settings.environment, "version": __version__})
        try:
            yield
        finally:
            await app.state.rate_limiter.aclose()
            await app.state.event_redis.aclose()
            for client in (
                app.state.embedder,
                app.state.answerer,
                app.state.planner,
                app.state.incident_analyzer,
            ):
                if hasattr(client, "aclose"):
                    await client.aclose()
            await app.state.db.dispose()
            logger.info("shutdown")

    app = FastAPI(
        title=settings.app_name,
        version=__version__,
        lifespan=lifespan,
        # Interactive docs are handy locally but should not be public in production.
        docs_url=None if settings.is_production else "/docs",
        redoc_url=None,
        openapi_url=None if settings.is_production else "/openapi.json",
        # Tracing is done by RequestContextMiddleware (one server span per request, with the
        # request ID and route template); FastAPI's built-in spans would duplicate it.
        telemetry={"tracing": False, "metrics": False, "logs": False},
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=["Authorization", "Content-Type", "X-Request-ID", "traceparent"],
        expose_headers=["X-Request-ID", "X-Trace-ID"],
    )
    # Added last so it wraps everything (including CORS) and every response gets an ID.
    app.add_middleware(RequestContextMiddleware)

    # Unhandled exceptions are turned into a 500 JSON response (with the request ID)
    # by RequestContextMiddleware, so no generic exception handler is registered here.
    routers = (
        health.router,
        auth_router,
        users_router,
        organizations_router,
        audit_router,
        documents_router,
        rag_router,
        agents_router,
        integrations_router,
        events_router,
        observability_router,
        incidents_router,
    )
    for router in routers:
        app.include_router(router, prefix=settings.api_prefix)
    app.include_router(metrics.router)
    return app
