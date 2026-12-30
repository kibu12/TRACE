"""Local Ollama embeddings for both passages and retrieval queries."""

import hashlib
import re
from array import array
from threading import Lock

import httpx

from .config import RetrievalSettings
from .contracts import EmbeddingSpec, RetrievalError

_DIMENSIONS = 768
_PREPROCESSING = "collapse-whitespace-v1"
_FLOAT32_MAX = float.fromhex("0x1.fffffep+127")


def validate_vectors(vectors: object, count: int) -> list[list[float]]:
    """Check the batch and the norms used for pgvector cosine distance."""
    if not isinstance(vectors, list) or len(vectors) != count:
        raise RetrievalError("embedding_count_mismatch")

    validated = []
    for vector in vectors:
        if not isinstance(vector, list) or len(vector) != _DIMENSIONS:
            raise RetrievalError("embedding_dimension_mismatch")
        if any(type(value) not in (int, float) for value in vector):
            raise RetrievalError("embedding_invalid_vector")
        try:
            values = [float(value) for value in vector]
            stored = array("f", values)
            # Even finite components may underflow or overflow when squared.
            norm_squared = sum(array("f", (x * x for x in stored)))
        except OverflowError:
            raise RetrievalError("embedding_invalid_vector") from None
        if not 0 < norm_squared <= _FLOAT32_MAX:
            raise RetrievalError("embedding_invalid_vector")
        validated.append(values)
    return validated


def _local_url(url: str) -> str:
    match = re.fullmatch(
        r"(https?)://(localhost|127\.0\.0\.1|\[::1\])(?::([0-9]{1,5}))?/?",
        url.lower(),
    )
    if not match:
        raise RetrievalError("embedding_invalid_url")
    scheme, host, port = match.groups()
    if port and not 1 <= int(port) <= 65535:
        raise RetrievalError("embedding_invalid_url")
    # Keep passage text on loopback even if local name resolution is misconfigured.
    if host == "localhost":
        host = "127.0.0.1"
    return f"{scheme}://{host}" + (f":{int(port)}" if port else "")


def _request(client: httpx.Client, method: str, path: str, **kwargs) -> dict:
    try:
        response = client.request(method, path, **kwargs)
        if response.status_code == 404 and path == "/api/embed":
            raise RetrievalError("embedding_model_missing")
        response.raise_for_status()
        payload = response.json()
    except httpx.TimeoutException:
        raise RetrievalError("embedding_timeout") from None
    except httpx.HTTPError:
        raise RetrievalError("embedding_unavailable") from None
    except (ValueError, RecursionError):
        raise RetrievalError("embedding_invalid_response") from None
    if not isinstance(payload, dict) or "error" in payload:
        raise RetrievalError("embedding_invalid_response")
    return payload


class OllamaEmbedder:
    """Pin one installed model per instance. A model update requires a new index."""

    def __init__(
        self, settings: RetrievalSettings, *, transport: httpx.BaseTransport | None = None,
    ):
        self._url = _local_url(settings.embedding_base_url)
        self._settings = settings
        self._transport = transport
        self._names = (settings.embedding_model, f"{settings.embedding_model}:latest")
        self._spec: EmbeddingSpec | None = None
        self._lock = Lock()

    def _client(self) -> httpx.Client:
        return httpx.Client(
            base_url=self._url,
            timeout=self._settings.embedding_timeout_seconds,
            transport=self._transport,
            follow_redirects=False,
            trust_env=False,
        )

    def _check_model(self, client: httpx.Client) -> EmbeddingSpec:
        models = _request(client, "GET", "/api/tags").get("models")
        if not isinstance(models, list):
            raise RetrievalError("embedding_invalid_response")
        matches = [
            entry for entry in models
            if isinstance(entry, dict) and entry.get("name", entry.get("model")) in self._names
        ]
        if not matches:
            raise RetrievalError("embedding_model_missing")
        entry = matches[0]
        digest = entry.get("digest")
        capabilities = entry.get("capabilities")
        if "capabilities" in entry and (
            not isinstance(capabilities, list) or "embedding" not in capabilities
        ):
            raise RetrievalError("embedding_invalid_model")
        if (
            len(matches) != 1
            or entry.get("model", entry.get("name")) not in self._names
            or entry.get("remote_model")
            or entry.get("remote_host")
            or not isinstance(digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
        ):
            raise RetrievalError("embedding_invalid_model")

        with self._lock:
            if self._spec is None:
                settings = self._settings
                identity = (
                    f"{settings.embedding_provider}/{settings.embedding_model}/"
                    f"{digest}/{settings.embedding_dim}/{_PREPROCESSING}"
                )
                self._spec = EmbeddingSpec(
                    provider=settings.embedding_provider,
                    model=settings.embedding_model,
                    dimensions=settings.embedding_dim,
                    digest=digest,
                    preprocessing_version=_PREPROCESSING,
                    index_version=hashlib.sha256(identity.encode()).hexdigest(),
                )
            if self._spec.digest != digest:
                raise RetrievalError("embedding_model_changed")
            return self._spec

    @property
    def spec(self) -> EmbeddingSpec:
        if self._spec is None:
            with self._client() as client:
                return self._check_model(client)
        return self._spec

    def embed(self, texts: list[str]) -> list[list[float]]:
        if not isinstance(texts, list) or any(
            not isinstance(text, str) or not text.strip() for text in texts
        ):
            raise RetrievalError("embedding_invalid_input")
        if not texts:
            return []
        inputs = [" ".join(text.split()) for text in texts]
        with self._client() as client:
            spec = self._check_model(client)
            batch = _request(
                client, "POST", "/api/embed",
                json={"model": spec.model, "input": inputs, "truncate": False},
            )
            if batch.get("model") not in self._names:
                raise RetrievalError("embedding_model_mismatch")
            vectors = validate_vectors(batch.get("embeddings"), len(inputs))
            self._check_model(client)
            return vectors
