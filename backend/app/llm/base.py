import json
import time
from collections.abc import Callable
from threading import Lock
from typing import Any, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, PositiveFloat, PositiveInt

from app.core.config import ExecutionLimits
from app.llm.errors import ErrorCode, LLMError


class Contract(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, frozen=True, allow_inf_nan=False, hide_input_in_errors=True,
    )


class ModelRequest(Contract):
    system: str = Field(min_length=1, repr=False)
    user: str = Field(min_length=1, repr=False)
    timeout_seconds: PositiveFloat
    max_output_tokens: PositiveInt | None = None
    response_schema: dict[str, Any] | None = None
    temperature: float | None = Field(default=None, ge=0, le=2)


class Usage(Contract):
    prompt_tokens: NonNegativeInt | None = None
    completion_tokens: NonNegativeInt | None = None
    total_tokens: NonNegativeInt | None = None


class CallMetadata(Contract):
    model_id: str | None = None
    request_id: str | None = None
    response_id: str | None = None
    usage: Usage | None = None


class ModelResponse(Contract):
    # Keep text until the agent validates it. Invalid JSON may need one repair.
    content: str = Field(repr=False)
    metadata: CallMetadata = CallMetadata()


class Provider(Protocol):
    @property
    def model_id(self) -> str: ...

    def generate(self, request: ModelRequest) -> ModelResponse:
        """One JSON generation attempt. Retry policy belongs to ModelSession."""
        ...


def decode_json(text: str | bytes) -> Any:
    """Reject duplicate object keys and non-JSON constants instead of losing data."""
    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("Duplicate JSON key")
        return result

    def invalid(_: str) -> None:
        raise ValueError("Invalid JSON constant")

    return json.loads(text, object_pairs_hook=unique, parse_constant=invalid)


class ModelSession:
    """Share one instance across calls for a session's active execution window."""

    def __init__(
        self, session_id: UUID, provider: Provider, limits: ExecutionLimits, *,
        remaining_calls: int, remaining_seconds: float,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        if not isinstance(session_id, UUID):
            raise ValueError("Invalid session identifier")
        if type(remaining_calls) is not int or remaining_calls < 0:
            raise ValueError("Invalid remaining call count")
        if type(remaining_seconds) not in (int, float) or not 0 <= remaining_seconds < float("inf"):
            raise ValueError("Invalid remaining time")
        self.session_id = session_id
        self.provider = provider
        self.limits = limits
        self._clock = clock
        self._sleep = sleep
        self._lock = Lock()
        self._calls = min(remaining_calls, limits.max_llm_calls)
        self._deadline = clock() + min(remaining_seconds, limits.active_deadline_seconds)

    @property
    def remaining_calls(self) -> int:
        with self._lock:
            return self._calls

    def _time_left(self) -> float:
        seconds = self._deadline - self._clock()
        if seconds <= 0:
            raise LLMError(ErrorCode.DEADLINE)
        return seconds

    def _reserve(self) -> float:
        with self._lock:
            seconds = self._time_left()
            if not self._calls:
                raise LLMError(ErrorCode.CALL_LIMIT)
            self._calls -= 1
            return min(seconds, self.limits.call_timeout_seconds)

    def generate(
        self, system: str, user: str, *, retry: bool = True,
        max_output_tokens: int | None = None,
        response_schema: dict[str, Any] | None = None,
        temperature: float | None = None,
        on_metadata: Callable[[CallMetadata], None] | None = None,
    ) -> ModelResponse:
        """At most two attempts. Failed calls, retries and repairs all consume budget."""
        while True:
            request = ModelRequest(
                system=system, user=user, timeout_seconds=self._reserve(),
                max_output_tokens=max_output_tokens,
                response_schema=response_schema, temperature=temperature,
            )
            try:
                response = self.provider.generate(request)
            except LLMError as exc:
                if on_metadata and exc.request_id:
                    on_metadata(CallMetadata(request_id=exc.request_id))
                if not retry or not exc.retryable or not self.remaining_calls:
                    raise
                if self._time_left() <= 0.5:
                    raise
                retry = False
                self._sleep(0.5)
                continue
            if on_metadata:
                on_metadata(response.metadata)
            self._time_left()  # Discard late output even if the transport returned normally.
            return response
