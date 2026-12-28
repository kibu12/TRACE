from typing import Annotated

from fastapi import Depends, HTTPException

from app.core.config import Settings, get_settings


def current_subject(settings: Annotated[Settings, Depends(get_settings)]) -> str:
    if settings.app_env == "development":
        return "development:local"
    raise HTTPException(503, detail={"code": "AUTH_NOT_CONFIGURED"})
