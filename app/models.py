import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.time import utcnow
from app.db.base import Base


class Transaction(Base):
    __tablename__ = "transactions"
    __table_args__ = (
        Index("ix_transactions_account_id_occurred_at", "account_id", "occurred_at"),
        Index(
            "ix_transactions_account_id_merchant_category_occurred_at",
            "account_id",
            "merchant_category",
            "occurred_at",
        ),
        Index("ix_transactions_occurred_at_id", "occurred_at", "id"),
        Index(
            "ix_transactions_flagged_occurred_at_id",
            "occurred_at",
            "id",
            postgresql_where=text("is_flagged"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    transaction_id: Mapped[str] = mapped_column(String(64), unique=True)
    account_id: Mapped[str] = mapped_column(String(64))
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    currency: Mapped[str] = mapped_column(String(3))
    merchant_name: Mapped[str] = mapped_column(String(255))
    merchant_category: Mapped[str] = mapped_column(String(64), index=True)
    channel: Mapped[str] = mapped_column(String(32))
    country: Mapped[str] = mapped_column(String(2))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    risk_score: Mapped[int] = mapped_column(Integer)
    risk_level: Mapped[str] = mapped_column(String(16), index=True)
    is_flagged: Mapped[bool] = mapped_column(Boolean)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, server_default=func.now()
    )

    flags: Mapped[list["FraudFlag"]] = relationship(
        back_populates="transaction",
        cascade="all, delete-orphan",
        lazy="selectin",
        order_by=lambda: [FraudFlag.score.desc(), FraudFlag.rule_name],
    )


class FraudFlag(Base):
    __tablename__ = "fraud_flags"
    __table_args__ = (
        UniqueConstraint(
            "transaction_pk", "rule_name", name="uq_fraud_flags_transaction_pk_rule_name"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    transaction_pk: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("transactions.id", ondelete="CASCADE")
    )
    rule_name: Mapped[str] = mapped_column(String(64), index=True)
    severity: Mapped[str] = mapped_column(String(16))
    score: Mapped[int] = mapped_column(Integer)
    reason: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, server_default=func.now()
    )

    transaction: Mapped[Transaction] = relationship(back_populates="flags")
