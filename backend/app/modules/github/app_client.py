"""GitHub App: proves who a user is on GitHub, and opens private repositories.

No GitHub token of a user is ever stored:

* The user signs in at GitHub once. The token from that sign-in is used for a single
  request ("who is this?") and revoked; only the numeric account id is kept.
* Private code is read with an *installation token*, made from the App's private key when
  it is needed. It is limited to one repository, read-only, lives for at most an hour and
  stays in memory.
* An installation token shows what the **App** may read, not what the **user** may read.
  ``open_repository`` therefore asks GitHub for the user's own permission every time.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx
import jwt

from app.core.config import Settings
from app.core.logging import get_logger
from app.modules.ingestion.errors import DisallowedHost, GitHubUnavailable, IngestionError
from app.modules.ingestion.github import GitHubClient, RepoRef, raise_for_status

log = get_logger(__name__)

WEB_URL = "https://github.com"
READ_ONLY = {"contents": "read", "metadata": "read"}


class AuthorizationRejectedError(IngestionError):
    """GitHub did not accept the code: expired, used before, or not ours."""

    code = "github_authorization_failed"


@dataclass(frozen=True, slots=True)
class GitHubIdentity:
    id: int
    login: str


class GitHubApp:
    """Synchronous, like ``GitHubClient``: the API calls it in a thread pool."""

    def __init__(
        self,
        *,
        slug: str,
        client_id: str,
        client_secret: str,
        private_key: str,
        redirect_uri: str,
        api_url: str = "https://api.github.com",
        timeout_s: float = 20.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._slug = slug
        self._client_id = client_id
        self._client_secret = client_secret
        self._private_key = private_key
        self._redirect_uri = redirect_uri
        self._api_url = api_url
        self._timeout_s = timeout_s
        self._transport = transport
        self._allowed_hosts = {urlsplit(api_url).hostname, urlsplit(WEB_URL).hostname}
        self._http = httpx.Client(
            base_url=api_url,
            headers={
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "RepoLens-Indexer",
            },
            timeout=httpx.Timeout(timeout_s),
            follow_redirects=True,
            max_redirects=3,
            transport=transport,
            event_hooks={"request": [self._enforce_allowed_host]},
        )
        self._app_token()  # an unusable private key should stop the start, not the first user

    def _enforce_allowed_host(self, request: httpx.Request) -> None:
        if request.url.scheme != "https" or request.url.host not in self._allowed_hosts:
            raise DisallowedHost(f"Refusing request to disallowed host {request.url.host!r}")

    def close(self) -> None:
        self._http.close()

    # --- Who is the user? ----------------------------------------------------------------

    @property
    def install_url(self) -> str:
        """Where an owner chooses the repositories that the App may read."""
        return f"{WEB_URL}/apps/{self._slug}/installations/new"

    def authorize_url(self, *, state: str, code_challenge: str) -> str:
        query = urlencode(
            {
                "client_id": self._client_id,
                "redirect_uri": self._redirect_uri,
                "state": state,
                "code_challenge": code_challenge,
                "code_challenge_method": "S256",
            }
        )
        return f"{WEB_URL}/login/oauth/authorize?{query}"

    def identify(self, *, code: str, code_verifier: str) -> GitHubIdentity:
        """Exchange the code from GitHub's redirect for the identity of the user."""
        resp = self._request(
            "POST",
            f"{WEB_URL}/login/oauth/access_token",
            headers={"Accept": "application/json"},
            data={
                "client_id": self._client_id,
                "client_secret": self._client_secret,
                "code": code,
                "redirect_uri": self._redirect_uri,
                "code_verifier": code_verifier,
            },
        )
        raise_for_status(resp)
        token = resp.json().get("access_token")  # errors come with status 200 too
        if not token:
            raise AuthorizationRejectedError("GitHub did not accept the sign-in")
        try:
            resp = self._request("GET", "/user", headers={"Authorization": f"Bearer {token}"})
            raise_for_status(resp)
            user: dict[str, Any] = resp.json()
            return GitHubIdentity(id=int(user["id"]), login=str(user["login"]))
        finally:
            self._revoke(token)

    def _revoke(self, token: str) -> None:
        try:
            self._request(
                "DELETE",
                f"/applications/{self._client_id}/token",
                auth=(self._client_id, self._client_secret),
                json={"access_token": token},
            )
        except IngestionError:
            # It was never stored, so nobody can use it; GitHub lets it expire.
            log.warning("github_token_revocation_failed")

    # --- Private repositories ----------------------------------------------------------------

    def open_repository(
        self, ref: RepoRef, *, github_user_id: int, repository_id: int | None = None
    ) -> GitHubClient | None:
        """A client for this repository only, or None if the App or the user has no access.

        The caller cannot tell which of the two it was, and should not tell the user either:
        that would reveal that a private repository exists.
        """
        app_auth = {"Authorization": f"Bearer {self._app_token()}"}
        resp = self._request("GET", f"/repos/{ref.owner}/{ref.name}/installation", headers=app_auth)
        if resp.status_code == 404:
            return None
        raise_for_status(resp)
        only: dict[str, Any] = (
            {"repositories": [ref.name]}
            if repository_id is None
            else {"repository_ids": [repository_id]}
        )
        resp = self._request(
            "POST",
            f"/app/installations/{int(resp.json()['id'])}/access_tokens",
            headers=app_auth,
            json=only | {"permissions": READ_ONLY},
        )
        suspended = resp.status_code == 403 and resp.headers.get("x-ratelimit-remaining") != "0"
        if suspended or resp.status_code in (404, 422):
            return None
        raise_for_status(resp)
        client = GitHubClient(
            api_url=self._api_url,
            token=str(resp.json()["token"]),
            timeout_s=self._timeout_s,
            transport=self._transport,
        )
        try:
            allowed = client.user_can_read(ref, github_user_id)
        except BaseException:
            client.close()
            raise
        if not allowed:
            client.close()
            return None
        return client

    # --- Helpers ---------------------------------------------------------------------------

    def _app_token(self) -> str:
        now = int(time.time())
        # One minute back: GitHub rejects tokens "from the future" if our clock is ahead.
        claims = {"iat": now - 60, "exp": now + 9 * 60, "iss": self._client_id}
        return jwt.encode(claims, self._private_key, algorithm="RS256")

    def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        try:
            return self._http.request(method, url, **kwargs)
        except httpx.TimeoutException as exc:
            raise GitHubUnavailable("Timed out talking to GitHub") from exc
        except httpx.TransportError as exc:
            raise GitHubUnavailable("Network error talking to GitHub") from exc


def create_github_app(settings: Settings) -> GitHubApp | None:
    client_secret, private_key = settings.github_app_client_secret, settings.github_app_private_key
    if not settings.github_app_enabled or client_secret is None or private_key is None:
        return None  # Settings rejects a half-configured App
    return GitHubApp(
        slug=settings.github_app_slug,
        client_id=settings.github_app_client_id,
        client_secret=client_secret.get_secret_value(),
        # An .env file holds one line per value, so line breaks may be written as \n.
        private_key=private_key.get_secret_value().replace("\\n", "\n"),
        redirect_uri=f"{settings.public_url.rstrip('/')}/github/callback",
        api_url=settings.github_api_url,
        timeout_s=settings.github_timeout_s,
    )
