import logging

from fastapi import APIRouter, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.api.deps import SessionDep
from app.core.metrics import render_latest
from app.schemas import HealthStatus

logger = logging.getLogger(__name__)

router = APIRouter(tags=["operations"])


# Liveness and metrics are async so they run on the event loop, not in the worker thread pool:
# under overload every pool thread is busy with (or queued behind) database work, and probes or
# scrapes queued behind it would time out, reporting a healthy-but-busy instance as dead and
# blanking its metrics exactly when they are needed.
@router.get("/health/live", response_model=HealthStatus, summary="Liveness probe")
async def liveness() -> HealthStatus:
    return HealthStatus(status="ok")


@router.get(
    "/health/ready",
    response_model=HealthStatus,
    summary="Readiness probe: can this instance reach the database?",
    responses={status.HTTP_503_SERVICE_UNAVAILABLE: {"model": HealthStatus}},
)
def readiness(session: SessionDep) -> HealthStatus | JSONResponse:
    if not _database_reachable(session):
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content=HealthStatus(status="unavailable").model_dump(),
        )
    return HealthStatus(status="ok")


def _database_reachable(session: Session) -> bool:
    try:
        session.execute(text("SELECT 1"))
    except SQLAlchemyError:
        logger.warning("readiness check failed: database unavailable", exc_info=True)
        return False
    return True


@router.get("/metrics", include_in_schema=False)
async def metrics() -> Response:
    body, content_type = render_latest()
    return Response(content=body, media_type=content_type)
