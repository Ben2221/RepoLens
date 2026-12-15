"""Packs search results into a token-budgeted list of labelled sources."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from app.modules.chunking.tokens import estimate_tokens


@dataclass(frozen=True, slots=True)
class Candidate:
    """One chunk offered to the prompt, in order of importance."""

    chunk_id: int
    path: str
    kind: str
    start_line: int
    end_line: int
    header: str
    content: str


@dataclass(frozen=True, slots=True)
class Source:
    label: str  # C1, C2, ...
    chunk_id: int
    path: str
    start_line: int
    end_line: int
    header: str
    content: str


def _inside(inner: Candidate, outer: Candidate) -> bool:
    # A class summary spans the class but folds method bodies away, so it
    # does not make the chunk of one of its methods redundant.
    return (
        inner.path == outer.path
        and outer.kind != "class_summary"
        and outer.start_line <= inner.start_line
        and inner.end_line <= outer.end_line
    )


def pack_sources(candidates: Iterable[Candidate], *, max_tokens: int) -> list[Source]:
    """Take candidates in order while they fit the budget.

    One that does not fit is skipped, not cut: half a function invites wrong
    conclusions, and a smaller, lower-ranked chunk may still fit.
    """
    taken: list[Candidate] = []
    used = 0
    for c in candidates:
        if any(c.chunk_id == t.chunk_id or _inside(c, t) for t in taken):
            continue
        cost = estimate_tokens(c.header) + estimate_tokens(c.content) + 30  # 30: the XML tags
        if used + cost > max_tokens:
            continue
        used += cost
        taken.append(c)
    return [
        Source(f"C{i}", c.chunk_id, c.path, c.start_line, c.end_line, c.header, c.content)
        for i, c in enumerate(taken, start=1)
    ]
