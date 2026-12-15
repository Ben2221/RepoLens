"""Conversation use cases.

Asking a question has three parts, so that no database connection is held
while the model writes (which can take minutes):

1. ``ask`` -- checks, search, then both messages in one commit. Any failure up
   to here is an ordinary HTTP error and leaves nothing behind.
2. ``stream_answer`` (rag module) -- model events to client events; no database.
3. ``_save_answer`` -- a new short transaction with the final status.
"""

from __future__ import annotations

import inspect
import itertools
import uuid
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.errors import ConflictError, NotFoundError, RateLimitedError
from app.core.logging import get_logger
from app.infra.db import bind_tenant
from app.modules.auth.models import User
from app.modules.conversations.models import (
    ONE_STREAMING_INDEX,
    Conversation,
    LLMUsage,
    Message,
    MessageCitation,
    MessageStatus,
)
from app.modules.conversations.schemas import CitationOut, ConversationOut, MessageOut
from app.modules.embeddings.providers import EmbeddingProvider
from app.modules.rag.answer import TRUNCATED, AnswerResult, ClientEvent, Save, stream_answer
from app.modules.rag.context import Source
from app.modules.rag.llm import LLMProvider, LLMRequest
from app.modules.rag.prompts import CURRENT, PROMPTS, build_messages, fit_history
from app.modules.rag.retrieve import retrieve_context, search_query
from app.modules.repositories.models import Repository, VersionStatus
from app.modules.repositories.service import RepositoryService, ensure_access
from app.modules.retrieval.rerank import Reranker
from app.shared.clock import utcnow
from app.shared.pagination import Page

log = get_logger(__name__)

TITLE_LENGTH = 80
# A streaming message older than the answer deadline plus this was orphaned
# by a crashed process.
STALE_GRACE_S = 60


@dataclass(frozen=True, slots=True)
class PendingAnswer:
    """One answer, stored as ``streaming`` and ready to be streamed.

    The holder must call ``close`` in the end, whether or not it read
    ``events``: that stops the model and stores the final status.
    """

    start: dict[str, Any]  # data of the first event
    body: AsyncGenerator[ClientEvent]
    save: Save

    async def events(self) -> AsyncGenerator[ClientEvent]:
        yield ClientEvent("start", self.start)
        async for event in self.body:
            yield event

    async def close(self) -> None:
        if inspect.getasyncgenstate(self.body) == inspect.AGEN_CREATED:
            # The client left before the body was started. A generator that
            # never ran does not run its own cleanup.
            await self.save(AnswerResult())
        await self.body.aclose()  # does nothing if it already finished


