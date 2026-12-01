import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta

from opentelemetry import trace

from app.core.config import Settings
from app.core.metrics import RULE_DURATION, RULE_ERRORS, RULE_TRIGGERED
from app.rules.base import (
    FraudRule,
    RiskLevel,
    RuleResult,
    TransactionEvent,
    TransactionHistory,
)
from app.rules.builtin import (
    AmountDeviationRule,
    GeoVelocityRule,
    HighAmountRule,
    HighRiskCategoryRule,
    HighRiskCountryRule,
    VelocityRule,
)

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)

MAX_RISK_SCORE = 100


@dataclass(frozen=True, slots=True)
class Evaluation:
    risk_score: int
    risk_level: RiskLevel
    results: tuple[RuleResult, ...]

    @property
    def is_flagged(self) -> bool:
        return bool(self.results)


class RuleEngine:
    """Runs every configured rule against an event and aggregates the outcome into a risk score.

    Results are ordered by descending score. A rule that raises is logged and skipped so that a
    single faulty rule cannot halt ingestion. Exceptions of a `propagate` type (infrastructure
    failures of the history store) are re-raised instead: the event must then be retried, not
    stored with an incomplete evaluation, and on PostgreSQL the failed statement has aborted the
    surrounding database transaction anyway.
    """

    def __init__(
        self,
        rules: Sequence[FraudRule],
        medium_threshold: int,
        high_threshold: int,
        propagate: tuple[type[Exception], ...] = (),
    ) -> None:
        names = [rule.name for rule in rules]
        if len(names) != len(set(names)):
            raise ValueError(f"Rule names must be unique, got {names}")
        if not 0 < medium_threshold < high_threshold <= MAX_RISK_SCORE:
            raise ValueError("Risk thresholds must satisfy 0 < medium < high <= 100")
        self._rules = tuple(rules)
        self._medium_threshold = medium_threshold
        self._high_threshold = high_threshold
        self._propagate = propagate

    @property
    def rules(self) -> tuple[FraudRule, ...]:
        return self._rules

    def evaluate(self, event: TransactionEvent, history: TransactionHistory) -> Evaluation:
        with tracer.start_as_current_span("fraud_rules.evaluate") as span:
            results: list[RuleResult] = []
            failed: list[str] = []
            for rule in self._rules:
                started = time.perf_counter()
                try:
                    result = rule.evaluate(event, history)
                except self._propagate:
                    raise
                except Exception as exc:
                    RULE_ERRORS.labels(rule.name).inc()
                    span.record_exception(exc, attributes={"fraud.rule": rule.name})
                    failed.append(rule.name)
                    logger.exception(
                        "fraud rule failed",
                        extra={"rule": rule.name, "transaction_id": event.transaction_id},
                    )
                    continue
                finally:
                    RULE_DURATION.labels(rule.name).observe(time.perf_counter() - started)
                if result is not None:
                    RULE_TRIGGERED.labels(rule.name).inc()
                    results.append(result)
            results.sort(key=lambda result: (-result.score, result.rule_name))

            score = min(MAX_RISK_SCORE, sum(result.score for result in results))
            evaluation = Evaluation(
                risk_score=score, risk_level=self._risk_level(score), results=tuple(results)
            )
            span.set_attributes(
                {
                    "fraud.risk_score": score,
                    "fraud.risk_level": evaluation.risk_level.value,
                    "fraud.rules_triggered": [r.rule_name for r in results],
                    "fraud.rules_failed": failed,
                }
            )
            return evaluation

    def _risk_level(self, score: int) -> RiskLevel:
        if score >= self._high_threshold:
            return RiskLevel.HIGH
        if score >= self._medium_threshold:
            return RiskLevel.MEDIUM
        if score > 0:
            return RiskLevel.LOW
        return RiskLevel.NONE


def build_rule_engine(settings: Settings, *, propagate: tuple[type[Exception], ...]) -> RuleEngine:
    """`propagate`: the history store's infrastructure errors (see `RuleEngine`)."""
    available: list[FraudRule] = [
        HighAmountRule(
            threshold=settings.high_amount_threshold,
            currency_thresholds=settings.high_amount_currency_thresholds,
        ),
        HighRiskCategoryRule(categories=settings.high_risk_categories),
        HighRiskCountryRule(countries=settings.high_risk_countries),
        VelocityRule(
            max_transactions=settings.velocity_max_transactions,
            window=timedelta(minutes=settings.velocity_window_minutes),
        ),
        GeoVelocityRule(window=timedelta(minutes=settings.geo_velocity_window_minutes)),
        AmountDeviationRule(
            multiplier=settings.amount_deviation_multiplier,
            lookback=timedelta(days=settings.amount_deviation_lookback_days),
            min_history=settings.amount_deviation_min_history,
        ),
    ]

    unknown = settings.disabled_rules - {rule.name for rule in available}
    if unknown:
        raise ValueError(f"Unknown rule(s) in DISABLED_RULES: {sorted(unknown)}")

    return RuleEngine(
        rules=[rule for rule in available if rule.name not in settings.disabled_rules],
        medium_threshold=settings.risk_medium_threshold,
        high_threshold=settings.risk_high_threshold,
        propagate=propagate,
    )
