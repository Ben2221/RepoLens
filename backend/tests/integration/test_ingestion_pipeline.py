"""Ingestion pipeline against real Postgres: idempotency, content addressing,
lease/fencing, retries and failure handling."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, sessionmaker

from app.modules.auth.models import User
from app.modules.ingestion.errors import ArchiveInvalid, GitHubUnavailable
from app.modules.ingestion.pipeline import (
    IngestionDeps,
    LeaseLost,
    _claim,
    _fenced_update,
    find_jobs_to_requeue,
    run_ingestion_job,
)
from app.modules.jobs.models import IngestionJob, JobKind, JobStatus
from app.modules.repositories.models import File, Repository, RepositoryVersion, VersionFile
from tests.fakes import FakeGitHub
from tests.helpers import make_tarball

pytestmark = pytest.mark.integration

SHA1, SHA2 = "1" * 40, "2" * 40
FILES_V1 = {
    "README.md": b"# Demo\n",
    "app/main.py": b"def main():\n    return 1\n",
    "app/util.py": b"def helper():\n    pass\n",
    "node_modules/lib/index.js": b"module.exports = 1\n",
    "logo.png": b"\x89PNG",
}


@pytest.fixture
def repo_and_job(
    sync_session_factory: sessionmaker[Session], fake_github: FakeGitHub
) -> tuple[uuid.UUID, uuid.UUID]:
    fake_github.add("octo/demo", head=SHA1, tarball=make_tarball(FILES_V1), repo_id=55)
    with sync_session_factory() as s:
        user = User(email="dev@example.com", password_hash="x")
        s.add(user)
        s.flush()
        repo = Repository(
            owner_id=user.id,
            external_id=55,
            full_name="octo/demo",
            default_branch="main",
            size_kb=1,
        )
        s.add(repo)
        s.flush()
        job = IngestionJob(repository_id=repo.id, kind=JobKind.FULL)
        s.add(job)
        s.commit()
        return repo.id, job.id


def new_job(sf: sessionmaker[Session], repo_id: uuid.UUID) -> uuid.UUID:
    with sf() as s:
        job = IngestionJob(repository_id=repo_id, kind=JobKind.SYNC)
        s.add(job)
        s.commit()
        return job.id


def get_job(sf: sessionmaker[Session], job_id: uuid.UUID) -> IngestionJob:
    with sf() as s:
        job = s.get(IngestionJob, job_id)
        assert job is not None
        return job


def count(sf: sessionmaker[Session], model: type) -> int:
    with sf() as s:
        return int(s.scalar(select(func.count()).select_from(model)) or 0)


def test_full_ingestion(
    repo_and_job: tuple[uuid.UUID, uuid.UUID],
    ingestion_deps: IngestionDeps,
    sync_session_factory: sessionmaker[Session],
) -> None:
    repo_id, job_id = repo_and_job
    assert run_ingestion_job(job_id, ingestion_deps).status == "succeeded"

    job = get_job(sync_session_factory, job_id)
    assert (job.status, job.stage, job.attempts) == ("succeeded", "done", 1)
    assert job.files_processed == 4  # node_modules never reached the pipeline

    with sync_session_factory() as s:
        repo = s.get(Repository, repo_id)
        assert repo is not None and repo.active_version_id == job.version_id
        version = s.get(RepositoryVersion, job.version_id)
        assert version is not None
        assert (version.status, version.commit_sha) == ("ready", SHA1)
        assert (version.file_count, version.indexed_file_count) == (4, 3)
        assert version.stats["skipped"] == {"binary": 1, "excluded_dir": 1}
        assert version.stats["languages"]["python"]["files"] == 2
        files = {f.path: f for f in s.scalars(select(File))}
    assert set(files) == {"README.md", "app/main.py", "app/util.py", "logo.png"}
    assert files["logo.png"].content is None and files["logo.png"].skip_reason == "binary"
    assert files["app/main.py"].content == "def main():\n    return 1\n"


def test_same_commit_again_is_a_noop(
    repo_and_job: tuple[uuid.UUID, uuid.UUID],
    ingestion_deps: IngestionDeps,
    sync_session_factory: sessionmaker[Session],
    fake_github: FakeGitHub,
) -> None:
    repo_id, job_id = repo_and_job
    run_ingestion_job(job_id, ingestion_deps)
    files_before = count(sync_session_factory, File)

    job2 = new_job(sync_session_factory, repo_id)
    assert run_ingestion_job(job2, ingestion_deps).status == "succeeded"
    assert fake_github.downloads == 1  # already-indexed commit: no download at all
    assert count(sync_session_factory, File) == files_before
    assert count(sync_session_factory, RepositoryVersion) == 1


def test_new_commit_reuses_unchanged_files(
    repo_and_job: tuple[uuid.UUID, uuid.UUID],
    ingestion_deps: IngestionDeps,
    sync_session_factory: sessionmaker[Session],
    fake_github: FakeGitHub,
) -> None:
    """Content addressing: only changed/added files get new rows."""
    repo_id, job_id = repo_and_job
    run_ingestion_job(job_id, ingestion_deps)

    v2 = dict(FILES_V1)
    v2["app/main.py"] = b"def main():\n    return 2\n"  # modified
    del v2["app/util.py"]  # deleted
    v2["app/new.py"] = b"x = 1\n"  # added
    fake_github.push("octo/demo", SHA2, make_tarball(v2))

    job2 = new_job(sync_session_factory, repo_id)
    assert run_ingestion_job(job2, ingestion_deps).status == "succeeded"

    with sync_session_factory() as s:
        # 4 rows from v1 + 2 new rows (modified main.py, added new.py)
        assert s.scalar(select(func.count()).select_from(File)) == 6
        v2_row = s.scalar(select(RepositoryVersion).where(RepositoryVersion.commit_sha == SHA2))
        assert v2_row is not None
        paths = set(
            s.scalars(
                select(File.path)
                .join(VersionFile, VersionFile.file_id == File.id)
                .where(VersionFile.version_id == v2_row.id)
            )
        )
        assert paths == {"README.md", "app/main.py", "app/new.py", "logo.png"}
        repo = s.get(Repository, repo_id)
        assert repo is not None and repo.active_version_id == v2_row.id
        # The old version is intact and still queryable.
        v1_files = s.scalar(
            select(func.count())
            .select_from(VersionFile)
            .join(RepositoryVersion, RepositoryVersion.id == VersionFile.version_id)
            .where(RepositoryVersion.commit_sha == SHA1)
        )
        assert v1_files == 4


def test_duplicate_delivery_runs_once(
    repo_and_job: tuple[uuid.UUID, uuid.UUID], ingestion_deps: IngestionDeps
) -> None:
    _, job_id = repo_and_job
    assert run_ingestion_job(job_id, ingestion_deps).status == "succeeded"
    # At-least-once delivery: the same message arrives again.
    assert run_ingestion_job(job_id, ingestion_deps).status == "skipped"


def test_running_job_with_live_lease_cannot_be_claimed(
    repo_and_job: tuple[uuid.UUID, uuid.UUID], ingestion_deps: IngestionDeps
) -> None:
    _, job_id = repo_and_job
    assert _claim(job_id, ingestion_deps) is not None
    assert _claim(job_id, ingestion_deps) is None


def test_expired_lease_takeover_fences_out_stale_worker(
    repo_and_job: tuple[uuid.UUID, uuid.UUID],
    ingestion_deps: IngestionDeps,
    sync_session_factory: sessionmaker[Session],
) -> None:
    _, job_id = repo_and_job
    stale = _claim(job_id, ingestion_deps)
    assert stale is not None

    # Worker A stalls; its heartbeat goes stale beyond the lease.
    with sync_session_factory() as s:
        s.execute(
            update(IngestionJob)
            .where(IngestionJob.id == job_id)
            .values(heartbeat_at=datetime.now(UTC) - timedelta(hours=1))
        )
        s.commit()

    fresh = _claim(job_id, ingestion_deps)
    assert fresh is not None and fresh.attempt == stale.attempt + 1

    # Worker A wakes up and tries to write: rejected by the fencing token.
    with sync_session_factory() as s, pytest.raises(LeaseLost):
        _fenced_update(s, stale, files_processed=999)
    with sync_session_factory() as s:
        _fenced_update(s, fresh, files_processed=1)
        s.commit()
    assert get_job(sync_session_factory, job_id).files_processed == 1


def test_transient_error_requeues_with_backoff(
    repo_and_job: tuple[uuid.UUID, uuid.UUID],
    ingestion_deps: IngestionDeps,
    sync_session_factory: sessionmaker[Session],
    fake_github: FakeGitHub,
) -> None:
    _, job_id = repo_and_job
    fake_github.fail_next.append(GitHubUnavailable("502"))
    outcome = run_ingestion_job(job_id, ingestion_deps)
    assert outcome.status == "retry"
    assert outcome.retry_in_s == 30

    job = get_job(sync_session_factory, job_id)
    assert (job.status, job.error_code, job.attempts) == ("queued", "github_unavailable", 1)
    assert job.run_after is not None and job.run_after > datetime.now(UTC)

    # Not claimable before run_after (backoff is respected)...
    assert run_ingestion_job(job_id, ingestion_deps).status == "skipped"
    # ...and succeeds once it is due.
    with sync_session_factory() as s:
        s.execute(update(IngestionJob).where(IngestionJob.id == job_id).values(run_after=None))
        s.commit()
    assert run_ingestion_job(job_id, ingestion_deps).status == "succeeded"
    job = get_job(sync_session_factory, job_id)
    assert (job.attempts, job.error_code) == (2, None)


def test_retries_are_bounded(
    repo_and_job: tuple[uuid.UUID, uuid.UUID],
    ingestion_deps: IngestionDeps,
    sync_session_factory: sessionmaker[Session],
    fake_github: FakeGitHub,
) -> None:
    _, job_id = repo_and_job
    max_attempts = ingestion_deps.settings.job_max_attempts
    for _ in range(max_attempts):
        fake_github.fail_next.append(GitHubUnavailable("502"))
        run_ingestion_job(job_id, ingestion_deps)
        with sync_session_factory() as s:
            s.execute(update(IngestionJob).where(IngestionJob.id == job_id).values(run_after=None))
            s.commit()
    job = get_job(sync_session_factory, job_id)
    assert (job.status, job.attempts) == ("failed", max_attempts)


def test_permanent_error_fails_job_and_version_keeps_previous_index(
    repo_and_job: tuple[uuid.UUID, uuid.UUID],
    ingestion_deps: IngestionDeps,
    sync_session_factory: sessionmaker[Session],
    fake_github: FakeGitHub,
) -> None:
    repo_id, job_id = repo_and_job
    run_ingestion_job(job_id, ingestion_deps)
    with sync_session_factory() as s:
        repo = s.get(Repository, repo_id)
        assert repo is not None
        good_version = repo.active_version_id

    fake_github.push("octo/demo", SHA2, b"corrupt tarball bytes")
    job2 = new_job(sync_session_factory, repo_id)
    outcome = run_ingestion_job(job2, ingestion_deps)
    assert outcome.status == "failed"
    assert outcome.error_code == ArchiveInvalid.code

    job = get_job(sync_session_factory, job2)
    assert job.status == JobStatus.FAILED and job.finished_at is not None
    with sync_session_factory() as s:
        bad = s.scalar(select(RepositoryVersion).where(RepositoryVersion.commit_sha == SHA2))
        assert bad is not None and bad.status == "failed"
        repo = s.get(Repository, repo_id)
        assert repo is not None and repo.active_version_id == good_version  # still serving v1


def test_one_active_job_per_repository_enforced_by_db(
    repo_and_job: tuple[uuid.UUID, uuid.UUID], sync_session_factory: sessionmaker[Session]
) -> None:
    from sqlalchemy.exc import IntegrityError

    repo_id, _ = repo_and_job
    with pytest.raises(IntegrityError):
        new_job(sync_session_factory, repo_id)  # first job is still queued


def test_sweeper_finds_stuck_jobs(
    repo_and_job: tuple[uuid.UUID, uuid.UUID],
    ingestion_deps: IngestionDeps,
    sync_session_factory: sessionmaker[Session],
) -> None:
    _, job_id = repo_and_job
    settings = ingestion_deps.settings
    with sync_session_factory() as s:
        assert find_jobs_to_requeue(s, settings, datetime.now(UTC)) == []
        later = datetime.now(UTC) + timedelta(seconds=settings.job_requeue_after_s + 5)
        assert find_jobs_to_requeue(s, settings, later) == [job_id]
