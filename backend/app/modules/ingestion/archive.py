"""Safe streaming reader for repository tarballs.

The archive is **never extracted to disk**. Members are read directly from
the gzip stream into memory, one at a time, so the classic extraction
attacks have nothing to act on:

* path traversal (``../../etc/passwd``, absolute paths) -- paths are only
  validated strings used as database keys, never filesystem paths;
* symlink / hardlink tricks -- non-regular members are skipped;
* device files, FIFOs -- skipped.

Resource-exhaustion ("tar/gzip bomb") defences:
* a cap on total *uncompressed* bytes (checked from each header before reading),
* a cap on the number of archive entries,
* per-file content is only kept in memory up to ``max_file_bytes``; larger
  files are still hashed (streamed in chunks) so the tree is complete.

Streaming mode (``r|gz``) reads the archive strictly forward, so memory use
is O(largest kept file), not O(archive).
"""

from __future__ import annotations

import gzip
import hashlib
import tarfile
import zlib
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import IO

from app.modules.ingestion.errors import ArchiveInvalid, ArchiveLimitExceeded

_CHUNK = 64 * 1024


def git_blob_sha(data: bytes) -> str:
    """Git's object id for file content: sha1(b"blob <len>\\0" + content)."""
    h = hashlib.sha1(usedforsecurity=False)
    h.update(b"blob %d\x00" % len(data))
    h.update(data)
    return h.hexdigest()


@dataclass(frozen=True, slots=True)
class ArchiveLimits:
    max_uncompressed_bytes: int
    max_entries: int
    max_file_bytes: int
    max_path_length: int


@dataclass(frozen=True, slots=True)
class ArchiveEntry:
    path: str
    size: int
    blob_sha: str
    data: bytes | None  # None when size > max_file_bytes


@dataclass
class ArchiveStats:
    entries: int = 0
    uncompressed_bytes: int = 0
    skipped: Counter[str] = field(default_factory=Counter)


def normalize_member_path(name: str, *, strip_components: int, max_length: int) -> str | None:
    """Return a safe, repository-relative POSIX path, or None if unsafe/irrelevant."""
    if "\x00" in name or name.startswith("/"):
        return None
    parts = name.split("/")
    if len(parts) <= strip_components:
        return None  # the top-level directory itself
    parts = parts[strip_components:]
    if parts and parts[-1] == "":
        parts = parts[:-1]  # trailing slash
    if not parts or any(p in ("", ".", "..") for p in parts):
        return None
    path = "/".join(parts)
    if len(path) > max_length:
        return None
    return path


def iter_archive(
    fileobj: IO[bytes],
    limits: ArchiveLimits,
    *,
    stats: ArchiveStats,
    is_excluded_dir: Callable[[str], bool] = lambda _p: False,
    strip_components: int = 1,
) -> Iterator[ArchiveEntry]:
    """Yield regular files from a .tar.gz stream. Updates ``stats`` as it goes.

    GitHub tarballs wrap everything in one top-level directory
    (``owner-repo-<sha>/``), hence ``strip_components=1``.
    """
    seen: set[str] = set()
    try:
        # gzip.GzipFile (not tarfile's "r|gz") so the gzip CRC and length
        # trailer are verified: tarfile's own stream decompressor does not
        # check them, and a truncated download would otherwise be accepted
        # silently as a smaller repository.
        gz = gzip.GzipFile(fileobj=fileobj, mode="rb")
        with tarfile.open(fileobj=gz, mode="r|") as tar:
            for member in tar:
                stats.entries += 1
                if stats.entries > limits.max_entries:
                    raise ArchiveLimitExceeded(
                        f"Archive has more than {limits.max_entries} entries"
                    )
                if not member.isreg():
                    if member.issym() or member.islnk():
                        stats.skipped["link"] += 1
                    elif not member.isdir():
                        stats.skipped["special"] += 1
                    continue

                path = normalize_member_path(
                    member.name,
                    strip_components=strip_components,
                    max_length=limits.max_path_length,
                )
                if path is None:
                    stats.skipped["unsafe_path"] += 1
                    continue
                if is_excluded_dir(path):
                    # Not read at all: streaming mode skips the data blocks.
                    stats.skipped["excluded_dir"] += 1
                    continue
                if path in seen:
                    stats.skipped["duplicate_path"] += 1
                    continue
                seen.add(path)

                # Check the budget from the header *before* reading the data.
                stats.uncompressed_bytes += member.size
                if stats.uncompressed_bytes > limits.max_uncompressed_bytes:
                    raise ArchiveLimitExceeded("Archive exceeds the uncompressed size limit")

                yield _read_member(tar, member, path, limits.max_file_bytes)
        # Drain to EOF so the gzip trailer (CRC32 + size) is actually checked.
        while gz.read(_CHUNK):
            pass
    except (tarfile.TarError, zlib.error, EOFError, OSError) as exc:
        raise ArchiveInvalid(f"Corrupt or unsupported archive: {type(exc).__name__}") from exc


def _read_member(
    tar: tarfile.TarFile, member: tarfile.TarInfo, path: str, max_file_bytes: int
) -> ArchiveEntry:
    extracted = tar.extractfile(member)
    if extracted is None:  # pragma: no cover - isreg() members always have data
        raise ArchiveInvalid(f"Unreadable archive member {path!r}")
    keep = member.size <= max_file_bytes
    h = hashlib.sha1(usedforsecurity=False)
    h.update(b"blob %d\x00" % member.size)
    buf = bytearray() if keep else None
    while chunk := extracted.read(_CHUNK):
        h.update(chunk)
        if buf is not None:
            buf += chunk
    return ArchiveEntry(
        path=path,
        size=member.size,
        blob_sha=h.hexdigest(),
        data=bytes(buf) if buf is not None else None,
    )
