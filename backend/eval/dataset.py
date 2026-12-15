"""Benchmark dataset format (JSON, validated with pydantic)."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, model_validator


class Target(BaseModel):
    path: str = Field(min_length=1)
    # Qualified name (``APIRouter.include_router``) or plain name; None = any
    # chunk of the file counts.
    symbol: str | None = None


class Query(BaseModel):
    id: str = Field(min_length=1)
    category: Literal["identifier", "natural", "mixed"]
    query: str = Field(min_length=1, max_length=500)
    targets: list[Target] = Field(min_length=1)


class RepositorySpec(BaseModel):
    url: str
    ref: str
    include: list[str] = Field(default_factory=list, description="Path prefixes to index")


class Dataset(BaseModel):
    name: str
    description: str = ""
    repository: RepositorySpec
    queries: list[Query] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_ids(self) -> Dataset:
        ids = [q.id for q in self.queries]
        if len(ids) != len(set(ids)):
            raise ValueError("query ids must be unique")
        return self


def load_dataset(path: Path) -> Dataset:
    return Dataset.model_validate_json(path.read_text(encoding="utf-8"))
