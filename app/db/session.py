from typing import Any

from sqlalchemy import Engine, create_engine, event, make_url
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import Settings
from app.core.metrics import DB_POOL_CAPACITY, DB_POOL_CHECKED_OUT


def build_engine(settings: Settings) -> Engine:
    url = make_url(settings.database_url)

    if url.get_backend_name() == "sqlite":
        kwargs: dict[str, Any] = {
            "connect_args": {"check_same_thread": False},
            "hide_parameters": True,
        }
        if url.database in (None, "", ":memory:"):
            kwargs["poolclass"] = StaticPool
        return create_engine(url, echo=settings.db_echo, **kwargs)

    engine = create_engine(
        url,
        echo=settings.db_echo,
        # Error messages (logged, and recorded on spans) would otherwise embed bound
        # parameters: account ids, amounts and merchant names.
        hide_parameters=True,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_timeout=settings.db_pool_timeout_seconds,
        pool_recycle=settings.db_pool_recycle_seconds,
        pool_pre_ping=True,
        connect_args={
            "connect_timeout": settings.db_connect_timeout_seconds,
            "application_name": settings.app_name,
            # Bound every statement so a slow or wedged database surfaces as a fast, retryable
            # 503 instead of piling up. Lock waits (the per-account advisory lock, or an insert
            # racing on the same transaction_id) get a much shorter bound: a waiter holds a
            # pooled connection and a worker thread, so a burst on one hot account must not be
            # able to starve every other account served by the same worker.
            "options": (
                f"-c statement_timeout={settings.db_statement_timeout_ms} "
                f"-c lock_timeout={settings.db_lock_timeout_ms}"
            ),
        },
    )
    _instrument_pool(engine)
    DB_POOL_CAPACITY.set(settings.db_pool_size + settings.db_max_overflow)
    return engine


def _instrument_pool(engine: Engine) -> None:
    @event.listens_for(engine, "checkout")
    def _on_checkout(*_: Any) -> None:
        DB_POOL_CHECKED_OUT.inc()

    @event.listens_for(engine, "checkin")
    def _on_checkin(*_: Any) -> None:
        DB_POOL_CHECKED_OUT.dec()


def build_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
