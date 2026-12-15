"""Incremental indexing against real Postgres: what a sync reports, garbage
collection of old versions, and what happens when things run at the same time."""

from __future__ import annotations

import asyncio
import dataclasses
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

import app.modules.ingestion.gc as gc
from app.core.config import Settings
from app.modules.chunking.models import CodeChunk
from app.modules.conversations.models import Conversation
from app.modules.embeddings.models import ChunkEmbedding
from app.modules.embeddings.providers import FakeEmbeddings, InputType
from app.modules.ingestion.gc import collect_garbage
from app.modules.ingestion.pipeline import IngestionDeps, run_ingestion_job
from app.modules.jobs.models import IngestionJob, JobKind
from app.modules.parsing.models import CodeSymbol
from app.modules.parsing.registry import AdapterRegistry
from app.modules.repositories.models import File, Repository, RepositoryVersion, VersionFile
from app.shared.clock import utcnow
from tests.fakes import FakeGitHub, RecordingQueue
from tests.helpers import make_tarball
from tests.integration.conftest import auth_headers

pytestmark = pytest.mark.integration

API = "/api/v1"
SF = sessionmaker[Session]
SHAS = [str(n) * 40 for n in range(1, 6)]
LATER = timedelta(days=2)  # beyond the grace period

# One file that never changes, one that changes with every commit.
SHARED = b"def shared():\n    return 0\n"


def commit(n: int) -> dict[str, bytes]:
    return {"shared.py": SHARED, "own.py": b"def own_%d():\n    return %d\n" % (n, n)}


class HookedEmbeddings(FakeEmbeddings):
    """Calls ``hook`` in the middle of a job, while no transaction is open."""

    def __init__(self) -> None:
        super().__init__(dimensions=64)
        self.hook: Any = None

    def embed(self, texts: list[str], input_type: InputType = "document") -> list[list[float]]:
        if self.hook is not None:
            hook, self.hook = self.hook, None
            hook()
        return super().embed(texts, input_type)


@pytest.fixture
def embedder() -> HookedEmbeddings:
    return HookedEmbeddings()


@pytest.fixture
def deps(ingestion_deps: IngestionDeps, embedder: HookedEmbeddings) -> IngestionDeps:
    return dataclasses.replace(
        ingestion_deps, parsers=AdapterRegistry(), embeddings_factory=lambda: embedder
    )


@pytest.fixture
def repo_id(sync_session_factory: SF, fake_github: FakeGitHub) -> uuid.UUID:
    from app.modules.auth.models import User

    fake_github.add("octo/demo", head=SHAS[0], tarball=make_tarball(commit(1)), repo_id=55)
    with sync_session_factory() as s:
        user = User(email="dev@example.com", password_hash="x")
        s.add(user)
        s.flush()
        repo = Repository(
            owner_id=user.id, external_id=55, full_name="octo/demo", default_branch="main"
        )
        s.add(repo)
        s.commit()
        return repo.id


def new_job(sf: SF, repo_id: uuid.UUID) -> uuid.UUID:
    with sf() as s:
        job = IngestionJob(repository_id=repo_id, kind=JobKind.SYNC)
        s.add(job)
        s.commit()
        return job.id


def sync(
    sf: SF, deps: IngestionDeps, gh: FakeGitHub, repo_id: uuid.UUID, n: int
) -> dict[str, Any] | None:
    """Push commit ``n`` (1-based) and index it; return the job's change report."""
    gh.push("octo/demo", SHAS[n - 1], make_tarball(commit(n)))
    job_id = new_job(sf, repo_id)
    assert run_ingestion_job(job_id, deps).status == "succeeded"
    with sf() as s:
        return s.scalar(select(IngestionJob.changes).where(IngestionJob.id == job_id))


def shas(sf: SF) -> dict[str, str]:
    """commit sha (first digit) -> status"""
    with sf() as s:
        rows = s.execute(select(RepositoryVersion.commit_sha, RepositoryVersion.status))
        return {sha[0]: status for sha, status in rows}


def active_sha(sf: SF, repo_id: uuid.UUID) -> str | None:
    with sf() as s:
        return s.scalar(
            select(RepositoryVersion.commit_sha)
            .join(Repository, Repository.active_version_id == RepositoryVersion.id)
            .where(Repository.id == repo_id)
        )


def count(sf: SF, model: type) -> int:
    with sf() as s:
        return int(s.scalar(select(func.count()).select_from(model)) or 0)


