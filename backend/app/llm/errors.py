from enum import StrEnum


class ErrorCode(StrEnum):
    NOT_CONFIGURED = "LLM_NOT_CONFIGURED"
    AUTHENTICATION = "LLM_AUTHENTICATION_FAILED"
    RATE_LIMIT = "LLM_RATE_LIMITED"
    TIMEOUT = "LLM_TIMEOUT"
    NETWORK = "LLM_NETWORK_ERROR"
    UNAVAILABLE = "LLM_UNAVAILABLE"
    REJECTED = "LLM_REQUEST_REJECTED"
    MALFORMED_RESPONSE = "LLM_MALFORMED_RESPONSE"
    INVALID_OUTPUT = "LLM_INVALID_OUTPUT"
    CALL_LIMIT = "LLM_CALL_BUDGET_EXHAUSTED"
    DEADLINE = "DEADLINE_EXCEEDED"


class LLMError(Exception):
    """Only fixed codes cross this boundary, never HTTP bodies or SDK exceptions."""

    def __init__(self, code: ErrorCode, *, request_id: str | None = None):
        self.code = code
        self.request_id = request_id
        super().__init__(code.value)

    @property
    def retryable(self) -> bool:
        return self.code in (
            ErrorCode.RATE_LIMIT, ErrorCode.TIMEOUT, ErrorCode.NETWORK, ErrorCode.UNAVAILABLE,
        )