class ConversationService:
    def __init__(
        self,
        session: AsyncSession,
        session_factory: async_sessionmaker[AsyncSession],
        repositories: RepositoryService,
        settings: Settings,
    ) -> None:
        self._session = session
        self._session_factory = session_factory
        self._repositories = repositories
        self._settings = settings

    # --- Conversations ---------------------------------------------------------------

    async def create(
        self,
        user: User,
        *,
        repository_id: uuid.UUID,
        version_id: uuid.UUID | None,
        title: str | None,
    ) -> Conversation:
        repo = await self._repositories.get_owned(user, repository_id)
        # Held until commit: keeps garbage collection (ingestion/gc.py) away between
        # checking the version and pinning the conversation to it.
        locked = await self._session.scalar(
            select(Repository.id)
            .where(Repository.id == repo.id)
            .with_for_update(read=True, key_share=True)
        )
        if locked is None:
            raise NotFoundError("Repository not found")
        version = await self._repositories.resolve_version(repo, version_id)
        if version.status != VersionStatus.READY.value:
            raise ConflictError("This version is not indexed", code="repository_not_ready")
        conversation = Conversation(
            user_id=user.id, repository_id=repo.id, version_id=version.id, title=title
        )
        self._session.add(conversation)
        await self._session.commit()
        return conversation

    async def get_owned(self, user: User, conversation_id: uuid.UUID) -> Conversation:
        conversation = await self._session.scalar(
            select(Conversation).where(
                Conversation.id == conversation_id, Conversation.user_id == user.id
            )
        )
        if conversation is None:
            raise NotFoundError("Conversation not found")
        return conversation

    async def _get_readable(self, user: User, conversation_id: uuid.UUID) -> Conversation:
        """For everything that shows code: answers quote it."""
        conversation = await self.get_owned(user, conversation_id)
        ensure_access(await self._repositories.get_owned(user, conversation.repository_id))
        return conversation

    async def list_for_user(
        self,
        user: User,
        *,
        repository_id: uuid.UUID | None,
        cursor: uuid.UUID | None,
        limit: int,
    ) -> Page[ConversationOut]:
        stmt = select(Conversation).where(Conversation.user_id == user.id)
        if repository_id is not None:
            stmt = stmt.where(Conversation.repository_id == repository_id)
        if cursor is not None:
            stmt = stmt.where(Conversation.id < cursor)
        rows = list(
            await self._session.scalars(stmt.order_by(Conversation.id.desc()).limit(limit + 1))
        )
        page = rows[:limit]
        return Page(
            items=[ConversationOut.model_validate(c) for c in page],
            next_cursor=str(page[-1].id) if len(rows) > limit else None,
        )

    async def delete(self, user: User, conversation_id: uuid.UUID) -> None:
        conversation = await self.get_owned(user, conversation_id)
        await self._session.delete(conversation)  # messages and citations cascade
        await self._session.commit()

    async def list_messages(
        self, user: User, conversation_id: uuid.UUID, *, cursor: uuid.UUID | None, limit: int
    ) -> Page[MessageOut]:
        """Newest first: a chat window opens at the end of the conversation."""
        await self._get_readable(user, conversation_id)
        stmt = select(Message).where(Message.conversation_id == conversation_id)
        if cursor is not None:
            stmt = stmt.where(Message.id < cursor)
        rows = list(await self._session.scalars(stmt.order_by(Message.id.desc()).limit(limit + 1)))
        page = rows[:limit]
        citations: dict[uuid.UUID, list[CitationOut]] = {m.id: [] for m in page}
        for c in await self._session.scalars(
            select(MessageCitation).where(MessageCitation.message_id.in_(list(citations)))
        ):
            citations[c.message_id].append(CitationOut.model_validate(c))
        return Page(
            items=[_message_out(m, citations[m.id]) for m in page],
            next_cursor=str(page[-1].id) if len(rows) > limit else None,
        )

    # --- Asking -------------------------------------------------------------------------

    async def ask(
        self,
        user: User,
        conversation_id: uuid.UUID,
        question: str,
        *,
        embedder: EmbeddingProvider | None,
        llm: LLMProvider,
        reranker: Reranker | None = None,
    ) -> PendingAnswer:
        settings = self._settings
        conversation = await self._get_readable(user, conversation_id)
        await self._check_token_budget(user)
        # Before the search: a duplicate click should not pay for an embedding.
        # The unique index below decides races that slip past this check.
        await self._check_no_answer_in_progress(conversation.id)

        turns = await self._past_turns(conversation.id)
        context = await retrieve_context(
            self._session,
            embedder,
            settings,
            version_id=conversation.version_id,
            query=search_query(question, turns[-1][0] if turns else None),
            reranker=reranker,
        )
        history = fit_history(turns, max_tokens=settings.answer_history_tokens)
        request = LLMRequest(
            system=PROMPTS[CURRENT],
            messages=build_messages(question, context.sources, history),
            max_tokens=settings.llm_max_output_tokens,
        )

        user_message = Message(
            conversation_id=conversation.id,
            role="user",
            content=question,
            status=MessageStatus.COMPLETE.value,
        )
        if conversation.title is None:
            conversation.title = _title(question)
        try:
            self._session.add(user_message)
            await self._session.flush()  # its id must sort before the answer's
            answer = Message(
                conversation_id=conversation.id,
                role="assistant",
                status=MessageStatus.STREAMING.value,
                prompt_version=CURRENT,
                retrieval=context.trace,
            )
            self._session.add(answer)
            await self._session.commit()  # also returns the connection to the pool
        except IntegrityError as exc:
            await self._session.rollback()
            if ONE_STREAMING_INDEX in str(exc.orig):
                raise _answer_in_progress() from exc
            raise NotFoundError("Conversation not found") from exc  # deleted meanwhile

        answer_id, user_id, session_factory = answer.id, user.id, self._session_factory

        async def save(result: AnswerResult) -> None:
            await _save_answer(session_factory, answer_id, user_id, context.sources, result)

        return PendingAnswer(
            start={
                "user_message_id": str(user_message.id),
                "message_id": str(answer_id),
                "sources": [_source_out(s).model_dump() for s in context.sources],
            },
            body=stream_answer(
                request,
                context.sources,
                llm,
                save,
                heartbeat_s=settings.answer_heartbeat_s,
                deadline_s=settings.answer_deadline_s,
            ),
            save=save,
        )

    async def _check_token_budget(self, user: User) -> None:
        used = await self._session.scalar(
            select(func.sum(LLMUsage.input_tokens + LLMUsage.output_tokens)).where(
                LLMUsage.user_id == user.id,
                LLMUsage.created_at > utcnow() - timedelta(hours=24),
            )
        )
        if (used or 0) >= self._settings.llm_daily_tokens_per_user:
            raise RateLimitedError(
                "Daily token budget used up; it frees up over the next 24 hours",
                code="token_budget_exceeded",
            )

    async def _check_no_answer_in_progress(self, conversation_id: uuid.UUID) -> None:
        max_age = timedelta(seconds=self._settings.answer_deadline_s + STALE_GRACE_S)
        streaming = (
            Message.conversation_id == conversation_id,
            Message.status == MessageStatus.STREAMING.value,
        )
        await self._session.execute(
            update(Message)
            .where(*streaming, Message.created_at < utcnow() - max_age)
            .values(
                status=MessageStatus.FAILED.value,
                error_code="interrupted",
                completed_at=utcnow(),
            )
        )
        if await self._session.scalar(select(Message.id).where(*streaming)) is not None:
            raise _answer_in_progress()

    async def _past_turns(self, conversation_id: uuid.UUID) -> list[tuple[str, str]]:
        """Recent (question, complete answer) pairs, oldest first."""
        limit = self._settings.answer_history_turns * 2
        if limit == 0:
            return []
        rows = list(
            await self._session.scalars(
                select(Message)
                .where(Message.conversation_id == conversation_id)
                .order_by(Message.id.desc())
                .limit(limit)
            )
        )
        rows.reverse()
        return [
            (q.content, a.content)
            for q, a in itertools.pairwise(rows)
            if q.role == "user"
            and a.role == "assistant"
            and a.status == MessageStatus.COMPLETE.value
        ]


