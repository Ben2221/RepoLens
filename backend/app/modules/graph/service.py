"""Reading the code graph (API side, async).

Edges have no foreign keys, so every query joins ``code_symbols`` / ``files`` and
would silently lose rows if the graph were out of date. ``_version`` therefore
answers 409 unless the version's graph is valid.
"""

from __future__ import annotations

import uuid
from collections import Counter
from typing import Any

from sqlalchemy import Integer, and_, bindparam, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.errors import ConflictError, NotFoundError
from app.modules.auth.models import User
from app.modules.graph.models import ResolvedEdge
from app.modules.graph.resolver import EdgeKind, Resolution
from app.modules.graph.schemas import (
    GraphLink,
    GraphNode,
    ImpactedNode,
    ImpactOut,
    ModuleEdge,
    ModuleGraphOut,
    ModuleNode,
    NeighborhoodOut,
)
from app.modules.parsing.models import CodeSymbol
from app.modules.parsing.schemas import SymbolHit, SymbolOut
from app.modules.repositories.models import File, RepositoryVersion, VersionFile
from app.modules.repositories.service import RepositoryService

MAX_LINKS = 200  # per direction
MAX_IMPACT = 500
MAX_MODULES = 40

# Walks the edges backwards. Seeds are the symbol and everything inside it (changing
# a class can change each of its methods).
#
# UNION (not UNION ALL) drops rows that were produced before. As ``depth`` is part of
# the row, a cycle is not cut by that alone; the depth limit ends it. A symbol thus
# appears at most once per depth and flag, whatever the number of paths to it, which
# is what keeps hub functions affordable.
_IMPACT = text("""
WITH RECURSIVE seeds AS (
    SELECT CAST(:symbol_id AS bigint) AS id
    UNION
    SELECT s.id FROM code_symbols s JOIN seeds ON s.parent_id = seeds.id
),
reach AS (
    SELECT id, 0 AS depth, TRUE AS exact FROM seeds
    UNION
    SELECT e.source_symbol_id, r.depth + 1, r.exact AND e.resolution = 'exact'
    FROM reach r
    JOIN resolved_edges e ON e.version_id = :version_id AND e.target_symbol_id = r.id
    WHERE r.depth < :max_depth
      AND e.source_symbol_id IS NOT NULL
      AND (:include_likely OR e.resolution = 'exact')
),
found AS (
    SELECT id, NULL::bigint AS file_id, min(depth) AS depth, bool_or(exact) AS exact
    FROM reach
    WHERE id NOT IN (SELECT id FROM seeds)
    GROUP BY id
    UNION ALL
    -- Code at the top level of a file: nothing can refer to it, so it ends a path.
    SELECT NULL, e.source_file_id, min(r.depth) + 1, bool_or(r.exact AND e.resolution = 'exact')
    FROM reach r
    JOIN resolved_edges e ON e.version_id = :version_id AND e.target_symbol_id = r.id
    WHERE r.depth < :max_depth
      AND e.source_symbol_id IS NULL
      AND (:include_likely OR e.resolution = 'exact')
    GROUP BY e.source_file_id
)
SELECT found.id, found.depth, found.exact, s.kind, s.name, s.qualified_name,
       coalesce(s.start_line, 1) AS start_line, f.path
FROM found
LEFT JOIN code_symbols s ON s.id = found.id
JOIN files f ON f.id = coalesce(s.file_id, found.file_id)
ORDER BY found.depth, f.path, start_line, found.id
LIMIT :limit
""").bindparams(bindparam("max_depth", type_=Integer))


