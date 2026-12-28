from fastapi import APIRouter

router = APIRouter(tags=["health"])


@router.get("/health/live", summary="Liveness probe")
async def live() -> dict[str, str]:
    """Return process liveness without depending on external services."""
    return {"status": "alive"}


@router.get("/health/ready", summary="Readiness probe")
async def ready() -> dict[str, str]:
    """Initial readiness endpoint.

    Database connectivity will be checked here when the persistence layer
    and connection lifecycle are introduced.
    """
    return {"status": "ready", "checks": "not_yet_configured"}
