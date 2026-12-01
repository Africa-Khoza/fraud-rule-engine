from collections.abc import Iterator
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.orm import Session

from app.rules import RuleEngine
from app.services import TransactionService


def get_session(request: Request) -> Iterator[Session]:
    session: Session = request.app.state.session_factory()
    try:
        yield session
    finally:
        session.close()


def get_rule_engine(request: Request) -> RuleEngine:
    engine: RuleEngine = request.app.state.rule_engine
    return engine


SessionDep = Annotated[Session, Depends(get_session)]
RuleEngineDep = Annotated[RuleEngine, Depends(get_rule_engine)]


def get_transaction_service(session: SessionDep, rule_engine: RuleEngineDep) -> TransactionService:
    return TransactionService(session, rule_engine)


TransactionServiceDep = Annotated[TransactionService, Depends(get_transaction_service)]
