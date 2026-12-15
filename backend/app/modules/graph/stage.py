"""Linking stage (sync, worker side): symbols + references -> ``resolved_edges``.

Other stages work file by file and resume where they stopped. This one needs the
whole version at once, and is cheap, so it is all or nothing: read, resolve in
memory, then replace the version's edges in one transaction that also sets
``graph_version``. A crash before that leaves the version without a graph, and the
retry does it again.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any

from sqlalchemy import Select, delete, insert, select, update
from sqlalchemy.orm import Session, sessionmaker

from app.modules.graph.models import ResolvedEdge
from app.modules.graph.resolver import (
    RESOLVER_VERSION,
    Edge,
    FileNode,
    Reference,
    Resolver,
    SymbolNode,
)
from app.modules.parsing.models import CodeSymbol, SymbolReference
from app.modules.parsing.types import ReferenceKind
from app.modules.repositories.models import File, RepositoryVersion, VersionFile

_FILES_PER_QUERY = 200
_ROWS_PER_FETCH = 5_000
_ROWS_PER_INSERT = 5_000


def is_linked(session: Session, version_id: Any) -> bool:
    current = session.scalar(
        select(RepositoryVersion.graph_version).where(RepositoryVersion.id == version_id)
    )
    return current == RESOLVER_VERSION


def resolve_version(
    session_factory: sessionmaker[Session],
    version_id: Any,
    *,
    max_edges: int,
    heartbeat: Callable[[], None],
) -> Resolver:
    with session_factory() as session:
        files = [
            FileNode(r.id, r.path, r.language)
            for r in session.execute(
                select(File.id, File.path, File.language)
                .join(VersionFile, VersionFile.file_id == File.id)
                .where(VersionFile.version_id == version_id, File.parse_status.is_not(None))
                .order_by(File.id)
            )
        ]
    file_ids = [f.id for f in files]
    batches = [
        file_ids[i : i + _FILES_PER_QUERY] for i in range(0, len(file_ids), _FILES_PER_QUERY)
    ]

    def rows(statement: Select[Any], file_column: Any, order: Any) -> Iterator[Any]:
        # By file id rather than by a join with the version: every query is a plain
        # index lookup, and no transaction stays open for long.
        for batch in batches:
            with session_factory() as session:
                yield from session.execute(
                    statement.where(file_column.in_(batch)).order_by(order),
                    execution_options={"yield_per": _ROWS_PER_FETCH},
                )
            heartbeat()

    def references(*conditions: Any) -> Iterator[Reference]:
        r = SymbolReference
        statement = select(
            r.file_id, r.source_symbol_id, r.kind, r.name, r.target, r.line, r.extra
        ).where(*conditions)
        return (Reference(*row) for row in rows(statement, r.file_id, r.id))

    s = CodeSymbol
    symbols = (
        SymbolNode(*row)
        for row in rows(
            select(s.id, s.file_id, s.parent_id, s.kind, s.name, s.qualified_name, s.extra),
            s.file_id,
            s.id,
        )
    )
    kind = SymbolReference.kind
    default_export = SymbolReference.extra.has_key("default_export")
    resolver = Resolver(files, symbols, max_edges=max_edges)
    resolver.add_imports(references(kind == ReferenceKind.IMPORT))
    resolver.add_default_exports(references(kind == ReferenceKind.USE, default_export))
    resolver.add_bases(references(kind == ReferenceKind.INHERIT))
    for ref in references(kind.in_([ReferenceKind.CALL, ReferenceKind.USE]), ~default_export):
        resolver.add_reference(ref)
    return resolver


def store_edges(session: Session, version_id: Any, edges: list[Edge]) -> None:
    session.execute(delete(ResolvedEdge).where(ResolvedEdge.version_id == version_id))
    for start in range(0, len(edges), _ROWS_PER_INSERT):
        session.execute(
            insert(ResolvedEdge),
            [
                {
                    "version_id": version_id,
                    "kind": e.kind.value,
                    "source_file_id": e.source_file_id,
                    "source_symbol_id": e.source_symbol_id,
                    "target_file_id": e.target_file_id,
                    "target_symbol_id": e.target_symbol_id,
                    "line": e.line,
                    "count": e.count,
                    "resolution": e.resolution.value,
                }
                for e in edges[start : start + _ROWS_PER_INSERT]
            ],
        )
    session.execute(
        update(RepositoryVersion)
        .where(RepositoryVersion.id == version_id)
        .values(graph_version=RESOLVER_VERSION)
    )


def graph_stats(resolver: Resolver) -> dict[str, Any]:
    """For ``repository_versions.stats["graph"]``."""
    return {
        "edges": len(resolver.edges),
        "references": {
            outcome: resolver.outcomes[outcome]
            for outcome in ("exact", "likely", "external", "unresolved")
        },
        "truncated": resolver.truncated,
    }
