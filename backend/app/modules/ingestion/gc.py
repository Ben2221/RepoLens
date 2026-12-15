"""Garbage collection of old repository versions (runs in Celery, hourly).

Every indexed commit is a version. Unchanged files are shared between versions,
but each version still owns its links and the files only it contains, with their
symbols, chunks and vectors.

A version is **kept** while any of these is true:

* it is the repository's active version;
* a conversation is pinned to it (its citations point into it);
* it is one of the newest ``keep_versions`` indexed versions;
* it is younger than ``version_grace_s`` (open browser tabs; a failed attempt
  whose parsed files and paid-for vectors the next attempt will reuse).

Concurrency: one lock, the repository row
-----------------------------------------
Every transaction here first takes ``FOR UPDATE`` on the repository row. Creating
a job or a conversation takes ``FOR KEY SHARE`` on the same row (the foreign key
does it, ``ConversationService.create`` also explicitly), and the two conflict.
So under the lock the answers to "is a job active?" and "is a conversation pinned
to this version?" cannot change. ``SKIP LOCKED``: a busy repository is simply left
for the next run.

Order of deletion
-----------------
Deleting tens of thousands of files with their vectors in one transaction would
block the repository for too long, so it happens in batches, and a run can stop
between any two of them:

1. Mark the version ``failed``. If its commit becomes HEAD again (a revert), the
   pipeline indexes it again instead of trusting a half-deleted version.
2. Delete, batch by batch, the files that only such versions contain.
3. Delete the version row last: as long as it exists, the next run finds it and
   continues.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import ColumnElement, and_, delete, exists, func, or_, select, update
from sqlalchemy.orm import Session, aliased, sessionmaker

from app.core.config import Settings
from app.core.logging import get_logger
from app.modules.conversations.models import Conversation
from app.modules.jobs.models import ACTIVE_JOB_STATUSES, IngestionJob
from app.modules.repositories.models import (
    File,
    Repository,
    RepositoryVersion,
    VersionFile,
    VersionStatus,
)

log = get_logger(__name__)

FILE_BATCH = 200
MAX_REPOSITORIES_PER_RUN = 100


@dataclass
class GcReport:
    versions: int = 0
    files: int = 0
    skipped: int = 0  # repositories that were busy


def collect_garbage(
    session_factory: sessionmaker[Session],
    settings: Settings,
    now: datetime,
    *,
    file_batch: int = FILE_BATCH,
) -> GcReport:
    report = GcReport()
    with session_factory() as session:
        repository_ids = session.scalars(
            select(RepositoryVersion.repository_id)
            .where(_expired(settings, now))
            .distinct()
            .limit(MAX_REPOSITORIES_PER_RUN)
        ).all()
    for repository_id in repository_ids:
        step = _retire
        while step is not None:
            with session_factory() as session, session.begin():
                if not _lock_idle(session, repository_id):
                    report.skipped += 1
                    break
                step = step(session, repository_id, _expired(settings, now), file_batch, report)
    if report.versions or report.files:
        log.info("garbage_collected", versions=report.versions, files=report.files)
    return report


def _expired(settings: Settings, now: datetime) -> ColumnElement[bool]:
    """Versions nothing needs any more. Evaluated again in every transaction."""
    newer = aliased(RepositoryVersion)
    newer_ready = (
        select(func.count())
        .select_from(newer)
        .where(
            newer.repository_id == RepositoryVersion.repository_id,
            newer.status == VersionStatus.READY,
            newer.indexed_at > RepositoryVersion.indexed_at,
        )
        .correlate(RepositoryVersion)
        .scalar_subquery()
    )
    age = func.coalesce(RepositoryVersion.indexed_at, RepositoryVersion.created_at)
    return and_(
        age < now - timedelta(seconds=settings.version_grace_s),
        or_(
            RepositoryVersion.status != VersionStatus.READY,
            newer_ready >= settings.keep_versions,
        ),
        ~exists().where(Repository.active_version_id == RepositoryVersion.id),
        ~exists().where(Conversation.version_id == RepositoryVersion.id),
    )


def _lock_idle(session: Session, repository_id: uuid.UUID) -> bool:
    locked = session.scalar(
        select(Repository.id)
        .where(Repository.id == repository_id)
        .with_for_update(skip_locked=True)
    )
    if locked is None:
        return False
    # A new statement, so it sees every job committed before the lock was granted.
    active_job = session.scalar(
        select(IngestionJob.id)
        .where(
            IngestionJob.repository_id == repository_id,
            IngestionJob.status.in_(ACTIVE_JOB_STATUSES),
        )
        .limit(1)
    )
    return active_job is None


def _retire(
    session: Session,
    repository_id: uuid.UUID,
    expired: ColumnElement[bool],
    _file_batch: int,
    _report: GcReport,
) -> Any:
    session.execute(
        update(RepositoryVersion)
        .where(RepositoryVersion.repository_id == repository_id, expired)
        .values(status=VersionStatus.FAILED)
        .execution_options(synchronize_session=False)
    )
    return _delete_batch


def _delete_batch(
    session: Session,
    repository_id: uuid.UUID,
    expired: ColumnElement[bool],
    file_batch: int,
    report: GcReport,
) -> Any:
    """One batch of files; when none are left, the versions. Returns the next step."""
    dead = session.scalars(
        select(RepositoryVersion.id).where(
            RepositoryVersion.repository_id == repository_id,
            # Not READY: a job may have indexed the commit again since _retire.
            RepositoryVersion.status != VersionStatus.READY,
            expired,
        )
    ).all()
    if not dead:
        return None
    in_dead = exists().where(VersionFile.file_id == File.id, VersionFile.version_id.in_(dead))
    in_live = exists().where(VersionFile.file_id == File.id, VersionFile.version_id.not_in(dead))
    file_ids = session.scalars(
        select(File.id)
        .where(File.repository_id == repository_id, in_dead, ~in_live)
        .limit(file_batch)
    ).all()
    if file_ids:
        # Cascades to links, symbols, references, chunks and vectors.
        session.execute(
            delete(File).where(File.id.in_(file_ids)).execution_options(synchronize_session=False)
        )
        report.files += len(file_ids)
        return _delete_batch
    session.execute(
        delete(RepositoryVersion)
        .where(RepositoryVersion.id.in_(dead))
        .execution_options(synchronize_session=False)
    )
    report.versions += len(dead)
    return None
