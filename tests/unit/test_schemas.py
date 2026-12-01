from datetime import UTC, datetime
from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.schemas import TransactionCreate
from tests.factories import make_payload


def test_normalises_codes_category_and_timestamp() -> None:
    payload = TransactionCreate.model_validate(
        make_payload(
            currency="zar",
            country=" za ",
            merchant_category="Gift Cards",
            occurred_at="2026-11-30T14:00:00+02:00",
        )
    )

    assert payload.currency == "ZAR"
    assert payload.country == "ZA"
    assert payload.merchant_category == "gift_cards"
    assert payload.occurred_at == datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
    assert payload.occurred_at.tzinfo is UTC


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("amount", "0"),
        ("amount", "-5"),
        ("amount", "1.001"),
        ("currency", "RAND"),
        ("country", "ZAF"),
        ("channel", "carrier_pigeon"),
        ("merchant_category", "bad/category"),
        ("occurred_at", "2026-11-30T12:00:00"),
        ("transaction_id", ""),
    ],
)
def test_rejects_invalid_fields(field: str, value: str) -> None:
    with pytest.raises(ValidationError) as excinfo:
        TransactionCreate.model_validate(make_payload(**{field: value}))

    assert excinfo.value.errors()[0]["loc"] == (field,)


def test_rejects_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        TransactionCreate.model_validate(make_payload(unexpected="value"))


def test_accepts_numeric_amount() -> None:
    assert TransactionCreate.model_validate(make_payload(amount=12.5)).amount == Decimal("12.5")


def test_settings_reject_inverted_risk_thresholds() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, risk_medium_threshold=70, risk_high_threshold=60)
