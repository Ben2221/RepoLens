from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, computed_field

from app.modules.jobs.schemas import JobOut


class ConnectRepositoryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str = Field(
        min_length=3,
        max_length=500,
        examples=["https://github.com/fastapi/fastapi", "pallets/flask"],
    )


class VersionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    commit_sha: str
    status: str
    file_count: int
    indexed_file_count: int
    total_bytes: int
    created_at: datetime
    indexed_at: datetime | None
    # languages, skipped, parsing, chunking, embedding, graph (see docs/API.md)
    stats: dict[str, Any] = {}


class RepositoryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    provider: str
    full_name: str
    default_branch: str
    description: str | None
    size_kb: int
    private: bool
    # Set while the owner has no access to the private repository on GitHub.
    access_lost_at: datetime | None
    created_at: datetime
    active_version: VersionOut | None = None
    latest_job: JobOut | None = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def html_url(self) -> str:
        return f"https://github.com/{self.full_name}"


class ConnectRepositoryResponse(BaseModel):
    repository: RepositoryOut
    job: JobOut


class TreeEntry(BaseModel):
    path: str
    language: str | None
    size_bytes: int
    line_count: int | None
    skip_reason: str | None


class TreeOut(BaseModel):
    version_id: uuid.UUID
    commit_sha: str
    entries: list[TreeEntry]


class FileOut(BaseModel):
    path: str
    language: str | None
    size_bytes: int
    line_count: int | None
    blob_sha: str
    skip_reason: str | None
    parse_status: str | None = None
    content: str | None
    commit_sha: str


class LanguageStat(BaseModel):
    language: str
    files: int
    bytes: int
    lines: int


class LanguagesOut(BaseModel):
    version_id: uuid.UUID
    languages: list[LanguageStat]
    skipped: dict[str, int]

    @classmethod
    def from_stats(cls, version_id: uuid.UUID, stats: dict[str, Any]) -> LanguagesOut:
        langs = [
            LanguageStat(language=name, **values)
            for name, values in (stats.get("languages") or {}).items()
        ]
        langs.sort(key=lambda s: s.bytes, reverse=True)
        return cls(version_id=version_id, languages=langs, skipped=stats.get("skipped") or {})
