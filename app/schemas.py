import re
import uuid
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Any

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
)

from app.core.time import ensure_utc
from app.rules import RiskLevel, Severity, TransactionEvent

UtcDatetime = Annotated[datetime, AfterValidator(ensure_utc)]

_CATEGORY_SEPARATORS = re.compile(r"[\s\-]+")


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

    transaction_id: str = Field(min_length=1, max_length=64, description="Upstream unique id.")
    account_id: str = Field(min_length=1, max_length=64)
    amount: Decimal = Field(gt=0, max_digits=18, decimal_places=2)
    currency: str = Field(pattern=r"^[A-Z]{3}$", description="ISO 4217 currency code.")
    merchant_name: str = Field(min_length=1, max_length=255)
    merchant_category: str = Field(
        min_length=1,
        max_length=64,
        pattern=r"^[a-z0-9_]+$",
        description="Category assigned upstream; normalised to snake_case.",
    )
    channel: Channel
    country: str = Field(pattern=r"^[A-Z]{2}$", description="ISO 3166-1 alpha-2 country code.")
    occurred_at: AwareDatetime = Field(description="When the transaction happened (with offset).")

    @field_validator("currency", "country", mode="before")
    @classmethod
    def _uppercase(cls, value: Any) -> Any:
        return value.strip().upper() if isinstance(value, str) else value

    @field_validator("merchant_category", mode="before")
    @classmethod
    def _normalise_category(cls, value: Any) -> Any:
        if isinstance(value, str):
            return _CATEGORY_SEPARATORS.sub("_", value.strip().lower())
        return value

    @field_validator("amount")
    @classmethod
    def _to_cents(cls, value: Decimal) -> Decimal:
        return value.quantize(Decimal("0.01"))

    @field_validator("occurred_at")
    @classmethod
    def _to_utc(cls, value: datetime) -> datetime:
        return ensure_utc(value)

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


MAX_BATCH_SIZE = 100


class TransactionBatchCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    transactions: list[TransactionCreate] = Field(min_length=1, max_length=MAX_BATCH_SIZE)


class IngestOutcome(StrEnum):
    CREATED = "created"
    DUPLICATE = "duplicate"
    CONFLICT = "conflict"


class BatchItemRead(BaseModel):
    transaction_id: str
    outcome: IngestOutcome
    transaction: TransactionRead | None = None
    detail: str | None = None


class TransactionBatchRead(BaseModel):
    results: list[BatchItemRead]


class RuleRead(BaseModel):
    name: str
    description: str
    severity: Severity
    score: int
    parameters: dict[str, Any]


class HealthStatus(BaseModel):
    status: str
