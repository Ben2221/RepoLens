"""Ingestion pipeline (runs in Celery workers, synchronous SQLAlchemy).

Flow for one job::

    claim -> refresh GitHub metadata -> resolve HEAD sha -> upsert version
          -> (already indexed? finish) -> download tarball (temp file, capped)
          -> stream archive -> filter/classify -> persist files in batches
          -> parse changed files (tree-sitter; symbols + references, batched)
    -> chunk changed files -> embed chunks without a vector (deduped by hash)
    -> link references to definitions (edges of the whole version)
    -> finalize (version ready + repository.active_version_id) in ONE transaction

Correctness properties
----------------------
* **Exactly-one executor (lease + fencing).** ``claim`` is a compare-and-set
  UPDATE: it only succeeds from ``queued`` or from ``running`` whose
  heartbeat is older than the lease. It increments ``attempts``; that number
  is our *fencing token*. Every later write includes ``WHERE attempts = :mine``,
  so a worker that stalled (GC pause, network partition) and lost its lease
  cannot overwrite the newer attempt's results -- its writes match 0 rows and
  it aborts.
* **Idempotency.** Versions, files and version_files are inserted with
  ``ON CONFLICT DO NOTHING``, so a retried attempt converges to the same rows.
* **Atomic publish.** Readers only ever see ``repository.active_version_id``,
  which flips in the same transaction that marks the version ready. A
  half-ingested version is never visible.
* **Short transactions.** Files are committed per batch; we never hold one
  transaction open for the whole download.
"""

from __future__ import annotations

import tempfile
import time
import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Engine, func, literal, select, text, tuple_, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.logging import get_logger
from app.modules.chunking.chunker import ChunkLimits
from app.modules.chunking.stage import chunk_pending, store_chunks, version_chunk_stats
from app.modules.chunking.stage import select_pending as select_unchunked
from app.modules.embeddings.providers import EmbeddingProvider, create_provider
from app.modules.embeddings.registry import ensure_model
from app.modules.embeddings.stage import (
    existing_vectors,
    request_groups,
    select_unembedded,
    store_embeddings,
    version_embedding_stats,
)
from app.modules.github.app_client import GitHubApp
from app.modules.graph.stage import graph_stats, is_linked, resolve_version, store_edges
from app.modules.ingestion.access import open_private, set_access
from app.modules.ingestion.archive import ArchiveLimits, ArchiveStats, iter_archive
from app.modules.ingestion.errors import (
    IngestionError,
    PrivateRepositoryUnsupported,
    RepositoryAccessLost,
    RepositoryNotFound,
    RepositoryTooLarge,
)
from app.modules.ingestion.filters import FileFilter
from app.modules.ingestion.github import GitHubClient, parse_github_url
from app.modules.ingestion.languages import detect_language
from app.modules.jobs.models import IngestionJob, JobStage, JobStatus
from app.modules.parsing.registry import AdapterRegistry, get_registry
from app.modules.parsing.stage import (
    FileParse,
    ParseLimits,
    parse_file,
    select_pending,
    store_results,
    version_parse_stats,
)
from app.modules.repositories.models import (
    File,
    Repository,
    RepositoryVersion,
    SkipReason,
    VersionFile,
    VersionStatus,
)
from app.shared.clock import Clock, utcnow
from app.shared.ids import uuid7

log = get_logger(__name__)

BATCH_SIZE = 500
HEARTBEAT_EVERY_S = 10.0


class LeaseLost(Exception):  # noqa: N818 - control-flow signal, not an error condition
    """Another worker took over this job; stop without writing anything."""


@dataclass(frozen=True)
class IngestionDeps:
    settings: Settings
    session_factory: sessionmaker[Session]
    github_factory: Callable[[], GitHubClient]
    file_filter: FileFilter = field(default_factory=FileFilter)
    parsers: AdapterRegistry = field(default_factory=get_registry)
    github_app: GitHubApp | None = None  # None: public repositories only
    # None = build from settings (create_provider). Tests inject a fake.
    embeddings_factory: Callable[[], EmbeddingProvider] | None = None
    clock: Clock = utcnow


@dataclass(frozen=True, slots=True)
class JobOutcome:
    status: str  # "succeeded" | "failed" | "retry" | "skipped"
    retry_in_s: int | None = None
    error_code: str | None = None


@dataclass
class _Claim:
    job_id: uuid.UUID
    attempt: int
    repository_id: uuid.UUID


