from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any, ClassVar, Protocol


class Severity(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class RiskLevel(StrEnum):
    NONE = "none"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


@dataclass(frozen=True, slots=True)
class TransactionEvent:
    """A validated, categorized transaction as seen by the rules. Timestamps are UTC."""

    transaction_id: str
    account_id: str
    amount: Decimal
    currency: str
    merchant_name: str
    merchant_category: str
    channel: str
    country: str
    occurred_at: datetime


@dataclass(frozen=True, slots=True)
class RuleResult:
    rule_name: str
    severity: Severity
    score: int
    reason: str


@dataclass(frozen=True, slots=True)
class PriorTransaction:
    country: str
    occurred_at: datetime


@dataclass(frozen=True, slots=True)
class AmountStats:
    count: int
    average: Decimal | None


class TransactionHistory(Protocol):
    """Read-only view of previously processed transactions, used by stateful rules.

    All windows are inclusive and are evaluated relative to the event's `occurred_at`, so that
    late-arriving events are judged against the history around when they happened.
    """

    def count_transactions(self, account_id: str, since: datetime, until: datetime) -> int: ...

    def latest_transaction_before(
        self, account_id: str, before: datetime
    ) -> PriorTransaction | None: ...

    def category_amount_stats(
        self, account_id: str, category: str, currency: str, since: datetime, until: datetime
    ) -> AmountStats: ...


class FraudRule(ABC):
    name: ClassVar[str]
    description: ClassVar[str]
    severity: ClassVar[Severity]
    score: ClassVar[int]

    @abstractmethod
    def evaluate(self, event: TransactionEvent, history: TransactionHistory) -> RuleResult | None:
        """Return a result if the rule is triggered, otherwise `None`."""

    @property
    def parameters(self) -> Mapping[str, Any]:
        return {}

    def _hit(self, reason: str) -> RuleResult:
        return RuleResult(
            rule_name=self.name, severity=self.severity, score=self.score, reason=reason
        )
