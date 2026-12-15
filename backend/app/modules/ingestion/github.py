"""GitHub URL parsing and a minimal, hardened GitHub client.

SSRF defence
------------
Users submit a URL, but the server **never fetches a user-supplied URL**. The
input is parsed down to ``(owner, name)``, validated against GitHub's naming
rules, and every outbound URL is built by us. An httpx request hook also
refuses any host outside an allow-list -- including redirect targets -- so a
redirect cannot bounce us to an internal address (e.g. cloud metadata at
169.254.169.254).
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import IO, Any
from urllib.parse import quote, urlsplit

import httpx

from app.modules.ingestion.errors import (
    CommitNotFound,
    DisallowedHost,
    GitHubRateLimited,
    GitHubUnavailable,
    IngestionError,
    InvalidRepositoryUrl,
    RepositoryNotFound,
    RepositoryTooLarge,
)

# GitHub rules: owner 1-39 chars, alphanumeric or single hyphens, not starting
# or ending with a hyphen; repo names allow letters, digits, ".", "_", "-".
_OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}$")
_REPO_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_GITHUB_HOSTS = {"github.com", "www.github.com"}


@dataclass(frozen=True, slots=True)
class RepoRef:
    owner: str
    name: str

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.name}"


def parse_github_url(raw: str) -> RepoRef:
    """Accept ``https://github.com/o/r[.git][/...]``, ``github.com/o/r`` or ``o/r``."""
    value = raw.strip()
    if not value or len(value) > 500 or any(c.isspace() for c in value):
        raise InvalidRepositoryUrl("Expected a GitHub repository URL like github.com/owner/repo")

    if "://" in value:
        parts = urlsplit(value)
        if parts.scheme not in ("https", "http"):
            raise InvalidRepositoryUrl("Only http(s) GitHub URLs are supported")
        # .hostname is lower-cased; reject credentials and explicit ports outright.
        if parts.hostname not in _GITHUB_HOSTS or parts.username or parts.port:
            raise InvalidRepositoryUrl("Only github.com repositories are supported")
        path = parts.path
    elif value.lower().startswith(("github.com/", "www.github.com/")):
        path = value.split("/", 1)[1]
    else:
        path = value

    segments = [s for s in path.split("/") if s]
    if len(segments) < 2:
        raise InvalidRepositoryUrl("URL must include both owner and repository name")
    owner, name = segments[0], segments[1]
    if name.lower().endswith(".git"):
        name = name[:-4]
    if not _OWNER_RE.match(owner) or not _REPO_RE.match(name) or name in (".", ".."):
        raise InvalidRepositoryUrl("Invalid GitHub owner or repository name")
    return RepoRef(owner=owner, name=name)


@dataclass(frozen=True, slots=True)
class GitHubRepository:
    id: int
    full_name: str
    default_branch: str
    private: bool
    size_kb: int
    description: str | None