class GraphService:
    def __init__(self, session: AsyncSession, repositories: RepositoryService) -> None:
        self._session = session
        self._repositories = repositories

    async def neighborhood(
        self, user: User, repository_id: uuid.UUID, symbol_id: int, version_id: uuid.UUID | None
    ) -> NeighborhoodOut:
        version = await self._version(user, repository_id, version_id)
        symbol = await self._symbol(version, symbol_id)
        incoming, incoming_total = await self._links(version, symbol_id, incoming=True)
        outgoing, outgoing_total = await self._links(version, symbol_id, incoming=False)
        return NeighborhoodOut(
            version_id=version.id,
            commit_sha=version.commit_sha,
            symbol=symbol,
            incoming=incoming,
            outgoing=outgoing,
            incoming_total=incoming_total,
            outgoing_total=outgoing_total,
        )

    async def impact(
        self,
        user: User,
        repository_id: uuid.UUID,
        symbol_id: int,
        *,
        depth: int,
        include_likely: bool,
        version_id: uuid.UUID | None,
    ) -> ImpactOut:
        version = await self._version(user, repository_id, version_id)
        await self._symbol(version, symbol_id)
        rows = (
            await self._session.execute(
                _IMPACT,
                {
                    "symbol_id": symbol_id,
                    "version_id": version.id,
                    "max_depth": depth,
                    "include_likely": include_likely,
                    "limit": MAX_IMPACT + 1,
                },
            )
        ).all()
        items = [
            ImpactedNode(
                **_node(r).model_dump(),
                depth=r.depth,
                resolution=Resolution.EXACT if r.exact else Resolution.LIKELY,
            )
            for r in rows[:MAX_IMPACT]
        ]
        return ImpactOut(
            version_id=version.id,
            symbol_id=symbol_id,
            max_depth=depth,
            items=items,
            files=len({i.path for i in items}),
            truncated=len(rows) > MAX_IMPACT,
        )

    async def modules(
        self, user: User, repository_id: uuid.UUID, path: str, version_id: uuid.UUID | None
    ) -> ModuleGraphOut:
        """The direct children of a folder and the imports between them."""
        version = await self._version(user, repository_id, version_id)
        path = path.strip("/")
        prefix = f"{path}/" if path else ""

        def child(file: Any) -> Any:
            return func.split_part(func.substr(file.path, len(prefix) + 1), "/", 1)

        rest = func.substr(File.path, len(prefix) + 1)
        children = (
            await self._session.execute(
                select(
                    child(File).label("name"),
                    func.count().label("files"),
                    func.bool_or(func.strpos(rest, "/") > 0).label("is_folder"),
                )
                .join(VersionFile, VersionFile.file_id == File.id)
                .where(
                    VersionFile.version_id == version.id,
                    # Files of languages without a parser have no edges.
                    File.parse_status.is_not(None),
                    File.path.startswith(prefix, autoescape=True),
                )
                # By label: the repeated expression would get new bind parameters,
                # and Postgres would not see that it is the same one.
                .group_by("name")
            )
        ).all()
        if not children:
            raise NotFoundError("No parsed files in this folder", code="path_not_found")

        source, target = aliased(File), aliased(File)
        imports = (
            await self._session.execute(
                select(
                    child(source).label("source"),
                    child(target).label("target"),
                    func.count().label("imports"),
                )
                .select_from(ResolvedEdge)
                .join(
                    source,
                    and_(
                        source.id == ResolvedEdge.source_file_id,
                        source.path.startswith(prefix, autoescape=True),
                    ),
                )
                .join(
                    target,
                    and_(
                        target.id == ResolvedEdge.target_file_id,
                        target.path.startswith(prefix, autoescape=True),
                    ),
                )
                .where(
                    ResolvedEdge.version_id == version.id,
                    ResolvedEdge.kind == EdgeKind.IMPORT.value,
                    child(source) != child(target),
                )
                .group_by("source", "target")
            )
        ).all()

        # Too many children to draw: keep the best connected ones.
        links: Counter[str] = Counter()
        for row in imports:
            links[row.source] += row.imports
            links[row.target] += row.imports
        children = sorted(children, key=lambda c: (-links[c.name], -c.files, c.name))
        shown = {c.name for c in children[:MAX_MODULES]}
        return ModuleGraphOut(
            version_id=version.id,
            path=path,
            nodes=[
                ModuleNode(
                    path=prefix + c.name, kind="folder" if c.is_folder else "file", files=c.files
                )
                for c in sorted(children[:MAX_MODULES], key=lambda c: c.name)
            ],
            edges=sorted(
                (
                    ModuleEdge(
                        source=prefix + e.source, target=prefix + e.target, imports=e.imports
                    )
                    for e in imports
                    if e.source in shown and e.target in shown
                ),
                key=lambda e: (-e.imports, e.source, e.target),
            ),
            truncated=len(children) > MAX_MODULES,
        )

    # --- helpers ---

    async def _version(
        self, user: User, repository_id: uuid.UUID, version_id: uuid.UUID | None
    ) -> RepositoryVersion:
        repo = await self._repositories.get_owned(user, repository_id)
        version = await self._repositories.resolve_version(repo, version_id)
        if version.graph_version is None:
            raise ConflictError(
                "This version has no code graph yet. Sync the repository to build it.",
                code="graph_not_ready",
            )
        return version

    async def _symbol(self, version: RepositoryVersion, symbol_id: int) -> SymbolHit:
        row = (
            await self._session.execute(
                select(CodeSymbol, File.path, File.language)
                .join(File, File.id == CodeSymbol.file_id)
                .join(VersionFile, VersionFile.file_id == File.id)
                .where(CodeSymbol.id == symbol_id, VersionFile.version_id == version.id)
            )
        ).one_or_none()
        if row is None:
            raise NotFoundError("Symbol not found in this version", code="symbol_not_found")
        symbol, path, language = row
        return SymbolHit(
            **SymbolOut.model_validate(symbol).model_dump(), path=path, language=language
        )

    async def _links(
        self, version: RepositoryVersion, symbol_id: int, *, incoming: bool
    ) -> tuple[list[GraphLink], int]:
        e = ResolvedEdge
        this_end, other_end, other_file_id = (
            (e.target_symbol_id, e.source_symbol_id, e.source_file_id)
            if incoming
            else (e.source_symbol_id, e.target_symbol_id, e.target_file_id)
        )
        written_in, other_file = aliased(File), aliased(File)
        rows = (
            await self._session.execute(
                select(
                    e.kind.label("edge_kind"),
                    e.resolution,
                    e.line,
                    e.count,
                    written_in.path.label("written_in"),
                    CodeSymbol.id,
                    CodeSymbol.kind,
                    CodeSymbol.name,
                    CodeSymbol.qualified_name,
                    func.coalesce(CodeSymbol.start_line, 1).label("start_line"),
                    other_file.path,
                    func.count().over().label("total"),
                )
                .select_from(e)
                .join(written_in, written_in.id == e.source_file_id)
                .join(other_file, other_file.id == other_file_id)
                .outerjoin(CodeSymbol, CodeSymbol.id == other_end)
                .where(e.version_id == version.id, this_end == symbol_id)
                .order_by(e.resolution, other_file.path, e.line, e.id)
                .limit(MAX_LINKS)
            )
        ).all()
        links = [
            GraphLink(
                kind=EdgeKind(r.edge_kind),
                resolution=Resolution(r.resolution),
                path=r.written_in,
                line=r.line,
                count=r.count,
                node=_node(r),
            )
            for r in rows
        ]
        return links, rows[0].total if rows else 0


def _node(row: Any) -> GraphNode:
    name = row.path.rsplit("/", 1)[-1]
    return GraphNode(
        id=row.id,
        kind=row.kind,
        name=row.name or name,
        qualified_name=row.qualified_name or name,
        path=row.path,
        start_line=row.start_line,
    )
