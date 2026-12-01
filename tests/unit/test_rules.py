from datetime import timedelta
from decimal import Decimal

import pytest

from app.rules import Severity
from app.rules.builtin import (
    AmountDeviationRule,
    GeoVelocityRule,
    HighAmountRule,
    HighRiskCategoryRule,
    HighRiskCountryRule,
    VelocityRule,
)
from tests.factories import BASE_TIME, FakeHistory, make_event, minutes


class TestHighAmountRule:
    rule = HighAmountRule(threshold=Decimal("10000"))

    @pytest.mark.parametrize("amount", ["10000.00", "10000.01", "250000"])
    def test_triggers_at_or_above_threshold(self, amount: str) -> None:
        result = self.rule.evaluate(make_event(amount=Decimal(amount)), FakeHistory())

        assert result is not None
        assert result.rule_name == "high_amount"
        assert result.severity is Severity.HIGH
        assert result.score == 40

    def test_does_not_trigger_below_threshold(self) -> None:
        assert self.rule.evaluate(make_event(amount=Decimal("9999.99")), FakeHistory()) is None

    def test_per_currency_threshold_overrides_default(self) -> None:
        rule = HighAmountRule(
            threshold=Decimal("10000"),
            currency_thresholds={"USD": Decimal("1000"), "JPY": Decimal("1500000")},
        )

        usd = rule.evaluate(make_event(amount=Decimal("1000"), currency="USD"), FakeHistory())
        assert usd is not None
        assert "1000 USD threshold" in usd.reason
        jpy = make_event(amount=Decimal("50000"), currency="JPY")
        assert rule.evaluate(jpy, FakeHistory()) is None
        zar = make_event(amount=Decimal("10000"), currency="ZAR")
        assert rule.evaluate(zar, FakeHistory()) is not None


class TestHighRiskCategoryRule:
    rule = HighRiskCategoryRule(categories={"gambling", "crypto"})

    def test_triggers_for_listed_category(self) -> None:
        result = self.rule.evaluate(make_event(merchant_category="crypto"), FakeHistory())

        assert result is not None
        assert "crypto" in result.reason

    def test_ignores_other_categories(self) -> None:
        assert self.rule.evaluate(make_event(merchant_category="groceries"), FakeHistory()) is None


class TestHighRiskCountryRule:
    rule = HighRiskCountryRule(countries={"KP"})

    def test_triggers_for_listed_country(self) -> None:
        assert self.rule.evaluate(make_event(country="KP"), FakeHistory()) is not None

    def test_ignores_other_countries(self) -> None:
        assert self.rule.evaluate(make_event(country="ZA"), FakeHistory()) is None


class TestVelocityRule:
    rule = VelocityRule(max_transactions=3, window=timedelta(minutes=10))

    def test_triggers_when_limit_exceeded_within_window(self) -> None:
        history = FakeHistory([make_event(occurred_at=BASE_TIME - minutes(i)) for i in (1, 2, 3)])

        result = self.rule.evaluate(make_event(), history)

        assert result is not None
        assert "4 transactions within 10 minutes" in result.reason

    def test_allows_up_to_limit(self) -> None:
        history = FakeHistory([make_event(occurred_at=BASE_TIME - minutes(i)) for i in (1, 2)])

        assert self.rule.evaluate(make_event(), history) is None

    def test_ignores_transactions_outside_window_or_other_accounts(self) -> None:
        history = FakeHistory(
            [
                make_event(occurred_at=BASE_TIME - minutes(11)),
                make_event(occurred_at=BASE_TIME - minutes(30)),
                make_event(account_id="acc_other", occurred_at=BASE_TIME - minutes(1)),
                make_event(account_id="acc_other", occurred_at=BASE_TIME - minutes(2)),
                make_event(occurred_at=BASE_TIME - minutes(1)),
            ]
        )

        assert self.rule.evaluate(make_event(), history) is None


class TestGeoVelocityRule:
    rule = GeoVelocityRule(window=timedelta(minutes=60))

    def test_triggers_for_country_change_within_window(self) -> None:
        history = FakeHistory([make_event(country="ZA", occurred_at=BASE_TIME - minutes(20))])

        result = self.rule.evaluate(make_event(country="GB"), history)

        assert result is not None
        assert "'GB' 20 minutes after a transaction in 'ZA'" in result.reason

    def test_ignores_country_change_outside_window(self) -> None:
        history = FakeHistory([make_event(country="ZA", occurred_at=BASE_TIME - minutes(61))])

        assert self.rule.evaluate(make_event(country="GB"), history) is None

    def test_ignores_same_country(self) -> None:
        history = FakeHistory([make_event(country="ZA", occurred_at=BASE_TIME - minutes(5))])

        assert self.rule.evaluate(make_event(country="ZA"), history) is None

    def test_ignores_first_transaction(self) -> None:
        assert self.rule.evaluate(make_event(), FakeHistory()) is None


class TestAmountDeviationRule:
    rule = AmountDeviationRule(multiplier=Decimal("5"), lookback=timedelta(days=30), min_history=3)

    def _history(self, *amounts: str, category: str = "groceries") -> FakeHistory:
        return FakeHistory(
            [
                make_event(
                    amount=Decimal(a),
                    merchant_category=category,
                    occurred_at=BASE_TIME - minutes(i),
                )
                for i, a in enumerate(amounts, start=1)
            ]
        )

    def test_triggers_when_amount_far_above_category_average(self) -> None:
        history = self._history("100", "200", "300")

        result = self.rule.evaluate(make_event(amount=Decimal("1000.01")), history)

        assert result is not None
        assert "average of 200.00 across 3 'groceries' transactions" in result.reason

    def test_does_not_trigger_at_multiplier_boundary(self) -> None:
        history = self._history("100", "200", "300")

        assert self.rule.evaluate(make_event(amount=Decimal("1000.00")), history) is None

    def test_requires_minimum_history(self) -> None:
        history = self._history("10", "10")

        assert self.rule.evaluate(make_event(amount=Decimal("5000")), history) is None

    def test_only_compares_same_category(self) -> None:
        history = self._history("10", "10", "10", category="coffee")

        assert self.rule.evaluate(make_event(amount=Decimal("5000")), history) is None

    def test_only_compares_same_currency(self) -> None:
        # 10 USD spends say nothing about a 5000 ZAR one: amounts are not FX-converted.
        history = FakeHistory(
            [
                make_event(amount=Decimal("10"), currency="USD", occurred_at=BASE_TIME - minutes(i))
                for i in range(1, 4)
            ]
        )

        assert self.rule.evaluate(make_event(amount=Decimal("5000")), history) is None
        assert (
            self.rule.evaluate(make_event(amount=Decimal("5000"), currency="USD"), history)
            is not None
        )
