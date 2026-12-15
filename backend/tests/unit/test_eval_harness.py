"""Benchmark harness pieces that need no database: metrics, dataset
validation, the local tarball source, relevance and report rendering."""

from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from eval.dataset import Dataset, load_dataset
from eval.metrics import (
    first_relevant_rank,
    hit_at_k,
    mrr_at_k,
    percentile,
    precision_at_k,
    recall_at_k,
)
from eval.run import (
    ContextRun,
    QueryRun,
    Report,
    ResolvedTarget,
    relevant_to,
    render_markdown,
    to_json,
)
from eval.source import LocalSource

BACKEND = Path(__file__).resolve().parents[2]
N = frozenset[int]()
A, B, AB = frozenset({0}), frozenset({1}), frozenset({0, 1})


def test_metrics_worked_example() -> None:
    matches = [N, A, N, B, N]
    assert first_relevant_rank(matches) == 2
    assert hit_at_k(matches, 1) == 0.0
    assert hit_at_k(matches, 2) == 1.0
    assert recall_at_k(matches, 2, 2) == 0.5
    assert recall_at_k(matches, 5, 2) == 1.0
    assert precision_at_k(matches, 5) == pytest.approx(0.4)
    assert mrr_at_k(matches, 10) == 0.5
    assert mrr_at_k(matches, 1) == 0.0


def test_metrics_edge_cases() -> None:
    assert first_relevant_rank([]) is None
    assert recall_at_k([], 10, 1) == 0.0
    assert recall_at_k([AB], 1, 2) == 1.0  # one chunk can cover two targets
    assert precision_at_k([A], 5) == pytest.approx(0.2)  # short lists still divide by k
    with pytest.raises(ValueError, match="at least one target"):
        recall_at_k([A], 1, 0)


def test_percentile_nearest_rank() -> None:
    values = [float(v) for v in range(1, 11)]
    assert percentile(values, 50) == 5.0
    assert percentile(values, 95) == 10.0
    assert percentile([], 50) == 0.0


def test_shipped_datasets_are_valid() -> None:
    datasets = BACKEND / "eval" / "datasets"
    main = load_dataset(datasets / "fastapi-0.140.0.json")
    heldout = load_dataset(datasets / "fastapi-0.140.0-heldout.json")
    for ds, size in ((main, 30), (heldout, 24)):
        assert {q.category for q in ds.queries} == {"identifier", "natural", "mixed"}
        assert len(ds.queries) >= size
    # Same corpus, but nothing the ranking was tuned on.
    assert heldout.repository == main.repository
    targets = [
        {(t.path, t.symbol) for q in ds.queries for t in q.targets} for ds in (main, heldout)
    ]
    assert not targets[0] & targets[1]


def _dataset(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "name": "t",
        "repository": {"url": "u", "ref": "r", "include": ["src/"]},
        "queries": [
            {"id": "q1", "category": "natural", "query": "x", "targets": [{"path": "a.py"}]}
        ],
    }
    return base | overrides


def test_dataset_validation() -> None:
    Dataset.model_validate(_dataset())
    dup = _dataset(queries=_dataset()["queries"] * 2)
    with pytest.raises(ValidationError, match="unique"):
        Dataset.model_validate(dup)
    no_targets = _dataset(queries=[{"id": "q", "category": "natural", "query": "x", "targets": []}])
    with pytest.raises(ValidationError):
        Dataset.model_validate(no_targets)
    with pytest.raises(ValidationError):
        Dataset.model_validate(
            _dataset(queries=[{"id": "q", "category": "other", "query": "x", "targets": []}])
        )


