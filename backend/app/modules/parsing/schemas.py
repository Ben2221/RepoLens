from __future__ import annotations

import uuid
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class SymbolOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    parent_id: int | None
    kind: str
    name: str
    qualified_name: str
    start_line: int
    end_line: int
    signature: str | None
    docstring: str | None
    extra: dict[str, Any] = Field(serialization_alias="metadata")


class FileOutlineOut(BaseModel):
    """Symbols of one file in document order; ``parent_id`` builds the tree."""

    path: str
    language: str | None
    parse_status: str | None
    commit_sha: str
    symbols: list[SymbolOut]


class SymbolHit(SymbolOut):
    path: str
    language: str | None


class SymbolSearchOut(BaseModel):
    version_id: uuid.UUID
    items: list[SymbolHit]
