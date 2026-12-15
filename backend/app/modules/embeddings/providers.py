"""Embedding providers: one small protocol, four implementations.

* ``FakeEmbeddings`` -- deterministic feature hashing of code-aware tokens.
  No network, no key, stable across processes. Texts sharing identifiers get
  similar vectors, so retrieval tests behave sensibly offline. It is a lexical
  baseline, not a semantic model.
* ``LocalEmbeddings`` -- a small open model on the CPU (ONNX). No key, and no code leaves
  the machine; indexing is much slower than through an API.
* ``OpenAIEmbeddings`` -- ``text-embedding-3-small`` (default 1536 dims).
* ``VoyageEmbeddings`` -- ``voyage-code-3`` (default 1024 dims), trained for
  code retrieval; distinguishes ``document`` from ``query`` inputs.

Errors map to the ingestion error model: rate limits, timeouts and 5xx are
transient (the job retries later, keeping finished batches); 4xx such as a bad
key are permanent. Short in-client retries absorb brief 429s first.
"""

from __future__ import annotations

import hashlib
import math
import re
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal, Protocol

import httpx

from app.core.config import Settings
from app.core.local_models import LocalModelsNotInstalled, load_text_embedding
from app.modules.ingestion.errors import IngestionError

InputType = Literal["document", "query"]


class EmbeddingProviderError(IngestionError):
    code = "embedding_provider_error"


class EmbeddingProviderUnavailable(EmbeddingProviderError):
    code = "embedding_provider_unavailable"
    transient = True


@dataclass(frozen=True, slots=True)
class ModelSpec:
    provider: str
    name: str
    dimensions: int

    @property
    def label(self) -> str:
        return f"{self.provider}/{self.name}@{self.dimensions}"


class EmbeddingProvider(Protocol):
    spec: ModelSpec

    def embed(self, texts: list[str], input_type: InputType = "document") -> list[list[float]]:
        """One vector per text, same order, L2-normalised."""
        ...

    def close(self) -> None: ...


# --- Fake -------------------------------------------------------------------------

# Acronym before a capitalised word (HTTP|Server), capitalised/lower words,
# trailing acronyms, numbers.
_WORD = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+")


def code_tokens(text: str) -> list[str]:
    """``getUserById`` / ``get_user_by_id`` -> get, user, by, id (lowercased)."""
    return [w.lower() for w in _WORD.findall(text)]


class FakeEmbeddings:
    def __init__(self, dimensions: int = 256, name: str = "hash-v1") -> None:
        self.spec = ModelSpec("fake", name, dimensions)

    def embed(self, texts: list[str], input_type: InputType = "document") -> list[list[float]]:
        return [self._one(t) for t in texts]

    def _one(self, text: str) -> list[float]:
        vec = [0.0] * self.spec.dimensions
        for token, count in Counter(code_tokens(text)).items():
            # blake2b, not hash(): Python's hash is randomised per process.
            digest = hashlib.blake2b(token.encode(), digest_size=8).digest()
            index = int.from_bytes(digest[:4], "little") % self.spec.dimensions
            sign = 1.0 if digest[4] & 1 else -1.0
            vec[index] += sign * (1.0 + math.log(count))
        norm = math.sqrt(sum(v * v for v in vec))
        if norm == 0:
            vec[0] = 1.0  # empty/symbol-only text: a valid unit vector
            return vec
        return [v / norm for v in vec]

    def close(self) -> None:
        pass


# --- Local ------------------------------------------------------------------------


class LocalEmbeddings:
    def __init__(self, spec: ModelSpec, cache_dir: str | None) -> None:
        self.spec = spec
        try:
            self._model = load_text_embedding(spec.name, cache_dir)
        except LocalModelsNotInstalled as exc:
            raise EmbeddingProviderError(str(exc)) from exc
        except ValueError as exc:  # fastembed does not know the model
            raise EmbeddingProviderError(f"Unknown local model {spec.name}") from exc
        except Exception as exc:  # download failed; a later attempt may work
            raise EmbeddingProviderUnavailable(
                f"Local model {spec.name} could not be loaded: {type(exc).__name__}"
            ) from exc

    def embed(self, texts: list[str], input_type: InputType = "document") -> list[list[float]]:
        if not texts:
            return []
        # A batch is padded to its longest text, so similar lengths go together.
        order = sorted(range(len(texts)), key=lambda i: len(texts[i]))
        ordered = [texts[i] for i in order]
        # Some models expect an instruction before a query; query_embed adds it.
        run = self._model.query_embed if input_type == "query" else self._model.embed
        vectors: list[list[float]] = [[]] * len(texts)
        for i, raw in zip(order, run(ordered, batch_size=16), strict=True):
            vector = [float(x) for x in raw]
            if len(vector) != self.spec.dimensions:
                raise EmbeddingProviderError(
                    f"{self.spec.name} returns {len(vector)} dimensions, "
                    f"REPOLENS_EMBEDDING_DIMENSIONS says {self.spec.dimensions}"
                )
            norm = math.sqrt(sum(x * x for x in vector)) or 1.0
            vectors[i] = [x / norm for x in vector]
        return vectors

    def close(self) -> None:
        pass


# --- HTTP providers ------------------------------------------------------------------


