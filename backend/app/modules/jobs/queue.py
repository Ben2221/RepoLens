"""Publishing jobs from the API.

The "dual write" problem: the API must (1) commit the job row and (2) publish
a message to Redis. These are two systems; no transaction spans both.

* Publish *before* commit -> a worker may pick up a job that does not exist yet
  (or is rolled back).
* Publish *after* commit (what we do) -> if the process dies in between, the
  job is committed but never announced.

The textbook fix is a transactional outbox. Here the jobs table *is* the
outbox: a periodic sweeper re-publishes queued jobs that have waited too long
(``maintenance.requeue_stale_jobs``). Because claiming is idempotent, an
occasional duplicate message is harmless. Publishing failures are therefore
logged, not raised -- the job is durable and will run.
"""

from __future__ import annotations

import uuid
from typing import Protocol

from fastapi import Request
from starlette.concurrency import run_in_threadpool

from app.core.logging import get_logger

log = get_logger(__name__)


class JobQueue(Protocol):
    async def enqueue_ingestion(self, job_id: uuid.UUID) -> None: ...


class CeleryJobQueue:
    def __init__(self) -> None:
        # Imported lazily so the API process only loads Celery when used.
        from app.modules.ingestion.tasks import INGEST_TASK
        from app.worker import celery_app

        self._celery = celery_app
        self._task_name = INGEST_TASK

    async def enqueue_ingestion(self, job_id: uuid.UUID) -> None:
        try:
            # send_task does blocking network I/O to Redis: keep it off the event loop.
            await run_in_threadpool(self._celery.send_task, self._task_name, args=[str(job_id)])
        except Exception as exc:
            log.error("job_publish_failed", job_id=str(job_id), error=type(exc).__name__)


def get_job_queue(request: Request) -> JobQueue:
    queue: JobQueue = request.app.state.job_queue
    return queue
