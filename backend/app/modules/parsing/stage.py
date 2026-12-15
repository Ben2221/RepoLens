"""Parsing stage of the ingestion pipeline (synchronous; runs in workers).

The pipeline drives the loop (it owns the job lease and fencing); this module
supplies the three pieces it needs:

1. :func:`select_pending` -- next batch of this version's files that need
   parsing: a supported language, content stored, and either never parsed or
   parsed by an older adapter version. Keyset pagination on ``files.id``.
2. :func:`parse_file` -- pure CPU work, done *outside* any transaction so no
   connection or row lock is held while tree-sitter runs.
3. :func:`store_results` -- replace a batch's symbols/references and mark the
   files parsed, all in the caller's transaction.

Why this is restartable and idempotent
--------------------------------------
"Needs parsing" is derived from ``files.parser_version``, which is set in the
same transaction that stores the symbols. A crash mid-stage therefore loses at
most one uncommitted batch, and the retry simply selects what is still
pending. Storing deletes a file's previous rows first, so re-parsing (a retry,
or a newer adapter version) never duplicates symbols.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import delete, func, insert, or_, select, text, update
from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.modules.parsing.models import CodeSymbol, SymbolReference
from app.modules.parsing.registry import AdapterRegistry
from app.modules.parsing.types import ParseResult, ParseStatus
from app.modules.repositories.models import File, RepositoryVersion, VersionFile

log = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class ParseLimits:
    timeout_s: float = 5.0
    max_symbols: int = 5_000
    max_references: int = 20_000


@dataclass(frozen=True, slots=True)
class PendingFile:
    id: int
    path: str
    language: str
    content: str


@dataclass(frozen=True, slots=True)
class FileParse:
    file_id: int
    parser_version: int
    result: ParseResult


def select_pending(
    session: Session,
    version_id: Any,
    versions: dict[str, int],
    *,
    after_id: int,
    limit: int,
) -> list[PendingFile]:
    # One OR-branch per language: "language = L AND parser_version IS
    # DISTINCT FROM current(L)". IS DISTINCT FROM treats NULL (never parsed)
    # as different, which plain != would not.
    needs_parse = or_(
        *[
            (File.language == lang) & File.parser_version.is_distinct_from(ver)
            for lang, ver in versions.items()
        ]
    )
    rows = session.execute(
        select(File.id, File.path, File.language, File.content)
        .join(VersionFile, VersionFile.file_id == File.id)
        .where(
            VersionFile.version_id == version_id,
            File.id > after_id,
            File.content.is_not(None),
            needs_parse,
        )
        .order_by(File.id)
        .limit(limit)
    ).all()
    return [PendingFile(r.id, r.path, r.language, r.content) for r in rows]


def parse_file(registry: AdapterRegistry, f: PendingFile, limits: ParseLimits) -> FileParse:
    adapter = registry.for_file(f.language, f.path)
    if adapter is None:  # cannot happen with select_pending; defensive
        return FileParse(f.id, 0, ParseResult(ParseStatus.FAILED, detail="no adapter"))
    try:
        result = adapter.parse(
            f.content.encode("utf-8"),
            timeout_s=limits.timeout_s,
            max_symbols=limits.max_symbols,
            max_references=limits.max_references,
        )
    except Exception as exc:
        # An adapter bug must not fail the whole repository: record the file
        # as failed (so it is not retried forever) and keep going.
        log.exception("parse_crashed", file_id=f.id, path=f.path, language=f.language)
        result = ParseResult(ParseStatus.FAILED, detail=f"adapter error: {type(exc).__name__}")
    if result.status is not ParseStatus.PARSED:
        log.info(
            "parse_incomplete",
            file_id=f.id,
            path=f.path,
            status=result.status.value,
            error_nodes=result.error_nodes,
            truncated=result.truncated,
            detail=result.detail,
        )
    return FileParse(f.id, adapter.version, result)


def store_results(session: Session, parses: list[FileParse]) -> None:
    if not parses:
        return
    file_ids = [p.file_id for p in parses]
    # Edges point to symbols that are about to be replaced, in every version that
    # contains one of these files. Invalidate those graphs (see graph/models.py).
    session.execute(
        update(RepositoryVersion)
        .where(
            RepositoryVersion.graph_version.is_not(None),
            RepositoryVersion.id.in_(
                select(VersionFile.version_id).where(VersionFile.file_id.in_(file_ids))
            ),
        )
        .values(graph_version=None)
        .execution_options(synchronize_session=False)
    )
    # Re-parse = replace. References first is not required (FK cascades),
    # but file-level references (source NULL) are only reachable by file_id.
    # Chunks are derived from symbols, but are NOT deleted here: deleting
    # them would cascade away their embeddings, and an unchanged chunk would
    # then be paid for again. chunker_version is reset instead (below), and
    # the chunking stage diffs old against new chunks by content hash. Until
    # then, chunk.symbol_id is NULL (ON DELETE SET NULL) for this file.
    session.execute(delete(SymbolReference).where(SymbolReference.file_id.in_(file_ids)))
    session.execute(delete(CodeSymbol).where(CodeSymbol.file_id.in_(file_ids)))

    # Parent links need database ids *before* inserting. Reserve them from
    # the identity sequence in one round trip instead of inserting row by row
    # with RETURNING (whose row order Postgres does not guarantee).
    total = sum(len(p.result.symbols) for p in parses if p.result.status is not ParseStatus.FAILED)
    ids = _reserve_ids(session, total)

    symbol_rows: list[dict[str, Any]] = []
    reference_rows: list[dict[str, Any]] = []
    cursor = 0
    for p in parses:
        if p.result.status is ParseStatus.FAILED:
            continue
        local_ids = ids[cursor : cursor + len(p.result.symbols)]
        cursor += len(p.result.symbols)
        for i, s in enumerate(p.result.symbols):
            symbol_rows.append(
                {
                    "id": local_ids[i],
                    "file_id": p.file_id,
                    "parent_id": local_ids[s.parent] if s.parent is not None else None,
                    "kind": s.kind.value,
                    "name": s.name,
                    "qualified_name": s.qualified_name,
                    "start_line": s.start_line,
                    "end_line": s.end_line,
                    "start_byte": s.start_byte,
                    "end_byte": s.end_byte,
                    "signature": s.signature,
                    "docstring": s.docstring,
                    "extra": s.metadata,
                }
            )
        for r in p.result.references:
            reference_rows.append(
                {
                    "file_id": p.file_id,
                    "source_symbol_id": local_ids[r.source] if r.source is not None else None,
                    "kind": r.kind.value,
                    "name": r.name,
                    "target": r.target,
                    "line": r.line,
                    "extra": r.metadata,
                }
            )

    # Parents precede children in symbol_rows (document order), and the FK is
    # checked per statement, so one multi-row insert is valid.
    if symbol_rows:
        session.execute(insert(CodeSymbol), symbol_rows)
    if reference_rows:
        session.execute(insert(SymbolReference), reference_rows)
    session.execute(
        update(File),
        [
            {
                "id": p.file_id,
                "parse_status": p.result.status.value,
                "parser_version": p.parser_version,
                "chunker_version": None,
            }
            for p in parses
        ],
    )


def _reserve_ids(session: Session, count: int) -> list[int]:
    if count == 0:
        return []
    return list(
        session.scalars(
            text(
                "SELECT nextval(pg_get_serial_sequence('code_symbols', 'id')) "
                "FROM generate_series(1, :n)"
            ),
            {"n": count},
        )
    )


def version_parse_stats(session: Session, version_id: Any) -> dict[str, Any]:
    """Summary for repository_versions.stats["parsing"], computed from the
    version's files (so reused files are counted, not only newly parsed ones)."""
    rows = session.execute(
        select(File.parse_status, func.count())
        .join(VersionFile, VersionFile.file_id == File.id)
        .where(VersionFile.version_id == version_id, File.parse_status.is_not(None))
        .group_by(File.parse_status)
    ).all()
    # Not dict(result): a Result has .keys() (its column names), so dict()
    # treats it as a mapping and fails. Build the dict from the rows instead.
    by_status = {status: count for status, count in rows}
    symbols = session.scalar(
        select(func.count())
        .select_from(CodeSymbol)
        .join(VersionFile, VersionFile.file_id == CodeSymbol.file_id)
        .where(VersionFile.version_id == version_id)
    )
    return {"files": {k: int(v) for k, v in by_status.items()}, "symbols": int(symbols or 0)}
