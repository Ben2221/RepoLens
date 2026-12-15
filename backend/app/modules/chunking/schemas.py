from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class ChunkOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    kind: str
    start_line: int
    end_line: int
    symbol_id: int | None
    token_count: int = Field(description="Estimated tokens of header + content")
    header: str
    content: str
    extra: dict[str, Any] = Field(serialization_alias="metadata")


class FileChunksOut(BaseModel):
    path: str
    commit_sha: str
    chunker_version: int | None
    chunks: list[ChunkOut]