async def _save_answer(
    session_factory: async_sessionmaker[AsyncSession],
    message_id: uuid.UUID,
    user_id: uuid.UUID,
    sources: list[Source],
    result: AnswerResult,
) -> None:
    async with session_factory() as session:
        await bind_tenant(session, user_id)
        if result.model is not None and (result.input_tokens or result.output_tokens):
            session.add(
                LLMUsage(
                    user_id=user_id,
                    model=result.model,
                    input_tokens=result.input_tokens,
                    output_tokens=result.output_tokens,
                )
            )
        updated = await session.scalar(
            update(Message)
            .where(Message.id == message_id, Message.status == MessageStatus.STREAMING.value)
            .values(
                status=result.status,
                content=result.content.replace("\x00", ""),
                error_code=result.error_code,
                stop_reason=result.stop_reason,
                model=result.model,
                input_tokens=result.input_tokens,
                output_tokens=result.output_tokens,
                invalid_citations=result.invalid_citations,
                completed_at=utcnow(),
            )
            .returning(Message.id)
        )
        # None: the conversation was deleted while the answer was written.
        # The usage still counts.
        if updated is not None:
            session.add_all(
                MessageCitation(message_id=message_id, **_source_out(s).model_dump())
                for s in sources
                if s.label in result.cited
            )
        await session.commit()
    log.info(
        "answer_finished",
        message_id=str(message_id),
        status=result.status,
        error_code=result.error_code,
        model=result.model,
        input_tokens=result.input_tokens,
        output_tokens=result.output_tokens,
        citations=len(result.cited),
        invalid_citations=result.invalid_citations,
    )


def _answer_in_progress() -> ConflictError:
    return ConflictError(
        "This conversation is still answering the previous question", code="answer_in_progress"
    )


def _title(question: str) -> str:
    line = " ".join(question.split())
    return line if len(line) <= TITLE_LENGTH else line[: TITLE_LENGTH - 3].rstrip() + "..."


def _source_out(source: Source) -> CitationOut:
    symbol = next(
        (
            line.removeprefix("Symbol: ")
            for line in source.header.splitlines()
            if line.startswith("Symbol: ")
        ),
        None,
    )
    return CitationOut(
        label=source.label,
        chunk_id=source.chunk_id,
        path=source.path,
        start_line=source.start_line,
        end_line=source.end_line,
        symbol=symbol,
    )


def _message_out(message: Message, citations: list[CitationOut]) -> MessageOut:
    return MessageOut(
        id=message.id,
        role=message.role,
        content=message.content,
        status=message.status,
        error_code=message.error_code,
        truncated=message.stop_reason in TRUNCATED,
        model=message.model,
        prompt_version=message.prompt_version,
        citations=sorted(citations, key=lambda c: int(c.label[1:])),
        created_at=message.created_at,
        completed_at=message.completed_at,
    )
