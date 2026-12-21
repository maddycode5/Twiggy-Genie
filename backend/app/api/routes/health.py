"""Health and readiness endpoints."""

from datetime import UTC, datetime

from fastapi import APIRouter, Response, status

from app.core.config import get_settings
from app.db.session import check_database_connection
from app.schemas.health import ComponentStatuses, HealthResponse, ReadinessResponse

router = APIRouter(tags=["health"])


@router.get("/health", response_model=HealthResponse, summary="Liveness check")
def health_check() -> HealthResponse:
    """Return service liveness metadata without requiring PostgreSQL."""
    settings = get_settings()
    return HealthResponse(
        status="ok",
        service="twiggy-genie-api",
        version=settings.app_version,
        environment=settings.app_env,
        timestamp=datetime.now(UTC),
        components=ComponentStatuses(
            api="ok",
            mcp_server="ok",
            agent="ok",
        ),
    )


@router.get("/health/ready", response_model=ReadinessResponse, summary="Readiness check")
def readiness_check(response: Response) -> ReadinessResponse:
    """Verify PostgreSQL connectivity for readiness probes."""
    settings = get_settings()
    db_ok = check_database_connection()
    if not db_ok:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return ReadinessResponse(
        status="ready" if db_ok else "not_ready",
        service="twiggy-genie-api",
        version=settings.app_version,
        database="reachable" if db_ok else "unreachable",
        timestamp=datetime.now(UTC),
    )
