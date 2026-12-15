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
