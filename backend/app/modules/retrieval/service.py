"""Search use case (API side): authorization, version resolution, mapping to
the response schema. Ranking lives in ``searcher.py``."""

from __future__ import annotations

import dataclasses
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.modules.auth.models import User
from app.modules.embeddings.providers import EmbeddingProvider
from app.modules.repositories.service import RepositoryService
from app.modules.retrieval.rerank import Reranker
from app.modules.retrieval.retrievers import SearchFilters
from app.modules.retrieval.schemas import RetrieverOut, SearchHit, SearchRequest, SearchResponse
from app.modules.retrieval.searcher import HybridSearcher


class RetrievalService:
    def __init__(
        self,
        session: AsyncSession,
        repositories: RepositoryService,
        embedder: EmbeddingProvider | None,
        settings: Settings,
        reranker: Reranker | None = None,
    ) -> None:
        self._repositories = repositories
        self._searcher = HybridSearcher(session, embedder, settings, reranker)

    async def search(
        self, user: User, repository_id: uuid.UUID, body: SearchRequest
    ) -> SearchResponse:
        repo = await self._repositories.get_owned(user, repository_id)
        version = await self._repositories.resolve_version(repo, body.version_id)
        outcome = await self._searcher.search(
            version.id,
            body.query,
            mode=body.mode,
            filters=SearchFilters(
                languages=tuple(body.filters.languages), path_prefix=body.filters.path_prefix
            ),
            limit=body.limit,
        )
        return SearchResponse(
            version_id=version.id,
            commit_sha=version.commit_sha,
            query=body.query,
            mode=body.mode,
            identifiers=outcome.identifiers,
            embedding_model=outcome.embedding_model,
            retrievers={
                name: RetrieverOut(**dataclasses.asdict(report))
                for name, report in outcome.retrievers.items()
            },
            reranker=(
                RetrieverOut(**dataclasses.asdict(outcome.reranker)) if outcome.reranker else None
            ),
            took_ms=round(outcome.took_ms, 2),
            items=[
                SearchHit(
                    chunk_id=item.chunk.id,
                    path=item.path,
                    language=item.language,
                    kind=item.chunk.kind,
                    start_line=item.chunk.start_line,
                    end_line=item.chunk.end_line,
                    symbol_id=item.chunk.symbol_id,
                    header=item.chunk.header,
                    content=item.chunk.content,
                    metadata=item.chunk.extra,
                    score=item.score,
                    ranks=item.ranks,
                    scores=item.scores,
                    exact_symbol=item.exact_symbol,
                    rerank_score=item.rerank_score,
                )
                for item in outcome.items
            ],
        )
