"""Second-stage ranking with a cross-encoder (optional, off by default).

The first stage compares a query with every chunk through something computed in
advance (a vector, an index). A cross-encoder reads query and chunk *together*, which
judges relevance better and costs far more: it runs once per candidate, at query
time. So it only reorders the best few candidates of the first stage.

``local`` runs an ONNX model on the CPU of the API process. No key and no code leaves
the machine, at the price of latency (measured in docs/TESTING.md).
"""

from __future__ import annotations

import threading
from collections.abc import Sequence
from typing import Protocol

from app.core.config import Settings
from app.core.local_models import load_cross_encoder


class Reranker(Protocol):
    name: str

    def score(self, query: str, texts: Sequence[str]) -> list[float]:
        """One relevance score per text, same order; higher is better."""
        ...


class LocalReranker:
    def __init__(self, model: str, cache_dir: str | None) -> None:
        self.name = f"local/{model}"
        self._model = load_cross_encoder(model, cache_dir)
        # One call already uses every core; more at once only make each other slower.
        self._lock = threading.Lock()

    def score(self, query: str, texts: Sequence[str]) -> list[float]:
        with self._lock:
            return [float(s) for s in self._model.rerank(query, list(texts), batch_size=16)]


def create_reranker(settings: Settings) -> Reranker | None:
    if settings.search_reranker == "none":
        return None
    return LocalReranker(settings.search_reranker_model, settings.local_models_dir)
