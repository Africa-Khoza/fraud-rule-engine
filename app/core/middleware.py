import logging
import re
import time
import uuid

from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode
from starlette.datastructures import MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.logging import request_id_ctx
from app.core.metrics import HTTP_REQUEST_DURATION, HTTP_REQUESTS, HTTP_REQUESTS_IN_PROGRESS
from app.core.tracing import current_trace_id

logger = logging.getLogger("app.request")

REQUEST_ID_HEADER = "x-request-id"
TRACE_ID_HEADER = "x-trace-id"
_VALID_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_UNINSTRUMENTED_PATHS = frozenset({"/metrics", "/health/live", "/health/ready"})
# The method is client-controlled (any token is accepted), so it is bounded before use as a label.
_KNOWN_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})


class RequestObservabilityMiddleware:
    """Per-request request id, structured access log and Prometheus metrics.

    Unhandled exceptions are converted into a JSON 500 that carries the request and trace ids,
    so a failing call reported by a client can be found in the logs and in the trace backend.
    """

    def __init__(self, app: ASGIApp, *, access_log_enabled: bool = True) -> None:
        self.app = app
        self.access_log_enabled = access_log_enabled

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        inbound = dict(scope["headers"]).get(REQUEST_ID_HEADER.encode(), b"").decode("latin-1")
        request_id = inbound if _VALID_REQUEST_ID.match(inbound) else uuid.uuid4().hex
        token = request_id_ctx.set(request_id)
        instrumented = scope["path"] not in _UNINSTRUMENTED_PATHS
        status_code = 500
        response_started = False
        started = time.perf_counter()

        async def send_with_ids(message: Message) -> None:
            nonlocal status_code, response_started
            if message["type"] == "http.response.start":
                response_started = True
                status_code = message["status"]
                response_headers = MutableHeaders(scope=message)
                response_headers.append(REQUEST_ID_HEADER, request_id)
                trace_id = current_trace_id()
                if trace_id:
                    response_headers.append(TRACE_ID_HEADER, trace_id)
            await send(message)

        if instrumented:
            HTTP_REQUESTS_IN_PROGRESS.inc()
        try:
            await self.app(scope, receive, send_with_ids)
        except Exception as exc:
            span = trace.get_current_span()
            span.record_exception(exc)
            span.set_status(Status(StatusCode.ERROR, type(exc).__name__))
            logger.exception(
                "unhandled error", extra={"method": scope["method"], "path": scope["path"]}
            )
            if not response_started:
                response = JSONResponse(error_body("Internal server error"), status_code=500)
                await response(scope, receive, send_with_ids)
        finally:
            duration = time.perf_counter() - started
            route = _route_template(scope)
            if instrumented:
                method = scope["method"] if scope["method"] in _KNOWN_METHODS else "OTHER"
                HTTP_REQUESTS_IN_PROGRESS.dec()
                HTTP_REQUESTS.labels(method, route, str(status_code)).inc()
                HTTP_REQUEST_DURATION.labels(method, route).observe(duration)
            self._log(scope, route, status_code, duration)
            request_id_ctx.reset(token)

    def _log(self, scope: Scope, route: str, status_code: int, duration: float) -> None:
        if status_code >= 500:
            level = logging.ERROR
        elif status_code >= 400:
            level = logging.WARNING
        elif self.access_log_enabled:
            level = logging.INFO
        else:
            return
        logger.log(
            level,
            "request completed",
            extra={
                "method": scope["method"],
                "path": scope["path"],
                "route": route,
                "status_code": status_code,
                "duration_ms": round(duration * 1000, 2),
            },
        )


def error_body(detail: str) -> dict[str, str | None]:
    """Server-error payload carrying the ids that locate the call in the logs and traces."""
    body = {"detail": detail, "request_id": request_id_ctx.get()}
    trace_id = current_trace_id()
    if trace_id:
        body["trace_id"] = trace_id
    return body


def _route_template(scope: Scope) -> str:
    """Use the matched route template (not the raw path) to keep metric cardinality bounded.

    FastAPI records the full template (including router prefixes) on the effective route
    context; `scope["route"]` only has the path relative to its router.
    """
    effective = scope.get("fastapi", {}).get("effective_route_context")
    path = getattr(effective, "path_format", None) or getattr(scope.get("route"), "path", None)
    return path if isinstance(path, str) else "unmatched"