class _HttpEmbeddings:
    max_attempts = 3
    max_wait_s = 20.0

    def __init__(
        self,
        spec: ModelSpec,
        *,
        base_url: str,
        api_key: str,
        timeout_s: float,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.spec = spec
        self._sleep = sleep
        self._client = httpx.Client(
            base_url=base_url,
            timeout=timeout_s,
            headers={"Authorization": f"Bearer {api_key}"},
            transport=transport,
            follow_redirects=False,
        )

    def _payload(self, texts: list[str], input_type: InputType) -> dict[str, object]:
        raise NotImplementedError

    def embed(self, texts: list[str], input_type: InputType = "document") -> list[list[float]]:
        if not texts:
            return []
        body = self._post(self._payload(texts, input_type))
        try:
            rows = sorted(body["data"], key=lambda d: d["index"])
            vectors = [[float(x) for x in row["embedding"]] for row in rows]
        except (KeyError, TypeError, ValueError) as exc:
            raise EmbeddingProviderError("Malformed embedding response") from exc
        if len(vectors) != len(texts) or any(len(v) != self.spec.dimensions for v in vectors):
            raise EmbeddingProviderError(
                f"Expected {len(texts)} vectors of {self.spec.dimensions} dimensions"
            )
        return vectors

    def _post(self, payload: dict[str, object]) -> dict[str, Any]:
        last: EmbeddingProviderError | None = None
        for attempt in range(1, self.max_attempts + 1):
            try:
                resp = self._client.post("/embeddings", json=payload)
            except httpx.TransportError as exc:  # timeouts, resets, DNS
                last = EmbeddingProviderUnavailable(f"{self.spec.provider}: {type(exc).__name__}")
                self._wait(attempt, None)
                continue
            if resp.status_code == 200:
                data: dict[str, Any] = resp.json()
                return data
            retry_after = _retry_after(resp)
            if resp.status_code == 429 or resp.status_code >= 500:
                last = EmbeddingProviderUnavailable(
                    f"{self.spec.provider} returned {resp.status_code}", retry_after_s=retry_after
                )
                if retry_after is not None and retry_after > self.max_wait_s:
                    break  # long rate-limit window: let the job back off instead
                self._wait(attempt, retry_after)
                continue
            # 400/401/403/404: retrying cannot help. Never include the body:
            # some providers echo request headers or inputs back.
            raise EmbeddingProviderError(
                f"{self.spec.provider} rejected the request ({resp.status_code})"
            )
        raise last or EmbeddingProviderUnavailable(f"{self.spec.provider}: no attempt made")

    def _wait(self, attempt: int, retry_after: int | None) -> None:
        if attempt >= self.max_attempts:
            return
        delay = retry_after if retry_after is not None else 2 ** (attempt - 1)
        self._sleep(min(float(delay), self.max_wait_s))

    def close(self) -> None:
        self._client.close()


def _retry_after(resp: httpx.Response) -> int | None:
    value = resp.headers.get("retry-after")
    try:
        return max(0, int(float(value))) if value is not None else None
    except ValueError:
        return None


class OpenAIEmbeddings(_HttpEmbeddings):
    def _payload(self, texts: list[str], input_type: InputType) -> dict[str, object]:
        payload: dict[str, object] = {
            "model": self.spec.name,
            "input": texts,
            "encoding_format": "float",
        }
        if self.spec.name.startswith("text-embedding-3"):
            payload["dimensions"] = self.spec.dimensions  # Matryoshka truncation
        return payload


class VoyageEmbeddings(_HttpEmbeddings):
    def _payload(self, texts: list[str], input_type: InputType) -> dict[str, object]:
        return {
            "model": self.spec.name,
            "input": texts,
            "input_type": input_type,
            "output_dimension": self.spec.dimensions,
        }


# --- Factory ---------------------------------------------------------------------------

DEFAULTS: dict[str, tuple[str, int]] = {
    "fake": ("hash-v1", 256),
    "local": ("BAAI/bge-small-en-v1.5", 384),
    "openai": ("text-embedding-3-small", 1536),
    "voyage": ("voyage-code-3", 1024),
}


def model_spec(settings: Settings) -> ModelSpec:
    name, dims = DEFAULTS[settings.embedding_provider]
    return ModelSpec(
        settings.embedding_provider,
        settings.embedding_model or name,
        settings.embedding_dimensions or dims,
    )


def create_provider(
    settings: Settings, transport: httpx.BaseTransport | None = None
) -> EmbeddingProvider:
    spec = model_spec(settings)
    if spec.provider == "fake":
        return FakeEmbeddings(spec.dimensions, spec.name)
    if spec.provider == "local":
        return LocalEmbeddings(spec, settings.local_models_dir)
    key = settings.openai_api_key if spec.provider == "openai" else settings.voyage_api_key
    if key is None:  # Settings validation already rejects this configuration
        raise EmbeddingProviderError(f"No API key configured for {spec.provider}")
    if spec.provider == "openai":
        return OpenAIEmbeddings(
            spec,
            base_url=settings.openai_base_url,
            api_key=key.get_secret_value(),
            timeout_s=settings.embedding_timeout_s,
            transport=transport,
        )
    return VoyageEmbeddings(
        spec,
        base_url=settings.voyage_base_url,
        api_key=key.get_secret_value(),
        timeout_s=settings.embedding_timeout_s,
        transport=transport,
    )
