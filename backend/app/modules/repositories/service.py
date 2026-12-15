"""Repository use cases (API side).

Authorization rule: every lookup is scoped by ``owner_id``. Another user's
repository is indistinguishable from a non-existent one (404), so ids cannot
be probed. This check lives here -- in one place -- rather than in each route.
"""

from __future__ import annotations

import uuid

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.core.config import Settings
from app.core.errors import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ServiceUnavailableError,
    UnprocessableError,
)
from app.core.logging import get_logger
from app.modules.auth.models import User
from app.modules.github.app_client import GitHubApp
from app.modules.github.models import GitHubAccount
from app.modules.ingestion.errors import (
    IngestionError,
    InvalidRepositoryUrl,
    PrivateRepositoryUnsupported,
    RepositoryNotFound,
    RepositoryTooLarge,
)
from app.modules.ingestion.github import (
    GitHubClient,
    GitHubRepository,
    RepoRef,
    parse_github_url,
)
from app.modules.jobs.models import ACTIVE_JOB_STATUSES, IngestionJob, JobKind
from app.modules.jobs.queue import JobQueue
from app.modules.jobs.schemas import JobOut
from app.modules.repositories.models import File, Repository, RepositoryVersion, VersionFile
from app.modules.repositories.schemas import (
    FileOut,
    LanguagesOut,
    RepositoryOut,
    TreeEntry,
    TreeOut,
    VersionOut,
)
from app.shared.pagination import Page

log = get_logger(__name__)

ACTIVE_JOB_INDEX = "uq_ingestion_jobs_one_active_per_repository"


def ensure_access(repo: Repository) -> None:
    """Every read of a repository's content passes here (through ``resolve_version``)."""
    if repo.access_lost_at is not None:
        raise ForbiddenError(
            "Your GitHub account has no access to this private repository any more",
            code="repository_access_lost",
        )


