import hashlib
import json
from collections.abc import Callable

from fastapi import HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models import IdempotencyRecord
from app.services.state import Conflict


def mutate(
    db: Session, subject: str, route: str, key: str, body: BaseModel,
    status: int, operation: Callable[[], BaseModel],
) -> JSONResponse:
    """Reserve a key and commit its response together with the business writes."""
    encoded = json.dumps(body.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(encoded.encode()).hexdigest()
    identity = dict(owner_subject=subject, route_key=route, idempotency_key=key)

    with db.begin():
        # A concurrent insert waits for commit or rollback. Under READ COMMITTED the
        # next SELECT sees the winner's complete snapshot, never the placeholder.
        reserved = db.scalar(
            insert(IdempotencyRecord).values(
                **identity, payload_hash=digest, response_status=0, response_json={},
            ).on_conflict_do_nothing(constraint="uq_idempotency_owner_route_key")
            .returning(IdempotencyRecord.id)
        )
        record = db.execute(select(IdempotencyRecord).filter_by(**identity)).scalar_one()
        if record.payload_hash != digest:
            raise HTTPException(409, detail={"code": "IDEMPOTENCY_KEY_REUSED"})
        if reserved is not None:
            try:
                with db.begin_nested():
                    record.response_json = operation().model_dump(mode="json")
            except Conflict as exc:
                status = 409
                record.response_json = {"detail": {"code": exc.code}}
            except HTTPException as exc:
                if exc.status_code >= 500:
                    raise
                status = exc.status_code
                record.response_json = {"detail": exc.detail}
            record.response_status = status
        return JSONResponse(record.response_json, status_code=record.response_status)
