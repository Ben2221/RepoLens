"""Chunking + embedding stages against real Postgres/pgvector: storage, HNSW
index, reuse across commits and repositories, budget stop, transient provider
failures, and the chunks API."""

from __future__ import annotations

import dataclasses
import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session, sessionmaker

import app.modules.chunking.stage as chunk_stage
from app.modules.auth.models import User
from app.modules.chunking.chunker import ChunkResult
from app.modules.chunking.chunker import chunk_file as real_chunk_file
from app.modules.chunking.models import CodeChunk
from app.modules.embeddings.models import ChunkEmbedding, EmbeddingModel
from app.modules.embeddings.providers import (
    EmbeddingProviderUnavailable,
    FakeEmbeddings,
    InputType,
)
from app.modules.embeddings.registry import ensure_model, hnsw_index_name
from app.modules.ingestion.pipeline import IngestionDeps, run_ingestion_job
from app.modules.jobs.models import IngestionJob, JobKind
from app.modules.parsing.registry import AdapterRegistry
from app.modules.repositories.models import File, Repository, RepositoryVersion
from tests.fakes import FakeGitHub, RecordingQueue
from tests.helpers import make_tarball
from tests.integration.conftest import auth_headers

pytestmark = pytest.mark.integration

API = "/api/v1"
SHA1, SHA2 = "1" * 40, "2" * 40

AUTH_PY = b'''\
import hashlib


def hash_password(password):
    """Hash a password for storage."""
    return hashlib.sha256(password.encode()).hexdigest()


def verify_password(password, stored):
    return hash_password(password) == stored
'''
CONFIG_PY = b"""\
DATABASE_URL = "postgresql://localhost/app"


def load_yaml_config(path):
    return parse_yaml(open(path).read())
"""
README = b"# Demo\n\nA demo project.\n\n## Install\n\nRun pip install demo.\n"
FILES = {"app/auth.py": AUTH_PY, "app/config.py": CONFIG_PY, "README.md": README}


class CountingFake(FakeEmbeddings):
    """Fake provider that records every text it was asked to embed."""

    def __init__(self) -> None:
        super().__init__(dimensions=64)
        self.texts: list[str] = []
        self.fail_next: int = 0

    def embed(self, texts: list[str], input_type: InputType = "document") -> list[list[float]]:
        if self.fail_next:
            self.fail_next -= 1
            raise EmbeddingProviderUnavailable("provider down", retry_after_s=1)
        self.texts.extend(texts)
        return super().embed(texts, input_type)


@pytest.fixture
def provider() -> CountingFake:
    return CountingFake()


@pytest.fixture
def deps(ingestion_deps: IngestionDeps, provider: CountingFake) -> IngestionDeps:
    return dataclasses.replace(
        ingestion_deps, parsers=AdapterRegistry(), embeddings_factory=lambda: provider
    )


def make_repo(sf: sessionmaker[Session], gh: FakeGitHub, name: str, ext_id: int) -> uuid.UUID:
    gh.add(name, head=SHA1, tarball=make_tarball(FILES), repo_id=ext_id)
    with sf() as s:
        user = User(email=f"{ext_id}@example.com", password_hash="x")
        s.add(user)
        s.flush()
        repo = Repository(
            owner_id=user.id, external_id=ext_id, full_name=name, default_branch="main"
        )
        s.add(repo)
        s.commit()
        return repo.id


def run_job(sf: sessionmaker[Session], deps: IngestionDeps, repo_id: uuid.UUID) -> str:
    with sf() as s:
        job = IngestionJob(repository_id=repo_id, kind=JobKind.SYNC)
        s.add(job)
        s.commit()
        job_id = job.id
    return run_ingestion_job(job_id, deps).status


def version_stats(sf: sessionmaker[Session], repo_id: uuid.UUID) -> dict:  # type: ignore[type-arg]
    with sf() as s:
        repo = s.get(Repository, repo_id)
        assert repo is not None and repo.active_version_id is not None
        version = s.get(RepositoryVersion, repo.active_version_id)
        assert version is not None
        return dict(version.stats)


def chunk_ids(s: Session, path: str) -> set[int]:
    return set(
        s.scalars(
            select(CodeChunk.id).join(File, File.id == CodeChunk.file_id).where(File.path == path)
        )
    )


