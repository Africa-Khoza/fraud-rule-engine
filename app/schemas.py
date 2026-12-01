import re
import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Any

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
)

from app.core.time import ensure_utc, utcnow
from app.rules import RiskLevel, Severity, TransactionEvent

UtcDatetime = Annotated[datetime, AfterValidator(ensure_utc)]

# Free-text identifiers end up in SQL parameters, logs and URLs. PostgreSQL rejects NUL in text
# (which would surface as a 500), and other control characters have no business in them.
PRINTABLE = r"^[^\x00-\x1f\x7f]+$"

Identifier = Annotated[str, StringConstraints(min_length=1, max_length=64, pattern=PRINTABLE)]

# Tolerated clock skew between the upstream producer and this service.
MAX_FUTURE_SKEW = timedelta(minutes=5)

_CATEGORY_SEPARATORS = re.compile(r"[\s\-]+")


def normalise_category(value: str) -> str:
    return _CATEGORY_SEPARATORS.sub("_", value.strip().lower())


class Channel(StrEnum):
    POS = "pos"
    ONLINE = "online"
    ATM = "atm"
    TRANSFER = "transfer"


class TransactionCreate(BaseModel):
    model_config = ConfigDict(
        str_strip_whitespace=True,
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "transaction_id": "txn_000123",
                    "account_id": "acc_42",
                    "amount": "249.99",
                    "currency": "ZAR",
                    "merchant_name": "Lucky Spin Casino",
                    "merchant_category": "gambling",
                    "channel": "online",
                    "country": "ZA",
                    "occurred_at": "2026-11-30T21:15:00Z",
                }
            ]
        },
    )

    transaction_id: Identifier = Field(description="Upstream unique id.")
    account_id: Identifier
    amount: Decimal = Field(gt=0, max_digits=18, decimal_places=2)
    currency: str = Field(pattern=r"^[A-Z]{3}$", description="ISO 4217 currency code.")
    merchant_name: str = Field(min_length=1, max_length=255, pattern=PRINTABLE)
    merchant_category: str = Field(
        min_length=1,
        max_length=64,
        pattern=r"^[a-z0-9_]+$",
        description="Category assigned upstream; normalised to snake_case.",
    )
    channel: Channel
    country: str = Field(pattern=r"^[A-Z]{2}$", description="ISO 3166-1 alpha-2 country code.")
    occurred_at: AwareDatetime = Field(
        description="When the transaction happened (with offset). At most 5 minutes in the future."
    )

    @field_validator("currency", "country", mode="before")
    @classmethod
    def _uppercase(cls, value: Any) -> Any:
        return value.strip().upper() if isinstance(value, str) else value

    @field_validator("merchant_category", mode="before")
    @classmethod
    def _normalise_category(cls, value: Any) -> Any:
        return normalise_category(value) if isinstance(value, str) else value

    @field_validator("amount")
    @classmethod
    def _to_cents(cls, value: Decimal) -> Decimal:
        return value.quantize(Decimal("0.01"))

    @field_validator("occurred_at")
    @classmethod
    def _to_utc(cls, value: datetime) -> datetime:
        value = ensure_utc(value)
        if value > utcnow() + MAX_FUTURE_SKEW:
            raise ValueError("occurred_at must not be in the future")
        return value

    def to_event(self) -> TransactionEvent:
        return TransactionEvent(
            transaction_id=self.transaction_id,
            account_id=self.account_id,
            amount=self.amount,
            currency=self.currency,
            merchant_name=self.merchant_name,
            merchant_category=self.merchant_category,
            channel=self.channel.value,
            country=self.country,
            occurred_at=self.occurred_at,
        )


class FraudFlagRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    rule_name: str
    severity: Severity
    score: int
    reason: str
    created_at: UtcDatetime


class TransactionRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    transaction_id: str
    account_id: str
    amount: Decimal
    currency: str
    merchant_name: str
    merchant_category: str
    channel: Channel
    country: str
    occurred_at: UtcDatetime
    risk_score: int = Field(ge=0, le=100)
    risk_level: RiskLevel
    is_flagged: bool
    flags: list[FraudFlagRead]
    created_at: UtcDatetime


class TransactionPage(BaseModel):
    items: list[TransactionRead]
    next_cursor: str | None = Field(
        description="Pass as `cursor` to fetch the next page; null on the last page."
    )


class TransactionListParams(BaseModel):
    """Query parameters for `GET /transactions`. Bound via `Annotated[..., Query()]`."""

    model_config = ConfigDict(extra="forbid")

    account_id: Annotated[str | None, Field(max_length=64, pattern=PRINTABLE)] = None
    is_flagged: bool | None = None
    risk_level: RiskLevel | None = None
    merchant_category: Annotated[str | None, Field(max_length=64, pattern=PRINTABLE)] = None
    rule_name: Annotated[
        str | None,
        Field(
            max_length=64,
            pattern=PRINTABLE,
            description="Only transactions flagged by this rule.",
        ),
    ] = None
    occurred_from: Annotated[UtcDatetime | None, Field(description="Inclusive, ISO 8601.")] = None
    occurred_to: Annotated[UtcDatetime | None, Field(description="Inclusive, ISO 8601.")] = None
    limit: Annotated[int, Field(ge=1, le=200)] = 50
    cursor: Annotated[
        str | None,
        Field(max_length=256, description="`next_cursor` from the previous page."),
    ] = None


MAX_BATCH_SIZE = 100


class TransactionBatchCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    transactions: list[TransactionCreate] = Field(min_length=1, max_length=MAX_BATCH_SIZE)


class IngestOutcome(StrEnum):
    CREATED = "created"
    DUPLICATE = "duplicate"
    CONFLICT = "conflict"


class BatchItemRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    transaction_id: str
    outcome: IngestOutcome
    transaction: TransactionRead | None = None
    detail: str | None = None


class TransactionBatchRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    results: list[BatchItemRead]


class RuleRead(BaseModel):
    name: str
    description: str
    severity: Severity
    score: int
    parameters: dict[str, Any]


class HealthStatus(BaseModel):
    status: str


class ErrorRead(BaseModel):
    detail: str


class UnavailableRead(ErrorRead):
    request_id: str
    trace_id: str | None = Field(default=None, description="Present when tracing is enabled.")
