"""Linking a GitHub account, private repositories, and what happens when access ends."""

from __future__ import annotations

import dataclasses
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.orm import Session, sessionmaker

from app.modules.github.app_client import GitHubIdentity
from app.modules.ingestion.access import check_private_access
from app.modules.ingestion.errors import GitHubUnavailable
from app.modules.ingestion.pipeline import IngestionDeps, run_ingestion_job
from app.shared.clock import utcnow
from tests.fakes import FakeGitHub, FakeGitHubApp, RecordingQueue
from tests.helpers import make_tarball
from tests.integration.conftest import auth_headers

pytestmark = pytest.mark.integration

API = "/api/v1"
SHA1 = "1" * 40
ALICE, MALLORY = 501, 666  # GitHub account ids
Headers = dict[str, str]


@pytest.fixture
def github_app(db_app: FastAPI, fake_github: FakeGitHub) -> FakeGitHubApp:
    app = FakeGitHubApp(fake_github)
    app.accounts = {
        "code-alice": GitHubIdentity(ALICE, "alice-gh"),
        "code-mallory": GitHubIdentity(MALLORY, "mallory-gh"),
    }
    app.readers = {"octo/secret": {ALICE}}
    fake_github.add(
        "octo/secret",
        head=SHA1,
        tarball=make_tarball({"app/main.py": b"def main():\n    return 1\n"}),
        repo_id=7,
        private=True,
    )
    db_app.state.github_app = app
    return app


@pytest.fixture
def deps(ingestion_deps: IngestionDeps, github_app: FakeGitHubApp) -> IngestionDeps:
    return dataclasses.replace(ingestion_deps, github_app=github_app)  # type: ignore[arg-type]


async def start(client: httpx.AsyncClient, headers: Headers) -> str:
    r = await client.post(f"{API}/github/authorization", headers=headers)
    assert r.status_code == 200, r.text
    return parse_qs(urlsplit(r.json()["url"]).query)["state"][0]


async def complete(
    client: httpx.AsyncClient, headers: Headers, code: str, state: str
) -> httpx.Response:
    return await client.post(
        f"{API}/github/authorization/complete",
        json={"code": code, "state": state},
        headers=headers,
    )


async def link(client: httpx.AsyncClient, headers: Headers, code: str = "code-alice") -> None:
    r = await complete(client, headers, code, await start(client, headers))
    assert r.status_code == 200, r.text


async def connect(client: httpx.AsyncClient, headers: Headers) -> httpx.Response:
    return await client.post(f"{API}/repositories", json={"url": "octo/secret"}, headers=headers)


async def test_link_and_unlink(db_client: httpx.AsyncClient, github_app: FakeGitHubApp) -> None:
    headers = await auth_headers(db_client)
    r = await db_client.get(f"{API}/github/account", headers=headers)
    assert r.json() == {"enabled": True, "login": None, "install_url": github_app.install_url}

    await link(db_client, headers)
    r = await db_client.get(f"{API}/github/account", headers=headers)
    assert r.json()["login"] == "alice-gh"

    r = await db_client.delete(f"{API}/github/account", headers=headers)
    assert r.status_code == 204
    r = await db_client.get(f"{API}/github/account", headers=headers)
    assert r.json()["login"] is None


async def test_without_an_app(db_client: httpx.AsyncClient) -> None:
    headers = await auth_headers(db_client)
    r = await db_client.get(f"{API}/github/account", headers=headers)
    assert r.json()["enabled"] is False
    r = await db_client.post(f"{API}/github/authorization", headers=headers)
    assert (r.status_code, r.json()["code"]) == (404, "github_app_not_configured")


async def test_state_of_another_user_is_rejected(
    db_client: httpx.AsyncClient, github_app: FakeGitHubApp
) -> None:
    """Otherwise an attacker could make a victim's browser link the attacker's account."""
    mallory = await auth_headers(db_client, "mallory@example.com")
    victim = await auth_headers(db_client, "victim@example.com")
    state = await start(db_client, mallory)
    for bad_state in (state, state + "x", "nonsense"):
        r = await complete(db_client, victim, "code-mallory", bad_state)
        assert (r.status_code, r.json()["code"]) == (400, "github_state_invalid")
    # An access token is signed with the same secret, but it is not a state.
    token = victim["Authorization"].removeprefix("Bearer ")
    assert (await complete(db_client, victim, "code-mallory", token)).status_code == 400


