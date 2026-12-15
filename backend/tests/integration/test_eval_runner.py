"""The benchmark runner end to end on a tiny corpus: real pipeline, real
search, metrics. Keeps the eval harness from rotting between benchmark runs."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.modules.retrieval.searcher import SearchMode
from eval.dataset import Dataset
from eval.run import DatasetError, render_markdown, run_benchmark

pytestmark = pytest.mark.integration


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
    modes = [SearchMode.HYBRID, SearchMode.FULLTEXT, SearchMode.SYMBOL]
    report = run_benchmark(db_settings, tmp_path, dataset(), modes=modes, k=5)

    assert report.corpus["files_indexed"] == 2  # notes.md is outside the include prefix
    assert report.embedding_model == "fake/hash-v1@256"
    hybrid = report.runs["hybrid"]
    assert hybrid["q1"].matches[0] == {0}  # the method's chunk ranks first
    assert hybrid["q2"].matches[0] == {0}
    assert report.runs["symbol"]["q2"].matches == []  # no identifiers in an English query
    md = render_markdown(report)
    assert "| hybrid | 1.00 | 1.00 | 1.00 | 1.00 |" in md

    # Same content again: the version is reused, results are identical.
    again = run_benchmark(db_settings, tmp_path, dataset(), modes=modes, k=5)
    assert again.corpus["commit"] == report.corpus["commit"]
    assert again.runs["hybrid"]["q1"].matches == hybrid["q1"].matches


def test_runner_rejects_targets_missing_from_the_repository(
    db_settings: Settings, sync_session_factory: sessionmaker[Session], tmp_path: Path
) -> None:
    write_corpus(tmp_path)
    with pytest.raises(DatasetError, match=r"Nope\.revoke not found in src/auth\.py"):
        run_benchmark(db_settings, tmp_path, dataset("Nope.revoke"), modes=[SearchMode.HYBRID])
