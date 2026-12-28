from fastapi import APIRouter, HTTPException, status
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.core.database import engine

router = APIRouter(tags=["health"])


@router.get("/health/live", summary="Liveness probe")
def live() -> dict[str, str]:
    """Return process liveness without depending on external services."""
    return {"status": "alive"}


def get_database_readiness_checks() -> dict[str, str]:
    """Check PostgreSQL connectivity and the required pgvector extension."""
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
            vector_enabled = connection.execute(
                text(
                    "SELECT EXISTS ("
                    "SELECT 1 FROM pg_extension WHERE extname = 'vector'"
                    ")"
                )
            ).scalar_one()

        return {
            "database": "connected",
            "pgvector": "enabled" if vector_enabled else "missing",
        }
    except SQLAlchemyError:
        # Do not leak connection details, credentials or driver exceptions.
        return {"database": "unavailable", "pgvector": "not_checked"}


@router.get("/health/ready", summary="Readiness probe")
def ready() -> dict[str, object]:
    """Report ready only when PostgreSQL and pgvector are available."""
    checks = get_database_readiness_checks()
    if checks["database"] != "connected" or checks["pgvector"] != "enabled":
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"status": "not_ready", "checks": checks},
        )

    return {"status": "ready", "checks": checks}
