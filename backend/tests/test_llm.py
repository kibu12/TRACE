import json
import logging
import traceback
from uuid import uuid4

import httpx
import pytest

from app.core.config import ExecutionLimits, LLMSettings
from app.llm.base import ModelRequest, ModelSession
from app.llm.errors import ErrorCode, LLMError
from app.llm.openai_compatible import OpenAICompatible


@pytest.fixture
def config():
    return {
        "provider": "openai_compatible", "base_url": "https://provider.invalid/v1/",
        "model": "offline-model", "api_key": "unit-test-marker",
        "timeout_seconds": 8, "max_output_tokens": 321,
    }


@pytest.fixture
def request_data():
    return ModelRequest(system="Return JSON.", user='{"user":"data"}', timeout_seconds=3)


def adapter(config, handler):
    return OpenAICompatible(
        LLMSettings(_env_file=None, **config), transport=httpx.MockTransport(handler),
    )


def completion(**extra):
    return {"choices": [{"message": {"content": '{"ok":true}'}, "finish_reason": "stop"}], **extra}


def test_json_request_usage_and_identifiers(config, request_data):
    def handler(request):
        assert request.method == "POST" and str(request.url) == "https://provider.invalid/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer " + config["api_key"]
        assert request.extensions["timeout"]["read"] == 3
        assert json.loads(request.content) == {
            "model": "offline-model", "messages": [
                {"role": "system", "content": request_data.system},
                {"role": "user", "content": request_data.user},
            ],
            "response_format": {"type": "json_object"}, "max_tokens": 321,
        }
        return httpx.Response(200, headers={"x-request-id": "req1"}, json=completion(
            id="resp1", usage={"prompt_tokens": 13, "completion_tokens": 3, "total_tokens": 16},
        ))

    result = adapter(config, handler).generate(request_data)
    assert json.loads(result.content) == {"ok": True}
    assert result.metadata.request_id == "req1" and result.metadata.response_id == "resp1"
    assert result.metadata.usage.model_dump() == {
        "prompt_tokens": 13, "completion_tokens": 3, "total_tokens": 16,
    }


def test_no_fabricated_usage_or_ids(config, request_data):
    result = adapter(config, lambda _: httpx.Response(200, json=completion())).generate(request_data)
    assert result.metadata.model_dump(exclude_none=True) == {}
    response = completion(usage={"prompt_tokens": 0, "details": {}})
    other = adapter(config, lambda _: httpx.Response(200, json=response)).generate(request_data)
    assert other.metadata.usage.model_dump(exclude_none=True) == {"prompt_tokens": 0}


@pytest.mark.parametrize("status,code", [
    (401, ErrorCode.AUTHENTICATION), (403, ErrorCode.AUTHENTICATION),
    (429, ErrorCode.RATE_LIMIT), (503, ErrorCode.UNAVAILABLE), (504, ErrorCode.TIMEOUT),
    (400, ErrorCode.REJECTED), (307, ErrorCode.REJECTED),
])
def test_http_errors_are_sanitized(config, request_data, status, code, caplog):
    caplog.set_level(logging.DEBUG)
    secret = config["api_key"]

    def handler(request):
        return httpx.Response(status, headers={"Location": "https://other.invalid"}, text=secret)

    provider = adapter(config, handler)
    with pytest.raises(LLMError) as caught:
        provider.generate(request_data)
    assert caught.value.code == code
    text = caplog.text + repr(provider) + repr(LLMSettings(**config)) + repr(caught.value)
    assert secret not in text and "authorization" not in text.lower()


@pytest.mark.parametrize("error,code", [
    (httpx.ReadTimeout, ErrorCode.TIMEOUT), (httpx.ConnectTimeout, ErrorCode.TIMEOUT),
    (httpx.ConnectError, ErrorCode.NETWORK), (httpx.ReadError, ErrorCode.NETWORK),
])
def test_transport_failure_hides_exception(config, request_data, error, code, caplog):
    def handler(request):
        raise error("Authorization: Bearer " + config["api_key"])

    with pytest.raises(LLMError) as caught:
        adapter(config, handler).generate(request_data)
    assert caught.value.code == code
    rendered = "".join(traceback.format_exception(caught.value))
    assert config["api_key"] not in rendered + caplog.text


