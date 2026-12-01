from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Path, Query, Response, status

from app.api.deps import TransactionServiceDep
from app.core.time import ensure_utc
from app.repositories import InvalidCursorError, PageCursor, TransactionFilters
from app.rules import RiskLevel
from app.schemas import (
    BatchItemRead,
    TransactionBatchCreate,
    TransactionBatchRead,
    TransactionCreate,
    TransactionPage,
    TransactionRead,
)

router = APIRouter(prefix="/transactions", tags=["transactions"])

_ERROR: dict[str, Any] = {
    "content": {
        "application/json": {
            "schema": {"type": "object", "properties": {"detail": {"type": "string"}}}
        }
    }
}
_UNAVAILABLE: dict[str, Any] = {
    **_ERROR,
    "description": "Transient dependency failure. Safe to retry after `Retry-After` seconds.",
}


@router.post(
    "",
    response_model=TransactionRead,
    status_code=status.HTTP_201_CREATED,
    summary="Ingest a transaction event and evaluate it against the fraud rules",
    responses={
        status.HTTP_200_OK: {
            "model": TransactionRead,
            "description": "Identical event was already processed; the stored result is returned.",
        },
        status.HTTP_409_CONFLICT: {
            **_ERROR,
            "description": "transaction_id already used for a different event.",
        },
        status.HTTP_503_SERVICE_UNAVAILABLE: _UNAVAILABLE,
    },
)
def ingest_transaction(
    payload: TransactionCreate, response: Response, service: TransactionServiceDep
) -> TransactionRead:
    transaction, created = service.process(payload)
    if not created:
        response.status_code = status.HTTP_200_OK
    return TransactionRead.model_validate(transaction)


@router.post(
    "/batch",
    response_model=TransactionBatchRead,
    summary="Ingest up to 100 transaction events in one call",
    description=(
        "Events are processed in order and each is committed independently, so a conflict on "
        "one item does not affect the others. The response has one result per input item. On "
        "a 503 some items may already be stored; retrying the whole batch is safe."
    ),
    responses={status.HTTP_503_SERVICE_UNAVAILABLE: _UNAVAILABLE},
)
def ingest_transaction_batch(
    payload: TransactionBatchCreate, service: TransactionServiceDep
) -> TransactionBatchRead:
    results = service.process_batch(payload.transactions)
    return TransactionBatchRead(
        results=[
            BatchItemRead(
                transaction_id=result.transaction_id,
                outcome=result.outcome,
                transaction=(
                    TransactionRead.model_validate(result.transaction)
                    if result.transaction is not None
                    else None
                ),
                detail=result.detail,
            )
            for result in results
        ]
    )


@router.get(
    "",
    response_model=TransactionPage,
    summary="Search processed transactions, newest first, with cursor pagination",
)
def list_transactions(
    service: TransactionServiceDep,
    account_id: Annotated[str | None, Query(max_length=64)] = None,
    is_flagged: bool | None = None,
    risk_level: RiskLevel | None = None,
    merchant_category: Annotated[str | None, Query(max_length=64)] = None,
    rule_name: Annotated[
        str | None, Query(max_length=64, description="Only transactions flagged by this rule.")
    ] = None,
    occurred_from: Annotated[datetime | None, Query(description="Inclusive, ISO 8601.")] = None,
    occurred_to: Annotated[datetime | None, Query(description="Inclusive, ISO 8601.")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    cursor: Annotated[
        str | None, Query(max_length=256, description="`next_cursor` from the previous page.")
    ] = None,
) -> TransactionPage:
    occurred_from = ensure_utc(occurred_from) if occurred_from else None
    occurred_to = ensure_utc(occurred_to) if occurred_to else None
    if occurred_from and occurred_to and occurred_from > occurred_to:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="occurred_from must not be after occurred_to",
        )
    try:
        after = PageCursor.decode(cursor) if cursor else None
    except InvalidCursorError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc

    filters = TransactionFilters(
        account_id=account_id,
        is_flagged=is_flagged,
        risk_level=risk_level.value if risk_level else None,
        merchant_category=merchant_category.lower() if merchant_category else None,
        rule_name=rule_name,
        occurred_from=occurred_from,
        occurred_to=occurred_to,
    )
    items, next_cursor = service.search(filters, limit=limit, after=after)
    return TransactionPage(
        items=[TransactionRead.model_validate(item) for item in items],
        next_cursor=next_cursor.encode() if next_cursor else None,
    )


@router.get(
    "/{transaction_id}",
    response_model=TransactionRead,
    summary="Get a processed transaction and its fraud flags",
    responses={status.HTTP_404_NOT_FOUND: _ERROR},
)
def get_transaction(
    transaction_id: Annotated[str, Path(min_length=1, max_length=64)],
    service: TransactionServiceDep,
) -> TransactionRead:
    transaction = service.get(transaction_id)
    if transaction is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Transaction '{transaction_id}' not found",
        )
    return TransactionRead.model_validate(transaction)
