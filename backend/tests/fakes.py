"""In-memory fakes for external systems (GitHub, job queue, language model)."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator, Callable, Sequence
from dataclasses import dataclass, field
from typing import IO

from app.modules.ingestion.errors import IngestionError, RepositoryNotFound
from app.modules.ingestion.github import GitHubRepository, RepoRef
from app.modules.rag.llm import LLMEvent, LLMRequest, StreamEnd, TextDelta


@dataclass
class FakeRepo:
    meta: GitHubRepository
    head: str
    tarballs: dict[str, bytes] = field(default_factory=dict)  # sha -> .tar.gz bytes


class FakeGitHub:
    """Implements the subset of GitHubClient used by the API and the pipeline."""

    def __init__(self) -> None:
        self.repos: dict[str, FakeRepo] = {}
        self.fail_next: list[IngestionError] = []
        self.downloads = 0

    def add(
        self,
        full_name: str,
        *,
        head: str,
        tarball: bytes,
        repo_id: int = 1,
        private: bool = False,
        size_kb: int = 10,
    ) -> FakeRepo:
        repo = FakeRepo(
            meta=GitHubRepository(
                id=repo_id,
                full_name=full_name,
                default_branch="main",
                private=private,
                size_kb=size_kb,
                description="fake",
            ),
            head=head,
            tarballs={head: tarball},
        )
        self.repos[full_name.lower()] = repo
        return repo

    def push(self, full_name: str, sha: str, tarball: bytes) -> None:
        repo = self.repos[full_name.lower()]
        repo.head = sha
        repo.tarballs[sha] = tarball

    def _get(self, ref: RepoRef) -> FakeRepo:
        if self.fail_next:
            raise self.fail_next.pop(0)
        repo = self.repos.get(ref.full_name.lower())
        if repo is None:
            raise RepositoryNotFound(f"{ref.full_name} not found")
        return repo

    # GitHubClient API
    def get_repository(self, ref: RepoRef) -> GitHubRepository:
        return self._get(ref).meta

    def resolve_commit(self, ref: RepoRef, git_ref: str) -> str:
        return self._get(ref).head

    def download_tarball(
        self,
        ref: RepoRef,
        sha: str,
        *,
        dest: IO[bytes],
        max_bytes: int,
        on_progress: Callable[[int], None] | None = None,
    ) -> int:
        data = self._get(ref).tarballs[sha]
        self.downloads += 1
        dest.write(data)
        dest.flush()
        dest.seek(0)
        return len(data)

    def close(self) -> None:
        pass

    def __enter__(self) -> FakeGitHub:
        return self

    def __exit__(self, *_exc: object) -> None:
        pass


class RecordingQueue:
    def __init__(self) -> None:
        self.enqueued: list[uuid.UUID] = []

    async def enqueue_ingestion(self, job_id: uuid.UUID) -> None:
        self.enqueued.append(job_id)


class ScriptedLLM:
    """Plays a script: str = text delta, float = pause in seconds,
    StreamEnd = final event, exception = raised."""

    model = "scripted-model"

    def __init__(self, script: Sequence[str | float | StreamEnd | Exception]) -> None:
        self.script = script
        self.requests: list[LLMRequest] = []
        self.closed = False  # the stream ended or was cancelled

    async def stream(self, request: LLMRequest) -> AsyncGenerator[LLMEvent]:
        self.requests.append(request)
        try:
            for step in self.script:
                if isinstance(step, Exception):
                    raise step
                if isinstance(step, float):
                    await asyncio.sleep(step)
                elif isinstance(step, StreamEnd):
                    yield step
                else:
                    yield TextDelta(step)
        finally:
            self.closed = True

    async def close(self) -> None:
        pass
