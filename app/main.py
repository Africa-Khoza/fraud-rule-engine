import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from anyio import to_thread
from fastapi import FastAPI
from opentelemetry.sdk.trace.export import SpanExporter
from sqlalchemy.exc import SQLAlchemyError

from app import __version__
from app.api import health, v1
from app.api.errors import register_exception_handlers
from app.core.config import Settings, get_settings
from app.core.logging import configure_logging
from app.core.middleware import RequestObservabilityMiddleware
from app.core.tracing import configure_tracing, instrument_database, shutdown_tracing
from app.db.session import build_engine, build_session_factory
from app.rules import build_rule_engine

logger = logging.getLogger(__name__)


def create_app(
    settings: Settings | None = None, span_exporter: SpanExporter | None = None
) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level)
    telemetry = configure_tracing(settings, span_exporter)

    db_engine = build_engine(settings)
    instrument_database(db_engine)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        # Sync endpoints run in this pool; sizing it to the DB pool means excess requests
        # queue here (bounded upstream by the server's concurrency limit) rather than
        # failing with pool timeouts.
        to_thread.current_default_thread_limiter().total_tokens = settings.effective_threadpool_size
        logger.info(
            "application started",
            extra={
                "environment": settings.environment,
                "version": __version__,
                "threadpool_size": settings.effective_threadpool_size,
                "db_pool_size": settings.db_pool_size,
                "db_max_overflow": settings.db_max_overflow,
            },
        )
        yield
        logger.info("application shutting down")
        db_engine.dispose()
        shutdown_tracing()

    app = FastAPI(
        title="Fraud Rule Engine",
        version=__version__,
        description=(
            "Evaluates categorized transaction events against a configurable set of fraud "
            "rules, stores the outcome and exposes it for retrieval."
        ),
        lifespan=lifespan,
        max_body_size=settings.max_request_body_bytes,
        telemetry=telemetry,
    )
    app.state.settings = settings
    app.state.db_engine = db_engine
    app.state.session_factory = build_session_factory(db_engine)
    app.state.rule_engine = build_rule_engine(settings, propagate=(SQLAlchemyError,))

    app.add_middleware(
        RequestObservabilityMiddleware, access_log_enabled=settings.access_log_enabled
    )
    register_exception_handlers(app)
    app.include_router(health.router)
    app.include_router(v1.router)
    return app


app = create_app()
