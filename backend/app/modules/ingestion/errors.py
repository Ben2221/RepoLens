"""Ingestion error taxonomy.

The split that matters operationally is *transient* vs *permanent*:
* transient (network blip, GitHub 5xx, rate limit) -> retry with backoff;
* permanent (repo deleted, archive too large, corrupt archive) -> fail fast,
  retrying would only waste resources and delay the error message.

Each error has a stable ``code`` stored on the job and shown to the user.
"""

from __future__ import annotations


class IngestionError(Exception):
    code: str = "ingestion_failed"
    transient: bool = False

    def __init__(self, detail: str, *, retry_after_s: int | None = None) -> None:
        super().__init__(detail)
        self.detail = detail
        self.retry_after_s = retry_after_s


class InvalidRepositoryUrl(IngestionError):
    code = "invalid_repository_url"


class RepositoryNotFound(IngestionError):
    code = "repository_not_found"


class PrivateRepositoryUnsupported(IngestionError):
    code = "private_repository_unsupported"


class RepositoryAccessLost(IngestionError):
    """The owner of a private repository cannot (or can no longer) read it on GitHub."""

    code = "repository_access_lost"


class RepositoryTooLarge(IngestionError):
    code = "repository_too_large"


class CommitNotFound(IngestionError):
    code = "commit_not_found"


class ArchiveInvalid(IngestionError):
    code = "archive_invalid"


class ArchiveLimitExceeded(IngestionError):
    code = "archive_limit_exceeded"


class DisallowedHost(IngestionError):
    """An outbound request (or redirect) targeted a host outside the allow-list."""

    code = "disallowed_host"


class GitHubRateLimited(IngestionError):
    code = "github_rate_limited"
    transient = True


class GitHubUnavailable(IngestionError):
    code = "github_unavailable"
    transient = True