# --- Entry point --------------------------------------------------------------


def run_ingestion_job(job_id: uuid.UUID, deps: IngestionDeps) -> JobOutcome:
    claim = _claim(job_id, deps)
    if claim is None:
        log.info("ingestion_job_not_claimable", job_id=str(job_id))
        return JobOutcome("skipped")

    bound = log.bind(job_id=str(job_id), attempt=claim.attempt)
    if claim.attempt > deps.settings.job_max_attempts:
        _fail(claim, deps, "max_attempts_exceeded", "Job exceeded its retry budget")
        return JobOutcome("failed", error_code="max_attempts_exceeded")

    started = time.monotonic()
    try:
        _Run(claim, deps).execute()
    except LeaseLost:
        bound.warning("ingestion_lease_lost")
        return JobOutcome("skipped")
    except IngestionError as exc:
        if exc.transient and claim.attempt < deps.settings.job_max_attempts:
            delay = exc.retry_after_s or _backoff_s(claim.attempt)
            _requeue(claim, deps, exc, delay)
            bound.warning("ingestion_retry_scheduled", code=exc.code, retry_in_s=delay)
            return JobOutcome("retry", retry_in_s=delay, error_code=exc.code)
        _fail(claim, deps, exc.code, exc.detail)
        bound.warning("ingestion_failed", code=exc.code, detail=exc.detail)
        return JobOutcome("failed", error_code=exc.code)
    except OperationalError as exc:
        # Lost DB connection etc.: transient by nature.
        err = IngestionError(f"Database error: {type(exc.orig).__name__}")
        if claim.attempt < deps.settings.job_max_attempts:
            delay = _backoff_s(claim.attempt)
            _requeue(claim, deps, err, delay, code="database_unavailable")
            return JobOutcome("retry", retry_in_s=delay, error_code="database_unavailable")
        _fail(claim, deps, "database_unavailable", err.detail)
        return JobOutcome("failed", error_code="database_unavailable")
    except Exception:
        # Unknown error = probably a bug. Retrying a bug only burns resources;
        # fail loudly with the stack trace in the logs (not in the API).
        bound.exception("ingestion_crashed")
        _fail(claim, deps, "internal_error", "Unexpected error during ingestion")
        return JobOutcome("failed", error_code="internal_error")

    bound.info("ingestion_succeeded", duration_s=round(time.monotonic() - started, 2))
    return JobOutcome("succeeded")


def _backoff_s(attempt: int) -> int:
    # Exponential backoff: 30s, 60s, 120s ... capped at 15 minutes.
    return int(min(30 * 2 ** (attempt - 1), 900))


# --- Claim / state transitions ----------------------------------------------------


def _claim(job_id: uuid.UUID, deps: IngestionDeps) -> _Claim | None:
    lease = timedelta(seconds=deps.settings.job_lease_s)
    with deps.session_factory() as session:
        now = deps.clock()
        row = session.execute(
            update(IngestionJob)
            .where(
                IngestionJob.id == job_id,
                (
                    (IngestionJob.status == JobStatus.QUEUED)
                    & ((IngestionJob.run_after.is_(None)) | (IngestionJob.run_after <= now))
                )
                | (
                    (IngestionJob.status == JobStatus.RUNNING)
                    & (IngestionJob.heartbeat_at < now - lease)
                ),
            )
            .values(
                status=JobStatus.RUNNING,
                stage=JobStage.RESOLVING,
                attempts=IngestionJob.attempts + 1,
                started_at=func.coalesce(IngestionJob.started_at, now),
                heartbeat_at=now,
                run_after=None,
                error_code=None,
                error_detail=None,
            )
            .returning(IngestionJob.attempts, IngestionJob.repository_id)
        ).one_or_none()
        session.commit()
    if row is None:
        return None
    return _Claim(job_id=job_id, attempt=row.attempts, repository_id=row.repository_id)


def _fenced_update(session: Session, claim: _Claim, **values: Any) -> None:
    result = session.execute(
        update(IngestionJob)
        .where(
            IngestionJob.id == claim.job_id,
            IngestionJob.attempts == claim.attempt,
            IngestionJob.status == JobStatus.RUNNING,
        )
        .values(**values)
    )
    if result.rowcount == 0:  # type: ignore[attr-defined]
        session.rollback()
        raise LeaseLost


