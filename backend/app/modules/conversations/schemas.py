from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints


def _no_nul(value: str) -> str:
    # PostgreSQL text cannot store NUL: answer 422 here instead of 500 later.
    if "\x00" in value:
        raise ValueError("must not contain NUL characters")
    return value


Title = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=200),
    AfterValidator(_no_nul),
]
Question = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=2000),
    AfterValidator(_no_nul),
]


class CreateConversationRequest(BaseModel):
    repository_id: uuid.UUID
    version_id: uuid.UUID | None = Field(default=None, description="Defaults to the active version")
    title: Title | None = Field(default=None, description="Defaults to the first question")


class ConversationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    repository_id: uuid.UUID
    version_id: uuid.UUID
    title: str | None
    created_at: datetime
    updated_at: datetime


class AskRequest(BaseModel):
    content: Question = Field(description="The question")


class CitationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    label: str = Field(description="Matches a [C<n>] marker in the answer")
    chunk_id: int | None
    path: str
    start_line: int
    end_line: int
    symbol: str | None


class MessageOut(BaseModel):
    id: uuid.UUID
    role: str
    content: str
    status: str = Field(description="streaming | complete | failed | cancelled")
    error_code: str | None
    truncated: bool = Field(description="The model hit its output limit")
    model: str | None
    prompt_version: str | None
    citations: list[CitationOut]
    created_at: datetime
    completed_at: datetime | None
