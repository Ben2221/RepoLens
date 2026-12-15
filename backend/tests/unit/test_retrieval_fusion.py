"""RRF: worked examples plus properties that must hold for any input."""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.modules.retrieval.fusion import collapse_groups, pin_first, rrf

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


# --- collapse_groups / pin_first ------------------------------------------------------


def test_windows_of_one_function_share_one_vote() -> None:
    # Chunks 11, 12, 13 are windows of symbol 7. Full-text ranks window 12 first,
    # symbol search ranks window 11 first: before collapsing they split the vote.
    # Chunk 99 is found at ranks 2 and 1 by two retrievers.
    rankings = {"fulltext": [12, 99, 13], "symbol": [11, 98], "vector": [99, 50]}
    group_of = {11: 7, 12: 7, 13: 7}
    assert rrf(rankings)[0].chunk_id == 99  # the failure mode: 1/61 + 1/61 split
    collapsed, rep = collapse_groups(rankings, group_of)
    assert rep == {11: 11, 12: 11, 13: 11}  # tie on rank 1 -> lower chunk id
    assert collapsed == {"fulltext": [11, 99], "symbol": [11, 98], "vector": [99, 50]}
    assert rrf(collapsed)[0].chunk_id == 11  # 2/61 > 1/62 + 1/61


def test_representative_is_best_ranked_window() -> None:
    collapsed, rep = collapse_groups({"a": [5, 21], "b": [22]}, {21: 1, 22: 1, 23: 1})
    assert rep[23] == 22  # rank 1 in "b" beats rank 2 in "a"
    assert collapsed == {"a": [5, 22], "b": [22]}


@given(
    rankings_st,
    st.dictionaries(st.integers(1, 40), st.integers(1, 5), max_size=20),
)
def test_collapse_keeps_one_chunk_per_group(
    rankings: dict[str, list[int]], group_of: dict[int, int]
) -> None:
    collapsed, rep = collapse_groups(rankings, group_of)
    for name, ranking in collapsed.items():
        assert len(ranking) == len(set(ranking))
        groups = [group_of[c] for c in ranking if c in group_of]
        assert len(groups) == len(set(groups))
        # Every original chunk is represented, order of first appearance kept.
        expected: list[int] = []
        for c in rankings[name]:
            r = rep.get(c, c)
            if r not in expected:
                expected.append(r)
        assert ranking == expected


def test_pin_first() -> None:
    fused = rrf({"a": [1, 2, 3, 4, 5]})
    order = [f.chunk_id for f in pin_first(fused, [4, 2, 99], max_pinned=3)]
    assert order == [2, 4, 1, 3, 5]  # pinned keep fused order; unknown id ignored
    order = [f.chunk_id for f in pin_first(fused, [5, 4, 3], max_pinned=2)]
    assert order == [3, 4, 1, 2, 5]
    assert [f.chunk_id for f in pin_first(fused, [], max_pinned=3)] == [1, 2, 3, 4, 5]