def pin_conversation(s: Session, repo_id: uuid.UUID, sha: str) -> None:
    version_id = s.scalar(select(RepositoryVersion.id).where(RepositoryVersion.commit_sha == sha))
    owner_id = s.scalar(select(Repository.owner_id).where(Repository.id == repo_id))
    s.add(Conversation(user_id=owner_id, repository_id=repo_id, version_id=version_id))
    s.flush()


# --- Change report --------------------------------------------------------------------------


def test_sync_reports_what_changed(
    deps: IngestionDeps, sync_session_factory: SF, fake_github: FakeGitHub, repo_id: uuid.UUID
) -> None:
    sf = sync_session_factory
    assert sync(sf, deps, fake_github, repo_id, 1) is None  # nothing to compare with

    files = {
        "shared.py": SHARED,
        "own.py": b"x = 1\n",
        "new1.py": b"a = 1\n",
        "new2.py": b"b = 1\n",
    }
    fake_github.push("octo/demo", SHAS[1], make_tarball(files))
    job_id = new_job(sf, repo_id)
    run_ingestion_job(job_id, deps)
    fake_github.push("octo/demo", SHAS[2], make_tarball({"own.py": b"x = 1\n"}))
    job_id2 = new_job(sf, repo_id)
    run_ingestion_job(job_id2, deps)
    job_id3 = new_job(sf, repo_id)  # no new commit
    run_ingestion_job(job_id3, deps)

    def report(base: str, added: int, modified: int, removed: int, unchanged: int) -> Any:
        return {
            "base_commit": base,
            "added": added,
            "modified": modified,
            "removed": removed,
            "unchanged": unchanged,
        }

    with sf() as s:
        jobs = {j.id: j.changes for j in s.scalars(select(IngestionJob))}
    assert jobs[job_id] == report(SHAS[0], 2, 1, 0, 1)
    assert jobs[job_id2] == report(SHAS[1], 0, 0, 3, 1)
    assert jobs[job_id3] == report(SHAS[2], 0, 0, 0, 1)


def test_file_left_out_by_the_limit_is_indexed_once_there_is_room(
    deps: IngestionDeps, sync_session_factory: SF, fake_github: FakeGitHub, repo_id: uuid.UUID
) -> None:
    sf = sync_session_factory
    tight = dataclasses.replace(
        deps, settings=deps.settings.model_copy(update={"max_indexed_files": 1})
    )
    sync(sf, tight, fake_github, repo_id, 1)
    with sf() as s:
        left_out = s.scalar(select(File.path).where(File.skip_reason == "file_limit"))
    assert left_out is not None

    # The next commit does not touch that file: same path, same content, same row.
    files = {**commit(1), "README.md": b"# Demo\n"}
    fake_github.push("octo/demo", SHAS[1], make_tarball(files))
    run_ingestion_job(new_job(sf, repo_id), deps)
    with sf() as s:
        row = s.scalars(select(File).where(File.path == left_out)).one()
        assert row.skip_reason is None
        assert row.content == files[left_out].decode()
        assert s.scalar(select(func.count()).where(CodeSymbol.file_id == row.id)) == 1
        assert s.scalar(select(func.count()).where(CodeChunk.file_id == row.id)) == 1


# --- Garbage collection ---------------------------------------------------------------------


def test_old_versions_are_collected_and_shared_files_stay(
    deps: IngestionDeps, sync_session_factory: SF, fake_github: FakeGitHub, repo_id: uuid.UUID
) -> None:
    sf, settings = sync_session_factory, deps.settings
    for n in (1, 2, 3, 4):
        sync(sf, deps, fake_github, repo_id, n)
    assert count(sf, File) == 5

    # Within the grace period nothing is touched.
    assert collect_garbage(sf, settings, utcnow()).versions == 0
    assert len(shas(sf)) == 4

    report = collect_garbage(sf, settings, utcnow() + LATER, file_batch=1)
    assert (report.versions, report.files, report.skipped) == (2, 2, 0)
    assert shas(sf) == {"3": "ready", "4": "ready"}  # the active one and the one before
    with sf() as s:
        assert set(s.scalars(select(CodeSymbol.name))) == {"shared", "own_3", "own_4"}
    for model in (File, CodeChunk, ChunkEmbedding):
        assert count(sf, model) == 3
    assert count(sf, VersionFile) == 4

    again = collect_garbage(sf, settings, utcnow() + LATER)
    assert (again.versions, again.files) == (0, 0)


