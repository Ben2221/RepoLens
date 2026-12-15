"""Celery application (background workers + beat scheduler).

Run with:
    celery -A app.worker worker --loglevel=INFO --concurrency=2
    celery -A app.worker beat   --loglevel=INFO

Reliability settings (why each matters):
* ``task_acks_late`` + ``task_reject_on_worker_lost``: a message is acknowledged
  only after the task finishes, so a worker crash re-delivers it instead of
  silently losing it. This makes delivery *at-least-once* -- which is why job
  execution itself is idempotent and lease-protected (see ingestion.pipeline).
* ``worker_prefetch_multiplier=1``: ingestion tasks are long; prefetching
  would park queued jobs behind a busy worker while others sit idle.
* ``task_ignore_result``: job state lives in Postgres, not the result backend.
* time limits: a hung task (e.g. stuck network read) is killed eventually.
"""

from __future__ import annotations

from celery import Celery

from app.core.config import Settings, get_settings
from app.core.logging import configure_logging


def create_celery(settings: Settings) -> Celery:
    app = Celery("repolens", broker=settings.redis_url, include=["app.modules.ingestion.tasks"])
    app.conf.update(
        task_acks_late=True,
        task_reject_on_worker_lost=True,
        worker_prefetch_multiplier=1,
        task_ignore_result=True,
        task_time_limit=settings.celery_task_time_limit_s,
        task_soft_time_limit=settings.celery_task_time_limit_s - 30,
        task_always_eager=settings.celery_always_eager,
        broker_connection_retry_on_startup=True,
        # Redis transport: if a task is not acked within this window the
        # message is redelivered. Must exceed the longest task runtime.
        broker_transport_options={"visibility_timeout": settings.celery_task_time_limit_s + 600},
        timezone="UTC",
        beat_schedule={
            "requeue-stale-jobs": {"task": "maintenance.requeue_stale_jobs", "schedule": 60.0},
            "collect-garbage": {"task": "maintenance.collect_garbage", "schedule": 3600.0},
            "check-private-access": {
                "task": "maintenance.check_private_access",
                "schedule": 6 * 3600.0,
            },
            "purge-expired-refresh-tokens": {
                "task": "maintenance.purge_expired_refresh_tokens",
                "schedule": 6 * 3600.0,
            },
        },
    )
    return app


_settings = get_settings()
configure_logging(_settings.log_level, _settings.log_json)
celery_app = create_celery(_settings)
