"""Opt-in developer check. Run from backend with python -m app.ollama_smoke."""

import json
from time import perf_counter
from typing import Literal
from uuid import uuid4

import httpx

from app.agents.planner import PlanningAgent, PlanningInput
from app.core.config import ExecutionLimits, LLMSettings, get_settings
from app.llm.base import CallMetadata, Contract, ModelSession, decode_json
from app.llm.errors import ErrorCode, LLMError
from app.llm.openai_compatible import OpenAICompatible


class SmokeFailure(Exception):
    """Only static, credential-free diagnostics should be displayed."""


class Probe(Contract):
    answer: Literal[4]


def _local_origin(config: LLMSettings) -> str:
    allowed = tuple(f"http://{host}:11434/v1" for host in ("localhost", "127.0.0.1", "[::1]"))
    if config.base_url.removesuffix("/") not in allowed or config.provider != "openai_compatible":
        raise SmokeFailure("Use the local OpenAI-compatible Ollama endpoint on port 11434.")
    if config.api_key.get_secret_value() != "ollama":
        raise SmokeFailure("Refusing to send a real API key. Use the local placeholder.")
    return config.base_url.removesuffix("/").removesuffix("/v1")


def _check_server(config: LLMSettings, transport: httpx.BaseTransport | None) -> str:
    origin = _local_origin(config)
    with httpx.Client(
        base_url=origin, transport=transport, trust_env=False, follow_redirects=False,
        timeout=min(5.0, config.timeout_seconds),
    ) as client:
        def read(path: str) -> dict:
            response = client.get(path)
            if not response.is_success:
                raise SmokeFailure(f"Ollama discovery failed at {path} (HTTP {response.status_code}).")
            data = decode_json(response.content)
            if not isinstance(data, dict):
                raise SmokeFailure(f"Invalid Ollama response at {path}.")
            return data

        version = read("/api/version").get("version")
        tags = read("/api/tags").get("models")
        models = read("/v1/models").get("data")
    if not isinstance(version, str) or not version:
        raise SmokeFailure("Invalid Ollama version.")
    if not isinstance(tags, list) or not isinstance(models, list):
        raise SmokeFailure("Invalid Ollama discovery response.")
    tag = next((t for t in tags if isinstance(t, dict) and t.get("name") == config.model), None)
    if not tag or not any(isinstance(m, dict) and m.get("id") == config.model for m in models):
        raise SmokeFailure("Model not found. Set LLM_MODEL to an exact local tag from ollama list.")
    cloud_tag = config.model.lower().endswith((":cloud", "-cloud"))
    if tag.get("remote_host") or tag.get("remote_model") or cloud_tag:
        raise SmokeFailure("Cloud models are not allowed for this local check.")
    return version


def _measurements(start: float, calls: list[CallMetadata], model: str) -> dict:
    if not calls or calls[-1].model_id != model or any(c.model_id not in (model, None) for c in calls):
        raise SmokeFailure("The completion model is missing or differs from LLM_MODEL.")
    return {
        "elapsed_seconds": round(perf_counter() - start, 3),
        "usage": [c.usage.model_dump(exclude_none=True) for c in calls if c.usage is not None],
    }


def run_smoke(
    config: LLMSettings, limits: ExecutionLimits, *, transport: httpx.BaseTransport | None = None,
) -> None:
    version = _check_server(config, transport)
    print(f"Ollama {version} | {config.model}", flush=True)
    session = ModelSession(
        uuid4(), OpenAICompatible(config, transport=transport), limits,
        remaining_calls=limits.max_llm_calls, remaining_seconds=limits.active_deadline_seconds,
    )
    start = perf_counter()
    response = session.generate(
        'Return only a JSON object with a single integer field named "answer".',
        "What is 2 + 2?", response_schema=Probe.model_json_schema(),
        temperature=0, max_output_tokens=64, retry=False,
    )
    probe = Probe.model_validate(decode_json(response.content))
    print("Structured output", json.dumps({
        **probe.model_dump(), **_measurements(start, [response.metadata], config.model),
    }), flush=True)

    task = PlanningInput(
        input_revision=1,
        question="How does urban tree canopy cover influence street temperature?",
        scope={"domain": "urban climate"},
    )
    start = perf_counter()
    result = PlanningAgent(session, use_json_schema=True).run(task)
    if result.error:
        raise LLMError(result.error.code)
    if result.status != "ok" or result.output is None or result.model_id != config.model:
        raise SmokeFailure(f"Planner returned {result.status} instead of a complete plan.")
    print("Planning Agent", json.dumps({
        "status": result.status, "prompt_version": result.prompt_version,
        "plan": result.output.model_dump(mode="json"), "warnings": result.warnings,
        **_measurements(start, result.calls, config.model),
    }), flush=True)
    print(f"PASS | {limits.max_llm_calls - session.remaining_calls} model calls charged")


def main() -> int:
    try:
        settings = get_settings()
        if settings.app_env != "development":
            raise SmokeFailure("This command requires APP_ENV=development.")
        config = LLMSettings(_env_file=(".env.example", ".env"))
        run_smoke(config, settings.limits)
        return 0
    except SmokeFailure as exc:
        message = str(exc)
    except httpx.TimeoutException:
        message = "Local Ollama discovery timed out."
    except httpx.HTTPError:
        message = "Cannot connect to local Ollama. Start it with ollama serve."
    except LLMError as exc:
        message = {
            ErrorCode.NETWORK: "Ollama connection failed. Check ollama serve.",
            ErrorCode.TIMEOUT: "Ollama inference timed out. Check model size and call limits.",
        }.get(exc.code, exc.code.value)
    except (ValueError, RecursionError):
        message = "Invalid local configuration or structured response."
    print(f"FAIL | {message}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
