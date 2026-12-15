"""Embedding providers: fake determinism, HTTP contracts, retry/error mapping."""

from __future__ import annotations

import json
import math
from collections.abc import Callable

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from app.core.config import Settings
from app.modules.embeddings.providers import (
    EmbeddingProviderError,
    EmbeddingProviderUnavailable,
    FakeEmbeddings,
    ModelSpec,
    OpenAIEmbeddings,
    VoyageEmbeddings,
    code_tokens,
    create_provider,
    model_spec,
)
from app.modules.embeddings.stage import request_groups


def cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


# --- fake -------------------------------------------------------------------------


def test_code_tokens_split_identifiers() -> None:
    assert code_tokens("getUserById(user_id) HTTPServer v2") == [
        "get", "user", "by", "id", "user", "id", "http", "server", "v", "2",
    ]  # fmt: skip


def test_fake_is_deterministic_normalised_and_lexically_meaningful() -> None:
    fake = FakeEmbeddings(dimensions=128)
    a, b, c, empty = fake.embed(
        ["def get_user(user_id): ...", "getUser(userId)", "parse yaml config file", "{}"]
    )
    assert fake.embed(["def get_user(user_id): ..."])[0] == a  # stable across calls
    for v in (a, b, c, empty):
        assert len(v) == 128
        assert math.isclose(math.sqrt(sum(x * x for x in v)), 1.0, rel_tol=1e-9)
    assert cosine(a, b) > cosine(a, c)  # shared identifiers -> closer


# --- HTTP providers -----------------------------------------------------------------


def make(
    cls: type[OpenAIEmbeddings] | type[VoyageEmbeddings],
    handler: Callable[[httpx.Request], httpx.Response],
    dims: int = 3,
    sleeps: list[float] | None = None,
) -> OpenAIEmbeddings | VoyageEmbeddings:
    spec = ModelSpec("openai" if cls is OpenAIEmbeddings else "voyage", "m", dims)
    if cls is OpenAIEmbeddings:
        spec = ModelSpec("openai", "text-embedding-3-small", dims)
    return cls(
        spec,
        base_url="https://api.example.test/v1",
        api_key="sk-test",
        timeout_s=5,
        transport=httpx.MockTransport(handler),
        sleep=(sleeps.append if sleeps is not None else lambda _s: None),
    )


def ok(vectors: list[list[float]], reverse: bool = False) -> httpx.Response:
    data = [{"index": i, "embedding": v} for i, v in enumerate(vectors)]
    return httpx.Response(200, json={"data": list(reversed(data)) if reverse else data})


def test_openai_request_shape_and_index_ordering() -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return ok([[1, 0, 0], [0, 1, 0]], reverse=True)  # out of order on purpose

    provider = make(OpenAIEmbeddings, handler)
    assert provider.embed(["a", "b"]) == [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]]
    req = seen[0]
    assert req.url == "https://api.example.test/v1/embeddings"
    assert req.headers["authorization"] == "Bearer sk-test"
    assert json.loads(req.content) == {
        "model": "text-embedding-3-small",
        "input": ["a", "b"],
        "encoding_format": "float",
        "dimensions": 3,
    }


def test_voyage_sends_input_type() -> None:
    bodies: list[dict[str, object]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(req.content))
        return ok([[0.6, 0.8, 0.0]])

    provider = make(VoyageEmbeddings, handler)
    provider.embed(["how is auth done?"], "query")
    assert bodies[0] == {
        "model": "m",
        "input": ["how is auth done?"],
        "input_type": "query",
        "output_dimension": 3,
    }


def test_empty_input_makes_no_request() -> None:
    def handler(_req: httpx.Request) -> httpx.Response:
        raise AssertionError("no request expected")

    assert make(OpenAIEmbeddings, handler).embed([]) == []


def test_rate_limit_is_retried_honouring_retry_after() -> None:
    calls = iter(
        [httpx.Response(429, headers={"Retry-After": "2"}), httpx.Response(503), ok([[1, 0, 0]])]
    )
    sleeps: list[float] = []
    provider = make(OpenAIEmbeddings, lambda _r: next(calls), sleeps=sleeps)
    assert provider.embed(["x"]) == [[1.0, 0.0, 0.0]]
    assert sleeps == [2.0, 2.0]  # Retry-After, then exponential backoff (2^1)


def test_persistent_5xx_becomes_transient_error() -> None:
    provider = make(OpenAIEmbeddings, lambda _r: httpx.Response(502))
    with pytest.raises(EmbeddingProviderUnavailable) as exc:
        provider.embed(["x"])
    assert exc.value.transient is True


def test_long_retry_after_is_left_to_job_backoff() -> None:
    sleeps: list[float] = []
    provider = make(
        OpenAIEmbeddings,
        lambda _r: httpx.Response(429, headers={"Retry-After": "600"}),
        sleeps=sleeps,
    )
    with pytest.raises(EmbeddingProviderUnavailable) as exc:
        provider.embed(["x"])
    assert exc.value.retry_after_s == 600
    assert sleeps == []  # did not block the worker for 10 minutes


def test_network_errors_are_transient() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timeout", request=req)

    with pytest.raises(EmbeddingProviderUnavailable):
        make(OpenAIEmbeddings, handler).embed(["x"])


def test_auth_errors_are_permanent_and_not_retried() -> None:
    calls: list[int] = []

    def handler(_req: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(401, json={"error": "bad key sk-test"})

    with pytest.raises(EmbeddingProviderError) as exc:
        make(OpenAIEmbeddings, handler).embed(["x"])
    assert exc.value.transient is False
    assert len(calls) == 1
    assert "sk-test" not in exc.value.detail  # response body never echoed


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, json={"data": [{"index": 0, "embedding": [1, 0]}]}),  # wrong dims
        httpx.Response(200, json={"data": []}),  # wrong count
        httpx.Response(200, json={"unexpected": True}),
    ],
)
def test_malformed_responses_are_rejected(response: httpx.Response) -> None:
    with pytest.raises(EmbeddingProviderError):
        make(OpenAIEmbeddings, lambda _r: response).embed(["x"])


# --- configuration -------------------------------------------------------------------


def test_defaults_per_provider() -> None:
    assert model_spec(Settings()) == ModelSpec("fake", "hash-v1", 256)
    openai = Settings(embedding_provider="openai", openai_api_key=SecretStr("k"))
    assert model_spec(openai) == ModelSpec("openai", "text-embedding-3-small", 1536)
    voyage = Settings(
        embedding_provider="voyage", voyage_api_key=SecretStr("k"), embedding_dimensions=512
    )
    assert model_spec(voyage) == ModelSpec("voyage", "voyage-code-3", 512)
    assert isinstance(create_provider(Settings()), FakeEmbeddings)


@pytest.mark.parametrize("provider", ["openai", "voyage"])
def test_real_provider_requires_key(provider: str) -> None:
    with pytest.raises(ValidationError, match="API_KEY"):
        Settings(embedding_provider=provider)  # type: ignore[arg-type]


def test_dimensions_bounded_by_hnsw_limit() -> None:
    with pytest.raises(ValidationError):
        Settings(embedding_dimensions=3072)


def test_request_groups_respect_count_and_token_limits() -> None:
    items = [(bytes([i]), f"t{i}", tokens) for i, tokens in enumerate([10, 10, 10, 50, 5])]
    groups = list(request_groups(items, max_inputs=2, max_tokens=40))
    assert [[i[2] for i in g] for g in groups] == [[10, 10], [10], [50], [5]]
    # An item larger than the token limit still goes alone (never dropped).
    assert sum(len(g) for g in groups) == len(items)
