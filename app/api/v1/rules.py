from fastapi import APIRouter

from app.api.deps import RuleEngineDep
from app.rules import FraudRule
from app.schemas import RuleRead

router = APIRouter(prefix="/rules", tags=["rules"])


@router.get("", response_model=list[RuleRead], summary="List the active fraud rules")
def list_rules(rule_engine: RuleEngineDep) -> tuple[FraudRule, ...]:
    return rule_engine.rules
