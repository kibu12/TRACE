"""One budgeted regeneration from original input. Never echo rejected completions."""

import json
from collections.abc import Callable
from typing import TypeVar

from app.llm.base import CallMetadata, Contract, ModelSession, decode_json
from app.llm.errors import ErrorCode, LLMError

T = TypeVar("T", bound=Contract)


def user_data(data: dict) -> str:
    # Escape delimiters in JSON so passages cannot introduce chat-template tokens.
    return json.dumps(data, allow_nan=False, ensure_ascii=False).replace("<", "\\u003c")


def structured(
    session: ModelSession, calls: list[CallMetadata], *, system: str,
    data: dict, schema: type[T], validate: Callable[[T], None] | None = None,
) -> T:
    user = user_data(data)
    for repair in (False, True):
        reply = session.generate(
            system + (" Regenerate valid JSON. Copy quoted text exactly, without ellipses."
                      if repair else ""),
            user, retry=not repair, on_metadata=calls.append, temperature=0,
            response_schema=schema.model_json_schema(), max_output_tokens=1536,
        )
        if reply.metadata.model_id not in (None, session.provider.model_id):
            raise LLMError(ErrorCode.MALFORMED_RESPONSE)
        try:
            result = schema.model_validate(decode_json(reply.content))
            if validate:
                validate(result)
            return result
        except (ValueError, RecursionError):
            continue
    raise LLMError(ErrorCode.INVALID_OUTPUT)
