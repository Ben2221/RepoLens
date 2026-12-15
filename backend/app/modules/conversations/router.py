from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response, status

from app.core.errors import ProblemDetail
from app.infra.rate_limit import get_rate_limiter
from app.modules.auth.dependencies import CurrentUser, SessionDep, SettingsDep
from app.modules.conversations.schemas import (
    AskRequest,
    ConversationOut,
    CreateConversationRequest,
    MessageOut,
)
from app.modules.conversations.service import ConversationService
from app.modules.conversations.sse import AnswerResponse
from app.modules.embeddings.providers import EmbeddingProvider
from app.modules.rag.llm import LLMProvider
from app.modules.repositories.router import ServiceDep as RepositoryServiceDep
from app.modules.retrieval.rerank import Reranker
from app.modules.retrieval.router import get_query_embedder, get_reranker
from app.shared.pagination import DEFAULT_LIMIT, CursorParam, LimitParam, Page, parse_cursor

router = APIRouter(prefix="/conversations", tags=["conversations"])
_problem = {"model": ProblemDetail}


def get_llm(request: Request) -> LLMProvider:
    """Process-wide provider built in the app lifespan."""
    llm: LLMProvider = request.app.state.llm
    return llm


def get_conversation_service(
    request: Request,
    session: SessionDep,
    settings: SettingsDep,
    repositories: RepositoryServiceDep,
) -> ConversationService:
    return ConversationService(session, request.app.state.session_factory, repositories, settings)


ServiceDep = Annotated[ConversationService, Depends(get_conversation_service)]


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=ConversationOut,
    responses={404: _problem, 409: _problem},
)
async def create_conversation(
    body: CreateConversationRequest, user: CurrentUser, service: ServiceDep
) -> ConversationOut:
    """Start a conversation about one indexed version of a repository."""
    conversation = await service.create(
        user, repository_id=body.repository_id, version_id=body.version_id, title=body.title
    )
    return ConversationOut.model_validate(conversation)


@router.get("", response_model=Page[ConversationOut])
async def list_conversations(
    user: CurrentUser,
    service: ServiceDep,
    repository_id: Annotated[uuid.UUID | None, Query()] = None,
    cursor: CursorParam = None,
    limit: LimitParam = DEFAULT_LIMIT,
) -> Page[ConversationOut]:
    """Newest first."""
    return await service.list_for_user(
        user, repository_id=repository_id, cursor=parse_cursor(cursor), limit=limit
    )


@router.get("/{conversation_id}", response_model=ConversationOut, responses={404: _problem})
async def get_conversation(
    conversation_id: uuid.UUID, user: CurrentUser, service: ServiceDep
) -> ConversationOut:
    return ConversationOut.model_validate(await service.get_owned(user, conversation_id))


@router.delete(
    "/{conversation_id}", status_code=status.HTTP_204_NO_CONTENT, responses={404: _problem}
)
async def delete_conversation(
    conversation_id: uuid.UUID, user: CurrentUser, service: ServiceDep
) -> Response:
    await service.delete(user, conversation_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/{conversation_id}/messages", response_model=Page[MessageOut], responses={404: _problem}
)
async def list_messages(
    conversation_id: uuid.UUID,
    user: CurrentUser,
    service: ServiceDep,
    cursor: CursorParam = None,
    limit: LimitParam = DEFAULT_LIMIT,
) -> Page[MessageOut]:
    """Messages with their citations, newest first."""
    return await service.list_messages(
        user, conversation_id, cursor=parse_cursor(cursor), limit=limit
    )


@router.post(
    "/{conversation_id}/messages",
    status_code=status.HTTP_200_OK,  # explicit: FastAPI cannot infer it from AnswerResponse
    response_class=AnswerResponse,
    responses={
        200: {
            "description": "Server-Sent Events: start, delta (repeated), then done or error",
            "content": {"text/event-stream": {"schema": {"type": "string"}}},
        },
        404: _problem,
        409: _problem,
        429: _problem,
    },
)
async def ask(
    conversation_id: uuid.UUID,
    body: AskRequest,
    request: Request,
    user: CurrentUser,
    settings: SettingsDep,
    service: ServiceDep,
    embedder: Annotated[EmbeddingProvider | None, Depends(get_query_embedder)],
    reranker: Annotated[Reranker | None, Depends(get_reranker)],
    llm: Annotated[LLMProvider, Depends(get_llm)],
) -> AnswerResponse:
    """Ask a question. The answer streams back with ``[C<n>]`` markers that
    always refer to a source listed in the ``start`` event. Closing the
    connection stops the model; the partial answer is kept as ``cancelled``."""
    await get_rate_limiter(request).enforce(
        f"ask:user:{user.id}", limit=settings.rl_ask_per_user, window_s=60
    )
    return AnswerResponse(
        await service.ask(
            user, conversation_id, body.content, embedder=embedder, reranker=reranker, llm=llm
        )
    )
