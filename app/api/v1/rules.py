from fastapi import APIRouter

from app.api.deps import RuleEngineDep
from app.schemas import RuleRead

router = APIRouter(prefix="/rules", tags=["rules"])


@router.get("", response_model=list[RuleRead], summary="List the active fraud rules")
def list_rules(rule_engine: RuleEngineDep) -> list[RuleRead]:
    return [
        RuleRead(
            name=rule.name,
            description=rule.description,
            severity=rule.severity,
            score=rule.score,
            parameters=dict(rule.parameters),
        )
        for rule in rule_engine.rules
    ]