def test_version_with_a_conversation_is_kept(
    deps: IngestionDeps, sync_session_factory: SF, fake_github: FakeGitHub, repo_id: uuid.UUID
) -> None:
    sf = sync_session_factory
    for n in (1, 2, 3, 4):
        sync(sf, deps, fake_github, repo_id, n)
    with sf() as s:
        pin_conversation(s, repo_id, SHAS[0])
        s.commit()
    collect_garbage(sf, deps.settings, utcnow() + LATER)
    assert set(shas(sf)) == {"1", "3", "4"}
    with sf() as s:
        assert set(s.scalars(select(CodeSymbol.name))) == {"shared", "own_1", "own_3", "own_4"}


def test_active_version_is_kept_even_when_it_is_the_oldest(
    deps: IngestionDeps, sync_session_factory: SF, fake_github: FakeGitHub, repo_id: uuid.UUID
) -> None:
    sf = sync_session_factory
    for n in (1, 2, 3):
        sync(sf, deps, fake_github, repo_id, n)
    downloads = fake_github.downloads
    sync(sf, deps, fake_github, repo_id, 1)  # the branch was reset to the first commit
    assert fake_github.downloads == downloads
    collect_garbage(sf, deps.settings, utcnow() + LATER)
    assert active_sha(sf, repo_id) == SHAS[0]
    assert shas(sf) == {"1": "ready", "2": "ready", "3": "ready"}


