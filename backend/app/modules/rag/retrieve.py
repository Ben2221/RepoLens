"""Question -> labelled sources: search, complete split functions, add callers and
callees, pack."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.modules.chunking.models import CodeChunk
from app.modules.embeddings.providers import EmbeddingProvider
from app.modules.rag.context import Candidate, Source, pack_sources
from app.modules.rag.neighbors import graph_neighbors
from app.modules.repositories.models import File
from app.modules.retrieval.query import analyze_query
from app.modules.retrieval.rerank import Reranker
from app.modules.retrieval.searcher import HybridSearcher, SearchItem

# answer_graph = "early": neighbours go behind this many search results.
EARLY_POSITION = 5


@dataclass(frozen=True, slots=True)
class RetrievedContext:
    sources: list[Source]
    trace: dict[str, Any]  # stored with the answer, for debugging and evaluation


def search_query(question: str, previous_question: str | None) -> str:
    """A follow-up such as "where is that called?" names nothing to search
    for, so it borrows the previous question's words. One that names an
    identifier stands on its own. (Cheaper and more predictable than having
    the model rewrite the question; weaker when the topic changes.)"""
    if previous_question is None or analyze_query(question).identifiers:
        return question
    return f"{previous_question}\n{question}"


async def retrieve_context(
    session: AsyncSession,
    embedder: EmbeddingProvider | None,
    settings: Settings,
    *,
    version_id: uuid.UUID,
    query: str,
    reranker: Reranker | None = None,
) -> RetrievedContext:
    outcome = await HybridSearcher(session, embedder, settings, reranker).search(
        version_id, query, limit=settings.answer_search_limit
    )
    candidates = [_candidate(item.chunk, item.path) for item in outcome.items]
    candidates += await _other_windows(session, outcome.items)
    neighbor_ids: set[int] = set()
    if settings.answer_graph != "off":
        rows = await graph_neighbors(
            session, version_id, outcome.items, limit=settings.answer_graph_neighbors
        )
        neighbors = [_candidate(chunk, path) for chunk, path in rows]
        neighbor_ids = {c.chunk_id for c in neighbors}
        at = EARLY_POSITION if settings.answer_graph == "early" else len(candidates)
        candidates[at:at] = neighbors
    sources = pack_sources(candidates, max_tokens=settings.answer_context_tokens)
    return RetrievedContext(
        sources,
        {
            "query": query,
            "identifiers": outcome.identifiers,
            "embedding_model": outcome.embedding_model,
            "retrievers": {name: r.status for name, r in outcome.retrievers.items()},
            "took_ms": round(outcome.took_ms, 1),
            "sources": [
                {
                    "label": s.label,
                    "chunk_id": s.chunk_id,
                    "path": s.path,
                    "start_line": s.start_line,
                    "end_line": s.end_line,
                    "via": "graph" if s.chunk_id in neighbor_ids else "search",
                }
                for s in sources
            ],
        },
    )


def _candidate(chunk: CodeChunk, path: str) -> Candidate:
    return Candidate(
        chunk.id, path, chunk.kind, chunk.start_line, chunk.end_line, chunk.header, chunk.content
    )


async def _other_windows(session: AsyncSession, items: Sequence[SearchItem]) -> list[Candidate]:
    """Search returns one window per split function. If the question names that
    function, offer the rest of it too (last, so they only use spare budget)."""
    symbol_ids = {
        i.chunk.symbol_id
        for i in items
        if i.exact_symbol and i.chunk.symbol_id is not None and "parts" in i.chunk.extra
    }
    if not symbol_ids:
        return []
    rows = await session.execute(
        select(CodeChunk, File.path)
        .join(File, File.id == CodeChunk.file_id)
        .where(
            CodeChunk.symbol_id.in_(symbol_ids),
            CodeChunk.extra["parts"].astext.is_not(None),
            CodeChunk.id.not_in([i.chunk.id for i in items]),
        )
        .order_by(CodeChunk.file_id, CodeChunk.start_line)
    )
    return [_candidate(chunk, path) for chunk, path in rows]
