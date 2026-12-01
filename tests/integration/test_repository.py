from decimal import Decimal

from sqlalchemy.orm import Session

from app.models import Transaction
from app.repositories import TransactionRepository
from tests.factories import BASE_TIME, minutes


def _store(session: Session, transaction_id: str, **overrides: object) -> None:
    values: dict[str, object] = {
        "transaction_id": transaction_id,
        "account_id": "acc_1",
        "amount": Decimal("100.00"),
        "currency": "ZAR",
        "merchant_name": "Shop",
        "merchant_category": "groceries",
        "channel": "pos",
        "country": "ZA",
        "occurred_at": BASE_TIME,
        "risk_score": 0,
        "risk_level": "none",
        "is_flagged": False,
    }
    values.update(overrides)
    session.add(Transaction(**values))
    session.commit()


def test_count_transactions_is_scoped_to_account_and_window(db_session: Session) -> None:
    _store(db_session, transaction_id="a", occurred_at=BASE_TIME - minutes(5))
    _store(db_session, transaction_id="b", occurred_at=BASE_TIME - minutes(10))
    _store(db_session, transaction_id="c", occurred_at=BASE_TIME - minutes(11))
    _store(db_session, transaction_id="d", account_id="acc_2", occurred_at=BASE_TIME)

    repo = TransactionRepository(db_session)

    assert repo.count_transactions("acc_1", since=BASE_TIME - minutes(10), until=BASE_TIME) == 2


def test_latest_transaction_before_returns_most_recent_prior(db_session: Session) -> None:
    _store(db_session, transaction_id="a", country="ZA", occurred_at=BASE_TIME - minutes(30))
    _store(db_session, transaction_id="b", country="GB", occurred_at=BASE_TIME - minutes(5))
    _store(db_session, transaction_id="c", country="US", occurred_at=BASE_TIME + minutes(5))

    prior = TransactionRepository(db_session).latest_transaction_before("acc_1", BASE_TIME)

    assert prior is not None
    assert prior.country == "GB"
    assert prior.occurred_at == BASE_TIME - minutes(5)
    assert prior.occurred_at.tzinfo is not None


def test_latest_transaction_before_with_no_history(db_session: Session) -> None:
    assert TransactionRepository(db_session).latest_transaction_before("acc_1", BASE_TIME) is None


def test_category_amount_stats(db_session: Session) -> None:
    _store(db_session, transaction_id="a", amount=Decimal("10.00"))
    _store(db_session, transaction_id="b", amount=Decimal("30.00"))
    _store(db_session, transaction_id="c", amount=Decimal("1000.00"), merchant_category="travel")
    _store(db_session, transaction_id="d", amount=Decimal("5000.00"), currency="USD")

    stats = TransactionRepository(db_session).category_amount_stats(
        "acc_1", "groceries", "ZAR", since=BASE_TIME - minutes(60), until=BASE_TIME
    )

    assert stats.count == 2
    assert stats.average == Decimal("20")


def test_category_amount_stats_empty(db_session: Session) -> None:
    stats = TransactionRepository(db_session).category_amount_stats(
        "acc_1", "groceries", "ZAR", since=BASE_TIME - minutes(60), until=BASE_TIME
    )

    assert stats.count == 0
    assert stats.average is None
