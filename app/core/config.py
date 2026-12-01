from decimal import Decimal
from functools import lru_cache

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application configuration, loaded from environment variables (and an optional `.env`).

    Collection-valued settings are parsed as JSON, e.g. `HIGH_RISK_CATEGORIES='["gambling"]'`.
    """

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "fraud-rule-engine"
    environment: str = "local"
    log_level: str = "INFO"
    access_log_enabled: bool = Field(
        default=True, description="Log successful requests; 4xx/5xx are always logged."
    )

    database_url: str = "postgresql+psycopg://fraud:fraud@localhost:5432/fraud"
    db_pool_size: int = Field(default=10, ge=1)
    db_max_overflow: int = Field(default=10, ge=0)
    db_pool_timeout_seconds: float = Field(default=5, gt=0)
    db_pool_recycle_seconds: int = Field(default=1800, ge=60)
    db_connect_timeout_seconds: int = Field(default=5, ge=1)
    db_statement_timeout_ms: int = Field(default=5000, ge=100)
    db_lock_timeout_ms: int = Field(
        default=1000,
        ge=10,
        description="Max wait for a lock (notably the per-account lock). Kept short so a burst "
        "on one hot account fails fast with a retryable 503 instead of tying up the pool.",
    )
    db_echo: bool = False

    threadpool_size: int | None = Field(
        default=None,
        ge=1,
        description="Worker threads for sync endpoints. Defaults to the DB pool capacity so "
        "requests queue for a thread rather than time out waiting for a connection.",
    )
    max_request_body_bytes: int = Field(default=1_048_576, ge=1024)

    otel_enabled: bool = False
    otel_exporter_otlp_endpoint: str = "http://localhost:4318"
    otel_sample_ratio: float = Field(default=1.0, ge=0, le=1)

    disabled_rules: set[str] = Field(default_factory=set)

    high_amount_threshold: Decimal = Field(default=Decimal("10000"), gt=0)
    high_amount_currency_thresholds: dict[str, Decimal] = Field(
        default_factory=dict,
        description='Per-currency overrides, e.g. {"USD": "1000", "JPY": "150000"}.',
    )

    high_risk_categories: set[str] = Field(
        default_factory=lambda: {"gambling", "crypto", "gift_cards", "money_transfer"}
    )
    high_risk_countries: set[str] = Field(default_factory=lambda: {"KP", "IR", "SY", "CU"})

    velocity_max_transactions: int = Field(default=5, ge=1)
    velocity_window_minutes: int = Field(default=10, ge=1)

    geo_velocity_window_minutes: int = Field(default=60, ge=1)

    amount_deviation_multiplier: Decimal = Field(default=Decimal("5"), gt=1)
    amount_deviation_lookback_days: int = Field(default=30, ge=1)
    amount_deviation_min_history: int = Field(default=5, ge=1)

    risk_medium_threshold: int = Field(default=30, ge=1, le=100)
    risk_high_threshold: int = Field(default=60, ge=1, le=100)

    @property
    def effective_threadpool_size(self) -> int:
        return self.threadpool_size or self.db_pool_size + self.db_max_overflow

    @field_validator("high_risk_categories")
    @classmethod
    def _normalise_categories(cls, value: set[str]) -> set[str]:
        return {category.strip().lower() for category in value}

    @field_validator("high_risk_countries")
    @classmethod
    def _normalise_countries(cls, value: set[str]) -> set[str]:
        return {country.strip().upper() for country in value}

    @field_validator("high_amount_currency_thresholds")
    @classmethod
    def _normalise_currency_thresholds(cls, value: dict[str, Decimal]) -> dict[str, Decimal]:
        normalised = {currency.strip().upper(): threshold for currency, threshold in value.items()}
        if any(threshold <= 0 for threshold in normalised.values()):
            raise ValueError("high_amount_currency_thresholds values must be positive")
        return normalised

    @model_validator(mode="after")
    def _check_consistency(self) -> "Settings":
        if self.risk_medium_threshold >= self.risk_high_threshold:
            raise ValueError("risk_medium_threshold must be lower than risk_high_threshold")
        if self.db_lock_timeout_ms >= self.db_statement_timeout_ms:
            raise ValueError("db_lock_timeout_ms must be lower than db_statement_timeout_ms")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
