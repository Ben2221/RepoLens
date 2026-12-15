"""Repository, version and content-addressed file storage.

Content addressing (ADR-004)
----------------------------
A ``files`` row is identified by ``(repository_id, path, blob_sha)`` where
``blob_sha`` is git's own object id for the file content. A *version* (one
commit) is just the set of file rows it contains, recorded in
``version_files``. When a new commit is indexed, every file whose path and
content are unchanged maps to the **existing** row -- so later phases
(parsing, chunking, embeddings) attach their results to ``files`` and are
reused for free. Incremental re-indexing becomes a hash set difference.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    false,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.db import Base, TimestampMixin
from app.shared.ids import uuid7


class VersionStatus(enum.StrEnum):
    PENDING = "pending"
    READY = "ready"
    FAILED = "failed"


class SkipReason(enum.StrEnum):
    """Why a file is listed in the tree but its content is not indexed."""

    BINARY = "binary"
    TOO_LARGE = "too_large"
    GENERATED = "generated"
    NON_UTF8 = "non_utf8"
    EXCLUDED = "excluded"  # matched an exclusion pattern (e.g. lockfiles, minified bundles)
    FILE_LIMIT = "file_limit"  # repository exceeded max_indexed_files


def _in_check(column: str, enum_cls: type[enum.StrEnum]) -> str:
    values = ", ".join(f"'{m.value}'" for m in enum_cls)
    return f"{column} IN ({values})"


class Repository(TimestampMixin, Base):
    __tablename__ = "repositories"
    __table_args__ = (
        # Leading column owner_id also serves "list my repositories" lookups,
        # so no separate index on owner_id is needed.
        UniqueConstraint("owner_id", "provider", "external_id"),
        CheckConstraint("provider IN ('github')", name="provider_valid"),
    )
    __mapper_args__ = {"eager_defaults": True}  # noqa: RUF012

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid7)
    owner_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    provider: Mapped[str] = mapped_column(String(16), nullable=False, default="github")
    # GitHub's numeric id survives renames and transfers; owner/name does not.
    external_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    full_name: Mapped[str] = mapped_column(String(200), nullable=False)
    default_branch: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    size_kb: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    private: Mapped[bool] = mapped_column(Boolean, server_default=false(), nullable=False)
    # Private repositories: since when the owner has no access on GitHub any more. While it
    # is set, nothing of the repository can be read (see ingestion/access.py).
    access_lost_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Circular FK (versions reference repositories too), so it is added with
    # ALTER TABLE after both tables exist (use_alter).
    active_version_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey(
            "repository_versions.id",
            ondelete="SET NULL",
            use_alter=True,
            name="fk_repositories_active_version_id_repository_versions",
        )
    )


class RepositoryVersion(Base):
    __tablename__ = "repository_versions"
    __table_args__ = (
        UniqueConstraint("repository_id", "commit_sha"),
        CheckConstraint(_in_check("status", VersionStatus), name="status_valid"),
        CheckConstraint("commit_sha ~ '^[0-9a-f]{40}$'", name="commit_sha_format"),
    )
    __mapper_args__ = {"eager_defaults": True}  # noqa: RUF012

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid7)
    repository_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("repositories.id", ondelete="CASCADE"), nullable=False
    )
    commit_sha: Mapped[str] = mapped_column(String(40), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=VersionStatus.PENDING.value
    )
    file_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    indexed_file_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    # {"languages": {"python": {"files": 3, "bytes": 1200, "lines": 80}}, "skipped": {...}}
    stats: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    indexed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Resolver version that built this version's resolved_edges. NULL: not built, or
    # a file was parsed again since then and the edges point to deleted symbols.
    graph_version: Mapped[int | None] = mapped_column(SmallInteger)


class File(Base):
    __tablename__ = "files"
    __table_args__ = (
        UniqueConstraint("repository_id", "path", "blob_sha"),
        CheckConstraint("blob_sha ~ '^[0-9a-f]{40}$'", name="blob_sha_format"),
        CheckConstraint(
            _in_check("skip_reason", SkipReason) + " OR skip_reason IS NULL",
            name="skip_reason_valid",
        ),
        # Invariant: content is stored if and only if the file is indexed.
        CheckConstraint("(content IS NULL) = (skip_reason IS NOT NULL)", name="content_xor_skip"),
        CheckConstraint(
            "parse_status IN ('parsed', 'partial', 'failed') OR parse_status IS NULL",
            name="parse_status_valid",
        ),
        CheckConstraint(
            "(parse_status IS NULL) = (parser_version IS NULL)", name="parse_status_version"
        ),
    )

    # bigint identity, not UUID: files are the highest-volume table and are
    # never exposed by id alone (always via repository + path).
    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    repository_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("repositories.id", ondelete="CASCADE"), nullable=False
    )
    path: Mapped[str] = mapped_column(Text, nullable=False)
    blob_sha: Mapped[str] = mapped_column(String(40), nullable=False)
    language: Mapped[str | None] = mapped_column(String(32))
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    line_count: Mapped[int | None] = mapped_column(Integer)
    content: Mapped[str | None] = mapped_column(Text)
    skip_reason: Mapped[str | None] = mapped_column(String(16))
    # Phase 3: NULL = not parsed (unsupported language, skipped, or pending).
    parse_status: Mapped[str | None] = mapped_column(String(16))
    # Extractor version that produced this file's symbols; files parsed by an
    # older adapter version are re-parsed on the next indexing job.
    parser_version: Mapped[int | None] = mapped_column(SmallInteger)
    # Phase 4: chunker version that produced this file's chunks (NULL = not
    # chunked yet). Reset to NULL whenever the file is re-parsed.
    chunker_version: Mapped[int | None] = mapped_column(SmallInteger)


class VersionFile(Base):
    __tablename__ = "version_files"

    version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("repository_versions.id", ondelete="CASCADE"), primary_key=True
    )
    # Index for the reverse direction ("which versions still use this file?"),
    # needed by garbage collection of old versions.
    file_id: Mapped[int] = mapped_column(
        ForeignKey("files.id", ondelete="CASCADE"), primary_key=True, index=True
    )
