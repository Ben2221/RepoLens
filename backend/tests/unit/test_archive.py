import io

import pytest

from app.modules.ingestion.archive import (
    ArchiveLimits,
    ArchiveStats,
    git_blob_sha,
    iter_archive,
    normalize_member_path,
)
from app.modules.ingestion.errors import ArchiveInvalid, ArchiveLimitExceeded
from app.modules.ingestion.filters import FileFilter
from tests.helpers import Member, make_tarball

TOP = "octo-demo-abc1234"
LIMITS = ArchiveLimits(
    max_uncompressed_bytes=10_000_000, max_entries=1000, max_file_bytes=1000, max_path_length=200
)


def read_all(
    blob: bytes, limits: ArchiveLimits = LIMITS, **kw: object
) -> tuple[dict[str, bytes | None], ArchiveStats]:
    stats = ArchiveStats()
    entries = {e.path: e.data for e in iter_archive(io.BytesIO(blob), limits, stats=stats, **kw)}  # type: ignore[arg-type]
    return entries, stats


def test_git_blob_sha_matches_git() -> None:
    # Values from `git hash-object`.
    assert git_blob_sha(b"") == "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"
    assert git_blob_sha(b"hello\n") == "ce013625030ba8dba906f756967f9e9ca394464a"


def test_reads_files_and_strips_top_directory() -> None:
    blob = make_tarball({"README.md": b"# hi\n", "src/app.py": b"print(1)\n"})
    stats = ArchiveStats()
    entries = list(iter_archive(io.BytesIO(blob), LIMITS, stats=stats))
    by_path = {e.path: e for e in entries}
    assert set(by_path) == {"README.md", "src/app.py"}
    assert by_path["src/app.py"].data == b"print(1)\n"
    assert by_path["src/app.py"].blob_sha == git_blob_sha(b"print(1)\n")
    assert by_path["README.md"].size == 5


@pytest.mark.parametrize(
    "name",
    [
        f"{TOP}/../../etc/passwd",
        f"{TOP}/a/../../escape.py",
        "/etc/passwd",
        f"{TOP}/./sneaky.py",
        f"{TOP}//double.py",
    ],
)
def test_unsafe_paths_are_skipped(name: str) -> None:
    blob = make_tarball({"ok.py": b"x"}, extra=[Member(name, b"evil")])
    entries, stats = read_all(blob)
    assert list(entries) == ["ok.py"]
    assert stats.skipped["unsafe_path"] == 1


def test_links_and_special_files_are_skipped() -> None:
    blob = make_tarball(
        {"ok.py": b"x"},
        extra=[
            Member(f"{TOP}/link", kind="symlink", target="/etc/passwd"),
            Member(f"{TOP}/hard", kind="hardlink", target=f"{TOP}/ok.py"),
            Member(f"{TOP}/pipe", kind="fifo"),
        ],
    )
    entries, stats = read_all(blob)
    assert list(entries) == ["ok.py"]
    assert stats.skipped["link"] == 2
    assert stats.skipped["special"] == 1


def test_excluded_dirs_are_not_read() -> None:
    blob = make_tarball(
        {"src/a.py": b"x", "node_modules/lib/index.js": b"y" * 5000, "build.py": b"ok"}
    )
    entries, stats = read_all(blob, is_excluded_dir=FileFilter().is_excluded_dir)
    assert set(entries) == {"src/a.py", "build.py"}
    assert stats.skipped["excluded_dir"] == 1
    # Excluded content does not count against the uncompressed budget.
    assert stats.uncompressed_bytes == 3


def test_large_file_is_hashed_but_not_kept() -> None:
    big = b"z" * 5000
    blob = make_tarball({"big.txt": big})
    stats = ArchiveStats()
    (entry,) = list(iter_archive(io.BytesIO(blob), LIMITS, stats=stats))
    assert entry.data is None
    assert entry.size == 5000
    assert entry.blob_sha == git_blob_sha(big)


def test_duplicate_paths_keep_first() -> None:
    blob = make_tarball({"a.py": b"first"}, extra=[Member(f"{TOP}/a.py", b"second")])
    entries, stats = read_all(blob)
    assert entries == {"a.py": b"first"}
    assert stats.skipped["duplicate_path"] == 1


def test_entry_limit() -> None:
    blob = make_tarball({f"f{i}.py": b"x" for i in range(20)})
    limits = ArchiveLimits(10_000, max_entries=5, max_file_bytes=100, max_path_length=100)
    with pytest.raises(ArchiveLimitExceeded):
        read_all(blob, limits)


def test_uncompressed_limit_guards_against_bombs() -> None:
    # 2 MB of zeros compresses to a few KB: a tiny download, a big expansion.
    blob = make_tarball({"zeros.bin": b"\x00" * 2_000_000})
    assert len(blob) < 50_000
    limits = ArchiveLimits(1_000_000, max_entries=10, max_file_bytes=100, max_path_length=100)
    with pytest.raises(ArchiveLimitExceeded):
        read_all(blob, limits)


def test_garbage_is_rejected() -> None:
    with pytest.raises(ArchiveInvalid):
        read_all(b"this is not a tarball")


@pytest.mark.parametrize("cut", [20, 200, -8, -1])
def test_truncated_archive_is_rejected_not_silently_shortened(cut: int) -> None:
    # Regression: tarfile's "r|gz" accepted truncated streams as smaller archives.
    full = make_tarball({f"f{i}.py": f"print({i})\n".encode() * 50 for i in range(30)})
    with pytest.raises(ArchiveInvalid):
        read_all(full[:cut])


def test_corrupted_crc_is_rejected() -> None:
    blob = bytearray(make_tarball({"a.py": b"x = 1\n"}))
    blob[-8] ^= 0xFF  # flip a byte of the gzip CRC32 trailer
    with pytest.raises(ArchiveInvalid):
        read_all(bytes(blob))


def test_path_length_limit() -> None:
    assert normalize_member_path(f"{TOP}/" + "a" * 50, strip_components=1, max_length=10) is None
    assert normalize_member_path(f"{TOP}/ok.py", strip_components=1, max_length=10) == "ok.py"
    assert normalize_member_path(TOP, strip_components=1, max_length=10) is None
    assert normalize_member_path(f"{TOP}/", strip_components=1, max_length=10) is None
