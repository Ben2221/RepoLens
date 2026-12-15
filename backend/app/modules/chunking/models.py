"""Retrieval units (chunks) of a file.

Chunks hang off content-addressed ``files`` (ADR-004) like symbols do, so an
unchanged file keeps its chunks -- and therefore its embeddings -- across
commits. ``files.chunker_version`` plays the role ``parser_version`` plays for
symbols: a better chunker re-chunks old files on the next job.

``content`` is the exact source text of ``start_line..end_line`` (except class
summaries, which are a folded view of that range). ``header`` is the short
context embedded with it; citations quote ``content`` only.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    Identity,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.db import Base

CHUNK_KINDS = ("function", "class", "class_summary", "module", "section", "text")


class CodeChunk(Base):
    __tablename__ = "code_chunks"
    __table_args__ = (
        CheckConstraint(f"kind IN ({', '.join(repr(k) for k in CHUNK_KINDS)})", name="kind_valid"),
        CheckConstraint("start_line >= 1 AND end_line >= start_line", name="line_range_valid"),
        CheckConstraint("octet_length(content_hash) = 32", name="content_hash_sha256"),
        # Chunks of a file in order (file view, citations, cascade lookups).
        Index("ix_code_chunks_file_id_start_line", "file_id", "start_line"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    file_id: Mapped[int] = mapped_column(ForeignKey("files.id", ondelete="CASCADE"), nullable=False)
    # Symbol rows are replaced when a file is re-parsed; chunks of that file
    # are deleted at the same moment, so SET NULL is only a safety net.
    symbol_id: Mapped[int | None] = mapped_column(
        ForeignKey("code_symbols.id", ondelete="SET NULL"), index=True
    )
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    start_line: Mapped[int] = mapped_column(Integer, nullable=False)
    end_line: Mapped[int] = mapped_column(Integer, nullable=False)
    header: Mapped[str] = mapped_column(Text, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    token_count: Mapped[int] = mapped_column(Integer, nullable=False)
    # sha256(header + "\n\n" + content): identical embedding inputs anywhere
    # share one provider call (dedupe lookup uses this index).
    content_hash: Mapped[bytes] = mapped_column(LargeBinary, nullable=False, index=True)
    extra: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
