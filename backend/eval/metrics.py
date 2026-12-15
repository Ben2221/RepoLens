"""Ranking metrics for one query, and aggregation helpers.

A ranked result list is given as ``matches``: for each returned item, the set
of target indexes it is relevant to (empty set = irrelevant). A query can have
several targets ("generate the OpenAPI schema" -> ``FastAPI.openapi`` and
``get_openapi``); one item can match more than one.

* ``hit@k``       -- 1 if any of the first k items is relevant.
* ``recall@k``    -- share of the query's targets covered by the first k items.
* ``precision@k`` -- relevant items among the first k, divided by k.
* ``mrr@k``       -- 1 / rank of the first relevant item (0 if none in the first k).
"""

from __future__ import annotations

import math
from collections.abc import Sequence

Matches = Sequence[frozenset[int]]


def first_relevant_rank(matches: Matches) -> int | None:
    for rank, targets in enumerate(matches, start=1):
        if targets:
            return rank
    return None


def hit_at_k(matches: Matches, k: int) -> float:
    return 1.0 if any(matches[:k]) else 0.0


def recall_at_k(matches: Matches, k: int, n_targets: int) -> float:
    if n_targets <= 0:
        raise ValueError("a query needs at least one target")
    covered: set[int] = set().union(*matches[:k]) if matches[:k] else set()
    return len(covered) / n_targets


def precision_at_k(matches: Matches, k: int) -> float:
    return sum(1 for targets in matches[:k] if targets) / k


def mrr_at_k(matches: Matches, k: int) -> float:
    rank = first_relevant_rank(matches[:k])
    return 0.0 if rank is None else 1.0 / rank


def mean(values: Sequence[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def percentile(values: Sequence[float], p: float) -> float:
    """Nearest-rank percentile (p in 0..100); exact for small samples."""
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(1, math.ceil(p / 100 * len(ordered)))
    return ordered[rank - 1]
