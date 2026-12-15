"""Hybrid search over one repository version.

Flow for ``mode=hybrid``::

    analyze query (identifiers)
      |-- start query embedding in a worker thread (network, slowest step)
      |-- full-text retriever        (SQL)
      |-- symbol retriever           (SQL, only if the query has identifiers)
      '-- await embedding -> vector retriever (SQL)
    -> windows of one big function count as one result (collapse_groups)
    -> RRF fusion -> exact definitions of query identifiers first (pin_first)
    -> optional: a cross-encoder reorders the best candidates (rerank.py)
    -> top `limit` -> load chunk rows

The two steps around RRF came from the first benchmark run (TESTING.md):
votes split across windows of one function, and an exact definition match
(one vote) lost to example code found at middling ranks by every retriever.

One AsyncSession cannot run two statements at once, so the SQL retrievers run
one after another; the embedding call overlaps with them instead.

Degradation: if the embedding provider fails (or no vectors exist for the
configured model) hybrid search still answers from the other retrievers and
reports the vector retriever's status; ``mode=vector`` fails with 503.

The searcher does no authorization: callers pass a version the user may read
(RetrievalService for the API; the evaluation runner for benchmarks).
"""

from __future__ import annotations

import asyncio
import enum
import time
import uuid
from dataclasses import dataclass
from typing import Any

import anyio.to_thread
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import ServiceUnavailableError
from app.core.logging import get_logger
from app.modules.chunking.models import CodeChunk
from app.modules.embeddings.models import EmbeddingModel
from app.modules.embeddings.providers import EmbeddingProvider, EmbeddingProviderError
from app.modules.repositories.models import File
from app.modules.retrieval.fusion import Fused, collapse_groups, pin_first, rrf
from app.modules.retrieval.query import analyze_query
from app.modules.retrieval.rerank import Reranker
from app.modules.retrieval.retrievers import (
    Hit,
    ModelRef,
    SearchFilters,
    fulltext_search,
    symbol_search,
    vector_search,
)

log = get_logger(__name__)


class SearchMode(enum.StrEnum):
    HYBRID = "hybrid"
    VECTOR = "vector"
    FULLTEXT = "fulltext"
    SYMBOL = "symbol"


RETRIEVERS = ("vector", "fulltext", "symbol")
MAX_PINNED = 3


@dataclass(slots=True)
class RetrieverReport:
    status: str  # ok | skipped | unavailable | error
    hits: int = 0
    ms: float = 0.0
    detail: str | None = None


@dataclass(slots=True)
class SearchItem:
    chunk: CodeChunk
    path: str
    language: str | None
    score: float
    ranks: dict[str, int]
    scores: dict[str, float]
    exact_symbol: bool = False
    rerank_score: float | None = None


@dataclass(slots=True)
class SearchOutcome:
    items: list[SearchItem]
    retrievers: dict[str, RetrieverReport]
    identifiers: list[str]
    embedding_model: str | None
    took_ms: float = 0.0
    reranker: RetrieverReport | None = None  # None: not configured or not used in this mode


