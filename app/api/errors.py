import logging

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse
from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode
from psycopg import errors as pg_errors
from sqlalchemy import exc as sa_exc

from app.core.exceptions import ConflictError
from app.core.logging import request_id_ctx
from app.core.metrics import DB_ERRORS
from app.core.tracing import current_trace_id

logger = logging.getLogger(__name__)

RETRY_AFTER_SECONDS = "1"


def classify_db_error(exc: Exception) -> str:
    if isinstance(exc, sa_exc.TimeoutError):
        return "pool_timeout"
    orig = getattr(exc, "orig", None)
    if isinstance(orig, pg_errors.QueryCanceled):
        return "statement_timeout"
    if isinstance(orig, pg_errors.LockNotAvailable):
        return "lock_timeout"
    if isinstance(orig, pg_errors.SerializationFailure | pg_errors.DeadlockDetected):
        return "contention"
    return "unavailable"


def register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(ConflictError)
    async def handle_conflict(request: Request, exc: ConflictError) -> JSONResponse:
        return JSONResponse(status_code=status.HTTP_409_CONFLICT, content={"detail": str(exc)})

    async def handle_db_unavailable(request: Request, exc: Exception) -> JSONResponse:
        """Transient database failures are reported as retryable 503s, not opaque 500s.

        Ingestion is idempotent, so clients can safely retry with the same transaction_id.
        """
        kind = classify_db_error(exc)
        DB_ERRORS.labels(kind).inc()
        span = trace.get_current_span()
        span.record_exception(exc)
        span.set_status(Status(StatusCode.ERROR, f"db_{kind}"))
        logger.error(
            "database unavailable",
            exc_info=exc,
            extra={"db_error_kind": kind, "path": request.url.path},
        )
        content = {
            "detail": "Service temporarily unavailable, retry later",
            "request_id": request_id_ctx.get(),
        }
        trace_id = current_trace_id()
        if trace_id:
            content["trace_id"] = trace_id
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content=content,
            headers={"Retry-After": RETRY_AFTER_SECONDS},
        )

    for exc_type in (sa_exc.OperationalError, sa_exc.InterfaceError, sa_exc.TimeoutError):
        app.add_exception_handler(exc_type, handle_db_unavailable)
