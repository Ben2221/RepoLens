"""Reciprocal Rank Fusion (Cormack, Clarke & Buettcher, SIGIR 2009).

Each retriever returns a ranked list of chunk ids. Their raw scores are not
comparable (cosine distance, ``ts_rank_cd``, trigram similarity), so RRF uses
only ranks::

    score(d) = sum over retrievers r of  weight_r / (k + rank_r(d))

``k`` (60 in the paper) damps the head: rank 1 vs rank 2 matters less than
"found by two retrievers" vs "found by one". A document missing from a list
contributes nothing for that list.

Ties are broken by best single rank, then by chunk id, so the output is a
deterministic function of the input (tests and evaluation rely on that).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

DEFAULT_K = 60


@dataclass(slots=True)
class Fused:
    chunk_id: int
    score: float
    ranks: dict[str, int] = field(default_factory=dict)  # retriever -> 1-based rank


def rrf(
    rankings: Mapping[str, Sequence[int]],
    *,
    k: int = DEFAULT_K,
    weights: Mapping[str, float] | None = None,
) -> list[Fused]:
    if k < 1:
        raise ValueError("k must be >= 1")
    fused: dict[int, Fused] = {}
    for name, ranking in rankings.items():
        weight = 1.0 if weights is None else weights.get(name, 1.0)
        seen: set[int] = set()
        for position, chunk_id in enumerate(ranking, start=1):
            if chunk_id in seen:  # a retriever must not vote twice for one chunk
                continue
            seen.add(chunk_id)
            item = fused.setdefault(chunk_id, Fused(chunk_id, 0.0))
            item.score += weight / (k + position)
            item.ranks[name] = position
    return sorted(fused.values(), key=lambda f: (-f.score, min(f.ranks.values()), f.chunk_id))


def collapse_groups(
    rankings: Mapping[str, Sequence[int]], group_of: Mapping[int, int]
) -> tuple[dict[str, list[int]], dict[int, int]]:
    """Make chunks of one group (the windows of one big function) count as one
    result before fusion.

    Without this, two retrievers that rank *different* windows of the same
    function first cast two separate single votes, and a chunk found at
    mediocre ranks by all three retrievers outscores both. Each group is
    represented by its best-ranked chunk (lowest rank in any list; ties ->
    lower chunk id); later windows of the group are dropped from each list.

    Returns the rewritten rankings and ``chunk id -> representative``.
    """
    best: dict[int, tuple[int, int]] = {}  # group -> (best rank, chunk id)
    for ranking in rankings.values():
        for position, chunk_id in enumerate(ranking, start=1):
            group = group_of.get(chunk_id)
            if group is None:
                continue
            if group not in best or (position, chunk_id) < best[group]:
                best[group] = (position, chunk_id)
    representative = {
        chunk_id: best[group][1] for chunk_id, group in group_of.items() if group in best
    }
    collapsed: dict[str, list[int]] = {}
    for name, ranking in rankings.items():
        seen: set[int] = set()
        out: list[int] = []
        for chunk_id in ranking:
            rep = representative.get(chunk_id, chunk_id)
            if rep not in seen:
                seen.add(rep)
                out.append(rep)
        collapsed[name] = out
    return collapsed, representative


def pin_first(fused: Sequence[Fused], pinned: Sequence[int], *, max_pinned: int) -> list[Fused]:
    """Move up to ``max_pinned`` pinned chunks (exact definitions of a query
    identifier) to the front, keeping their fused order; the rest follow in
    fused order. A pinned id absent from ``fused`` is ignored."""
    wanted = set(pinned)
    front = [f for f in fused if f.chunk_id in wanted][:max_pinned]
    moved = {f.chunk_id for f in front}
    return front + [f for f in fused if f.chunk_id not in moved]
