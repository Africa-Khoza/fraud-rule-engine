import itertools
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from app.rules import AmountStats, PriorTransaction, TransactionEvent

BASE_TIME = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)

_ids = itertools.count(1)


def make_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "transaction_id": f"txn_{next(_ids):06d}",
        "account_id": "acc_1",
        "amount": "100.00",
        "currency": "ZAR",
        "merchant_name": "Woolworths",
        "merchant_category": "groceries",
        "channel": "pos",
        "country": "ZA",
        "occurred_at": BASE_TIME.isoformat(),
    }
    payload.update(overrides)
    return payload


def make_event(**overrides: Any) -> TransactionEvent:
    event = TransactionEvent(
        transaction_id=f"txn_{next(_ids):06d}",
        account_id="acc_1",
        amount=Decimal("100.00"),
        currency="ZAR",
        merchant_name="Woolworths",
        merchant_category="groceries",
        channel="pos",
        country="ZA",
        occurred_at=BASE_TIME,
    )
    return replace(event, **overrides)


@dataclass
class FakeHistory:
    """In-memory `TransactionHistory` for unit-testing rules without a database."""

    events: list[TransactionEvent] = field(default_factory=list)

    def count_transactions(self, account_id: str, since: datetime, until: datetime) -> int:
        return sum(
            1 for e in self.events if e.account_id == account_id and since <= e.occurred_at <= until
        )

    def latest_transaction_before(
        self, account_id: str, before: datetime
    ) -> PriorTransaction | None:
        candidates = [
            e for e in self.events if e.account_id == account_id and e.occurred_at <= before
        ]
        if not candidates:
            return None
        latest = max(candidates, key=lambda e: e.occurred_at)
        return PriorTransaction(country=latest.country, occurred_at=latest.occurred_at)

    def category_amount_stats(
        self, account_id: str, category: str, currency: str, since: datetime, until: datetime
    ) -> AmountStats:
        amounts = [
            e.amount
            for e in self.events
            if e.account_id == account_id
            and e.merchant_category == category
            and e.currency == currency
            and since <= e.occurred_at <= until
        ]
        if not amounts:
            return AmountStats(count=0, average=None)
        return AmountStats(count=len(amounts), average=sum(amounts) / len(amounts))


def minutes(n: float) -> timedelta:
    return timedelta(minutes=n)