def _requeue(
    claim: _Claim, deps: IngestionDeps, exc: IngestionError, delay_s: int, code: str | None = None
) -> None:
    with deps.session_factory() as session:
        try:
            _fenced_update(
                session,
                claim,
                status=JobStatus.QUEUED,
                stage=JobStage.QUEUED,
                run_after=deps.clock() + timedelta(seconds=delay_s),
                error_code=code or exc.code,
                error_detail=exc.detail,
            )
            session.commit()
        except LeaseLost:
            pass


def _fail(claim: _Claim, deps: IngestionDeps, code: str, detail: str) -> None:
    with deps.session_factory() as session:
        try:
            _fenced_update(
                session,
                claim,
                status=JobStatus.FAILED,
                error_code=code,
                error_detail=detail[:2000],
                finished_at=deps.clock(),
            )
            version_id = session.scalar(
                select(IngestionJob.version_id).where(IngestionJob.id == claim.job_id)
            )
            if version_id is not None:
                session.execute(
                    update(RepositoryVersion)
                    .where(
                        RepositoryVersion.id == version_id,
                        RepositoryVersion.status == VersionStatus.PENDING,
                    )
                    .values(status=VersionStatus.FAILED)
                )
            session.commit()
        except LeaseLost:
            pass


# --- The actual work -------------------------------------------------------------


@dataclass
class _Totals:
    file_count: int = 0
    indexed: int = 0
    total_bytes: int = 0
    languages: dict[str, dict[str, int]] = field(default_factory=dict)
    skipped: Counter[str] = field(default_factory=Counter)


