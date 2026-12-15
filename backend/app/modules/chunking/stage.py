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
    """Replace a batch of files' chunks with the newly computed ones, as a
    *diff* keyed by ``(file_id, content_hash)``:

    * unchanged text -> the existing row is kept (same id, same embedding);
      only position, kind, symbol link and metadata are updated;
    * new text -> inserted (embedded later);
    * text that disappeared -> deleted (its embedding cascades away).

    Why not delete-and-insert: the deleted rows would take their vectors with
    them, so a parser or chunker upgrade that leaves text unchanged would
    re-embed (and re-pay for) the whole repository. Stable ids also keep
    citations of old answers pointing at real rows.
    """
    if not results:
        return
    file_ids = [file_id for file_id, _ in results]
    existing: dict[tuple[int, bytes], list[int]] = defaultdict(list)
    for row in session.execute(
        select(CodeChunk.id, CodeChunk.file_id, CodeChunk.content_hash)
        .where(CodeChunk.file_id.in_(file_ids))
        .order_by(CodeChunk.id)
    ):
        existing[(row.file_id, bytes(row.content_hash))].append(row.id)

    updates: list[dict[str, Any]] = []
    inserts: list[dict[str, Any]] = []
    for file_id, result in results:
        for c in result.chunks:
            fields = {
                "symbol_id": c.symbol_id,
                "kind": c.kind,
                "start_line": c.start_line,
                "end_line": c.end_line,
                "extra": c.extra,
            }
            kept = existing.get((file_id, c.content_hash))
            if kept:
                updates.append({"id": kept.pop(0), **fields})
            else:
                inserts.append(
                    {
                        "file_id": file_id,
                        "header": c.header,
                        "content": c.content,
                        "token_count": c.token_count,
                        "content_hash": c.content_hash,
                        **fields,
                    }
                )

    stale = [cid for ids in existing.values() for cid in ids]
    if stale:
        session.execute(delete(CodeChunk).where(CodeChunk.id.in_(stale)))
    if updates:
        session.execute(update(CodeChunk), updates)  # bulk UPDATE by primary key
    if inserts:
        session.execute(insert(CodeChunk), inserts)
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