async def test_rejected_code(db_client: httpx.AsyncClient, github_app: FakeGitHubApp) -> None:
    headers = await auth_headers(db_client)
    r = await complete(db_client, headers, "used-before", await start(db_client, headers))
    assert (r.status_code, r.json()["code"]) == (400, "github_authorization_failed")


async def test_private_and_missing_repositories_look_the_same(
    db_client: httpx.AsyncClient, github_app: FakeGitHubApp
) -> None:
    unlinked = await auth_headers(db_client, "unlinked@example.com")
    mallory = await auth_headers(db_client, "mallory@example.com")
    await link(db_client, mallory, "code-mallory")
    for headers in (unlinked, mallory):
        secret = await connect(db_client, headers)
        missing = await db_client.post(
            f"{API}/repositories", json={"url": "octo/missing"}, headers=headers
        )
        for r in (secret, missing):
            assert (r.status_code, r.json()["code"]) == (404, "repository_not_found")


async def test_private_repository_until_access_ends(
    db_client: httpx.AsyncClient,
    github_app: FakeGitHubApp,
    queue: RecordingQueue,
    deps: IngestionDeps,
    sync_session_factory: sessionmaker[Session],
) -> None:
    headers = await auth_headers(db_client)
    await link(db_client, headers)
    r = await connect(db_client, headers)
    assert r.status_code == 202, r.text
    repo = r.json()["repository"]
    assert repo["private"] is True
    assert run_ingestion_job(queue.enqueued[0], deps).status == "succeeded"

    url = f"{API}/repositories/{repo['id']}"
    r = await db_client.post(
        f"{API}/conversations", json={"repository_id": repo["id"]}, headers=headers
    )
    messages = f"{API}/conversations/{r.json()['id']}/messages"
    readable = (f"{url}/tree", f"{url}/files?path=app/main.py", f"{url}/languages", messages)

    async def statuses() -> set[int]:
        return {(await db_client.get(u, headers=headers)).status_code for u in readable}

    assert await statuses() == {200}

    # GitHub is down: that is no reason to lock anybody out.
    github_app.fail_next.append(GitHubUnavailable("down"))
    assert check_private_access(sync_session_factory, deps.github_app, utcnow()) == 0
    assert await statuses() == {200}

    github_app.readers.clear()
    assert check_private_access(sync_session_factory, deps.github_app, utcnow()) == 1
    assert await statuses() == {403}
    r = await db_client.post(f"{url}/search", json={"query": "main"}, headers=headers)
    assert (r.status_code, r.json()["code"]) == (403, "repository_access_lost")
    assert (await db_client.get(url, headers=headers)).json()["access_lost_at"] is not None

    # A sync fails as well, and one after access is back opens the repository again.
    for readers, outcome, expected in ((set(), "failed", {403}), ({ALICE}, "succeeded", {200})):
        github_app.readers["octo/secret"] = readers
        r = await db_client.post(f"{url}/sync", headers=headers)
        assert r.status_code == 202
        assert run_ingestion_job(queue.enqueued[-1], deps).status == outcome
        assert await statuses() == expected

    # Linking another GitHub account must not keep the old one's rights.
    await link(db_client, headers, "code-mallory")
    assert await statuses() == {403}
    assert (await db_client.delete(url, headers=headers)).status_code == 204


async def test_private_repository_that_became_public(
    db_client: httpx.AsyncClient,
    github_app: FakeGitHubApp,
    fake_github: FakeGitHub,
    queue: RecordingQueue,
    deps: IngestionDeps,
) -> None:
    headers = await auth_headers(db_client)
    await link(db_client, headers)
    repo_id = (await connect(db_client, headers)).json()["repository"]["id"]
    github_app.readers.clear()
    repo = fake_github.repos["octo/secret"]
    repo.meta = dataclasses.replace(repo.meta, private=False)

    assert run_ingestion_job(queue.enqueued[0], deps).status == "succeeded"
    r = await db_client.get(f"{API}/repositories/{repo_id}", headers=headers)
    assert (r.json()["private"], r.json()["access_lost_at"]) == (False, None)
