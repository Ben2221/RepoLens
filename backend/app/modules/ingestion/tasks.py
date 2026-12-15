"""Celery task entry points. Thin wrappers: all logic lives in pipeline.py."""

from __future__ import annotations

import uuid
from functools import lru_cache

from sqlalchemy.orm import Session, sessionmaker

from app.core.config import get_settings
from app.core.logging import get_logger
from app.infra.db import create_sync_engine
from app.modules.github.app_client import create_github_app
from app.modules.ingestion.access import check_private_access
from app.modules.ingestion.filters import FileFilter
from app.modules.ingestion.gc import collect_garbage
from app.modules.ingestion.github import GitHubClient
from app.modules.ingestion.pipeline import (
    IngestionDeps,
    find_jobs_to_requeue,
    purge_expired_refresh_tokens,
    run_ingestion_job,
)
from app.shared.clock import utcnow
from app.worker import celery_app

log = get_logger(__name__)

INGEST_TASK = "ingestion.run"


@lru_cache(maxsize=1)
def worker_deps() -> IngestionDeps:
    """Created lazily *inside the worker process*.

    Celery's prefork pool forks children after importing this module. A DB
    engine created before the fork would share sockets between processes and
    corrupt connections, so engines are only built on first use in the child.
    """
    settings = get_settings()
    engine = create_sync_engine(settings)
    token = settings.github_token.get_secret_value() if settings.github_token else None
    return IngestionDeps(
        settings=settings,
        session_factory=sessionmaker(engine, expire_on_commit=False, class_=Session),
        github_factory=lambda: GitHubClient(
            api_url=settings.github_api_url, token=token, timeout_s=settings.github_timeout_s
        ),
        file_filter=FileFilter(),
        github_app=create_github_app(settings),
    )


@celery_app.task(name=INGEST_TASK)
def ingest_repository(job_id: str) -> str:
    outcome = run_ingestion_job(uuid.UUID(job_id), worker_deps())
    if outcome.status == "retry" and outcome.retry_in_s is not None:
        # Postgres already holds run_after; this message just wakes a worker
        # up at the right time. If it is lost, the sweeper re-enqueues.
        ingest_repository.apply_async(args=[job_id], countdown=outcome.retry_in_s)
    return outcome.status


@celery_app.task(name="maintenance.requeue_stale_jobs")
def requeue_stale_jobs() -> int:
    deps = worker_deps()
    with deps.session_factory() as session:
        job_ids = find_jobs_to_requeue(session, deps.settings, utcnow())
    for job_id in job_ids:
        ingest_repository.delay(str(job_id))
    if job_ids:
        log.info("stale_jobs_requeued", count=len(job_ids))
    return len(job_ids)


@celery_app.task(name="maintenance.collect_garbage")
def collect_old_versions() -> int:
    deps = worker_deps()
    return collect_garbage(deps.session_factory, deps.settings, utcnow()).versions


@celery_app.task(name="maintenance.check_private_access")
def check_access() -> int:
    deps = worker_deps()
    return check_private_access(deps.session_factory, deps.github_app, utcnow())


@celery_app.task(name="maintenance.purge_expired_refresh_tokens")
def purge_refresh_tokens() -> int:
    deps = worker_deps()
    with deps.session_factory() as session:
        return purge_expired_refresh_tokens(session, utcnow())
