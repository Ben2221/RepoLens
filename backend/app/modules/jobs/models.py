"""Ingestion job state machine.

Postgres -- not Celery's result backend -- is the source of truth for job
state. Celery only *delivers* "please run job X"; delivery can be duplicated
(at-least-once) or lost, so correctness must not depend on it.

State machine::

    queued --claim--> running --success--> succeeded
       ^                 |  \\--permanent error--> failed
       |                 |
       +--transient err--+   (attempts < max; re-enqueued with backoff)

    running with an expired lease (worker died) --claim--> running (new attempt)

Guarantees:
* At most one *active* (queued/running) job per repository: partial unique index.
* A job is executed by one worker at a time: claiming is an atomic
  compare-and-set UPDATE that only succeeds from ``queued`` or from
  ``running`` with an expired lease (``heartbeat_at`` too old).
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.db import Base
from app.shared.ids import uuid7


class JobStatus(enum.StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


ACTIVE_JOB_STATUSES = (JobStatus.QUEUED, JobStatus.RUNNING)


class JobKind(enum.StrEnum):
    FULL = "full"
    SYNC = "sync"


class JobStage(enum.StrEnum):
    QUEUED = "queued"
    RESOLVING = "resolving"
    DOWNLOADING = "downloading"
    PROCESSING = "processing"
    PARSING = "parsing"
    CHUNKING = "chunking"
    EMBEDDING = "embedding"
    LINKING = "linking"
    FINALIZING = "finalizing"
    DONE = "done"


def _in(column: str, enum_cls: type[enum.StrEnum]) -> str:
    return f"{column} IN ({', '.join(repr(m.value) for m in enum_cls)})"


class IngestionJob(Base):
    __tablename__ = "ingestion_jobs"
    __table_args__ = (
        CheckConstraint(_in("status", JobStatus), name="status_valid"),
        CheckConstraint(_in("kind", JobKind), name="kind_valid"),
        CheckConstraint(_in("stage", JobStage), name="stage_valid"),
        Index(
            "uq_ingestion_jobs_one_active_per_repository",
            "repository_id",
            unique=True,
            postgresql_where=text("status IN ('queued', 'running')"),
        ),
        Index("ix_ingestion_jobs_repository_id_id", "repository_id", "id"),
    )
    __mapper_args__ = {"eager_defaults": True}  # noqa: RUF012

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid7)
    repository_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("repositories.id", ondelete="CASCADE"), nullable=False
    )
    version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("repository_versions.id", ondelete="SET NULL")
    )
    requested_by_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    kind: Mapped[str] = mapped_column(String(16), nullable=False, default=JobKind.FULL.value)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default=JobStatus.QUEUED.value)
    stage: Mapped[str] = mapped_column(String(16), nullable=False, default=JobStage.QUEUED.value)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    files_processed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    bytes_downloaded: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    error_code: Mapped[str | None] = mapped_column(String(64))
    error_detail: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Earliest time a queued job may be claimed (retry backoff). NULL = now.
    run_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # What the job changed compared with the version that was active before it
    # (schemas.JobChanges). NULL: not finished, or the first indexing.
    changes: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