class _Run:
    def __init__(self, claim: _Claim, deps: IngestionDeps) -> None:
        self.claim = claim
        self.deps = deps
        self.s = deps.settings
        self._last_beat = time.monotonic()
        # Per-job embedding numbers (not derivable from the DB afterwards).
        self.embed_report: dict[str, Any] = {
            "model": None,
            "model_id": None,
            "new": 0,  # unique texts sent to the provider
            "reused": 0,  # chunks that got an existing vector (dedupe)
            "tokens": 0,  # estimated tokens sent
            "truncated": False,  # stopped by max_embedding_tokens_per_job
        }

    def execute(self) -> None:
        with self.deps.session_factory() as session:
            repo = session.get(Repository, self.claim.repository_id)
            if repo is None:
                raise IngestionError("Repository was deleted")
            ref = parse_github_url(repo.full_name)
            was_private = repo.private
            private_client = (
                open_private(session, self.deps.github_app, repo) if was_private else None
            )

        # Without private access, a formerly private repository may have become public.
        with private_client or self.deps.github_factory() as gh:
            try:
                meta = gh.get_repository(ref)
            except RepositoryNotFound as exc:
                if was_private:
                    raise self._access_lost() from exc
                raise
            if meta.private and private_client is None:
                if was_private:
                    raise self._access_lost()
                raise PrivateRepositoryUnsupported(
                    "Repository is no longer public. Remove it and add it again"
                )
            if meta.size_kb > self.s.max_repo_size_kb:
                raise RepositoryTooLarge("Repository exceeds the configured size limit")
            sha = gh.resolve_commit(ref, meta.default_branch)

            version_id, already_ready = self._upsert_version(meta, sha)
            if already_ready:
                # Same commit as before: nothing to download, but work left by
                # older adapter/chunker versions, a model switch or an earlier
                # embedding budget stop is completed.
                self._index(version_id)
                self._finalize(version_id, totals=None)
                return

            self._stage(JobStage.DOWNLOADING)
            with tempfile.TemporaryFile(prefix="repolens-") as tmp:
                downloaded = gh.download_tarball(
                    ref,
                    sha,
                    dest=tmp,
                    max_bytes=self.s.max_download_bytes,
                    on_progress=self._download_heartbeat,
                )
                self._stage(JobStage.PROCESSING, bytes_downloaded=downloaded)
                totals = self._process_archive(tmp, version_id)

        # Outside the GitHub client block: these stages need no GitHub access.
        self._index(version_id)
        self._finalize(version_id, totals)

    def _index(self, version_id: uuid.UUID) -> None:
        self._parse(version_id)
        self._chunk(version_id)
        self._embed(version_id)
        self._link(version_id)

    # --- steps ---

    def _access_lost(self) -> RepositoryAccessLost:
        with self.deps.session_factory() as session:
            _fenced_update(session, self.claim, heartbeat_at=self.deps.clock())
            set_access(session, self.claim.repository_id, self.deps.clock())
            session.commit()
        return RepositoryAccessLost("The owner has no access to this private repository on GitHub")

    def _upsert_version(self, meta: Any, sha: str) -> tuple[uuid.UUID, bool]:
        with self.deps.session_factory() as session:
            # Fence first, as in every write: the job row is locked before anything
            # below the repository (same order as RepositoryService.delete).
            _fenced_update(session, self.claim, heartbeat_at=self.deps.clock())
            session.execute(
                update(Repository)
                .where(Repository.id == self.claim.repository_id)
                .values(
                    full_name=meta.full_name,
                    default_branch=meta.default_branch,
                    description=meta.description,
                    size_kb=meta.size_kb,
                    private=meta.private,
                    access_lost_at=None,
                )
            )
            session.execute(
                pg_insert(RepositoryVersion)
                .values(
                    id=uuid7(),
                    repository_id=self.claim.repository_id,
                    commit_sha=sha,
                    status=VersionStatus.PENDING,
                    stats={},
                )
                .on_conflict_do_nothing(index_elements=["repository_id", "commit_sha"])
            )
            version = session.execute(
                select(RepositoryVersion.id, RepositoryVersion.status).where(
                    RepositoryVersion.repository_id == self.claim.repository_id,
                    RepositoryVersion.commit_sha == sha,
                )
            ).one()
            if version.status == VersionStatus.FAILED:
                # A previous job failed on this commit; this attempt retries it.
                session.execute(
                    update(RepositoryVersion)
                    .where(RepositoryVersion.id == version.id)
                    .values(status=VersionStatus.PENDING)
                )
            _fenced_update(session, self.claim, version_id=version.id)
            session.commit()
            return version.id, version.status == VersionStatus.READY

    def _process_archive(self, fileobj: Any, version_id: uuid.UUID) -> _Totals:
        limits = ArchiveLimits(
            max_uncompressed_bytes=self.s.max_uncompressed_bytes,
            max_entries=self.s.max_archive_entries,
            max_file_bytes=self.s.max_file_bytes,
            max_path_length=self.s.max_path_length,
        )
        stats = ArchiveStats()
        totals = _Totals()
        batch: list[dict[str, Any]] = []
        ff = self.deps.file_filter

        for entry in iter_archive(fileobj, limits, stats=stats, is_excluded_dir=ff.is_excluded_dir):
            cls = ff.classify(entry.path, entry.data)
            reason = cls.skip_reason
            content = cls.text
            if reason is None and totals.indexed >= self.s.max_indexed_files:
                reason, content = SkipReason.FILE_LIMIT, None

            language = detect_language(entry.path, entry.data[:128] if entry.data else None)
            line_count = _count_lines(content) if content is not None else None

            totals.file_count += 1
            totals.total_bytes += entry.size
            if reason is None:
                totals.indexed += 1
                if language:
                    lang = totals.languages.setdefault(
                        language, {"files": 0, "bytes": 0, "lines": 0}
                    )
                    lang["files"] += 1
                    lang["bytes"] += entry.size
                    lang["lines"] += line_count or 0
            else:
                totals.skipped[reason.value] += 1

            batch.append(
                {
                    "repository_id": self.claim.repository_id,
                    "path": entry.path,
                    "blob_sha": entry.blob_sha,
                    "language": language,
                    "size_bytes": entry.size,
                    "line_count": line_count,
                    "content": content,
                    "skip_reason": reason.value if reason else None,
                }
            )
            if len(batch) >= BATCH_SIZE:
                self._persist(batch, version_id, totals.file_count)
                batch = []

        if batch:
            self._persist(batch, version_id, totals.file_count)
        totals.skipped.update(stats.skipped)
        return totals

    def _persist(self, rows: list[dict[str, Any]], version_id: uuid.UUID, processed: int) -> None:
        with self.deps.session_factory() as session:
            _fenced_update(
                session, self.claim, files_processed=processed, heartbeat_at=self.deps.clock()
            )
            same_files = (
                File.repository_id == self.claim.repository_id,
                tuple_(File.path, File.blob_sha).in_([(r["path"], r["blob_sha"]) for r in rows]),
            )
            known = {
                (f.path, f.blob_sha): f
                for f in session.execute(
                    select(File.id, File.path, File.blob_sha, File.skip_reason).where(*same_files)
                )
            }
            # Most files of a sync are known: do not send their content again.
            new = [r for r in rows if (r["path"], r["blob_sha"]) not in known]
            if new:
                session.execute(
                    pg_insert(File)
                    .values(new)
                    .on_conflict_do_nothing(index_elements=["repository_id", "path", "blob_sha"])
                )
            for row in rows:
                f = known.get((row["path"], row["blob_sha"]))
                # Skipped in an earlier version (file limit, older filter rules), wanted
                # now. Without this the file would stay out until its content changes.
                if f is not None and f.skip_reason is not None and row["skip_reason"] is None:
                    session.execute(
                        update(File)
                        .where(File.id == f.id)
                        .values(
                            content=row["content"],
                            line_count=row["line_count"],
                            language=row["language"],
                            skip_reason=None,
                        )
                    )
            file_ids = session.scalars(select(File.id).where(*same_files)).all()
            session.execute(
                pg_insert(VersionFile)
                .values([{"version_id": version_id, "file_id": fid} for fid in file_ids])
                .on_conflict_do_nothing()
            )
            session.commit()
        self._last_beat = time.monotonic()

    def _parse(self, version_id: uuid.UUID) -> None:
        """Parse every file of the version that is not parsed with the
        current adapter version. Files reused from earlier versions are
        already parsed, so a sync only parses what changed."""
        self._stage(JobStage.PARSING)
        registry = self.deps.parsers
        limits = ParseLimits(
            timeout_s=self.s.parse_timeout_s,
            max_symbols=self.s.max_symbols_per_file,
            max_references=self.s.max_references_per_file,
        )
        versions = registry.versions()
        after_id = 0
        while True:
            with self.deps.session_factory() as session:
                pending = select_pending(
                    session,
                    version_id,
                    versions,
                    after_id=after_id,
                    limit=self.s.parse_batch_files,
                )
            if not pending:
                return
            # CPU-bound work with no transaction open.
            parses: list[FileParse] = []
            for f in pending:
                parses.append(parse_file(registry, f, limits))
                self._parse_heartbeat()
            with self.deps.session_factory() as session:
                # Fence first: takes the job row lock, so a worker that lost
                # its lease cannot write symbols for this batch.
                _fenced_update(session, self.claim, heartbeat_at=self.deps.clock())
                store_results(session, parses)
                session.commit()
            self._last_beat = time.monotonic()
            after_id = pending[-1].id

    def _chunk(self, version_id: uuid.UUID) -> None:
        self._stage(JobStage.CHUNKING)
        limits = ChunkLimits(
            max_tokens=self.s.chunk_max_tokens,
            overlap_lines=self.s.chunk_overlap_lines,
            max_chunks=self.s.max_chunks_per_file,
        )
        after_id = 0
        while True:
            with self.deps.session_factory() as session:
                pending = select_unchunked(
                    session, version_id, after_id=after_id, limit=self.s.chunk_batch_files
                )
            if not pending:
                return
            results = []
            for f in pending:
                results.append((f.id, chunk_pending(f, limits)))
                self._heartbeat_if_due(JobStage.CHUNKING)
            with self.deps.session_factory() as session:
                _fenced_update(session, self.claim, heartbeat_at=self.deps.clock())
                store_chunks(session, results)
                session.commit()
            self._last_beat = time.monotonic()
            after_id = pending[-1].id

    def _embed(self, version_id: uuid.UUID) -> None:
        """Embed every chunk of the version that has no vector for the active
        model. Provider calls happen outside transactions; each batch's
        vectors are written under the job fence."""
        self._stage(JobStage.EMBEDDING)
        factory = self.deps.embeddings_factory or (lambda: create_provider(self.s))
        provider = factory()
        try:
            with self.deps.session_factory() as session:
                engine = session.get_bind()
            if not isinstance(engine, Engine):  # sessions are always engine-bound here
                raise TypeError("Embedding stage needs an Engine-bound session factory")
            model_id = ensure_model(engine, provider.spec)
            self.embed_report.update(model=provider.spec.label, model_id=model_id)
            after_id = 0
            while not self.embed_report["truncated"]:
                with self.deps.session_factory() as session:
                    batch = select_unembedded(
                        session,
                        version_id,
                        model_id,
                        after_id=after_id,
                        # Several requests' worth per DB round trip.
                        limit=self.s.embedding_batch_size * 4,
                    )
                    if not batch:
                        return
                    vectors = existing_vectors(session, model_id, {c.content_hash for c in batch})
                self.embed_report["reused"] += sum(1 for c in batch if c.content_hash in vectors)

                # Unique texts still missing (identical chunks in one batch: one call).
                missing: dict[bytes, tuple[bytes, str, int]] = {}
                for c in batch:
                    if c.content_hash not in vectors:
                        missing.setdefault(c.content_hash, (c.content_hash, c.text, c.token_count))
                for group in request_groups(
                    list(missing.values()),
                    max_inputs=self.s.embedding_batch_size,
                    max_tokens=self.s.embedding_batch_max_tokens,
                ):
                    tokens = sum(item[2] for item in group)
                    if self.embed_report["tokens"] + tokens > self.s.max_embedding_tokens_per_job:
                        self.embed_report["truncated"] = True
                        break
                    embedded = provider.embed([item[1] for item in group], "document")
                    vectors.update(zip((item[0] for item in group), embedded, strict=True))
                    self.embed_report["tokens"] += tokens
                    self.embed_report["new"] += len(group)
                    self._heartbeat_if_due(JobStage.EMBEDDING)

                rows = [(c.id, vectors[c.content_hash]) for c in batch if c.content_hash in vectors]
                with self.deps.session_factory() as session:
                    _fenced_update(session, self.claim, heartbeat_at=self.deps.clock())
                    store_embeddings(session, model_id, rows)
                    session.commit()
                self._last_beat = time.monotonic()
                after_id = batch[-1].id
        finally:
            provider.close()

    def _link(self, version_id: uuid.UUID) -> None:
        self._stage(JobStage.LINKING)
        with self.deps.session_factory() as session:
            if is_linked(session, version_id):
                return
        resolver = resolve_version(
            self.deps.session_factory,
            version_id,
            max_edges=self.s.graph_max_edges,
            heartbeat=lambda: self._heartbeat_if_due(JobStage.LINKING),
        )
        stats = {"graph": graph_stats(resolver)}
        with self.deps.session_factory() as session:
            _fenced_update(session, self.claim, heartbeat_at=self.deps.clock())
            store_edges(session, version_id, resolver.edges)
            session.execute(
                update(RepositoryVersion)
                .where(RepositoryVersion.id == version_id)
                .values(stats=RepositoryVersion.stats.op("||")(literal(stats, JSONB)))
            )
            # Again: writing many edges takes a while, and the lease counts from here.
            _fenced_update(session, self.claim, heartbeat_at=self.deps.clock())
            session.commit()
        self._last_beat = time.monotonic()

    def _heartbeat_if_due(self, stage: JobStage) -> None:
        if time.monotonic() - self._last_beat >= HEARTBEAT_EVERY_S:
            self._stage(stage)

    def _parse_heartbeat(self) -> None:
        if time.monotonic() - self._last_beat >= HEARTBEAT_EVERY_S:
            self._stage(JobStage.PARSING)

    def _download_heartbeat(self, bytes_so_far: int) -> None:
        # Throttled: a DB write every chunk would be wasteful; every 10s keeps
        # the lease alive (lease >= 30s) and gives the UI progress.
        if time.monotonic() - self._last_beat >= HEARTBEAT_EVERY_S:
            self._stage(JobStage.DOWNLOADING, bytes_downloaded=bytes_so_far)

    def _stage(self, stage: JobStage, **extra: Any) -> None:
        with self.deps.session_factory() as session:
            _fenced_update(
                session, self.claim, stage=stage, heartbeat_at=self.deps.clock(), **extra
            )
            session.commit()
        self._last_beat = time.monotonic()

    def _finalize(self, version_id: uuid.UUID, totals: _Totals | None) -> None:
        now = self.deps.clock()
        with self.deps.session_factory() as session:
            _fenced_update(session, self.claim, stage=JobStage.FINALIZING, heartbeat_at=now)
            index_stats = self._index_stats(session, version_id)
            if totals is not None:
                session.execute(
                    update(RepositoryVersion)
                    .where(RepositoryVersion.id == version_id)
                    .values(
                        status=VersionStatus.READY,
                        file_count=totals.file_count,
                        indexed_file_count=totals.indexed,
                        total_bytes=totals.total_bytes,
                        stats={
                            "languages": totals.languages,
                            "skipped": dict(totals.skipped),
                            **index_stats,
                        },
                        indexed_at=now,
                    )
                )
            else:
                # JSONB concatenation: replace only the index keys.
                session.execute(
                    update(RepositoryVersion)
                    .where(RepositoryVersion.id == version_id)
                    .values(stats=RepositoryVersion.stats.op("||")(literal(index_stats, JSONB)))
                )
            changes = self._changes(session, version_id)
            # Publish: readers switch to the new version atomically with the
            # job being marked succeeded.
            session.execute(
                update(Repository)
                .where(Repository.id == self.claim.repository_id)
                .values(active_version_id=version_id)
            )
            _fenced_update(
                session,
                self.claim,
                status=JobStatus.SUCCEEDED,
                stage=JobStage.DONE,
                finished_at=now,
                error_code=None,
                error_detail=None,
                changes=changes,
            )
            session.commit()

    def _changes(self, session: Session, version_id: uuid.UUID) -> dict[str, Any] | None:
        """Compare the version with the one that is active until now."""
        base = session.execute(
            select(RepositoryVersion.id, RepositoryVersion.commit_sha)
            .join(Repository, Repository.active_version_id == RepositoryVersion.id)
            .where(Repository.id == self.claim.repository_id)
        ).one_or_none()
        if base is None:
            return None

        def files_of(vid: uuid.UUID, name: str) -> Any:
            return (
                select(File.path, File.blob_sha)
                .join(VersionFile, VersionFile.file_id == File.id)
                .where(VersionFile.version_id == vid)
                .subquery(name)
            )

        old, new = files_of(base.id, "old"), files_of(version_id, "new")
        row = session.execute(
            select(
                func.count().filter(old.c.path.is_(None)).label("added"),
                func.count().filter(old.c.blob_sha != new.c.blob_sha).label("modified"),
                func.count().filter(new.c.path.is_(None)).label("removed"),
                func.count().filter(old.c.blob_sha == new.c.blob_sha).label("unchanged"),
            ).select_from(old.join(new, old.c.path == new.c.path, full=True))
        ).one()
        return {"base_commit": base.commit_sha, **row._mapping}

    def _index_stats(self, session: Session, version_id: uuid.UUID) -> dict[str, Any]:
        chunking = version_chunk_stats(session, version_id)
        report = dict(self.embed_report)
        model_id = report.pop("model_id")
        embedded = version_embedding_stats(session, version_id, model_id) if model_id else 0
        # Written by the linking stage, which is skipped when nothing changed.
        stats = session.scalar(
            select(RepositoryVersion.stats).where(RepositoryVersion.id == version_id)
        )
        return {
            "graph": (stats or {}).get("graph"),
            "parsing": version_parse_stats(session, version_id),
            "chunking": chunking,
            "embedding": {
                "model": report.pop("model"),
                "embedded": embedded,
                "missing": chunking["chunks"] - embedded,
                "this_job": report,
            },
        }


