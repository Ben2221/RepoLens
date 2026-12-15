from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class GitHubAccountOut(BaseModel):
    """``enabled`` is false if this installation of RepoLens has no GitHub App."""

    enabled: bool
    login: str | None = None
    install_url: str | None = None


class AuthorizationOut(BaseModel):
    url: str


class CompleteAuthorizationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(min_length=1, max_length=200)
    state: str = Field(min_length=1, max_length=2000)
