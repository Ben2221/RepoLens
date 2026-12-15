"""The benchmark runner end to end on a tiny corpus: real pipeline, real
search, metrics. Keeps the eval harness from rotting between benchmark runs."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.modules.rag.context import Source
from app.modules.rag.llm import FakeLLM
from eval.answers import AnswerDataset, Statement, Verdict, run_answers, summarize
from eval.dataset import Dataset
from eval.load import run_load
from eval.run import DatasetError, render_markdown, run_benchmark

pytestmark = pytest.mark.integration


class LikesPasswords:
    name = "test/reranker"

    def score(self, query: str, texts: Sequence[str]) -> list[float]:
        return [float("hash_password" in t) for t in texts]


def write_corpus(root: Path) -> None:
    (root / "src").mkdir()
    (root / "src" / "auth.py").write_text(
        "def hash_password(password):\n"
        '    """Hash a password for storage."""\n'
        "    return sha256(password)\n\n\n"
        "class TokenStore:\n"
        "    def revoke_token(self, token):\n"
        "        self.revoked.add(token)\n"
    )
    (root / "src" / "config.py").write_text("def load_yaml_config(path):\n    return path\n")
    (root / "notes.md").write_text("# Not indexed\n")


def dataset(symbol: str = "TokenStore.revoke_token") -> Dataset:
    return Dataset.model_validate(
        {
            "name": "tiny",
            "repository": {"url": "local", "ref": "test", "include": ["src/"]},
            "queries": [
                {
                    "id": "q1",
                    "category": "identifier",
                    "query": "revoke_token",
                    "targets": [{"path": "src/auth.py", "symbol": symbol}],
                },
                {
                    "id": "q2",
                    "category": "natural",
                    "query": "how are passwords hashed",
                    "targets": [{"path": "src/auth.py", "symbol": "hash_password"}],
                },
            ],
        }
    )


def test_runner_indexes_searches_and_scores(
    db_settings: Settings, sync_session_factory: sessionmaker[Session], tmp_path: Path
) -> None:
    write_corpus(tmp_path)
    modes = ["hybrid", "hybrid+rerank", "fulltext", "symbol"]
    report = run_benchmark(
        db_settings, tmp_path, dataset(), modes=modes, k=5, reranker=LikesPasswords()
    )

    assert report.corpus["files_indexed"] == 2  # notes.md is outside the include prefix
    assert report.embedding_model == "fake/hash-v1@256"
    hybrid = report.runs["hybrid"]
    assert hybrid["q1"].matches[0] == {0}  # the method's chunk ranks first
    assert hybrid["q2"].matches[0] == {0}
    assert report.runs["symbol"]["q2"].matches == []  # no identifiers in an English query
    md = render_markdown(report)
    assert report.runs["hybrid+rerank"]["q2"].matches[0] == {0}
    assert set(report.contexts) == {"off", "spare", "early"}
    assert report.contexts["off"]["q1"].covered == {0}
    assert "| hybrid | 1.00 | 1.00 | 1.00 | 1.00 |" in md

    # Same content again: the version is reused, results are identical.
    again = run_benchmark(db_settings, tmp_path, dataset(), modes=["hybrid"], k=5)
    assert again.corpus["commit"] == report.corpus["commit"]
    assert again.runs["hybrid"]["q1"].matches == hybrid["q1"].matches


def test_runner_rejects_targets_missing_from_the_repository(
    db_settings: Settings, sync_session_factory: sessionmaker[Session], tmp_path: Path
) -> None:
    write_corpus(tmp_path)
    with pytest.raises(DatasetError, match=r"Nope\.revoke not found in src/auth\.py"):
        run_benchmark(db_settings, tmp_path, dataset("Nope.revoke"), modes=["hybrid"])


class AgreeingJudge:
    model = "test/judge"

    async def judge(self, question: str, sources: Sequence[Source], answer: str) -> Verdict:
        statement = Statement(
            text="it hashes", about="repository", cited=["C1"], supported_by=[sources[0].label]
        )
        return Verdict(statements=[statement], says_not_found=False)


async def test_answer_evaluation(
    db_settings: Settings, sync_session_factory: sessionmaker[Session], tmp_path: Path
) -> None:
    write_corpus(tmp_path)
    questions = AnswerDataset.model_validate(
        {
            "name": "tiny-answers",
            "repository": {"url": "local", "ref": "test", "include": ["src/"]},
            "questions": [{"id": "a1", "question": "How does hash_password work?"}],
        }
    )
    report = await run_answers(db_settings, tmp_path, questions, FakeLLM(), AgreeingJudge())
    (run,) = report.runs
    assert run.status == "complete"
    assert run.sources["C1"].startswith("src/auth.py:")
    assert summarize(report)["faithfulness"] == 1.0


def test_load_runner_copies_tenants_and_keeps_results(
    db_settings: Settings, sync_session_factory: sessionmaker[Session], tmp_path: Path
) -> None:
    write_corpus(tmp_path)
    report, data = run_load(
        db_settings,
        tmp_path,
        dataset(),
        tenants=[0, 2, 3],
        concurrencies=[1],
        duration_s=0.1,
        port=None,  # the API process is only started in the load workflow
    )
    alone, two, three = data["scales"]
    assert (two["chunks"], three["chunks"]) == (
        # The database also has the chunks of the first index, before the one-file change.
        alone["chunks"] + 2 * (three["chunks"] - two["chunks"]),
        alone["chunks"] + 3 * (three["chunks"] - two["chunks"]),
    )
    assert alone["vector_recall"] == three["vector_recall"] == 1.0
    assert "| 3 |" in report
    # Inlined, these two were computed once per scored row: 2 seconds for one search.
    for step in ("CTE total", "CTE scored", "CTE weighted"):
        assert step in alone["slowest_plan"]