@pytest.mark.parametrize("body", [
    "not json", "null", "{}", '{"choices":[]}', '{"choices":[{"message":{"content":4}}]}',
    '{"choices":[{"message":{"content":"{}"},"finish_reason":"length"}]}',
    json.dumps(completion(usage={"prompt_tokens": "42"})),
    json.dumps(completion(usage={"total_tokens": -1})),
])
def test_invalid_wire_response(config, request_data, body):
    with pytest.raises(LLMError) as caught:
        adapter(config, lambda _: httpx.Response(200, text=body)).generate(request_data)
    assert caught.value.code == ErrorCode.MALFORMED_RESPONSE


@pytest.mark.parametrize("change", [
    {"provider": "unsupported"}, {"base_url": "ftp://example.invalid"},
    {"base_url": "https://user:password@example.invalid/v1"},
    {"base_url": "https://example.invalid/?token=secret"}, {"base_url": "not a URL"},
    {"base_url": "http://remote.invalid"}, {"api_key": ""},
])
def test_reject_invalid_configuration_before_request(config, change):
    with pytest.raises(LLMError) as caught:
        adapter({**config, **change}, lambda _: pytest.fail("unexpected HTTP"))
    assert caught.value.code == ErrorCode.NOT_CONFIGURED


def test_environment_config_and_missing_credentials(config, monkeypatch, request_data):
    monkeypatch.setitem(LLMSettings.model_config, "env_file", None)
    for key, value in config.items():
        monkeypatch.setenv("LLM_" + key.upper(), str(value))
    monkeypatch.delenv("LLM_API_KEY")
    with pytest.raises(LLMError, match="LLM_NOT_CONFIGURED"):
        OpenAICompatible(transport=httpx.MockTransport(lambda _: pytest.fail("unexpected HTTP")))
    monkeypatch.setenv("LLM_API_KEY", config["api_key"])
    monkeypatch.setenv("LLM_MODEL", "   ")
    with pytest.raises(LLMError, match="LLM_NOT_CONFIGURED"):
        OpenAICompatible(transport=httpx.MockTransport(lambda _: pytest.fail("unexpected HTTP")))
    monkeypatch.setenv("LLM_MODEL", config["model"])
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "1.5")

    def handler(request):
        assert request.extensions["timeout"]["read"] == 1.5
        return httpx.Response(200, json=completion())

    provider = OpenAICompatible(transport=httpx.MockTransport(handler))
    assert provider.model_id == config["model"]
    provider.generate(request_data)


def test_real_adapter_retries_once_and_charges_every_attempt(config):
    statuses = iter([429, 200])
    metadata = []

    def handler(request):
        status = next(statuses)
        assert json.loads(request.content)["max_tokens"] == 24
        return httpx.Response(status, headers={"x-request-id": f"attempt-{status}"}, json=completion())

    provider = adapter(config, handler)
    session = ModelSession(
        uuid4(), provider, ExecutionLimits(), remaining_calls=2, remaining_seconds=10,
        sleep=lambda _: None,
    )
    response = session.generate("Return JSON", "{}", max_output_tokens=24, on_metadata=metadata.append)
    assert response.content == '{"ok":true}'
    assert [item.request_id for item in metadata] == ["attempt-429", "attempt-200"]
    assert session.remaining_calls == 0
    with pytest.raises(LLMError, match="LLM_CALL_BUDGET_EXHAUSTED"):
        session.generate("Return JSON", "{}")


def test_invalid_session_rejected_before_call(config):
    provider = adapter(config, lambda _: pytest.fail("unexpected HTTP"))
    with pytest.raises(ValueError, match="session identifier"):
        ModelSession("invalid", provider, ExecutionLimits(), remaining_calls=1, remaining_seconds=10)