def test_interrupted_collection_continues_and_the_commit_can_come_back(
    deps: IngestionDeps,
    sync_session_factory: SF,
    fake_github: FakeGitHub,
    repo_id: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sf = sync_session_factory
    for n in (1, 2, 3):
        sync(sf, deps, fake_github, repo_id, n)

    real = gc._delete_batch
    calls = 0

    def crash_on_second(*args: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("worker killed")
        real(*args)
        return crash_on_second

    with monkeypatch.context() as m:
        m.setattr(gc, "_delete_batch", crash_on_second)
        with pytest.raises(RuntimeError):
            collect_garbage(sf, deps.settings, utcnow() + LATER)
    assert shas(sf)["1"] == "failed"  # half deleted, and marked as unusable

    # Commit 1 becomes HEAD again: indexed again from a download, completely.
    downloads = fake_github.downloads
    sync(sf, deps, fake_github, repo_id, 1)
    assert fake_github.downloads == downloads + 1
    with sf() as s:
        paths = s.scalars(
            select(File.path)
            .join(VersionFile, VersionFile.file_id == File.id)
            .join(Repository, Repository.active_version_id == VersionFile.version_id)
        )
        assert set(paths) == {"shared.py", "own.py"}

    # Now version 2 is the one nobody needs.
    assert collect_garbage(sf, deps.settings, utcnow() + LATER).versions == 1
    assert shas(sf) == {"1": "ready", "3": "ready"}


def test_failed_versions_are_collected_after_the_grace_period(
    deps: IngestionDeps, sync_session_factory: SF, fake_github: FakeGitHub, repo_id: uuid.UUID
) -> None:
    sf = sync_session_factory
    sync(sf, deps, fake_github, repo_id, 1)
    fake_github.push("octo/demo", SHAS[1], b"not a tarball")
    assert run_ingestion_job(new_job(sf, repo_id), deps).status == "failed"
    assert collect_garbage(sf, deps.settings, utcnow()).versions == 0
    assert collect_garbage(sf, deps.settings, utcnow() + LATER).versions == 1
    assert shas(sf) == {"1": "ready"}


def test_collection_leaves_busy_repositories_alone(
    deps: IngestionDeps, sync_session_factory: SF, fake_github: FakeGitHub, repo_id: uuid.UUID
) -> None:
    sf = sync_session_factory
    for n in (1, 2, 3):
        sync(sf, deps, fake_github, repo_id, n)

    # A conversation is being created on the version that would be collected.
    with sf() as s:
        pin_conversation(s, repo_id, SHAS[0])  # not committed yet
        report = collect_garbage(sf, deps.settings, utcnow() + LATER)
        assert (report.versions, report.skipped) == (0, 1)
        s.rollback()

    # A job is queued: it may be about to reuse the old version's files.
    job_id = new_job(sf, repo_id)
    report = collect_garbage(sf, deps.settings, utcnow() + LATER)
    assert (report.versions, report.skipped) == (0, 1)

    run_ingestion_job(job_id, deps)
    assert collect_garbage(sf, deps.settings, utcnow() + LATER).versions == 1


# --- Concurrency ------------------------------------------------------------------------------


def test_two_workers_get_the_same_message(
    deps: IngestionDeps, sync_session_factory: SF, fake_github: FakeGitHub, repo_id: uuid.UUID
) -> None:
    job_id = new_job(sync_session_factory, repo_id)
    start = threading.Barrier(2)

    def work() -> str:
        start.wait(timeout=10)
        return run_ingestion_job(job_id, deps).status

    with ThreadPoolExecutor(2) as pool:
        results = [f.result(timeout=60) for f in [pool.submit(work), pool.submit(work)]]
    assert sorted(results) == ["skipped", "succeeded"]
    assert fake_github.downloads == 1


def test_readers_see_the_old_version_until_the_new_one_is_complete(
    deps: IngestionDeps,
    sync_session_factory: SF,
    fake_github: FakeGitHub,
    repo_id: uuid.UUID,
    embedder: HookedEmbeddings,
) -> None:
    sf = sync_session_factory
    sync(sf, deps, fake_github, repo_id, 1)
    seen: list[Any] = []
    embedder.hook = lambda: seen.append((active_sha(sf, repo_id), shas(sf)))
    sync(sf, deps, fake_github, repo_id, 2)
    assert seen == [(SHAS[0], {"1": "ready", "2": "pending"})]
    assert active_sha(sf, repo_id) == SHAS[1]


def test_repository_deleted_during_a_job(
    deps: IngestionDeps,
    sync_session_factory: SF,
    fake_github: FakeGitHub,
    repo_id: uuid.UUID,
    embedder: HookedEmbeddings,
) -> None:
    sf = sync_session_factory

    def delete_repository() -> None:
        with sf() as s:
            s.delete(s.get(Repository, repo_id))
            s.commit()

    embedder.hook = delete_repository
    assert run_ingestion_job(new_job(sf, repo_id), deps).status == "skipped"
    for model in (Repository, RepositoryVersion, File, CodeChunk, IngestionJob):
        assert count(sf, model) == 0


async def test_api_sync_race_old_version_and_delete(
    db_client: httpx.AsyncClient,
    fake_github: FakeGitHub,
    queue: RecordingQueue,
    deps: IngestionDeps,
    sync_session_factory: SF,
    db_settings: Settings,
) -> None:
    headers = await auth_headers(db_client)
    fake_github.add("octo/api", head=SHAS[0], tarball=make_tarball(commit(1)), repo_id=77)
    r = await db_client.post(f"{API}/repositories", json={"url": "octo/api"}, headers=headers)
    repo = f"{API}/repositories/{r.json()['repository']['id']}"
    run_ingestion_job(queue.enqueued[-1], deps)
    first = (await db_client.get(repo, headers=headers)).json()
    assert first["latest_job"]["changes"] is None

    for n in (2, 3):
        fake_github.push("octo/api", SHAS[n - 1], make_tarball(commit(n)))
        # Two clicks at once: exactly one job.
        both = await asyncio.gather(
            *(db_client.post(f"{repo}/sync", headers=headers) for _ in range(2))
        )
        assert sorted(r.status_code for r in both) == [202, 409]
        run_ingestion_job(queue.enqueued[-1], deps)
    latest = (await db_client.get(repo, headers=headers)).json()["latest_job"]
    assert latest["changes"]["modified"] == 1
    assert latest["changes"]["unchanged"] == 1

    collect_garbage(sync_session_factory, db_settings, utcnow() + LATER)
    old = first["active_version"]["id"]
    r = await db_client.get(f"{repo}/tree", params={"version": old}, headers=headers)
    assert (r.status_code, r.json()["code"]) == (404, "version_not_found")
    body = {"repository_id": first["id"], "version_id": old}
    r = await db_client.post(f"{API}/conversations", json=body, headers=headers)
    assert (r.status_code, r.json()["code"]) == (404, "version_not_found")

    # A conversation protects its version, but not against deleting the repository.
    body = {"repository_id": first["id"]}
    r = await db_client.post(f"{API}/conversations", json=body, headers=headers)
    assert r.status_code == 201, r.text
    assert (await db_client.delete(repo, headers=headers)).status_code == 204
    assert count(sync_session_factory, RepositoryVersion) == 0
    assert count(sync_session_factory, Conversation) == 0
