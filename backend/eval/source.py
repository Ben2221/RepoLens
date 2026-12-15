"""A local folder served through the GitHubClient interface.

The benchmark indexes a checked-out repository with the *production*
ingestion pipeline (download -> filter -> parse -> chunk -> embed), so the
numbers describe the system as deployed, not a re-implementation. Only the
network source is swapped: this class packs the folder into a GitHub-style
tarball (one top-level directory) on request.
"""

from __future__ import annotations

import hashlib
import io
import tarfile
from collections.abc import Callable
from pathlib import Path
from typing import IO

from app.modules.ingestion.github import GitHubRepository, RepoRef


class LocalSource:
    def __init__(self, root: Path, include: list[str], *, full_name: str, repo_id: int) -> None:
        self.root = root.resolve()
        self.full_name = full_name
        self.repo_id = repo_id
        prefixes = tuple(p.strip("/") + "/" for p in include)
        self.files = sorted(
            path
            for path in self.root.rglob("*")
            if path.is_file()
            and not path.is_symlink()
            and (not prefixes or path.relative_to(self.root).as_posix().startswith(prefixes))
        )
        if not self.files:
            raise ValueError(f"No files under {self.root} matching {list(include)}")
        digest = hashlib.sha1(usedforsecurity=False)
        for path in self.files:
            digest.update(path.relative_to(self.root).as_posix().encode())
            digest.update(hashlib.sha1(path.read_bytes(), usedforsecurity=False).digest())
        # Same content -> same "commit": a re-run reuses the indexed version.
        self.commit_sha = digest.hexdigest()

    def tarball(self) -> bytes:
        buf = io.BytesIO()
        top = f"{self.full_name.replace('/', '-')}-{self.commit_sha[:7]}"
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            info = tarfile.TarInfo(top)
            info.type = tarfile.DIRTYPE
            tar.addfile(info)
            for path in self.files:
                data = path.read_bytes()
                info = tarfile.TarInfo(f"{top}/{path.relative_to(self.root).as_posix()}")
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        return buf.getvalue()

    # --- GitHubClient subset used by the pipeline ---------------------------------

    def get_repository(self, ref: RepoRef) -> GitHubRepository:
        size_kb = sum(p.stat().st_size for p in self.files) // 1024
        return GitHubRepository(
            id=self.repo_id,
            full_name=self.full_name,
            default_branch="main",
            private=False,
            size_kb=size_kb,
            description="local benchmark source",
        )

    def resolve_commit(self, ref: RepoRef, git_ref: str) -> str:
        return self.commit_sha

    def download_tarball(
        self,
        ref: RepoRef,
        sha: str,
        *,
        dest: IO[bytes],
        max_bytes: int,
        on_progress: Callable[[int], None] | None = None,
    ) -> int:
        data = self.tarball()
        if len(data) > max_bytes:
            raise ValueError(f"tarball is {len(data)} bytes, limit {max_bytes}")
        dest.write(data)
        dest.flush()
        dest.seek(0)
        return len(data)

    def close(self) -> None:
        pass

    def __enter__(self) -> LocalSource:
        return self

    def __exit__(self, *_exc: object) -> None:
        pass
