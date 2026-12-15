"""Local embeddings and reranking. The ONNX models themselves are replaced: these tests
must not download anything."""

from __future__ import annotations

import math
import sys
from collections.abc import Iterator, Sequence
from typing import Any

import pytest

from app.core.config import Settings
from app.modules.embeddings import providers
from app.modules.embeddings.providers import (
    EmbeddingProviderError,
    EmbeddingProviderUnavailable,
    ModelSpec,
    create_provider,
)
from app.modules.retrieval import rerank
from app.modules.retrieval.rerank import create_reranker

LOCAL = Settings(_env_file=None, embedding_provider="local").model_copy(  # type: ignore[call-arg]
    update={"embedding_dimensions": 2}  # below the limit of real models, so validated as unset
)


class StubEmbedding:
    """Vector = (length of the text, 1 for queries)."""

    def embed(self, texts: list[str], batch_size: int) -> Iterator[list[float]]:
        assert texts == sorted(texts, key=len)  # similar lengths share a batch
        return ([float(len(t)), 0.0] for t in texts)

    def query_embed(self, texts: list[str], batch_size: int) -> Iterator[list[float]]:
        return ([float(len(t)), 1.0] for t in texts)


def test_local_embeddings_keep_order_and_normalise(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(providers, "load_text_embedding", lambda *_: StubEmbedding())
    provider = create_provider(LOCAL)
    assert provider.spec == ModelSpec("local", "BAAI/bge-small-en-v1.5", 2)
    assert provider.embed(["long text", "x"]) == [[1.0, 0.0], [1.0, 0.0]]
    short, long = provider.embed(["x", "xxx"], "query")
    assert short == pytest.approx([1 / math.sqrt(2)] * 2)
    assert long == pytest.approx([3 / math.sqrt(10), 1 / math.sqrt(10)])
    assert provider.embed([]) == []


def test_wrong_dimensions_are_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(providers, "load_text_embedding", lambda *_: StubEmbedding())
    provider = create_provider(LOCAL.model_copy(update={"embedding_dimensions": 384}))
    with pytest.raises(EmbeddingProviderError, match="returns 2 dimensions"):
        provider.embed(["x"])


@pytest.mark.parametrize(
    ("failure", "expected"),
    [(ValueError("no such model"), False), (OSError("no network"), True)],
)
def test_load_failures_say_whether_a_retry_can_help(
    monkeypatch: pytest.MonkeyPatch, failure: Exception, expected: bool
) -> None:
    def load(*_: Any) -> Any:
        raise failure

    monkeypatch.setattr(providers, "load_text_embedding", load)
    with pytest.raises(EmbeddingProviderError) as caught:
        create_provider(LOCAL)
    assert isinstance(caught.value, EmbeddingProviderUnavailable) is expected


def test_missing_extra_explains_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    for module in ("fastembed", "fastembed.rerank", "fastembed.rerank.cross_encoder"):
        monkeypatch.setitem(sys.modules, module, None)  # import raises ImportError
    with pytest.raises(EmbeddingProviderError, match="uv sync --extra local"):
        create_provider(LOCAL)
    with pytest.raises(RuntimeError, match="uv sync --extra local"):
        create_reranker(LOCAL.model_copy(update={"search_reranker": "local"}))


def test_reranker(monkeypatch: pytest.MonkeyPatch) -> None:
    class Stub:
        def rerank(self, query: str, documents: Sequence[str], batch_size: int) -> Iterator[float]:
            return (float(query in d) for d in documents)

    monkeypatch.setattr(rerank, "load_cross_encoder", lambda *_: Stub())
    assert create_reranker(LOCAL) is None
    reranker = create_reranker(LOCAL.model_copy(update={"search_reranker": "local"}))
    assert reranker is not None
    assert reranker.name == "local/jinaai/jina-reranker-v1-turbo-en"
    assert reranker.score("b", ["abc", "xyz"]) == [1.0, 0.0]
