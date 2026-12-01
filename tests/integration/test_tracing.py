"""End-to-end tracing: one trace per request, linked to logs and error responses."""

import io
import json
import logging
from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from sqlalchemy import Engine

from app.api.deps import get_transaction_service
from app.core.config import Settings
from app.core.logging import JsonFormatter
from app.db.base import Base
from app.main import create_app
from tests.conftest import TEST_DATABASE_URL, is_postgres
from tests.factories import make_payload

pytestmark = pytest.mark.skipif(
    is_postgres(), reason="uses its own in-memory database; tracing is backend-independent"
)

EXPORTER = InMemorySpanExporter()


@pytest.fixture(scope="module")
def traced_app() -> Iterator[FastAPI]:
    settings = Settings(
        _env_file=None, database_url=TEST_DATABASE_URL, log_level="INFO", otel_enabled=True
    )
    app = create_app(settings, span_exporter=EXPORTER)
    engine: Engine = app.state.db_engine
    Base.metadata.create_all(engine)
    yield app
    Base.metadata.drop_all(engine)
    engine.dispose()


@pytest.fixture
def traced_client(traced_app: FastAPI) -> Iterator[TestClient]:
    EXPORTER.clear()
    yield TestClient(traced_app)
    traced_app.dependency_overrides.clear()


def test_request_produces_linked_trace(traced_client: TestClient) -> None:
    buffer = io.StringIO()
    handler = logging.StreamHandler(buffer)
    handler.setFormatter(JsonFormatter())
    logging.getLogger().addHandler(handler)
    try:
        response = traced_client.post("/api/v1/transactions", json=make_payload(amount="20000"))
    finally:
        logging.getLogger().removeHandler(handler)

    assert response.status_code == 201
    trace_id = response.headers["x-trace-id"]
    spans = [
        s for s in EXPORTER.get_finished_spans() if format(s.context.trace_id, "032x") == trace_id
    ]
    names = {span.name for span in spans}
    assert "POST /api/v1/transactions" in names
    assert {"transaction.process", "fraud_rules.evaluate"} <= names
    db_spans = [s for s in spans if s.attributes.get("db.system.name")]
    assert {s.attributes["db.operation.name"] for s in db_spans} >= {"SELECT", "INSERT"}
    process_span = next(s for s in spans if s.name == "transaction.process")
    assert all(s.parent is not None for s in db_spans)
    assert process_span.parent is not None

    rules_span = next(s for s in spans if s.name == "fraud_rules.evaluate")
    assert rules_span.attributes["fraud.rules_triggered"] == ("high_amount",)

    log_lines = [json.loads(line) for line in buffer.getvalue().splitlines()]
    request_log = next(line for line in log_lines if line["message"] == "request completed")
    assert request_log["trace_id"] == trace_id
    assert request_log["request_id"] == response.headers["x-request-id"]


def test_failed_request_is_marked_as_error_in_trace(
    traced_app: FastAPI, traced_client: TestClient
) -> None:
    class Exploding:
        def process(self, *_: object) -> None:
            raise RuntimeError("kaboom")

    traced_app.dependency_overrides[get_transaction_service] = Exploding

    response = traced_client.post("/api/v1/transactions", json=make_payload())

    assert response.status_code == 500
    trace_id = response.json()["trace_id"]
    assert response.headers["x-trace-id"] == trace_id
    server_span = next(
        s
        for s in EXPORTER.get_finished_spans()
        if format(s.context.trace_id, "032x") == trace_id and s.name == "POST /api/v1/transactions"
    )
    assert server_span.status.status_code is StatusCode.ERROR
    trace_events = [
        e
        for s in EXPORTER.get_finished_spans()
        if format(s.context.trace_id, "032x") == trace_id
        for e in s.events
    ]
    assert any(e.attributes.get("exception.message") == "kaboom" for e in trace_events)
