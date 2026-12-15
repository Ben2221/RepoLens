"""Symbols and raw references extracted from a file.

Both tables hang off ``files`` (content-addressed, ADR-004): a file whose blob
SHA did not change between commits keeps its rows, so a re-index only parses
changed files. ``files.parser_version`` records which extractor produced the
rows, so improving an adapter re-parses old files on the next sync instead of
serving stale results forever.

``symbol_references`` stores *unresolved* names exactly as written
(``self.repo.save``, ``./utils``, ``<vector>``). Resolving them to symbols
depends on the other files in a version, so that happens per version in
Phase 9 (``resolved_edges``); the per-file layer stays immutable and reusable.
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
    String,
    Text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.db import Base
from app.modules.parsing.types import ReferenceKind, SymbolKind


def _in(column: str, values: type[SymbolKind] | type[ReferenceKind]) -> str:
    return f"{column} IN ({', '.join(repr(m.value) for m in values)})"


class CodeSymbol(Base):
    __tablename__ = "code_symbols"
    __table_args__ = (
        CheckConstraint(_in("kind", SymbolKind), name="kind_valid"),
        CheckConstraint("start_line >= 1 AND end_line >= start_line", name="line_range_valid"),
        # File outline: WHERE file_id = ? ORDER BY start_line (also serves the
        # FK / cascade-delete lookup on file_id).
        Index("ix_code_symbols_file_id_start_line", "file_id", "start_line"),
        # Fuzzy / substring identifier search (ILIKE '%q%', similarity()).
        Index(
            "ix_code_symbols_name_trgm",
            "name",
            postgresql_using="gin",
            postgresql_ops={"name": "gin_trgm_ops"},
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    file_id: Mapped[int] = mapped_column(ForeignKey("files.id", ondelete="CASCADE"), nullable=False)
    # Self reference: method -> class -> namespace. Indexed so deleting a
    # parent's cascade does not scan the table.
    parent_id: Mapped[int | None] = mapped_column(
        ForeignKey("code_symbols.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    qualified_name: Mapped[str] = mapped_column(Text, nullable=False)
    start_line: Mapped[int] = mapped_column(Integer, nullable=False)
    end_line: Mapped[int] = mapped_column(Integer, nullable=False)
    start_byte: Mapped[int] = mapped_column(Integer, nullable=False)
    end_byte: Mapped[int] = mapped_column(Integer, nullable=False)
    signature: Mapped[str | None] = mapped_column(Text)
    docstring: Mapped[str | None] = mapped_column(Text)
    # Language-specific facts (decorators, modifiers, exported, declaration...).
    # "metadata" is reserved by SQLAlchemy's declarative base, hence "extra".
    extra: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)


class SymbolReference(Base):
    __tablename__ = "symbol_references"
    __table_args__ = (CheckConstraint(_in("kind", ReferenceKind), name="kind_valid"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    file_id: Mapped[int] = mapped_column(
        ForeignKey("files.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # Enclosing symbol (the caller); NULL for file-level code such as imports.
    source_symbol_id: Mapped[int | None] = mapped_column(
        ForeignKey("code_symbols.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    target: Mapped[str] = mapped_column(Text, nullable=False)
    line: Mapped[int] = mapped_column(Integer, nullable=False)
    extra: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
