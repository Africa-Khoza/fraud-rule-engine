"""Concurrent ingestion against PostgreSQL: the per-account lock and idempotency under races."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import FastAPI
from sqlalchemy import Engine, func, select

from app.models import Transaction
from app.schemas import TransactionCreate
from app.services import TransactionService
from tests.conftest import is_postgres
from tests.factories import make_payload

pytestmark = pytest.mark.skipif(not is_postgres(), reason="requires PostgreSQL advisory locks")


def _process(app: FastAPI, payload: dict[str, object]) -> tuple[str, int, bool]:
    session = app.state.session_factory()
    try:
        service = TransactionService(session, app.state.rule_engine)
        transaction, created = service.process(TransactionCreate.model_validate(payload))
        return transaction.transaction_id, len(transaction.flags), created
    finally:
        session.close()


def test_concurrent_burst_on_one_account_is_counted_exactly(app: FastAPI, clean_db: Engine) -> None:
    # Same timestamp for all events, so every later event must see every earlier one.
    payloads = [make_payload(account_id="acc_hot") for _ in range(12)]

    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(lambda p: _process(app, p), payloads))

    flagged_by_velocity = sum(1 for _, flags, _ in results if flags)
    # Velocity limit is 5: events 6..12 must be flagged regardless of interleaving.
    assert flagged_by_velocity == 7


def test_concurrent_duplicates_create_exactly_one_row(app: FastAPI, clean_db: Engine) -> None:
    payload = make_payload()

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: _process(app, payload), range(8)))

    assert sum(1 for *_, created in results if created) == 1
    with clean_db.connect() as connection:
        count = connection.scalar(select(func.count()).select_from(Transaction))
    assert count == 1
