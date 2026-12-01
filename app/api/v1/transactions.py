from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Response, status

from app.api.deps import TransactionServiceDep
from app.models import Transaction
from app.schemas import (
    ErrorRead,
    Identifier,
    TransactionBatchCreate,
    TransactionBatchRead,
    TransactionCreate,
    TransactionListParams,
    TransactionPage,
    TransactionRead,
    UnavailableRead,
)

# Handlers return ORM objects / service results; `response_model` maps them (from attributes).
router = APIRouter(prefix="/transactions", tags=["transactions"])

_UNAVAILABLE: dict[str, Any] = {
    "model": UnavailableRead,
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
            "model": ErrorRead,
            "description": "transaction_id already used for a different event.",
        },
        status.HTTP_503_SERVICE_UNAVAILABLE: _UNAVAILABLE,
    },
)
def ingest_transaction(
    payload: TransactionCreate, response: Response, service: TransactionServiceDep
) -> Transaction:
    transaction, created = service.process(payload)
    if not created:
        response.status_code = status.HTTP_200_OK
    return transaction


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
    return TransactionBatchRead.model_validate({"results": results})


@router.get(
    "",
    response_model=TransactionPage,
    summary="Search processed transactions, newest first, with cursor pagination",
)
def list_transactions(
    service: TransactionServiceDep,
    params: Annotated[TransactionListParams, Query()],
) -> TransactionPage:
    items, next_cursor = service.search(**params.model_dump())
    return TransactionPage(items=items, next_cursor=next_cursor)


@router.get(
    "/{transaction_id}",
    response_model=TransactionRead,
    summary="Get a processed transaction and its fraud flags",
    responses={status.HTTP_404_NOT_FOUND: {"model": ErrorRead}},
)
def get_transaction(transaction_id: Identifier, service: TransactionServiceDep) -> Transaction:
    transaction = service.get(transaction_id)
    if transaction is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, detail=f"Transaction '{transaction_id}' not found"
        )
    return transaction
