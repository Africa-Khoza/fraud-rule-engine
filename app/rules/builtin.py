from collections.abc import Iterable, Mapping
from datetime import timedelta
from decimal import Decimal
from typing import Any

from app.rules.base import FraudRule, RuleResult, Severity, TransactionEvent, TransactionHistory


class HighAmountRule(FraudRule):
    name = "high_amount"
    description = (
        "Transaction amount is at or above a fixed threshold (per currency where configured)."
    )
    severity = Severity.HIGH
    score = 40

    def __init__(
        self, threshold: Decimal, currency_thresholds: Mapping[str, Decimal] | None = None
    ) -> None:
        # Amounts are in the event's own currency; there is no FX conversion, so currencies
        # whose unit differs greatly in value from the default need their own threshold.
        self.threshold = threshold
        self.currency_thresholds = dict(currency_thresholds or {})

    @property
    def parameters(self) -> Mapping[str, Any]:
        return {
            "threshold": str(self.threshold),
            "currency_thresholds": {
                currency: str(value) for currency, value in sorted(self.currency_thresholds.items())
            },
        }

    def evaluate(self, event: TransactionEvent, history: TransactionHistory) -> RuleResult | None:
        threshold = self.currency_thresholds.get(event.currency, self.threshold)
        if event.amount >= threshold:
            return self._hit(
                f"Amount {event.amount} {event.currency} is at or above the "
                f"{threshold} {event.currency} threshold."
            )
        return None


class HighRiskCategoryRule(FraudRule):
    name = "high_risk_category"
    description = "Merchant category is on the high-risk list."
    severity = Severity.MEDIUM
    score = 25

    def __init__(self, categories: Iterable[str]) -> None:
        self.categories = frozenset(categories)

    @property
    def parameters(self) -> Mapping[str, Any]:
        return {"categories": sorted(self.categories)}

    def evaluate(self, event: TransactionEvent, history: TransactionHistory) -> RuleResult | None:
        if event.merchant_category in self.categories:
            return self._hit(f"Merchant category '{event.merchant_category}' is high risk.")
        return None


class HighRiskCountryRule(FraudRule):
    name = "high_risk_country"
    description = "Transaction originates from a high-risk country."
    severity = Severity.HIGH
    score = 35

    def __init__(self, countries: Iterable[str]) -> None:
        self.countries = frozenset(countries)

    @property
    def parameters(self) -> Mapping[str, Any]:
        return {"countries": sorted(self.countries)}

    def evaluate(self, event: TransactionEvent, history: TransactionHistory) -> RuleResult | None:
        if event.country in self.countries:
            return self._hit(f"Country '{event.country}' is high risk.")
        return None


class VelocityRule(FraudRule):
    name = "velocity"
    description = "Too many transactions on the same account within a short time window."
    severity = Severity.MEDIUM
    score = 30

    def __init__(self, max_transactions: int, window: timedelta) -> None:
        self.max_transactions = max_transactions
        self.window = window

    @property
    def parameters(self) -> Mapping[str, Any]:
        return {
            "max_transactions": self.max_transactions,
            "window_minutes": int(self.window.total_seconds() // 60),
        }

    def evaluate(self, event: TransactionEvent, history: TransactionHistory) -> RuleResult | None:
        prior = history.count_transactions(
            event.account_id, since=event.occurred_at - self.window, until=event.occurred_at
        )
        total = prior + 1
        if total > self.max_transactions:
            return self._hit(
                f"{total} transactions within {self.parameters['window_minutes']} minutes "
                f"exceeds the limit of {self.max_transactions}."
            )
        return None


class GeoVelocityRule(FraudRule):
    """Flags 'impossible travel': consecutive transactions from different countries too close
    together in time to be plausible for a single cardholder."""

    name = "geo_velocity"
    description = "Consecutive transactions from different countries within a short time window."
    severity = Severity.HIGH
    score = 40

    def __init__(self, window: timedelta) -> None:
        self.window = window

    @property
    def parameters(self) -> Mapping[str, Any]:
        return {"window_minutes": int(self.window.total_seconds() // 60)}

    def evaluate(self, event: TransactionEvent, history: TransactionHistory) -> RuleResult | None:
        previous = history.latest_transaction_before(event.account_id, before=event.occurred_at)
        if previous is None or previous.country == event.country:
            return None
        elapsed = event.occurred_at - previous.occurred_at
        if elapsed <= self.window:
            minutes = int(elapsed.total_seconds() // 60)
            return self._hit(
                f"Transaction in '{event.country}' {minutes} minutes after a transaction "
                f"in '{previous.country}'."
            )
        return None


class AmountDeviationRule(FraudRule):
    name = "amount_deviation"
    description = (
        "Amount is far above the account's recent average spend in the same merchant category "
        "and currency."
    )
    severity = Severity.MEDIUM
    score = 25

    def __init__(self, multiplier: Decimal, lookback: timedelta, min_history: int) -> None:
        self.multiplier = multiplier
        self.lookback = lookback
        self.min_history = min_history

    @property
    def parameters(self) -> Mapping[str, Any]:
        return {
            "multiplier": str(self.multiplier),
            "lookback_days": self.lookback.days,
            "min_history": self.min_history,
        }

    def evaluate(self, event: TransactionEvent, history: TransactionHistory) -> RuleResult | None:
        stats = history.category_amount_stats(
            event.account_id,
            event.merchant_category,
            event.currency,
            since=event.occurred_at - self.lookback,
            until=event.occurred_at,
        )
        if stats.count < self.min_history or not stats.average:
            return None
        average = stats.average.quantize(Decimal("0.01"))
        if event.amount > average * self.multiplier:
            return self._hit(
                f"Amount {event.amount} {event.currency} is more than {self.multiplier}x the "
                f"average of {average} across {stats.count} '{event.merchant_category}' "
                f"transactions in the last {self.lookback.days} days."
            )
        return None