def test_full_ingestion_chunks_and_embeds_everything(
    deps: IngestionDeps, sync_session_factory: sessionmaker[Session], fake_github: FakeGitHub
) -> None:
    repo_id = make_repo(sync_session_factory, fake_github, "octo/demo", 1)
    assert run_job(sync_session_factory, deps, repo_id) == "succeeded"

    with sync_session_factory() as s:
        chunks = {
            (c.kind, c.start_line, c.end_line): c
            for c in s.scalars(
                select(CodeChunk)
                .join(File, File.id == CodeChunk.file_id)
                .where(File.path == "app/auth.py")
            )
        }
        assert set(chunks) == {("module", 1, 1), ("function", 4, 6), ("function", 9, 10)}
        fn = chunks[("function", 4, 6)]
        assert fn.symbol_id is not None
        assert fn.header == "File: app/auth.py\nLanguage: python\nSymbol: hash_password (function)"
        assert len(fn.content_hash) == 32
        assert {f.chunker_version for f in s.scalars(select(File))} == {1}

        model = s.scalars(select(EmbeddingModel)).one()
        assert (model.provider, model.name, model.dimensions) == ("fake", "hash-v1", 64)
        total = s.scalar(select(func.count()).select_from(CodeChunk))
        embedded = s.scalar(select(func.count()).select_from(ChunkEmbedding))
        assert total == embedded and total is not None and total >= 6

        # The per-model partial HNSW index exists and is valid.
        valid = s.scalar(
            text(
                "SELECT i.indisvalid FROM pg_class c JOIN pg_index i ON i.indexrelid = c.oid "
                "WHERE c.relname = :n"
            ),
            {"n": hnsw_index_name(model.id)},
        )
        assert valid is True

    stats = version_stats(sync_session_factory, repo_id)
    assert stats["chunking"]["chunks"] == total
    emb = stats["embedding"]
    assert emb["model"] == "fake/hash-v1@64"
    assert (emb["embedded"], emb["missing"]) == (total, 0)
    assert emb["this_job"]["truncated"] is False
    assert emb["this_job"]["new"] == total  # all texts distinct here


def test_vector_search_uses_the_partial_hnsw_index(
    deps: IngestionDeps,
    sync_session_factory: sessionmaker[Session],
    fake_github: FakeGitHub,
    provider: CountingFake,
) -> None:
    repo_id = make_repo(sync_session_factory, fake_github, "octo/demo", 1)
    run_job(sync_session_factory, deps, repo_id)
    query = provider.embed(["hash password"], "query")[0]
    with sync_session_factory() as s:
        model_id = s.scalars(select(EmbeddingModel.id)).one()
        # model_id is inlined (an int from our own table), not bound: a partial
        # index predicate must be provable at plan time, which a generic
        # prepared plan with "$1" cannot do.
        sql = text(
            "SELECT c.content FROM chunk_embeddings e JOIN code_chunks c ON c.id = e.chunk_id "  # noqa: S608 - int only
            f"WHERE e.model_id = {int(model_id)} "
            "ORDER BY e.embedding::vector(64) <=> CAST(:q AS vector(64)) LIMIT 1"
        )
        params = {"q": str(query)}
        top = s.scalar(sql, params)
        assert top is not None and "def hash_password" in top
        # With sequential scans disabled the planner must be able to use the
        # expression + partial index: proves query and index shapes match.
        s.execute(text("SET LOCAL enable_seqscan = off"))
        plan = "\n".join(s.scalars(text("EXPLAIN " + sql.text), params))
        assert hnsw_index_name(model_id) in plan