def test_local_source_packs_included_files(tmp_path: Path) -> None:
    (tmp_path / "src" / "pkg").mkdir(parents=True)
    (tmp_path / "src" / "pkg" / "a.py").write_text("def a(): pass\n")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "skip.md").write_text("# no\n")
    source = LocalSource(tmp_path, ["src/"], full_name="eval/t", repo_id=1)
    with tarfile.open(fileobj=io.BytesIO(source.tarball()), mode="r:gz") as tar:
        names = tar.getnames()
    top = names[0]
    assert "/" not in top  # GitHub layout: one top-level directory
    assert names[1:] == [f"{top}/src/pkg/a.py"]
    assert len(source.commit_sha) == 40

    same = LocalSource(tmp_path, ["src/"], full_name="eval/t", repo_id=1)
    assert same.commit_sha == source.commit_sha  # deterministic "commit"
    (tmp_path / "src" / "pkg" / "a.py").write_text("def a(): return 1\n")
    changed = LocalSource(tmp_path, ["src/"], full_name="eval/t", repo_id=1)
    assert changed.commit_sha != source.commit_sha

    buf = io.BytesIO()
    assert source.download_tarball(None, source.commit_sha, dest=buf, max_bytes=10**6) > 0  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="limit"):
        source.download_tarball(None, source.commit_sha, dest=io.BytesIO(), max_bytes=10)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="No files"):
        LocalSource(tmp_path, ["nothing/"], full_name="eval/t", repo_id=1)


def _item(path: str, start: int, end: int, symbol_id: int | None, kind: str = "function") -> Any:
    chunk = SimpleNamespace(start_line=start, end_line=end, symbol_id=symbol_id, kind=kind)
    return SimpleNamespace(path=path, chunk=chunk)


def _relevant(item: Any, targets: list[ResolvedTarget]) -> frozenset[int]:
    return relevant_to(item.path, item.chunk, targets)


def test_relevance_rule() -> None:
    targets = [
        ResolvedTarget("a.py", frozenset({7}), ((10, 40),)),  # a class, lines 10-40
        ResolvedTarget("b.py", frozenset(), ()),  # any chunk of b.py
    ]
    assert _relevant(_item("a.py", 12, 20, None), targets) == {0}  # method inside the class
    assert _relevant(_item("a.py", 10, 40, 7, "class_summary"), targets) == {0}  # built for it
    assert _relevant(_item("a.py", 10, 40, None, "class_summary"), targets) == set()
    assert _relevant(_item("a.py", 41, 50, None), targets) == set()  # after the class
    assert _relevant(_item("b.py", 1, 2, None), targets) == {1}
    assert _relevant(_item("c.py", 10, 20, 7), targets) == set()  # wrong file


def test_report_rendering() -> None:
    ds = Dataset.model_validate(
        _dataset(
            queries=[
                {"id": "q1", "category": "natural", "query": "x", "targets": [{"path": "a"}]},
                {"id": "q2", "category": "identifier", "query": "y", "targets": [{"path": "b"}]},
            ]
        )
    )
    report = Report(ds, 10, "fake/hash-v1@256", {"files_indexed": 2, "chunks": 5})
    report.runs = {
        "hybrid": {
            "q1": QueryRun([A], 3.0, ["a:1-2"]),
            "q2": QueryRun([N, N], 5.0, ["c:1-2", "d:1-2"]),
        }
    }
    report.contexts = {
        "off": {"q1": ContextRun(A, 100, 2), "q2": ContextRun(N, 300, 4)},
        "spare": {"q1": ContextRun(A, 200, 3), "q2": ContextRun(A, 400, 5)},
    }
    md = render_markdown(report)
    assert "| off | 0.500 | 0.50 | 200 | 3.0 |" in md
    assert "| spare | 1.000 | 1.00 | 300 | 4.0 |" in md
    assert "| hybrid | 0.50 | 0.50 | 0.50 | 0.50 | 0.10 | 0.500 |" in md
    assert "| q1 | x | 1 |" in md and "| q2 | y | - |" in md
    data = to_json(report)
    json.dumps(data)  # serialisable
    assert data["queries"]["hybrid"]["q2"]["first_relevant_rank"] is None
    assert data["summary"]["hybrid"]["mrr@10"] == 0.5