class GitHubClient:
    """Synchronous client: used directly by workers, via a thread pool by the API."""

    TARBALL_HOST = "codeload.github.com"

    def __init__(
        self,
        *,
        api_url: str = "https://api.github.com",
        token: str | None = None,
        timeout_s: float = 20.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        api_host = urlsplit(api_url).hostname or ""
        self._allowed_hosts = {api_host, self.TARBALL_HOST}
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "RepoLens-Indexer",
        }
        if token:
            # httpx drops Authorization when a redirect changes origin, so the
            # token is never sent to codeload.github.com (or anywhere else).
            headers["Authorization"] = f"Bearer {token}"
        self._client = httpx.Client(
            base_url=api_url,
            headers=headers,
            timeout=httpx.Timeout(timeout_s),
            follow_redirects=True,
            max_redirects=3,
            transport=transport,
            event_hooks={"request": [self._enforce_allowed_host]},
        )

    def _enforce_allowed_host(self, request: httpx.Request) -> None:
        if request.url.scheme != "https" or request.url.host not in self._allowed_hosts:
            raise DisallowedHost(f"Refusing request to disallowed host {request.url.host!r}")

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> GitHubClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # --- API calls -------------------------------------------------------------------

    def get_repository(self, ref: RepoRef) -> GitHubRepository:
        resp = self._request("GET", f"/repos/{ref.owner}/{ref.name}")
        if resp.status_code == 404:
            raise RepositoryNotFound(f"Repository {ref.full_name} not found or not public")
        raise_for_status(resp)
        data: dict[str, Any] = resp.json()
        return GitHubRepository(
            id=int(data["id"]),
            full_name=str(data["full_name"]),
            default_branch=str(data["default_branch"]),
            private=bool(data.get("private", False)),
            size_kb=int(data.get("size", 0)),
            description=data.get("description"),
        )

    def resolve_commit(self, ref: RepoRef, git_ref: str) -> str:
        resp = self._request(
            "GET",
            f"/repos/{ref.owner}/{ref.name}/commits/{git_ref}",
            headers={"Accept": "application/vnd.github.sha"},
        )
        if resp.status_code in (404, 422):
            raise CommitNotFound(f"Ref {git_ref!r} not found in {ref.full_name}")
        raise_for_status(resp)
        sha = resp.text.strip()
        if not _SHA_RE.match(sha):
            raise GitHubUnavailable("GitHub returned an unexpected commit id")
        return sha

    def download_tarball(
        self,
        ref: RepoRef,
        sha: str,
        *,
        dest: IO[bytes],
        max_bytes: int,
        on_progress: Callable[[int], None] | None = None,
    ) -> int:
        """Stream the gzip tarball for ``sha`` into ``dest``; returns bytes written.

        The size cap is enforced *while streaming*: Content-Length may be absent
        or wrong, so we count bytes ourselves and abort as soon as the cap is hit.
        """
        if not _SHA_RE.match(sha):
            raise CommitNotFound("Invalid commit id")
        with self._client.stream("GET", f"/repos/{ref.owner}/{ref.name}/tarball/{sha}") as resp:
            if resp.status_code == 404:
                raise CommitNotFound(f"Archive for {sha} not found")
            raise_for_status(resp)
            declared = resp.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > max_bytes:
                raise RepositoryTooLarge("Repository archive exceeds the download limit")
            written = 0
            for chunk in resp.iter_bytes(chunk_size=256 * 1024):
                written += len(chunk)
                if written > max_bytes:
                    raise RepositoryTooLarge("Repository archive exceeds the download limit")
                dest.write(chunk)
                if on_progress is not None:
                    on_progress(written)
        dest.flush()
        dest.seek(0)
        return written

    def user_can_read(self, ref: RepoRef, github_user_id: int) -> bool:
        """Whether this GitHub account may read the repository (directly, through a team
        or through its organization). Needs a token that can read the repository."""
        resp = self._request("GET", f"/user/{github_user_id}")
        if resp.status_code == 404:
            return False  # the account was deleted
        raise_for_status(resp)
        # Logins can change hands after a rename; that is why the numeric id is stored,
        # and why the answer below must be about the same id.
        login = quote(str(resp.json()["login"]), safe="")
        resp = self._request(
            "GET", f"/repos/{ref.owner}/{ref.name}/collaborators/{login}/permission"
        )
        if resp.status_code == 404:
            return False
        raise_for_status(resp)
        data: dict[str, Any] = resp.json()
        same_user = (data.get("user") or {}).get("id") == github_user_id
        return same_user and data.get("permission") in ("admin", "write", "read")

    # --- Helpers ------------------------------------------------------------------------

    def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        try:
            return self._client.request(method, url, **kwargs)
        except httpx.TimeoutException as exc:
            raise GitHubUnavailable("Timed out talking to GitHub") from exc
        except httpx.TransportError as exc:
            raise GitHubUnavailable("Network error talking to GitHub") from exc


def raise_for_status(resp: httpx.Response) -> None:
    if resp.status_code < 400:
        return
    remaining = resp.headers.get("x-ratelimit-remaining")
    if resp.status_code == 429 or (resp.status_code == 403 and remaining == "0"):
        reset = resp.headers.get("x-ratelimit-reset", "")
        retry = resp.headers.get("retry-after", "")
        wait: int | None = None
        if retry.isdigit():
            wait = int(retry)
        elif reset.isdigit():
            wait = max(1, int(reset) - int(time.time()))
        raise GitHubRateLimited("GitHub API rate limit exceeded", retry_after_s=wait)
    if resp.status_code >= 500:
        raise GitHubUnavailable(f"GitHub returned {resp.status_code}")
    # Other 4xx (bad token, legal takedown...) will not fix themselves: permanent.
    raise IngestionError(f"Unexpected GitHub response {resp.status_code}")
