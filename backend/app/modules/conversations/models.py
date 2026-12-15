"""Saved question-and-answer threads.

* A conversation is pinned to one repository version, so answers and their
  line numbers stay true after the repository is synced again.
* An assistant message is inserted as ``streaming`` before the model is
  called and gets its final status when the stream ends. The partial unique
  index allows one streaming answer per conversation: two racing questions
  cannot both pass, whichever API process they reach.
* ``message_citations`` copies path and lines: chunks can be rebuilt (a new
  chunker version), and an old answer must still point at the right code.
* ``llm_usage`` is separate from messages, so deleting a conversation does
  not give its tokens back to the daily budget.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    String,
    Text,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.db import Base, TimestampMixin
from app.shared.ids import uuid7

ONE_STREAMING_INDEX = "uq_messages_one_streaming_per_conversation"


class MessageStatus(enum.StrEnum):
    STREAMING = "streaming"
    COMPLETE = "complete"
    FAILED = "failed"
    CANCELLED = "cancelled"


class Conversation(TimestampMixin, Base):
    __tablename__ = "conversations"
    __table_args__ = (Index("ix_conversations_user_id_id", "user_id", "id"),)
    __mapper_args__ = {"eager_defaults": True}  # noqa: RUF012

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid7)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    repository_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("repositories.id", ondelete="CASCADE"), index=True, nullable=False
    )
    # No cascade: garbage collection of versions must never delete a conversation.
    version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("repository_versions.id"), index=True, nullable=False
    )
    # NULL until the first question, which then becomes the title.
    title: Mapped[str | None] = mapped_column(String(200))


class Message(Base):
    __tablename__ = "messages"
    __table_args__ = (
        CheckConstraint("role IN ('user', 'assistant')", name="role_valid"),
        CheckConstraint(
            "status IN ('streaming', 'complete', 'failed', 'cancelled')", name="status_valid"
        ),
        CheckConstraint("role = 'assistant' OR status = 'complete'", name="user_message_complete"),
        Index("ix_messages_conversation_id_id", "conversation_id", "id"),
        Index(
            ONE_STREAMING_INDEX,
            "conversation_id",
            unique=True,
            postgresql_where=text("status = 'streaming'"),
        ),
    )
    __mapper_args__ = {"eager_defaults": True}  # noqa: RUF012

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid7)
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False
    )
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    # --- assistant messages only ---
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_code: Mapped[str | None] = mapped_column(String(64))
    stop_reason: Mapped[str | None] = mapped_column(String(64))
    model: Mapped[str | None] = mapped_column(String(100))
    prompt_version: Mapped[str | None] = mapped_column(String(32))
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    invalid_citations: Mapped[int | None] = mapped_column(Integer)
    # What was searched for and which sources the model saw.
    retrieval: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))


class MessageCitation(Base):
    __tablename__ = "message_citations"
    __table_args__ = (
        CheckConstraint("start_line >= 1 AND end_line >= start_line", name="line_range_valid"),
    )

    message_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("messages.id", ondelete="CASCADE"), primary_key=True
    )
    label: Mapped[str] = mapped_column(String(8), primary_key=True)
    chunk_id: Mapped[int | None] = mapped_column(
        ForeignKey("code_chunks.id", ondelete="SET NULL"), index=True
    )
    path: Mapped[str] = mapped_column(Text, nullable=False)
    start_line: Mapped[int] = mapped_column(Integer, nullable=False)
    end_line: Mapped[int] = mapped_column(Integer, nullable=False)
    symbol: Mapped[str | None] = mapped_column(Text)


class LLMUsage(Base):
    __tablename__ = "llm_usage"
    __table_args__ = (Index("ix_llm_usage_user_id_created_at", "user_id", "created_at"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    model: Mapped[str] = mapped_column(String(100), nullable=False)
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
