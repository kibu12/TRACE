"""Offline coverage only. The live command is never launched by pytest."""

import json
from types import SimpleNamespace

import httpx
import pytest

from app import ollama_smoke as smoke
from app.core.config import ExecutionLimits, LLMSettings
from app.llm.errors import ErrorCode, LLMError


@pytest.fixture
def config():
    return LLMSettings(
        _env_file=None, provider="openai_compatible", base_url="http://localhost:11434/v1/",
        model="test:local", api_key="ollama", timeout_seconds=120, max_output_tokens=2048,
    )


def local_transport(replies, requests, *, tag=None, models=None, response_model="test:local"):
    def handle(request):
        requests.append(request)
        assert request.url.host == "localhost" and request.url.port == 11434
        if request.method == "GET":
            assert "authorization" not in request.headers
            return httpx.Response(200, json={
                "/api/version": {"version": "test"},
                "/api/tags": {"models": [tag or {"name": "test:local"}]},
                "/v1/models": {"data": [{"id": "test:local"}] if models is None else models},
            }[request.url.path])
        assert request.url.path == "/v1/chat/completions"
        content = next(replies)
        if isinstance(content, Exception):
            raise content
        return httpx.Response(200, json={
            "model": response_model, "choices": [{"message": {"content": content}}],
            "usage": {"prompt_tokens": 9, "completion_tokens": 3},
        })

    return httpx.MockTransport(handle)


def test_local_schema_and_planner_with_one_repair(config, capsys):
    plan = {
        "objective": "Compare canopy cover and street temperatures.",
        "subquestions": ["How does shade affect daytime temperatures?"],
        "search_queries": ["urban canopy street temperature"],
        "filters": {"start_date": None, "end_date": None},
        "evidence_requirements": ["Field measurements at street level"],
        "stopping_rules": ["Stop at the paper limit."],
    }
    requests = []
    transport = local_transport(iter(['{"answer":4}', 'invalid', json.dumps(plan)]), requests)
    smoke.run_smoke(config, ExecutionLimits(), transport=transport)
    probe, planner, repair = requests[3:]
    body = json.loads(probe.content)
    assert body["temperature"] == 0
    assert body["response_format"]["type"] == "json_schema"
    assert body["response_format"]["json_schema"]["schema"] == smoke.Probe.model_json_schema()
    assert probe.extensions["timeout"]["read"] == 60
    planning_body = json.loads(planner.content)
    assert planning_body["max_tokens"] == 2048
    assert planning_body["temperature"] == 0
    schema = planning_body["response_format"]["json_schema"]["schema"]
    assert set(schema["$defs"]["ResearchPlan"]["required"]) == set(plan)
    assert len(schema["anyOf"]) == 2
    task = json.loads(json.loads(planner.content)["messages"][1]["content"])
    assert task["input_revision"] == 1 and task["scope"] == {"domain": "urban climate"}
    assert task["question"] == "How does urban tree canopy cover influence street temperature?"
    assert json.loads(repair.content)["messages"][1] == json.loads(planner.content)["messages"][1]
    text = capsys.readouterr().out
    assert "PASS | 3 model calls charged" in text and "elapsed_seconds" in text
    assert "prompt_tokens" in text and "total_tokens" not in text
    assert "authorization" not in text.lower() and "bearer" not in text.lower()


@pytest.mark.parametrize("url", [
    "https://host.invalid/v1", "http://localhost:11434@host.invalid/v1/",
    "http://localhost:11434/v1/?token=sensitive", "http://localhost:11434/api",
    "http://localhost:1234/v1/",
])
def test_nonlocal_or_unexpected_url_fails_before_http(config, url):
    transport = httpx.MockTransport(lambda _: pytest.fail("unexpected network request"))
    with pytest.raises(smoke.SmokeFailure, match="local"):
        smoke.run_smoke(config.model_copy(update={"base_url": url}), ExecutionLimits(), transport=transport)


@pytest.mark.parametrize("changes", [
    {"models": []}, {"tag": {"name": "other:tag"}},
    {"tag": {"name": "test:local", "remote_host": "https://host.invalid"}},
])
def test_missing_or_remote_model_never_generates(config, changes):
    requests = []
    with pytest.raises(smoke.SmokeFailure, match="Model not found|Cloud models"):
        smoke.run_smoke(config, ExecutionLimits(), transport=local_transport(iter([]), requests, **changes))
    assert all(r.method == "GET" for r in requests)


def test_wrong_completion_model(config):
    transport = local_transport(iter(['{"answer":4}']), [], response_model="wrong")
    with pytest.raises(smoke.SmokeFailure, match="differs"):
        smoke.run_smoke(config, ExecutionLimits(), transport=transport)


def test_real_key_rejected_without_sending_or_printing(config, capsys):
    local = LLMSettings(**{**config.model_dump(), "api_key": "sensitive"})
    transport = httpx.MockTransport(lambda _: pytest.fail("unexpected HTTP"))
    with pytest.raises(smoke.SmokeFailure, match="placeholder") as error:
        smoke.run_smoke(local, ExecutionLimits(), transport=transport)
    assert "sensitive" not in str(error.value) + capsys.readouterr().out


def test_schema_mode_still_allows_clarification(config):
    requests = []
    transport = local_transport(iter(['{"answer":4}', '{"clarification":"Which outcome?"}']), requests)
    with pytest.raises(smoke.SmokeFailure, match="needs_input"):
        smoke.run_smoke(config, ExecutionLimits(), transport=transport)
    assert sum(r.method == "POST" for r in requests) == 2


def test_invalid_repair_does_not_get_a_third_planning_attempt(config):
    requests = []
    transport = local_transport(iter(['{"answer":4}', "invalid", "{}"]), requests)
    with pytest.raises(LLMError, match="LLM_INVALID_OUTPUT"):
        smoke.run_smoke(config, ExecutionLimits(), transport=transport)
    assert sum(r.method == "POST" for r in requests) == 3


def test_no_repair_after_exhaustion(config):
    requests = []
    transport = local_transport(iter(['{"answer":4}', "invalid"]), requests)
    with pytest.raises(LLMError) as exc:
        smoke.run_smoke(config, ExecutionLimits(max_llm_calls=2), transport=transport)
    assert exc.value.code == ErrorCode.CALL_LIMIT
    assert sum(r.method == "POST" for r in requests) == 2


def test_inference_timeout(config):
    transport = local_transport(iter([httpx.ReadTimeout("sensitive")]), [])
    with pytest.raises(LLMError) as exc:
        smoke.run_smoke(config, ExecutionLimits(), transport=transport)
    assert exc.value.code == ErrorCode.TIMEOUT


@pytest.mark.parametrize("failure,expected", [
    (httpx.ConnectError("sensitive"), "ollama serve"),
    (httpx.ReadTimeout("sensitive"), "timed out"),
    (httpx.Response(307, headers={"location": "https://host.invalid"}), "HTTP 307"),
])
def test_unavailable_service_is_safe_and_actionable(config, failure, expected, capsys, monkeypatch):
    def handle(request):
        assert request.url.host == "localhost"
        if isinstance(failure, Exception):
            raise failure
        return failure

    run = smoke.run_smoke
    monkeypatch.setattr(smoke, "LLMSettings", lambda **_: config)
    settings = SimpleNamespace(app_env="development", limits=ExecutionLimits())
    monkeypatch.setattr(smoke, "get_settings", lambda: settings)
    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(smoke, "run_smoke", lambda c, limits: run(c, limits, transport=transport))
    assert smoke.main() == 1
    text = capsys.readouterr().out
    assert "FAIL" in text and expected in text and "sensitive" not in text
