import json

import httpx
import pytest

from app.retrieval.config import RetrievalSettings
from app.retrieval.contracts import RetrievalError
from app.retrieval.embeddings import OllamaEmbedder, validate_vectors

MODEL = "embeddinggemma"
TAG = {
    "name": f"{MODEL}:latest", "model": f"{MODEL}:latest",
    "digest": "a" * 64, "capabilities": ["embedding"],
}
VECTOR = [0.25, -0.5] + [0] * 766


def adapter(handler, url="http://localhost:11434"):
    settings = RetrievalSettings(
        _env_file=None, embedding_base_url=url, embedding_model=MODEL,
        embedding_dim=768, embedding_timeout_seconds=7,
    )
    return OllamaEmbedder(settings, transport=httpx.MockTransport(handler))


def tags(*models):
    return httpx.Response(200, json={"models": models})


def test_batch_and_query_share_preprocessing_model_and_dimension():
    calls = []

    def handle(request):
        assert request.url.host == "127.0.0.1"
        assert request.url.port == 11434
        assert request.extensions["timeout"]["read"] == 7
        calls.append((request.method, request.url.path))
        if request.url.path == "/api/tags":
            return tags({"name": "other"}, TAG)
        data = json.loads(request.content)
        expected = ["A B", "C"] if len(calls) == 2 else ["A B"]
        assert data == {"model": MODEL, "input": expected, "truncate": False}
        return httpx.Response(200, json={"model": MODEL, "embeddings": [VECTOR] * len(expected)})

    embedder = adapter(handle)
    assert embedder.embed([" A\n B ", "C"]) == [VECTOR, VECTOR]
    assert embedder.embed(["A\tB"]) == [VECTOR]
    assert calls == [("GET", "/api/tags"), ("POST", "/api/embed"), ("GET", "/api/tags")] * 2
    spec = embedder.spec
    assert spec.model == MODEL and spec.provider == "ollama"
    assert spec.digest == TAG["digest"] and spec.dimensions == 768
    assert spec.preprocessing_version == "collapse-whitespace-v1"
    assert spec == adapter(lambda _: tags(TAG)).spec
    changed = adapter(lambda _: tags(dict(TAG, digest="b" * 64))).spec
    assert changed.index_version != spec.index_version


@pytest.mark.parametrize("when", ["before", "during"])
def test_digest_change_blocks_vectors(when):
    requests = []

    def handle(request):
        requests.append(request.url.path)
        if request.url.path == "/api/embed":
            return httpx.Response(200, json={"model": MODEL, "embeddings": [VECTOR]})
        if len(requests) == 1 or (when == "during" and "/api/embed" not in requests):
            return tags(TAG)
        return tags(dict(TAG, digest="b" * 64))

    embedder = adapter(handle)
    assert embedder.spec.digest == TAG["digest"]
    with pytest.raises(RetrievalError, match="embedding_model_changed"):
        embedder.embed(["query"])
    assert ("/api/embed" in requests) == (when == "during")


@pytest.mark.parametrize("models,code", [
    ([], "embedding_model_missing"),
    ([{"name": "embeddinggemma:other"}], "embedding_model_missing"),
    ([dict(TAG, digest="")], "embedding_invalid_model"),
    ([dict(TAG, model="other")], "embedding_invalid_model"),
    ([dict(TAG, remote_model="example")], "embedding_invalid_model"),
    ([dict(TAG, remote_host="https://example.org")], "embedding_invalid_model"),
    ([dict(TAG, capabilities=["completion"])], "embedding_invalid_model"),
    ([TAG, TAG], "embedding_invalid_model"),
])
def test_refuse_missing_or_inconsistent_installation(models, code):
    def handle(request):
        assert request.url.path == "/api/tags"
        return tags(*models)

    with pytest.raises(RetrievalError, match=code):
        adapter(handle).embed(["query"])


@pytest.mark.parametrize("value", [
    True, "0.4", None, float("nan"), float("inf"), -float("inf"),
    10**400, 1e40, 1e30, 1e-40, 0,
])
def test_invalid_or_zero_float32_cosine_norm(value):
    with pytest.raises(RetrievalError, match="embedding_invalid_vector"):
        validate_vectors([[value] + [0] * 767], 1)


@pytest.mark.parametrize("response,code", [
    (httpx.Response(404), "embedding_model_missing"),
    (httpx.Response(503), "embedding_unavailable"),
    (httpx.Response(302, headers={"location": "https://example.org"}), "embedding_unavailable"),
    (httpx.Response(200, text="malformed"), "embedding_invalid_response"),
    (httpx.Response(200, json={"error": "private"}), "embedding_invalid_response"),
    (httpx.Response(200, json={"model": "other", "embeddings": [VECTOR]}), "embedding_model_mismatch"),
    (httpx.Response(200, json={"model": MODEL, "embeddings": []}), "embedding_count_mismatch"),
    (httpx.Response(200, json={"model": MODEL, "embeddings": [VECTOR, VECTOR]}), "embedding_count_mismatch"),
    (httpx.Response(200, json={"model": MODEL, "embeddings": [[1]]}), "embedding_dimension_mismatch"),
    (httpx.ConnectError("private"), "embedding_unavailable"),
    (httpx.ReadTimeout("private"), "embedding_timeout"),
])
def test_embed_failures_are_safe_and_explicit(response, code):
    def handle(request):
        assert request.url.host == "127.0.0.1"
        if request.url.path == "/api/tags":
            return tags(TAG)
        if isinstance(response, Exception):
            raise response
        return response

    with pytest.raises(RetrievalError) as failure:
        adapter(handle).embed(["private"])
    assert str(failure.value) == code


@pytest.mark.parametrize("url", [
    "https://example.org", "http://localhost.example.org", "http://localhost@remote",
    "http://user@localhost", "http://localhost:99999", "http://localhost/path",
    "http://127.0.0.1?param=1", "http://[::2]", "ftp://localhost",
])
def test_non_loopback_or_ambiguous_urls_are_rejected(url):
    with pytest.raises(RetrievalError, match="embedding_invalid_url"):
        adapter(lambda _: pytest.fail("unexpected HTTP request"), url)


def test_blank_inputs_do_not_call_ollama():
    embedder = adapter(lambda _: pytest.fail("unexpected HTTP request"))
    assert embedder.embed([]) == []
    with pytest.raises(RetrievalError, match="embedding_invalid_input"):
        embedder.embed(["valid", " \t"])
