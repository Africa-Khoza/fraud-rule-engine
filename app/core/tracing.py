import logging
from collections.abc import MutableMapping
from typing import Any

from fastapi.telemetry import TelemetryConfig
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor, SpanExporter
from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased
from opentelemetry.trace import SpanKind, Status, StatusCode
from sqlalchemy import Engine, event
from sqlalchemy.engine import ExceptionContext

from app import __version__
from app.core.config import Settings

logger = logging.getLogger(__name__)

_DB_SPANS_KEY = "otel_spans"

_UNTRACED_PATHS = frozenset({"/health/live", "/health/ready", "/metrics"})

_provider: TracerProvider | None = None


def current_trace_id() -> str | None:
    context = trace.get_current_span().get_span_context()
    return format(context.trace_id, "032x") if context.is_valid else None


def _exclude(scope: MutableMapping[str, Any]) -> bool:
    return scope.get("path") in _UNTRACED_PATHS


def configure_tracing(
    settings: Settings, span_exporter: SpanExporter | None = None
) -> TelemetryConfig:
    """Install a span exporter (OTLP/HTTP by default) and return FastAPI's telemetry config.

    When tracing is disabled the OpenTelemetry API stays a no-op and FastAPI adds no spans.
    """
    global _provider
    if not settings.otel_enabled:
        return {"tracing": False, "metrics": False, "logs": False}

    if _provider is None:
        _provider = TracerProvider(
            resource=Resource.create(
                {
                    "service.name": settings.app_name,
                    "service.version": __version__,
                    "deployment.environment": settings.environment,
                }
            ),
            sampler=ParentBased(TraceIdRatioBased(settings.otel_sample_ratio)),
        )
        if span_exporter is None:
            endpoint = settings.otel_exporter_otlp_endpoint.rstrip("/") + "/v1/traces"
            _provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
            logger.info("tracing enabled", extra={"otlp_endpoint": endpoint})
        else:
            _provider.add_span_processor(SimpleSpanProcessor(span_exporter))
        trace.set_tracer_provider(_provider)

    # Prometheus covers metrics; the JSON logs already carry trace ids.
    return {
        "tracer_provider": _provider,
        "tracing": True,
        "metrics": False,
        "logs": False,
        "operation_spans": True,
        "exclude": _exclude,
    }


def instrument_database(engine: Engine) -> None:
    """Emit a client span per SQL statement (statement text only, never bound parameters)."""
    if _provider is None:
        return
    tracer = _provider.get_tracer("app.db")
    system = engine.dialect.name

    @event.listens_for(engine, "before_cursor_execute")
    def _start(conn: Any, cursor: Any, statement: str, *_: Any) -> None:
        operation = statement.lstrip().split(" ", 1)[0].upper()
        span = tracer.start_span(
            f"{operation} {system}",
            kind=SpanKind.CLIENT,
            attributes={
                "db.system.name": system,
                "db.operation.name": operation,
                "db.query.text": statement[:2048],
            },
        )
        conn.info.setdefault(_DB_SPANS_KEY, []).append(span)

    @event.listens_for(engine, "after_cursor_execute")
    def _end(conn: Any, *_: Any) -> None:
        spans = conn.info.get(_DB_SPANS_KEY)
        if spans:
            spans.pop().end()

    @event.listens_for(engine, "handle_error")
    def _error(context: ExceptionContext) -> None:
        connection = context.connection
        spans = connection.info.get(_DB_SPANS_KEY) if connection is not None else None
        if spans:
            span = spans.pop()
            span.record_exception(context.original_exception)
            span.set_status(Status(StatusCode.ERROR, type(context.original_exception).__name__))
            span.end()


def shutdown_tracing() -> None:
    if _provider is not None:
        _provider.shutdown()
