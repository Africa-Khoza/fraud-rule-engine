import base64
import binascii
import json
import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from sqlalchemy import ColumnElement, func, select, text, tuple_
from sqlalchemy.orm import Session

from app.core.exceptions import InvalidQueryError
from app.core.time import ensure_utc
from app.models import FraudFlag, Transaction
from app.rules import AmountStats, PriorTransaction


@dataclass(frozen=True, slots=True)
class PageCursor:
    """Position after the last item of a page, for keyset pagination over (occurred_at, id)."""

    occurred_at: datetime
    id: uuid.UUID

    def encode(self) -> str:
        raw = json.dumps({"t": self.occurred_at.isoformat(), "i": str(self.id)})
        return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")

    @classmethod
    def decode(cls, value: str) -> "PageCursor":
        try:
            padded = value + "=" * (-len(value) % 4)
            data = json.loads(base64.urlsafe_b64decode(padded.encode()))
            return cls(
                occurred_at=ensure_utc(datetime.fromisoformat(data["t"])),
                id=uuid.UUID(data["i"]),
            )
        except (binascii.Error, ValueError, KeyError, TypeError) as exc:
            raise InvalidQueryError("Invalid pagination cursor") from exc


@dataclass(frozen=True, slots=True)
class TransactionFilters:
    account_id: str | None = None
    is_flagged: bool | None = None
    risk_level: str | None = None
    merchant_category: str | None = None
    rule_name: str | None = None
    occurred_from: datetime | None = None
    occurred_to: datetime | None = None

    def __post_init__(self) -> None:
        if self.occurred_from and self.occurred_to and self.occurred_from > self.occurred_to:
            raise InvalidQueryError("occurred_from must not be after occurred_to")


class TransactionRepository:
    """Persistence for transactions. Also implements `TransactionHistory` for stateful rules."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def add(self, transaction: Transaction) -> None:
        self._session.add(transaction)

    def get_by_transaction_id(self, transaction_id: str) -> Transaction | None:
        stmt = select(Transaction).where(Transaction.transaction_id == transaction_id)
        return self._session.scalars(stmt).one_or_none()

    def lock_account(self, account_id: str) -> None:
        """Serialise processing per account until the current DB transaction ends.

        Without this, concurrent events for one account could not see each other and
        history-based rules (velocity, geo-velocity) would undercount bursts. The wait is
        bounded by the lock timeout. No-op on non-PostgreSQL backends (tests).
        """
        if self._session.get_bind().dialect.name != "postgresql":
            return
        self._session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:account_id, 0))"),
            {"account_id": account_id},
        )

    def search(
        self, filters: TransactionFilters, limit: int, after: PageCursor | None = None
    ) -> tuple[list[Transaction], PageCursor | None]:
        """Newest first. Fetches one extra row to know whether another page exists."""
        conditions = self._conditions(filters)
        if after is not None:
            conditions.append(
                tuple_(Transaction.occurred_at, Transaction.id) < (after.occurred_at, after.id)
            )
        stmt = (
            select(Transaction)
            .where(*conditions)
            .order_by(Transaction.occurred_at.desc(), Transaction.id.desc())
            .limit(limit + 1)
        )
        rows = list(self._session.scalars(stmt))
        if len(rows) <= limit:
            return rows, None
        last = rows[limit - 1]
        return rows[:limit], PageCursor(occurred_at=ensure_utc(last.occurred_at), id=last.id)

    @staticmethod
    def _conditions(filters: TransactionFilters) -> list[ColumnElement[bool]]:
        conditions: list[ColumnElement[bool]] = []
        if filters.account_id is not None:
            conditions.append(Transaction.account_id == filters.account_id)
        if filters.is_flagged is not None:
            conditions.append(Transaction.is_flagged.is_(filters.is_flagged))
        if filters.risk_level is not None:
            conditions.append(Transaction.risk_level == filters.risk_level)
        if filters.merchant_category is not None:
            conditions.append(Transaction.merchant_category == filters.merchant_category)
        if filters.rule_name is not None:
            conditions.append(Transaction.flags.any(FraudFlag.rule_name == filters.rule_name))
        if filters.occurred_from is not None:
            conditions.append(Transaction.occurred_at >= filters.occurred_from)
        if filters.occurred_to is not None:
            conditions.append(Transaction.occurred_at <= filters.occurred_to)
        return conditions

    def count_transactions(self, account_id: str, since: datetime, until: datetime) -> int:
        stmt = select(func.count(Transaction.id)).where(
            Transaction.account_id == account_id,
            Transaction.occurred_at >= since,
            Transaction.occurred_at <= until,
        )
        return self._session.scalar(stmt) or 0

    def latest_transaction_before(
        self, account_id: str, before: datetime
    ) -> PriorTransaction | None:
        stmt = (
            select(Transaction.country, Transaction.occurred_at)
            .where(Transaction.account_id == account_id, Transaction.occurred_at <= before)
            .order_by(Transaction.occurred_at.desc())
            .limit(1)
        )
        row = self._session.execute(stmt).first()
        if row is None:
            return None
        return PriorTransaction(country=row.country, occurred_at=ensure_utc(row.occurred_at))

    def category_amount_stats(
        self, account_id: str, category: str, currency: str, since: datetime, until: datetime
    ) -> AmountStats:
        stmt = select(func.count(Transaction.id), func.avg(Transaction.amount)).where(
            Transaction.account_id == account_id,
            Transaction.merchant_category == category,
            Transaction.currency == currency,
            Transaction.occurred_at >= since,
            Transaction.occurred_at <= until,
        )
        count, average = self._session.execute(stmt).one()
        return AmountStats(
            count=count, average=Decimal(str(average)) if average is not None else None
        )
