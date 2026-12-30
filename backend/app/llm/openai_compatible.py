"""Synchronous chat-completions adapter. No network activity during construction."""

import httpx
from pydantic import BaseModel, ConfigDict, Field

from app.core.config import LLMSettings
from app.llm.base import CallMetadata, ModelRequest, ModelResponse, Usage, decode_json
from app.llm.errors import ErrorCode, LLMError


class _WireModel(BaseModel):
    # Providers add fields such as service tier. Only retain the fields we consume.
    model_config = ConfigDict(strict=True, hide_input_in_errors=True)


class _Message(_WireModel):
    content: str


class _Choice(_WireModel):
    message: _Message
    finish_reason: str | None = None


class _Completion(_WireModel):
    id: str | None = None
    model: str | None = None
    choices: list[_Choice] = Field(min_length=1, max_length=1)
    usage: dict[str, object] | None = None


def _parse(response: httpx.Response) -> ModelResponse:
    try:
        completion = _Completion.model_validate(decode_json(response.content))
        choice = completion.choices[0]
        if choice.finish_reason not in (None, "stop"):
            raise ValueError("Incomplete generation")
        counts = {
            key: value for key, value in (completion.usage or {}).items()
            if key in Usage.model_fields and value is not None
        }
        return ModelResponse(
            content=choice.message.content,
            metadata=CallMetadata(
                model_id=completion.model,
                request_id=response.headers.get("x-request-id"),
                response_id=completion.id,
                usage=Usage.model_validate(counts) if counts else None,
            ),
        )
    except (ValueError, RecursionError):
        raise LLMError(
            ErrorCode.MALFORMED_RESPONSE, request_id=response.headers.get("x-request-id"),
        ) from None


def _status_error(status: int) -> ErrorCode:
    if status in (401, 403):
        return ErrorCode.AUTHENTICATION
    if status == 429:
        return ErrorCode.RATE_LIMIT
    if status in (408, 504):
        return ErrorCode.TIMEOUT
    if status in (500, 502, 503):
        return ErrorCode.UNAVAILABLE
    return ErrorCode.REJECTED


class OpenAICompatible:
    def __init__(
        self, settings: LLMSettings | None = None, *, transport: httpx.BaseTransport | None = None,
    ):
        try:
            config = settings or LLMSettings()
            base = httpx.URL(config.base_url)
        except (httpx.InvalidURL, ValueError):
            raise LLMError(ErrorCode.NOT_CONFIGURED) from None
        key = config.api_key.get_secret_value()
        if (
            config.provider != "openai_compatible"
            or not key or not key.isascii() or not key.isprintable() or any(c.isspace() for c in key)
            or not base.host or base.userinfo or base.query or base.fragment
            or not (base.scheme == "https" or (
                base.scheme == "http" and base.host in ("localhost", "127.0.0.1", "::1")
            ))
        ):
            raise LLMError(ErrorCode.NOT_CONFIGURED)
        self._settings = config
        self._endpoint = str(base).rstrip("/") + "/chat/completions"
        self._transport = transport

    @property
    def model_id(self) -> str:
        return self._settings.model

    def generate(self, request: ModelRequest) -> ModelResponse:
        config = self._settings
        payload: dict[str, object] = {
            "model": config.model,
            "messages": [
                {"role": "system", "content": request.system},
                {"role": "user", "content": request.user},
            ],
            "response_format": {"type": "json_object"},
            "max_tokens": min(
                config.max_output_tokens, request.max_output_tokens or config.max_output_tokens,
            ),
        }
        if request.response_schema is not None:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "response", "strict": True, "schema": request.response_schema},
            }
        if request.temperature is not None:
            payload["temperature"] = request.temperature
        try:
            with httpx.Client(
                transport=self._transport, trust_env=False, follow_redirects=False,
                timeout=min(config.timeout_seconds, request.timeout_seconds),
            ) as client:
                response = client.post(
                    self._endpoint, json=payload,
                    headers={"Authorization": f"Bearer {config.api_key.get_secret_value()}"},
                )
        except httpx.TimeoutException:
            raise LLMError(ErrorCode.TIMEOUT) from None
        except (httpx.ConnectError, httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError):
            raise LLMError(ErrorCode.NETWORK) from None
        except httpx.DecodingError:
            raise LLMError(ErrorCode.MALFORMED_RESPONSE) from None
        except httpx.HTTPError:
            raise LLMError(ErrorCode.REJECTED) from None
        if not response.is_success:
            raise LLMError(
                _status_error(response.status_code), request_id=response.headers.get("x-request-id"),
            )
        return _parse(response)
