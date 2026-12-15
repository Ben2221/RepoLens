from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Request

from app.core.errors import ProblemDetail
from app.infra.rate_limit import get_rate_limiter
from app.modules.auth.dependencies import CurrentUser, SessionDep, SettingsDep
from app.modules.embeddings.providers import EmbeddingProvider
from app.modules.repositories.router import ServiceDep as RepositoryServiceDep
from app.modules.retrieval.rerank import Reranker
from app.modules.retrieval.schemas import SearchRequest, SearchResponse
from app.modules.retrieval.service import RetrievalService

router = APIRouter(tags=["search"])
_problem = {"model": ProblemDetail}


def get_query_embedder(request: Request) -> EmbeddingProvider | None:
    """Process-wide provider built in the app lifespan (None if not configured)."""
    embedder: EmbeddingProvider | None = getattr(request.app.state, "query_embedder", None)
    return embedder


def get_reranker(request: Request) -> Reranker | None:
    """Process-wide cross-encoder (None unless configured)."""
    reranker: Reranker | None = getattr(request.app.state, "reranker", None)
    return reranker


def get_retrieval_service(
    session: SessionDep,
    settings: SettingsDep,
    repositories: RepositoryServiceDep,
    embedder: Annotated[EmbeddingProvider | None, Depends(get_query_embedder)],
    reranker: Annotated[Reranker | None, Depends(get_reranker)],
) -> RetrievalService:
    return RetrievalService(session, repositories, embedder, settings, reranker)


@router.post(
    "/repositories/{repository_id}/search",
    response_model=SearchResponse,
    responses={404: _problem, 409: _problem, 429: _problem, 503: _problem},
)
async def search(
    repository_id: uuid.UUID,
    body: SearchRequest,
    request: Request,
    user: CurrentUser,
    settings: SettingsDep,
    service: Annotated[RetrievalService, Depends(get_retrieval_service)],
) -> SearchResponse:
    """Hybrid code search: vector + full-text + symbol-name retrieval fused
    with Reciprocal Rank Fusion. ``mode`` runs one retriever alone (debugging,
    evaluation). POST because the body carries filters; it changes nothing."""
    # Per user, not per IP: each search can cost an embedding API call.
    await get_rate_limiter(request).enforce(
        f"search:user:{user.id}", limit=settings.rl_search_per_user, window_s=60
    )
    return await service.search(user, repository_id, body)