class HybridSearcher:
    def __init__(
        self,
        session: AsyncSession,
        embedder: EmbeddingProvider | None,
        settings: Settings,
        reranker: Reranker | None = None,
    ) -> None:
        self._session = session
        self._embedder = embedder
        self._settings = settings
        self._reranker = reranker

    async def search(
        self,
        version_id: uuid.UUID,
        query: str,
        *,
        mode: SearchMode = SearchMode.HYBRID,
        filters: SearchFilters | None = None,
        limit: int = 10,
    ) -> SearchOutcome:
        started = time.perf_counter()
        filters = filters or SearchFilters()
        analysis = analyze_query(query)
        depth = max(self._settings.search_candidates, limit)
        wanted = set(RETRIEVERS) if mode is SearchMode.HYBRID else {mode.value}
        reports = {name: RetrieverReport("skipped") for name in RETRIEVERS}
        rankings: dict[str, list[Hit]] = {}

        weights = {"vector": self._settings.vector_weight}
        if mode is SearchMode.HYBRID and weights["vector"] == 0:
            wanted.discard("vector")
            reports["vector"] = RetrieverReport("skipped", detail="no vote for this model")

        embedding_task: asyncio.Task[list[list[float]]] | None = None
        model = await self._model() if "vector" in wanted else None
        if "vector" in wanted:
            if model is None or self._embedder is None:
                reports["vector"] = RetrieverReport("unavailable", detail="no embeddings")
            else:
                embedder = self._embedder
                embedding_task = asyncio.create_task(
                    anyio.to_thread.run_sync(embedder.embed, [analysis.text], "query")
                )

        if "symbol" in wanted and not analysis.identifiers:
            reports["symbol"] = RetrieverReport("skipped", detail="no identifiers in query")

        try:
            if "fulltext" in wanted:
                rankings["fulltext"] = await self._timed(
                    reports,
                    "fulltext",
                    fulltext_search(
                        self._session,
                        version_id=version_id,
                        query=analysis.text,
                        filters=filters,
                        limit=depth,
                    ),
                )
            if "symbol" in wanted and analysis.identifiers:
                rankings["symbol"] = await self._timed(
                    reports,
                    "symbol",
                    symbol_search(
                        self._session,
                        version_id=version_id,
                        identifiers=analysis.identifiers,
                        filters=filters,
                        limit=depth,
                        similarity_threshold=self._settings.search_trgm_threshold,
                    ),
                )
            if embedding_task is not None and model is not None:
                t0 = time.perf_counter()
                try:
                    vector = (await embedding_task)[0]
                except EmbeddingProviderError as exc:
                    log.warning("query_embedding_failed", error=exc.code)
                    reports["vector"] = RetrieverReport("error", detail=exc.code)
                else:
                    embed_ms = (time.perf_counter() - t0) * 1000
                    rankings["vector"] = await self._timed(
                        reports,
                        "vector",
                        vector_search(
                            self._session,
                            version_id=version_id,
                            model=model,
                            vector=vector,
                            filters=filters,
                            limit=depth,
                            ef_search=self._settings.search_hnsw_ef_search,
                        ),
                    )
                    reports["vector"].ms += embed_ms
        finally:
            if embedding_task is not None and not embedding_task.done():
                embedding_task.cancel()

        if mode is SearchMode.VECTOR and reports["vector"].status != "ok":
            raise ServiceUnavailableError(
                "Vector search is unavailable for this repository right now",
                code="vector_search_unavailable",
            )

        ids = {h.chunk_id for hits in rankings.values() for h in hits}
        collapsed, representative = collapse_groups(
            {name: [h.chunk_id for h in hits] for name, hits in rankings.items()},
            await self._window_groups(ids),
        )
        raw: dict[str, dict[int, float]] = {}
        for name, hits in rankings.items():
            per: dict[int, float] = raw.setdefault(name, {})
            for h in hits:
                rep = representative.get(h.chunk_id, h.chunk_id)
                per[rep] = max(per.get(rep, h.score), h.score)
        exact = [
            representative.get(h.chunk_id, h.chunk_id)
            for h in rankings.get("symbol", [])
            if h.exact
        ]
        fused = pin_first(
            rrf(collapsed, k=self._settings.search_rrf_k, weights=weights),
            exact,
            max_pinned=MAX_PINNED,
        )
        reranking = self._reranker if mode is SearchMode.HYBRID else None
        keep = limit if reranking is None else max(limit, self._settings.search_rerank_depth)
        items = await self._load(fused[:keep], raw, set(exact))
        rerank_report = None
        if reranking is not None and items:
            items, rerank_report = await self._rerank(reranking, analysis.text, items)
            items = items[:limit]
        return SearchOutcome(
            items=items,
            retrievers=reports,
            identifiers=[i.qualified for i in analysis.identifiers],
            embedding_model=self._embedder.spec.label if self._embedder else None,
            took_ms=(time.perf_counter() - started) * 1000,
            reranker=rerank_report,
        )

    async def _rerank(
        self, reranker: Reranker, query: str, items: list[SearchItem]
    ) -> tuple[list[SearchItem], RetrieverReport]:
        """Reorder the first ``search_rerank_depth`` items. Exact definitions of a name
        in the query stay in front: the model only reads text and often prefers code
        that *uses* the name. A failing model costs the better order, not the search."""
        depth = self._settings.search_rerank_depth
        head, tail = items[:depth], items[depth:]
        t0 = time.perf_counter()
        texts = [f"{i.chunk.header}\n\n{i.chunk.content}" for i in head]
        try:
            scores = await anyio.to_thread.run_sync(reranker.score, query, texts)
        except Exception as exc:
            log.warning("rerank_failed", error=type(exc).__name__, model=reranker.name)
            return items, RetrieverReport("error", detail="rerank_failed")
        for item, score in zip(head, scores, strict=True):
            item.rerank_score = score
        pinned = [i for i in head if i.exact_symbol][:MAX_PINNED]
        rest = [i for i in head if not any(i is p for p in pinned)]
        rest.sort(key=lambda i: -(i.rerank_score or 0.0))  # stable: ties keep the fused order
        ms = (time.perf_counter() - t0) * 1000
        return [*pinned, *rest, *tail], RetrieverReport("ok", hits=len(head), ms=ms)

    async def _timed(self, reports: dict[str, RetrieverReport], name: str, coro: Any) -> list[Hit]:
        t0 = time.perf_counter()
        hits: list[Hit] = await coro
        reports[name] = RetrieverReport("ok", hits=len(hits), ms=(time.perf_counter() - t0) * 1000)
        return hits

    async def _model(self) -> ModelRef | None:
        if self._embedder is None:
            return None
        spec = self._embedder.spec
        model_id = await self._session.scalar(
            select(EmbeddingModel.id).where(
                EmbeddingModel.provider == spec.provider,
                EmbeddingModel.name == spec.name,
                EmbeddingModel.dimensions == spec.dimensions,
            )
        )
        return None if model_id is None else ModelRef(model_id, spec.dimensions)

    async def _window_groups(self, chunk_ids: set[int]) -> dict[int, int]:
        """chunk id -> symbol id, for chunks that are one window of a split
        function (``extra.parts`` set by the chunker)."""
        if not chunk_ids:
            return {}
        rows = await self._session.execute(
            select(CodeChunk.id, CodeChunk.symbol_id).where(
                CodeChunk.id.in_(chunk_ids),
                CodeChunk.symbol_id.is_not(None),
                CodeChunk.extra["parts"].astext.is_not(None),
            )
        )
        return {chunk_id: symbol_id for chunk_id, symbol_id in rows if symbol_id is not None}

    async def _load(
        self, fused: list[Fused], raw: dict[str, dict[int, float]], exact: set[int]
    ) -> list[SearchItem]:
        if not fused:
            return []
        rows = await self._session.execute(
            select(CodeChunk, File.path, File.language)
            .join(File, File.id == CodeChunk.file_id)
            .where(CodeChunk.id.in_([f.chunk_id for f in fused]))
        )
        by_id = {chunk.id: (chunk, path, language) for chunk, path, language in rows}
        items: list[SearchItem] = []
        for f in fused:
            if f.chunk_id not in by_id:  # deleted between ranking and loading
                continue
            chunk, path, language = by_id[f.chunk_id]
            scores = {name: raw[name][f.chunk_id] for name in f.ranks}
            items.append(
                SearchItem(
                    chunk, path, language, f.score, dict(f.ranks), scores, f.chunk_id in exact
                )
            )
        return items
