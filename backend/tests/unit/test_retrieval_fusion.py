"""RRF: worked examples plus properties that must hold for any input."""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.modules.retrieval.fusion import rrf

rankings_st = st.dictionaries(
    keys=st.sampled_from(["vector", "fulltext", "symbol"]),
    values=st.lists(st.integers(min_value=1, max_value=40), max_size=30),
    max_size=3,
)


def test_worked_example() -> None:
    fused = rrf({"a": [1, 2, 3], "b": [3, 1]}, k=60)
    by_id = {f.chunk_id: f for f in fused}
    assert by_id[1].score == pytest.approx(1 / 61 + 1 / 62)
    assert by_id[3].score == pytest.approx(1 / 63 + 1 / 61)
    assert by_id[2].score == pytest.approx(1 / 62)
    assert [f.chunk_id for f in fused] == [1, 3, 2]
    assert by_id[3].ranks == {"a": 3, "b": 1}


def test_agreement_beats_one_top_rank() -> None:
    # Found at rank 5 by both retrievers beats rank 1 in only one.
    fused = rrf({"a": [9, 2, 3, 4, 7], "b": [8, 5, 6, 10, 7]})
    assert fused[0].chunk_id == 7


def test_ties_break_on_best_rank_then_id() -> None:
    fused = rrf({"a": [5, 6], "b": [6, 5]})
    assert [f.chunk_id for f in fused] == [5, 6]  # equal score, equal best rank -> id


def test_weights_scale_contribution() -> None:
    fused = rrf({"a": [1], "b": [2]}, weights={"a": 1.0, "b": 2.0})
    assert [f.chunk_id for f in fused] == [2, 1]


def test_rejects_bad_k() -> None:
    with pytest.raises(ValueError, match="k must be"):
        rrf({"a": [1]}, k=0)


@given(rankings_st)
def test_output_is_a_ranking_of_the_union(rankings: dict[str, list[int]]) -> None:
    fused = rrf(rankings)
    ids = [f.chunk_id for f in fused]
    assert len(ids) == len(set(ids))
    assert set(ids) == {c for ranking in rankings.values() for c in ranking}
    scores = [f.score for f in fused]
    assert scores == sorted(scores, reverse=True)


@given(rankings_st)
def test_score_matches_definition_and_ranks_are_first_positions(
    rankings: dict[str, list[int]],
) -> None:
    for f in rrf(rankings, k=10):
        expected = 0.0
        for name, ranking in rankings.items():
            if f.chunk_id in ranking:
                first = ranking.index(f.chunk_id) + 1
                assert f.ranks[name] == first
                expected += 1 / (10 + first)
            else:
                assert name not in f.ranks
        assert f.score == pytest.approx(expected)


@given(rankings_st)
def test_independent_of_retriever_order(rankings: dict[str, list[int]]) -> None:
    reversed_order = dict(reversed(list(rankings.items())))
    assert [f.chunk_id for f in rrf(rankings)] == [f.chunk_id for f in rrf(reversed_order)]


@given(st.lists(st.integers(1, 50), min_size=1, max_size=20, unique=True))
def test_single_retriever_order_is_preserved(ranking: list[int]) -> None:
    assert [f.chunk_id for f in rrf({"only": ranking})] == ranking