def test_new_commit_reuses_chunks_and_vectors_of_unchanged_files(
    deps: IngestionDeps,
    sync_session_factory: sessionmaker[Session],
    fake_github: FakeGitHub,
    provider: CountingFake,
) -> None:
    repo_id = make_repo(sync_session_factory, fake_github, "octo/demo", 1)
    run_job(sync_session_factory, deps, repo_id)
    with sync_session_factory() as s:
        config_before = chunk_ids(s, "app/config.py")
    provider.texts.clear()

    changed = dict(FILES)
    changed["app/auth.py"] = AUTH_PY + b"\n\ndef logout(session):\n    session.clear()\n"
    fake_github.push("octo/demo", SHA2, make_tarball(changed))
    assert run_job(sync_session_factory, deps, repo_id) == "succeeded"

    with sync_session_factory() as s:
        assert chunk_ids(s, "app/config.py") >= config_before  # same rows, untouched
    # Only the new function's text was sent; the unchanged functions of the
    # changed file got their vectors back through the content-hash lookup.
    assert len(provider.texts) == 1
    assert "def logout" in provider.texts[0]
    emb = version_stats(sync_session_factory, repo_id)["embedding"]
    assert emb["missing"] == 0
    assert emb["this_job"]["reused"] >= 2


def test_identical_content_in_another_repository_costs_no_provider_call(
    deps: IngestionDeps,
    sync_session_factory: sessionmaker[Session],
    fake_github: FakeGitHub,
    provider: CountingFake,
) -> None:
    first = make_repo(sync_session_factory, fake_github, "octo/demo", 1)
    run_job(sync_session_factory, deps, first)
    provider.texts.clear()
    fork = make_repo(sync_session_factory, fake_github, "fork/demo", 2)
    assert run_job(sync_session_factory, deps, fork) == "succeeded"
    assert provider.texts == []  # same paths + content -> same embedding inputs
    assert version_stats(sync_session_factory, fork)["embedding"]["missing"] == 0


