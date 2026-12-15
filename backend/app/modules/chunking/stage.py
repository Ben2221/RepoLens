"""Chunking stage (sync, worker side). Same shape as the parsing stage:
select a batch -> compute outside any transaction -> replace rows in one
fenced transaction. ``files.chunker_version`` is both the "done" marker and
the resume point.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.modules.chunking.chunker import (
    CHUNKER_VERSION,
    ChunkLimits,
    ChunkResult,
    SymbolInfo,
    chunk_file,
)
from app.modules.chunking.models import CodeChunk
from app.modules.parsing.models import CodeSymbol
from app.modules.repositories.models import File, VersionFile

log = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class PendingFile:
    id: int
    path: str
    language: str | None
    content: str
    symbols: list[SymbolInfo]


def select_pending(
    session: Session, version_id: Any, *, after_id: int, limit: int
) -> list[PendingFile]:
    rows = session.execute(
        select(File.id, File.path, File.language, File.content)
        .join(VersionFile, VersionFile.file_id == File.id)
        .where(
            VersionFile.version_id == version_id,
            File.id > after_id,
            File.content.is_not(None),
            File.chunker_version.is_distinct_from(CHUNKER_VERSION),
        )
        .order_by(File.id)
        .limit(limit)
    ).all()
    if not rows:
        return []
    by_file: dict[int, list[SymbolInfo]] = defaultdict(list)
    for s in session.scalars(
        select(CodeSymbol).where(CodeSymbol.file_id.in_([r.id for r in rows]))
    ):
        by_file[s.file_id].append(
            SymbolInfo(
                id=s.id,
                parent_id=s.parent_id,
                kind=s.kind,
                name=s.name,
                qualified_name=s.qualified_name,
                start_line=s.start_line,
                end_line=s.end_line,
                signature=s.signature,
                declaration=bool(s.extra.get("declaration")),
            )
        )
    return [PendingFile(r.id, r.path, r.language, r.content, by_file[r.id]) for r in rows]


def chunk_pending(f: PendingFile, limits: ChunkLimits) -> ChunkResult:
    try:
        result = chunk_file(f.path, f.language, f.content, f.symbols, limits)
    except Exception:
        # A chunker bug must not fail the repository: the file just has no
        # chunks (and is marked done, so it is not retried every job).
        log.exception("chunk_crashed", file_id=f.id, path=f.path)
        return ChunkResult([], truncated=True)
    if result.truncated:
        log.info("chunk_truncated", file_id=f.id, path=f.path, chunks=len(result.chunks))
    return result


def store_chunks(session: Session, results: list[tuple[int, ChunkResult]]) -> None:
    if not results:
        return
    file_ids = [file_id for file_id, _ in results]
    # Embeddings of the old chunks cascade away with them.
    session.execute(delete(CodeChunk).where(CodeChunk.file_id.in_(file_ids)))
    rows = [
        {
            "file_id": file_id,
            "symbol_id": c.symbol_id,
            "kind": c.kind,
            "start_line": c.start_line,
            "end_line": c.end_line,
            "header": c.header,
            "content": c.content,
            "token_count": c.token_count,
            "content_hash": c.content_hash,
            "extra": c.extra,
        }
        for file_id, result in results
        for c in result.chunks
    ]
    if rows:
        session.execute(insert(CodeChunk), rows)
    session.execute(
        update(File),
        [{"id": file_id, "chunker_version": CHUNKER_VERSION} for file_id in file_ids],
    )


def version_chunk_stats(session: Session, version_id: Any) -> dict[str, int]:
    row = session.execute(
        select(func.count(), func.coalesce(func.sum(CodeChunk.token_count), 0))
        .select_from(CodeChunk)
        .join(VersionFile, VersionFile.file_id == CodeChunk.file_id)
        .where(VersionFile.version_id == version_id)
    ).one()
    return {"chunks": int(row[0]), "tokens": int(row[1])}
