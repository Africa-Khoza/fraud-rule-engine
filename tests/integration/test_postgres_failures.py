"""Real PostgreSQL failure modes: lock waits and statement timeouts inside ingestion."""

import time
from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY
from sqlalchemy import Engine, func, select, text
from sqlalchemy.exc import SQLAlchemyError

from app.api.deps import get_rule_engine
from app.core.config import Settings
from app.models import Transaction
from app.repositories import TransactionRepository
from app.rules import FraudRule, RuleEngine, RuleResult, Severity
from app.rules.base import TransactionEvent, TransactionHistory
from tests.conftest import is_postgres
from tests.factories import make_payload

pytestmark = pytest.mark.skipif(not is_postgres(), reason="requires PostgreSQL")

URL = "/api/v1/transactions"


def _db_errors(kind: str) -> float:
    return REGISTRY.get_sample_value("db_errors_total", {"kind": kind}) or 0.0


def _stored(engine: Engine) -> int:
    with engine.connect() as connection:
        return connection.scalar(select(func.count()).select_from(Transaction)) or 0


def test_hot_account_lock_wait_fails_fast_as_retryable_503(
    client: TestClient, clean_db: Engine, settings: Settings
) -> None:
    before = _db_errors("lock_timeout")
    with clean_db.connect() as holder:
        holder.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:account_id, 0))"),
            {"account_id": "acc_hot"},
        )

        started = time.perf_counter()
        response = client.post(URL, json=make_payload(account_id="acc_hot"))
        elapsed = time.perf_counter() - started

        holder.rollback()

    assert response.status_code == 503
    assert response.headers["retry-after"] == "1"
    assert _db_errors("lock_timeout") == before + 1
    # Bounded by the lock timeout, well before the statement timeout.
    assert elapsed < settings.db_statement_timeout_ms / 1000
    assert _stored(clean_db) == 0

    assert client.post(URL, json=make_payload(account_id="acc_hot")).status_code == 201


class _SlowHistoryRule(FraudRule):
    name = "slow_history"
    description = "history query exceeds the statement timeout"
    severity = Severity.LOW
    score = 10

    def evaluate(self, event: TransactionEvent, history: TransactionHistory) -> RuleResult | None:
        assert isinstance(history, TransactionRepository)
        session = history._session
        session.execute(text("SET LOCAL statement_timeout = 50"))
        session.execute(text("SELECT pg_sleep(1)"))
        return None


@pytest.fixture
def slow_rule_engine(app: FastAPI) -> Iterator[None]:
    engine = RuleEngine(
        [_SlowHistoryRule()],
        medium_threshold=30,
        high_threshold=60,
        propagate=(SQLAlchemyError,),
    )
    app.dependency_overrides[get_rule_engine] = lambda: engine
    yield
    app.dependency_overrides.clear()


@pytest.mark.usefixtures("slow_rule_engine")
def test_history_query_timeout_is_a_503_and_stores_nothing(
    client: TestClient, clean_db: Engine
) -> None:
    before = _db_errors("statement_timeout")
    rule_errors_before = (
        REGISTRY.get_sample_value("fraud_rule_errors_total", {"rule": "slow_history"}) or 0.0
    )

    response = client.post(URL, json=make_payload())

    assert response.status_code == 503
    assert _db_errors("statement_timeout") == before + 1
    # Not misreported as a faulty rule (which would page as FraudRuleFailing).
    rule_errors_after = (
        REGISTRY.get_sample_value("fraud_rule_errors_total", {"rule": "slow_history"}) or 0.0
    )
    assert rule_errors_after == rule_errors_before
    assert _stored(clean_db) == 0
