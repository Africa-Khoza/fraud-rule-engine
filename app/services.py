import logging
import time
from dataclasses import dataclass

from opentelemetry import trace
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.exceptions import ConflictError
from app.core.metrics import (
    ACCOUNT_LOCK_WAIT,
    TRANSACTION_PROCESSING_DURATION,
    TRANSACTIONS_PROCESSED,
)
from app.core.time import ensure_utc
from app.models import FraudFlag, Transaction
from app.repositories import PageCursor, TransactionFilters, TransactionRepository
from app.rules import RuleEngine
from app.schemas import IngestOutcome, TransactionCreate

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)


@dataclass(frozen=True, slots=True)
class BatchItemResult:
    transaction_id: str
    outcome: IngestOutcome
    transaction: Transaction | None = None
    detail: str | None = None


class TransactionService:
    def __init__(self, session: Session, rule_engine: RuleEngine) -> None:
        self._session = session
        self._repository = TransactionRepository(session)
        self._rule_engine = rule_engine

    def process(self, payload: TransactionCreate) -> tuple[Transaction, bool]:
        """Evaluate and persist a transaction event, in its own database transaction.

        Ingestion is idempotent on `transaction_id`: replaying an identical event returns the
        stored result (`created=False`), while reusing the id for a different event raises
        `ConflictError`. Events for the same account are serialised by an advisory lock so
        that history-based rules see every earlier event.
        """
        started = time.perf_counter()
        with tracer.start_as_current_span("transaction.process") as span:
            span.set_attribute("transaction.id", payload.transaction_id)
            try:
                transaction, created = self._process(payload)
                if not created:
                    # Ends the read-only transaction (releasing any account lock) without
                    # expiring the loaded instance, unlike a rollback.
                    self._session.commit()
            except ConflictError:
                self._session.commit()
                TRANSACTIONS_PROCESSED.labels(IngestOutcome.CONFLICT, "n/a").inc()
                span.set_attribute("transaction.outcome", IngestOutcome.CONFLICT)
                raise
            except Exception:
                self._session.rollback()
                raise
            outcome = IngestOutcome.CREATED if created else IngestOutcome.DUPLICATE
            span.set_attribute("transaction.outcome", outcome)
            TRANSACTIONS_PROCESSED.labels(outcome, transaction.risk_level).inc()
            if created:
                TRANSACTION_PROCESSING_DURATION.observe(time.perf_counter() - started)
            return transaction, created

    def process_batch(self, payloads: list[TransactionCreate]) -> list[BatchItemResult]:
        """Process events one by one, each committed independently.

        Per-item conflicts are reported in the result. Infrastructure failures abort the batch
        and propagate; because ingestion is idempotent the whole batch can be retried safely.
        """
        results: list[BatchItemResult] = []
        for payload in payloads:
            try:
                transaction, created = self.process(payload)
            except ConflictError as exc:
                results.append(
                    BatchItemResult(payload.transaction_id, IngestOutcome.CONFLICT, detail=str(exc))
                )
                continue
            outcome = IngestOutcome.CREATED if created else IngestOutcome.DUPLICATE
            results.append(BatchItemResult(payload.transaction_id, outcome, transaction))
        return results

    def get(self, transaction_id: str) -> Transaction | None:
        return self._repository.get_by_transaction_id(transaction_id)

    def search(
        self, filters: TransactionFilters, limit: int, after: PageCursor | None = None
    ) -> tuple[list[Transaction], PageCursor | None]:
        return self._repository.search(filters, limit=limit, after=after)

    def _process(self, payload: TransactionCreate) -> tuple[Transaction, bool]:
        existing = self._repository.get_by_transaction_id(payload.transaction_id)
        if existing is not None:
            return self._replay(existing, payload), False

        lock_started = time.perf_counter()
        self._repository.lock_account(payload.account_id)
        ACCOUNT_LOCK_WAIT.observe(time.perf_counter() - lock_started)

        # A concurrent request for the same event may have committed while we waited.
        existing = self._repository.get_by_transaction_id(payload.transaction_id)
        if existing is not None:
            return self._replay(existing, payload), False

        evaluation = self._rule_engine.evaluate(payload.to_event(), self._repository)
        transaction = Transaction(
            transaction_id=payload.transaction_id,
            account_id=payload.account_id,
            amount=payload.amount,
            currency=payload.currency,
            merchant_name=payload.merchant_name,
            merchant_category=payload.merchant_category,
            channel=payload.channel.value,
            country=payload.country,
            occurred_at=payload.occurred_at,
            risk_score=evaluation.risk_score,
            risk_level=evaluation.risk_level.value,
            is_flagged=evaluation.is_flagged,
            flags=[
                FraudFlag(
                    rule_name=result.rule_name,
                    severity=result.severity.value,
                    score=result.score,
                    reason=result.reason,
                )
                for result in evaluation.results
            ],
        )
        self._repository.add(transaction)

        try:
            self._session.commit()
        except IntegrityError:
            # Same transaction_id committed concurrently under a different account lock.
            self._session.rollback()
            existing = self._repository.get_by_transaction_id(payload.transaction_id)
            if existing is None:
                raise
            return self._replay(existing, payload), False

        logger.log(
            logging.INFO if evaluation.is_flagged else logging.DEBUG,
            "transaction flagged" if evaluation.is_flagged else "transaction processed",
            extra={
                "transaction_id": transaction.transaction_id,
                "account_id": transaction.account_id,
                "risk_score": transaction.risk_score,
                "risk_level": transaction.risk_level,
                "rules_triggered": [flag.rule_name for flag in transaction.flags],
            },
        )
        return transaction, True

    def _replay(self, existing: Transaction, payload: TransactionCreate) -> Transaction:
        if not _is_same_event(existing, payload):
            logger.warning(
                "transaction_id reused for a different event",
                extra={"transaction_id": payload.transaction_id},
            )
            raise ConflictError(
                f"Transaction '{payload.transaction_id}' already exists with different details."
            )
        logger.debug(
            "duplicate transaction ignored", extra={"transaction_id": payload.transaction_id}
        )
        return existing


def _is_same_event(existing: Transaction, payload: TransactionCreate) -> bool:
    return (
        existing.account_id == payload.account_id
        and existing.amount == payload.amount
        and existing.currency == payload.currency
        and existing.merchant_name == payload.merchant_name
        and existing.merchant_category == payload.merchant_category
        and existing.channel == payload.channel.value
        and existing.country == payload.country
        and ensure_utc(existing.occurred_at) == payload.occurred_at
    )