def _count_lines(text_value: str) -> int:
    if not text_value:
        return 0
    return text_value.count("\n") + (0 if text_value.endswith("\n") else 1)


# --- Maintenance (periodic) ---------------------------------------------------------


def find_jobs_to_requeue(session: Session, settings: Settings, now: datetime) -> list[uuid.UUID]:
    """Jobs whose Celery message was probably lost, or whose worker died.

    This is the safety net for the "commit, then enqueue" gap: if the API
    commits a job and crashes before publishing to Redis (or Redis loses the
    message), the job would sit in ``queued`` forever. Re-publishing is safe
    because claiming is idempotent.
    """
    stale_queued = now - timedelta(seconds=settings.job_requeue_after_s)
    expired_lease = now - timedelta(seconds=settings.job_lease_s)
    rows = session.scalars(
        select(IngestionJob.id)
        .where(
            (
                (IngestionJob.status == JobStatus.QUEUED)
                & (func.coalesce(IngestionJob.run_after, IngestionJob.created_at) < stale_queued)
            )
            | (
                (IngestionJob.status == JobStatus.RUNNING)
                & (IngestionJob.heartbeat_at < expired_lease)
            )
        )
        .limit(100)
    ).all()
    return list(rows)


def purge_expired_refresh_tokens(session: Session, now: datetime) -> int:
    result = session.execute(
        text("DELETE FROM refresh_tokens WHERE expires_at < :cutoff"),
        {"cutoff": now - timedelta(days=1)},
    )
    session.commit()
    return int(result.rowcount)  # type: ignore[attr-defined]
