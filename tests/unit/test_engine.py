import logging
from decimal import Decimal

import pytest
from sqlalchemy import exc as sa_exc

from app.core.config import Settings
from app.rules import FraudRule, RiskLevel, RuleEngine, RuleResult, Severity, build_rule_engine
from app.rules.base import TransactionEvent, TransactionHistory
from tests.factories import FakeHistory, make_event


class _FixedRule(FraudRule):
    description = "test rule"
    severity = Severity.MEDIUM

    def __init__(self, name: str, score: int, triggers: bool = True) -> None:
        self.name = name  # type: ignore[misc]
        self.score = score  # type: ignore[misc]
        self.triggers = triggers

    def evaluate(self, event: TransactionEvent, history: TransactionHistory) -> RuleResult | None:
        return self._hit("fixed") if self.triggers else None


class _BrokenRule(FraudRule):
    name = "broken"
    description = "always raises"
    severity = Severity.LOW
    score = 10

    def evaluate(self, event: TransactionEvent, history: TransactionHistory) -> RuleResult | None:
        raise RuntimeError("boom")


def _engine(*rules: FraudRule) -> RuleEngine:
    return RuleEngine(rules, medium_threshold=30, high_threshold=60)


@pytest.mark.parametrize(
    ("scores", "expected_score", "expected_level"),
    [
        ((), 0, RiskLevel.NONE),
        ((10,), 10, RiskLevel.LOW),
        ((10, 20), 30, RiskLevel.MEDIUM),
        ((40, 20), 60, RiskLevel.HIGH),
        ((40, 40, 40), 100, RiskLevel.HIGH),
    ],
)
def test_aggregates_scores_into_risk_level(
    scores: tuple[int, ...], expected_score: int, expected_level: RiskLevel
) -> None:
    engine = _engine(*(_FixedRule(f"rule_{i}", s) for i, s in enumerate(scores)))

    evaluation = engine.evaluate(make_event(), FakeHistory())

    assert evaluation.risk_score == expected_score
    assert evaluation.risk_level is expected_level
    assert evaluation.is_flagged is bool(scores)


def test_only_triggered_rules_are_reported() -> None:
    engine = _engine(_FixedRule("hit", 20), _FixedRule("miss", 50, triggers=False))

    evaluation = engine.evaluate(make_event(), FakeHistory())

    assert [r.rule_name for r in evaluation.results] == ["hit"]


def test_failing_rule_is_skipped_and_logged(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.ERROR, logger="app.rules.engine")
    engine = _engine(_BrokenRule(), _FixedRule("hit", 20))

    evaluation = engine.evaluate(make_event(), FakeHistory())

    assert [r.rule_name for r in evaluation.results] == ["hit"]
    assert any(
        record.message == "fraud rule failed" and record.rule == "broken"  # type: ignore[attr-defined]
        for record in caplog.records
    )


class _HistoryDownRule(FraudRule):
    name = "history_down"
    description = "history store fails"
    severity = Severity.LOW
    score = 10

    def evaluate(self, event: TransactionEvent, history: TransactionHistory) -> RuleResult | None:
        raise sa_exc.OperationalError("SELECT 1", {}, Exception("connection lost"))


def test_infrastructure_errors_propagate_instead_of_being_skipped() -> None:
    engine = RuleEngine(
        [_FixedRule("hit", 20), _HistoryDownRule()],
        medium_threshold=30,
        high_threshold=60,
        propagate=(sa_exc.SQLAlchemyError,),
    )

    with pytest.raises(sa_exc.OperationalError):
        engine.evaluate(make_event(), FakeHistory())


def test_rejects_duplicate_rule_names() -> None:
    with pytest.raises(ValueError, match="unique"):
        _engine(_FixedRule("same", 10), _FixedRule("same", 20))


def test_build_rule_engine_honours_disabled_rules() -> None:
    settings = Settings(_env_file=None, disabled_rules={"velocity", "geo_velocity"})

    names = {rule.name for rule in build_rule_engine(settings, propagate=()).rules}

    assert names == {"high_amount", "high_risk_category", "high_risk_country", "amount_deviation"}


def test_build_rule_engine_rejects_unknown_disabled_rule() -> None:
    with pytest.raises(ValueError, match="not_a_rule"):
        build_rule_engine(Settings(_env_file=None, disabled_rules={"not_a_rule"}), propagate=())


def test_default_engine_scores_combined_signals() -> None:
    engine = build_rule_engine(Settings(_env_file=None), propagate=())
    event = make_event(amount=Decimal("50000"), merchant_category="crypto", country="KP")

    evaluation = engine.evaluate(event, FakeHistory())

    assert {r.rule_name for r in evaluation.results} == {
        "high_amount",
        "high_risk_category",
        "high_risk_country",
    }
    assert evaluation.risk_score == 100
    assert evaluation.risk_level is RiskLevel.HIGH
