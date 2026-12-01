"""Failure-path behaviour: what clients see, and what operators can trace, when things break."""

from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY
from psycopg import errors as pg_errors
from sqlalchemy import exc as sa_exc
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.api.deps import get_transaction_service
from tests.factories import FakeHistory, make_event, make_payload

URL = "/api/v1/transactions"


class _FailingService:
    def __init__(self, error: Exception) -> None:
        self.error = error

    def process(self, *_: object) -> None:
        raise self.error


@pytest.fixture
def fail_with(app: FastAPI, client: TestClient) -> Iterator[object]:
    def install(error: Exception) -> None:
        app.dependency_overrides[get_transaction_service] = lambda: _FailingService(error)

    yield install
    app.dependency_overrides.clear()


def _counter(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (sa_exc.OperationalError("SELECT 1", {}, Exception("connection refused")), "unavailable"),
        (sa_exc.TimeoutError("QueuePool limit reached"), "pool_timeout"),
        (
            sa_exc.OperationalError("SELECT 1", {}, pg_errors.QueryCanceled("statement timeout")),
            "statement_timeout",
        ),
    ],
)
def test_database_failures_are_retryable_503s(
    client: TestClient, fail_with: object, error: Exception, kind: str
) -> None:
    fail_with(error)  # type: ignore[operator]
    before = _counter("db_errors_total", kind=kind)

    response = client.post(URL, json=make_payload(), headers={"X-Request-ID": "req-503"})

    assert response.status_code == 503
    assert response.headers["retry-after"] == "1"
    assert response.json()["request_id"] == "req-503"
    assert response.headers["x-request-id"] == "req-503"
    assert _counter("db_errors_total", kind=kind) == before + 1


def test_unexpected_errors_return_traceable_500(
    client: TestClient, fail_with: object, caplog: pytest.LogCaptureFixture
) -> None:
    fail_with(RuntimeError("boom"))  # type: ignore[operator]

    response = client.post(URL, json=make_payload(), headers={"X-Request-ID": "req-500"})

    assert response.status_code == 500
    assert response.json() == {"detail": "Internal server error", "request_id": "req-500"}
    assert "boom" not in response.text
    assert any(
        r.message == "unhandled error" and r.exc_info and r.exc_info[0] is RuntimeError
        for r in caplog.records
    )


class _UnavailableHistory(FakeHistory):
    def count_transactions(self, *_: object, **__: object) -> int:
        raise sa_exc.OperationalError("SELECT 1", {}, Exception("connection lost"))


def test_app_rule_engine_propagates_database_errors(app: FastAPI) -> None:
    # Swallowed as a "failed rule", the event would be stored with an incomplete evaluation.
    with pytest.raises(sa_exc.OperationalError):
        app.state.rule_engine.evaluate(make_event(), _UnavailableHistory())


def test_database_errors_do_not_leak_bound_parameters(db_session: Session) -> None:
    # The exception text is logged and recorded on spans; parameters would carry customer data.
    with pytest.raises(sa_exc.DBAPIError) as excinfo:
        db_session.execute(
            text("SELECT * FROM no_such_table WHERE account_id = :account_id"),
            {"account_id": "acc_secret_42"},
        )

    assert "acc_secret_42" not in str(excinfo.value)
    db_session.rollback()


def test_unknown_http_methods_do_not_create_metric_series(client: TestClient) -> None:
    client.request("BREW", URL)

    body = client.get("/metrics").text

    assert 'method="BREW"' not in body
    assert 'method="OTHER"' in body


def test_oversized_body_is_rejected(client: TestClient) -> None:
    response = client.post(
        URL,
        content=b"{" + b" " * 2_000_000 + b"}",
        headers={"content-type": "application/json"},
    )

    assert response.status_code == 413


def test_metrics_endpoint_exposes_http_and_domain_metrics(client: TestClient) -> None:
    client.post(URL, json=make_payload(amount="20000"))
    client.get(f"{URL}/does-not-exist")

    body = client.get("/metrics").text

    assert 'http_requests_total{method="POST",route="/api/v1/transactions",status="201"}' in body
    assert 'route="/api/v1/transactions/{transaction_id}",status="404"' in body
    assert 'fraud_rule_triggered_total{rule="high_amount"}' in body
    assert "fraud_transactions_processed_total" in body
    assert "fraud_rule_duration_seconds_bucket" in body
    assert 'route="/metrics"' not in body