def test_parser_upgrade_keeps_unchanged_chunks_and_their_vectors(
    deps: IngestionDeps,
    sync_session_factory: sessionmaker[Session],
    fake_github: FakeGitHub,
    provider: CountingFake,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression (first CI run): re-parsing used to delete chunks, cascading
    away their vectors, so every parser upgrade re-embedded the repository."""
    repo_id = make_repo(sync_session_factory, fake_github, "octo/demo", 1)
    run_job(sync_session_factory, deps, repo_id)
    with sync_session_factory() as s:
        before = chunk_ids(s, "app/auth.py")
        old_symbols = set(s.scalars(select(CodeChunk.symbol_id).where(CodeChunk.id.in_(before))))
    provider.texts.clear()

    python = deps.parsers.for_file("python", "x.py")
    assert python is not None
    monkeypatch.setattr(python, "version", 99)
    assert run_job(sync_session_factory, deps, repo_id) == "succeeded"

    assert provider.texts == []  # same texts -> no provider cost
    with sync_session_factory() as s:
        assert chunk_ids(s, "app/auth.py") == before  # same rows (stable ids for citations)
        new_symbols = set(s.scalars(select(CodeChunk.symbol_id).where(CodeChunk.id.in_(before))))
        assert s.scalar(
            select(func.count())
            .select_from(ChunkEmbedding)
            .where(ChunkEmbedding.chunk_id.in_(before))
        ) == len(before)
    # Function chunks now point at the *new* symbol rows (old ones were replaced).
    assert (new_symbols - {None}) and (new_symbols - {None}).isdisjoint(old_symbols - {None})
    assert version_stats(sync_session_factory, repo_id)["embedding"]["missing"] == 0


def test_changed_text_replaces_only_that_chunk(
    deps: IngestionDeps,
    sync_session_factory: sessionmaker[Session],
    fake_github: FakeGitHub,
    provider: CountingFake,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Chunker upgrade where one chunk's text changes: diff, not replace-all."""
    repo_id = make_repo(sync_session_factory, fake_github, "octo/demo", 1)
    run_job(sync_session_factory, deps, repo_id)
    with sync_session_factory() as s:
        before = chunk_ids(s, "app/auth.py")
    provider.texts.clear()

    def tweaked(*args: Any, **kwargs: Any) -> ChunkResult:
        result = real_chunk_file(*args, **kwargs)
        for c in result.chunks:
            if "def verify_password" in c.content:
                c.content += "\n# tweak"
        return result

    monkeypatch.setattr(chunk_stage, "chunk_file", tweaked)
    monkeypatch.setattr(chunk_stage, "CHUNKER_VERSION", 2)
    assert run_job(sync_session_factory, deps, repo_id) == "succeeded"

    assert len(provider.texts) == 1 and "# tweak" in provider.texts[0]
    with sync_session_factory() as s:
        after = chunk_ids(s, "app/auth.py")
    assert len(after) == len(before)
    assert len(after & before) == len(before) - 1  # all but the changed chunk kept


def test_embedding_budget_stops_and_a_later_job_completes(
    deps: IngestionDeps, sync_session_factory: sessionmaker[Session], fake_github: FakeGitHub
) -> None:
    repo_id = make_repo(sync_session_factory, fake_github, "octo/demo", 1)
    tight = dataclasses.replace(
        deps,
        settings=deps.settings.model_copy(
            update={"max_embedding_tokens_per_job": 1, "embedding_batch_size": 1}
        ),
    )
    assert run_job(sync_session_factory, tight, repo_id) == "succeeded"  # published anyway
    emb = version_stats(sync_session_factory, repo_id)["embedding"]
    assert emb["this_job"]["truncated"] is True
    assert emb["missing"] > 0

    assert run_job(sync_session_factory, deps, repo_id) == "succeeded"  # same commit
    emb = version_stats(sync_session_factory, repo_id)["embedding"]
    assert (emb["missing"], emb["this_job"]["truncated"]) == (0, False)


def test_provider_outage_retries_and_keeps_progress(
    deps: IngestionDeps,
    sync_session_factory: sessionmaker[Session],
    fake_github: FakeGitHub,
    provider: CountingFake,
) -> None:
    repo_id = make_repo(sync_session_factory, fake_github, "octo/demo", 1)
    provider.fail_next = 1
    assert run_job(sync_session_factory, deps, repo_id) == "retry"
    with sync_session_factory() as s:
        assert s.scalar(select(func.count()).select_from(CodeChunk))  # chunks kept
        job = s.scalars(select(IngestionJob)).one()
        assert job.error_code == "embedding_provider_unavailable"
        job_id = job.id
        s.execute(text("UPDATE ingestion_jobs SET run_after = NULL WHERE id = :id"), {"id": job_id})
        s.commit()
    assert run_ingestion_job(job_id, deps).status == "succeeded"
    assert version_stats(sync_session_factory, repo_id)["embedding"]["missing"] == 0


def test_ensure_model_is_idempotent(sync_session_factory: sessionmaker[Session]) -> None:
    with sync_session_factory() as s:
        engine = s.get_bind()
    spec = FakeEmbeddings(dimensions=32).spec
    first = ensure_model(engine, spec)  # type: ignore[arg-type]
    assert ensure_model(engine, spec) == first  # type: ignore[arg-type]
    with sync_session_factory() as s:
        assert s.scalar(select(func.count()).select_from(EmbeddingModel)) == 1


# --- API ------------------------------------------------------------------------------


async def test_chunks_api_and_version_stats(
    db_client: httpx.AsyncClient,
    fake_github: FakeGitHub,
    queue: RecordingQueue,
    deps: IngestionDeps,
) -> None:
    alice = await auth_headers(db_client, "alice@example.com")
    bob = await auth_headers(db_client, "bob@example.com")
    fake_github.add("octo/api", head=SHA1, tarball=make_tarball(FILES), repo_id=9)
    resp = await db_client.post(f"{API}/repositories", json={"url": "octo/api"}, headers=alice)
    repo_id = resp.json()["repository"]["id"]
    assert run_ingestion_job(queue.enqueued[-1], deps).status == "succeeded"

    url = f"{API}/repositories/{repo_id}/chunks"
    r = await db_client.get(url, params={"path": "README.md"}, headers=alice)
    assert r.status_code == 200
    body = r.json()
    assert body["chunker_version"] == 1
    assert [c["kind"] for c in body["chunks"]] == ["section", "section"]
    assert "Section: Demo > Install" in body["chunks"][1]["header"]
    assert "metadata" in body["chunks"][0]

    assert (await db_client.get(url, params={"path": "nope"}, headers=alice)).status_code == 404
    assert (await db_client.get(url, params={"path": "README.md"}, headers=bob)).status_code == 404

    repo = (await db_client.get(f"{API}/repositories/{repo_id}", headers=alice)).json()
    stats = repo["active_version"]["stats"]
    assert stats["embedding"]["missing"] == 0
    assert stats["chunking"]["chunks"] >= 6
