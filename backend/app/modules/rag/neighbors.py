"""Code next to the search results in the code graph: callers and callees.

"Who calls ``solve_dependencies``?" cannot be answered by search: callers do not look
like the question, they only contain the name. The graph knows them. For the best
results this module offers the chunks at the other end of their links.

* A caller is represented by the chunk that contains the *call*, a callee by the chunk
  where it is defined.
* Callers and callees take turns, so a popular function's callers cannot use up all
  places. ``exact`` links come before ``likely`` ones.
* No graph (older version, see ``graph_version``): no neighbours, no error.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from itertools import zip_longest

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.modules.chunking.models import CodeChunk
from app.modules.graph.models import ResolvedEdge
from app.modules.graph.resolver import EdgeKind, Resolution
from app.modules.parsing.models import CodeSymbol
from app.modules.repositories.models import File, RepositoryVersion
from app.modules.retrieval.searcher import SearchItem

MAX_SEEDS = 3  # best search results whose links are followed
_LINKS_PER_DIRECTION = 20


@dataclass(frozen=True, slots=True)
class Place:
    """A line of code; its chunk is looked up afterwards."""

    file_id: int
    line: int


async def graph_neighbors(
    session: AsyncSession, version_id: uuid.UUID, items: Sequence[SearchItem], *, limit: int
) -> list[tuple[CodeChunk, str]]:
    seeds = _seeds(items)
    if limit <= 0 or not seeds:
        return []
    has_graph = await session.scalar(
        select(RepositoryVersion.graph_version).where(RepositoryVersion.id == version_id)
    )
    if has_graph is None:
        return []

    places: list[Place] = []
    for chunk in seeds:
        symbols = await _symbols_of(session, chunk)
        if symbols:
            callers = await _callers(session, version_id, symbols)
            callees = await _callees(session, version_id, symbols)
            places += take_turns(callers, callees)
    return await _chunks_at(session, places, exclude={i.chunk.id for i in items}, limit=limit)


def _seeds(items: Sequence[SearchItem]) -> list[CodeChunk]:
    """Definitions the question names; without any, the best results."""
    named = [i.chunk for i in items if i.exact_symbol]
    return (named or [i.chunk for i in items if i.chunk.symbol_id is not None])[:MAX_SEEDS]


def take_turns(first: Iterable[Place], second: Iterable[Place]) -> list[Place]:
    mixed = (p for pair in zip_longest(first, second) for p in pair if p is not None)
    return list(dict.fromkeys(mixed))


async def _symbols_of(session: AsyncSession, chunk: CodeChunk) -> list[int]:
    """The chunk's own symbol, and what is defined inside it (the methods of a small
    class). A summary only stands for the class: its methods have their own chunks."""
    own = [chunk.symbol_id] if chunk.symbol_id is not None else []
    if chunk.kind == "class_summary":
        return own
    inside = await session.scalars(
        select(CodeSymbol.id)
        .where(
            CodeSymbol.file_id == chunk.file_id,
            CodeSymbol.start_line >= chunk.start_line,
            CodeSymbol.end_line <= chunk.end_line,
        )
        .order_by(CodeSymbol.start_line)
        .limit(50)
    )
    return list(dict.fromkeys([*own, *inside]))


async def _callers(session: AsyncSession, version_id: uuid.UUID, symbols: list[int]) -> list[Place]:
    rows = await session.execute(
        select(ResolvedEdge.source_file_id, ResolvedEdge.line)
        .where(
            ResolvedEdge.version_id == version_id,
            ResolvedEdge.kind != EdgeKind.IMPORT.value,
            ResolvedEdge.target_symbol_id.in_(symbols),
            # Recursion and calls between methods of one class are no news.
            or_(
                ResolvedEdge.source_symbol_id.is_(None),
                ResolvedEdge.source_symbol_id.not_in(symbols),
            ),
        )
        .order_by(
            ResolvedEdge.resolution != Resolution.EXACT.value,
            ResolvedEdge.source_file_id,
            ResolvedEdge.line,
        )
        .limit(_LINKS_PER_DIRECTION)
    )
    return [Place(file_id, line) for file_id, line in rows]


async def _callees(session: AsyncSession, version_id: uuid.UUID, symbols: list[int]) -> list[Place]:
    target = aliased(CodeSymbol)
    rows = await session.execute(
        select(target.file_id, target.start_line)
        .join(ResolvedEdge, ResolvedEdge.target_symbol_id == target.id)
        .where(
            ResolvedEdge.version_id == version_id,
            ResolvedEdge.kind != EdgeKind.IMPORT.value,
            ResolvedEdge.source_symbol_id.in_(symbols),
            target.id.not_in(symbols),
        )
        # In the order in which the code mentions them.
        .order_by(
            ResolvedEdge.resolution != Resolution.EXACT.value, ResolvedEdge.line, ResolvedEdge.id
        )
        .limit(_LINKS_PER_DIRECTION)
    )
    return [Place(file_id, line) for file_id, line in rows]


async def _chunks_at(
    session: AsyncSession, places: list[Place], *, exclude: set[int], limit: int
) -> list[tuple[CodeChunk, str]]:
    places = list(dict.fromkeys(places))[: 4 * limit]  # some share a chunk or are excluded
    if not places:
        return []
    rows = (
        await session.execute(
            select(CodeChunk, File.path)
            .join(File, File.id == CodeChunk.file_id)
            .where(
                or_(
                    *(
                        and_(
                            CodeChunk.file_id == p.file_id,
                            CodeChunk.start_line <= p.line,
                            CodeChunk.end_line >= p.line,
                        )
                        for p in places
                    )
                )
            )
        )
    ).all()
    found: dict[int, tuple[CodeChunk, str]] = {}
    for p in places:
        covering = [
            (chunk, path)
            for chunk, path in rows
            if chunk.file_id == p.file_id and chunk.start_line <= p.line <= chunk.end_line
        ]
        if not covering:
            continue
        # Like symbol search: real code before a class summary, then the smallest.
        chunk, path = min(
            covering,
            key=lambda r: (r[0].kind == "class_summary", r[0].end_line - r[0].start_line, r[0].id),
        )
        if chunk.id not in exclude:
            found.setdefault(chunk.id, (chunk, path))
    return list(found.values())[:limit]