class RepositoryService:
    def __init__(
        self,
        session: AsyncSession,
        settings: Settings,
        github: GitHubClient,
        queue: JobQueue,
        github_app: GitHubApp | None = None,
    ) -> None:
        self._session = session
        self._settings = settings
        self._github = github
        self._queue = queue
        self._github_app = github_app

    # --- Connect -------------------------------------------------------------------

    async def connect(self, user: User, url: str) -> tuple[Repository, IngestionJob]:
        try:
            ref = parse_github_url(url)
        except InvalidRepositoryUrl as exc:
            raise UnprocessableError(exc.detail, code=exc.code) from exc

        count = await self._session.scalar(
            select(func.count()).select_from(Repository).where(Repository.owner_id == user.id)
        )
        if (count or 0) >= self._settings.max_repositories_per_user:
            raise ForbiddenError(
                f"Repository limit reached ({self._settings.max_repositories_per_user})",
                code="repository_quota_exceeded",
            )

        meta = await self._fetch_metadata(user, ref)

        repo = Repository(
            owner_id=user.id,
            provider="github",
            external_id=meta.id,
            full_name=meta.full_name,
            default_branch=meta.default_branch,
            description=meta.description,
            size_kb=meta.size_kb,
            private=meta.private,
        )
        self._session.add(repo)
        try:
            await self._session.flush()
        except IntegrityError as exc:
            await self._session.rollback()
            raise ConflictError(
                f"{meta.full_name} is already connected", code="repository_already_connected"
            ) from exc

        job = IngestionJob(repository_id=repo.id, requested_by_id=user.id, kind=JobKind.FULL)
        self._session.add(job)
        await self._session.commit()  # repository + job: one transaction

        await self._queue.enqueue_ingestion(job.id)  # after commit (see jobs/queue.py)
        log.info("repository_connected", repository_id=str(repo.id), full_name=repo.full_name)
        return repo, job

    async def _fetch_metadata(self, user: User, ref: RepoRef) -> GitHubRepository:
        account = None
        if self._github_app is not None:
            account = await self._session.get(GitHubAccount, user.id)
        try:
            meta = await run_in_threadpool(
                self._find_on_github, ref, account.github_user_id if account else None
            )
        except RepositoryNotFound as exc:
            raise NotFoundError(exc.detail, code=exc.code) from exc
        except PrivateRepositoryUnsupported as exc:
            raise UnprocessableError(exc.detail, code=exc.code) from exc
        except IngestionError as exc:
            headers = {"Retry-After": str(exc.retry_after_s)} if exc.retry_after_s else None
            raise ServiceUnavailableError(
                "GitHub is unavailable, try again later", code=exc.code, headers=headers
            ) from exc
        if meta.size_kb > self._settings.max_repo_size_kb:
            err2 = RepositoryTooLarge("Repository exceeds the configured size limit")
            raise UnprocessableError(err2.detail, code=err2.code)
        return meta

    def _find_on_github(self, ref: RepoRef, github_user_id: int | None) -> GitHubRepository:
        not_found = RepositoryNotFound(f"Repository {ref.full_name} not found or not accessible")
        try:
            meta: GitHubRepository | None = self._github.get_repository(ref)
        except RepositoryNotFound:
            meta = None
        if meta is not None and not meta.private:
            return meta
        if self._github_app is None:
            if meta is None:
                raise not_found
            raise PrivateRepositoryUnsupported("Only public repositories are supported")
        # A private repository, or none. Unless the user has access, the answer is the same
        # for both; that the server's own token may see it (meta) must not show either.
        client = (
            self._github_app.open_repository(ref, github_user_id=github_user_id)
            if github_user_id is not None
            else None
        )
        if client is None:
            raise not_found
        with client:
            return client.get_repository(ref)

    # --- Read ----------------------------------------------------------------------------

    async def get_owned(self, user: User, repository_id: uuid.UUID) -> Repository:
        repo = await self._session.scalar(
            select(Repository).where(Repository.id == repository_id, Repository.owner_id == user.id)
        )
        if repo is None:
            raise NotFoundError("Repository not found")
        return repo

    async def to_out(self, repo: Repository) -> RepositoryOut:
        out = RepositoryOut.model_validate(repo)
        if repo.active_version_id is not None:
            version = await self._session.get(RepositoryVersion, repo.active_version_id)
            out.active_version = VersionOut.model_validate(version) if version else None
        latest = await self._session.scalar(
            select(IngestionJob)
            .where(IngestionJob.repository_id == repo.id)
            .order_by(IngestionJob.id.desc())
            .limit(1)
        )
        out.latest_job = JobOut.model_validate(latest) if latest else None
        return out

    async def list_for_user(
        self, user: User, *, cursor: uuid.UUID | None, limit: int
    ) -> Page[RepositoryOut]:
        stmt = select(Repository).where(Repository.owner_id == user.id)
        if cursor is not None:
            stmt = stmt.where(Repository.id < cursor)
        # limit + 1: fetch one extra row to know whether another page exists
        # without a separate COUNT query.
        rows = list(
            await self._session.scalars(stmt.order_by(Repository.id.desc()).limit(limit + 1))
        )
        has_more = len(rows) > limit
        rows = rows[:limit]
        items = [await self.to_out(r) for r in rows]
        return Page(items=items, next_cursor=str(rows[-1].id) if has_more else None)

    async def delete(self, user: User, repository_id: uuid.UUID) -> None:
        repo = await self.get_owned(user, repository_id)
        # Lock order: a worker locks its job row first and then touches rows below the
        # repository. Doing the same here avoids a deadlock with a running job, which
        # then finds its job gone and stops.
        await self._session.execute(
            select(IngestionJob.id)
            .where(
                IngestionJob.repository_id == repo.id,
                IngestionJob.status.in_(ACTIVE_JOB_STATUSES),
            )
            .with_for_update()
        )
        # ON DELETE CASCADE removes versions, files, jobs. For very large
        # repositories this should become a background job (Phase 11).
        await self._session.delete(repo)
        await self._session.commit()
        log.info("repository_deleted", repository_id=str(repository_id))

    # --- Sync -------------------------------------------------------------------

    async def request_sync(self, user: User, repository_id: uuid.UUID) -> IngestionJob:
        repo = await self.get_owned(user, repository_id)
        job = IngestionJob(repository_id=repo.id, requested_by_id=user.id, kind=JobKind.SYNC)
        self._session.add(job)
        try:
            await self._session.commit()
        except IntegrityError as exc:
            await self._session.rollback()
            # The partial unique index guarantees one active job per repository,
            # even if two sync requests race.
            if ACTIVE_JOB_INDEX in str(exc.orig):
                raise ConflictError(
                    "An indexing job is already queued or running", code="job_already_active"
                ) from exc
            # The only other constraint a race can hit: the repository was deleted.
            raise NotFoundError("Repository not found") from exc
        await self._queue.enqueue_ingestion(job.id)
        return job

    # --- Jobs -----------------------------------------------------------------------

    async def list_jobs(
        self, user: User, repository_id: uuid.UUID, *, cursor: uuid.UUID | None, limit: int
    ) -> Page[JobOut]:
        await self.get_owned(user, repository_id)
        stmt = select(IngestionJob).where(IngestionJob.repository_id == repository_id)
        if cursor is not None:
            stmt = stmt.where(IngestionJob.id < cursor)
        rows = list(
            await self._session.scalars(stmt.order_by(IngestionJob.id.desc()).limit(limit + 1))
        )
        has_more = len(rows) > limit
        rows = rows[:limit]
        return Page(
            items=[JobOut.model_validate(j) for j in rows],
            next_cursor=str(rows[-1].id) if has_more else None,
        )

    async def get_job(self, user: User, job_id: uuid.UUID) -> IngestionJob:
        job = await self._session.scalar(
            select(IngestionJob)
            .join(Repository, Repository.id == IngestionJob.repository_id)
            .where(IngestionJob.id == job_id, Repository.owner_id == user.id)
        )
        if job is None:
            raise NotFoundError("Job not found")
        return job

    # --- Content ---------------------------------------------------------------------

    async def resolve_version(
        self, repo: Repository, version_id: uuid.UUID | None
    ) -> RepositoryVersion:
        ensure_access(repo)
        target = version_id or repo.active_version_id
        if target is None:
            raise ConflictError("Repository has not been indexed yet", code="repository_not_ready")
        version = await self._session.scalar(
            select(RepositoryVersion).where(
                RepositoryVersion.id == target, RepositoryVersion.repository_id == repo.id
            )
        )
        if version is None:
            raise NotFoundError("Version not found", code="version_not_found")
        return version

    async def tree(
        self, user: User, repository_id: uuid.UUID, version_id: uuid.UUID | None
    ) -> TreeOut:
        repo = await self.get_owned(user, repository_id)
        version = await self.resolve_version(repo, version_id)
        rows = await self._session.execute(
            select(File.path, File.language, File.size_bytes, File.line_count, File.skip_reason)
            .join(VersionFile, VersionFile.file_id == File.id)
            .where(VersionFile.version_id == version.id)
            .order_by(File.path)
        )
        return TreeOut(
            version_id=version.id,
            commit_sha=version.commit_sha,
            entries=[TreeEntry.model_validate(r, from_attributes=True) for r in rows],
        )

    async def file(
        self, user: User, repository_id: uuid.UUID, path: str, version_id: uuid.UUID | None
    ) -> FileOut:
        repo = await self.get_owned(user, repository_id)
        version = await self.resolve_version(repo, version_id)
        # `path` is only ever a lookup key compared for equality in SQL; it
        # never touches the filesystem, so "../" has no meaning here.
        row = await self._session.scalar(
            select(File)
            .join(VersionFile, VersionFile.file_id == File.id)
            .where(VersionFile.version_id == version.id, File.path == path)
        )
        if row is None:
            raise NotFoundError("File not found in this version", code="file_not_found")
        return FileOut(
            path=row.path,
            language=row.language,
            size_bytes=row.size_bytes,
            line_count=row.line_count,
            blob_sha=row.blob_sha,
            skip_reason=row.skip_reason,
            parse_status=row.parse_status,
            content=row.content,
            commit_sha=version.commit_sha,
        )

    async def languages(
        self, user: User, repository_id: uuid.UUID, version_id: uuid.UUID | None
    ) -> LanguagesOut:
        repo = await self.get_owned(user, repository_id)
        version = await self.resolve_version(repo, version_id)
        return LanguagesOut.from_stats(version.id, version.stats)
