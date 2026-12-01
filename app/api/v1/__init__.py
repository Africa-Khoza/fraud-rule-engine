from fastapi import APIRouter

from app.api.v1 import rules, transactions

router = APIRouter(prefix="/api/v1")
router.include_router(transactions.router)
router.include_router(rules.router)
