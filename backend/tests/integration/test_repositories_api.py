"""Repository API against real Postgres with a fake GitHub and a recording queue."""

from __future__ import annotations

import httpx
import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.modules.ingestion.errors import GitHubRateLimited
from app.modules.ingestion.pipeline import IngestionDeps, run_ingestion_job
from tests.fakes import FakeGitHub, RecordingQueue
from tests.helpers import make_tarball
from tests.integration.conftest import auth_headers

pytestmark = pytest.mark.integration

API = "/api/v1"
SHA1 = "1" * 40


@pytest.fixture
def demo(fake_github: FakeGitHub) -> FakeGitHub:
    fake_github.add(
        "octo/demo",
        head=SHA1,
        tarball=make_tarball(
            {
                "README.md": b"# Demo\n",
                "app/main.py": b"def main():\n    return 1\n",
                "logo.png": b"\x89PNG\r\n",
            }
        ),
        repo_id=101,
    )
    return fake_github


async def connect(client: httpx.AsyncClient, headers: dict[str, str], url: str) -> httpx.Response:
    return await client.post(f"{API}/repositories", json={"url": url}, headers=headers)


async def test_connect_returns_202_and_enqueues_job(
    db_client: httpx.AsyncClient, demo: FakeGitHub, queue: RecordingQueue
) -> None:
    headers = await auth_headers(db_client)
    resp = await connect(db_client, headers, "https://github.com/octo/demo")
    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert body["repository"]["full_name"] == "octo/demo"
    assert body["repository"]["html_url"] == "https://github.com/octo/demo"
    assert body["repository"]["active_version"] is None
    assert body["job"]["status"] == "queued"
    assert [str(j) for j in queue.enqueued] == [body["job"]["id"]]


@pytest.mark.parametrize(
    ("url", "status", "code"),
    [
        ("https://gitlab.com/a/b", 422, "invalid_repository_url"),
        ("https://github.com/octo/missing", 404, "repository_not_found"),
    ],
)
async def test_connect_errors(
    db_client: httpx.AsyncClient, demo: FakeGitHub, url: str, status: int, code: str
) -> None:
    headers = await auth_headers(db_client)
    resp = await connect(db_client, headers, url)
    assert resp.status_code == status
    assert resp.json()["code"] == code


async def test_private_and_oversized_rejected(
    db_client: httpx.AsyncClient, fake_github: FakeGitHub
) -> None:
    fake_github.add("octo/secret", head=SHA1, tarball=b"", repo_id=7, private=True)
    fake_github.add("octo/huge", head=SHA1, tarball=b"", repo_id=8, size_kb=10**9)
    headers = await auth_headers(db_client)
    assert (await connect(db_client, headers, "octo/secret")).json()["code"] == (
        "private_repository_unsupported"
    )
    assert (await connect(db_client, headers, "octo/huge")).json()["code"] == (
        "repository_too_large"
    )


async def test_github_outage_is_503_with_retry_after(
    db_client: httpx.AsyncClient, demo: FakeGitHub
) -> None:
    headers = await auth_headers(db_client)
    demo.fail_next.append(GitHubRateLimited("limited", retry_after_s=60))
    resp = await connect(db_client, headers, "octo/demo")
    assert resp.status_code == 503
    assert resp.headers["retry-after"] == "60"


async def test_duplicate_connect_is_409(db_client: httpx.AsyncClient, demo: FakeGitHub) -> None:
    headers = await auth_headers(db_client)
    assert (await connect(db_client, headers, "octo/demo")).status_code == 202
    # Different spelling of the same repository: identity is GitHub's numeric id.
    resp = await connect(db_client, headers, "https://github.com/OCTO/demo.git")
    assert resp.status_code == 409
    assert resp.json()["code"] == "repository_already_connected"


async def test_two_users_can_connect_same_repo_independently(
    db_client: httpx.AsyncClient, demo: FakeGitHub
) -> None:
    alice = await auth_headers(db_client, "alice@example.com")
    bob = await auth_headers(db_client, "bob@example.com")
    assert (await connect(db_client, alice, "octo/demo")).status_code == 202
    assert (await connect(db_client, bob, "octo/demo")).status_code == 202


async def test_tenant_isolation(db_client: httpx.AsyncClient, demo: FakeGitHub) -> None:
    alice = await auth_headers(db_client, "alice@example.com")
    bob = await auth_headers(db_client, "bob@example.com")
    body = (await connect(db_client, alice, "octo/demo")).json()
    repo_id, job_id = body["repository"]["id"], body["job"]["id"]

    for path in (
        f"/repositories/{repo_id}",
        f"/repositories/{repo_id}/tree",
        f"/repositories/{repo_id}/jobs",
        f"/jobs/{job_id}",
    ):
        resp = await db_client.get(f"{API}{path}", headers=bob)
        assert resp.status_code == 404, path
    assert (await db_client.delete(f"{API}/repositories/{repo_id}", headers=bob)).status_code == 404
    assert (await db_client.get(f"{API}/repositories", headers=bob)).json()["items"] == []


async def test_requires_auth(db_client: httpx.AsyncClient) -> None:
    assert (await db_client.get(f"{API}/repositories")).status_code == 401


async def test_quota(db_client: httpx.AsyncClient, fake_github: FakeGitHub, db_app: object) -> None:
    db_app.state.settings = db_app.state.settings.model_copy(  # type: ignore[attr-defined]
        update={"max_repositories_per_user": 2}
    )
    for i in range(3):
        fake_github.add(f"octo/r{i}", head=SHA1, tarball=b"", repo_id=1000 + i)
    headers = await auth_headers(db_client)
    assert (await connect(db_client, headers, "octo/r0")).status_code == 202
    assert (await connect(db_client, headers, "octo/r1")).status_code == 202
    resp = await connect(db_client, headers, "octo/r2")
    assert resp.status_code == 403
    assert resp.json()["code"] == "repository_quota_exceeded"


async def test_pagination(db_client: httpx.AsyncClient, fake_github: FakeGitHub) -> None:
    for i in range(5):
        fake_github.add(f"octo/p{i}", head=SHA1, tarball=b"", repo_id=2000 + i)
    headers = await auth_headers(db_client)
    for i in range(5):
        assert (await connect(db_client, headers, f"octo/p{i}")).status_code == 202

    seen: list[str] = []
    cursor = None
    while True:
        params = {"limit": 2} | ({"cursor": cursor} if cursor else {})
        page = (await db_client.get(f"{API}/repositories", params=params, headers=headers)).json()
        seen += [r["full_name"] for r in page["items"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert seen == [f"octo/p{i}" for i in reversed(range(5))]  # newest first, no dups

    bad = await db_client.get(f"{API}/repositories", params={"cursor": "nope"}, headers=headers)
    assert bad.status_code == 400
    assert bad.json()["code"] == "invalid_cursor"


async def test_sync_conflicts_while_job_active(
    db_client: httpx.AsyncClient, demo: FakeGitHub
) -> None:
    headers = await auth_headers(db_client)
    repo_id = (await connect(db_client, headers, "octo/demo")).json()["repository"]["id"]
    resp = await db_client.post(f"{API}/repositories/{repo_id}/sync", headers=headers)
    assert resp.status_code == 409
    assert resp.json()["code"] == "job_already_active"


async def test_content_endpoints_after_ingestion(
    db_client: httpx.AsyncClient,
    demo: FakeGitHub,
    queue: RecordingQueue,
    ingestion_deps: IngestionDeps,
) -> None:
    headers = await auth_headers(db_client)
    repo_id = (await connect(db_client, headers, "octo/demo")).json()["repository"]["id"]

    not_ready = await db_client.get(f"{API}/repositories/{repo_id}/tree", headers=headers)
    assert not_ready.status_code == 409
    assert not_ready.json()["code"] == "repository_not_ready"

    assert run_ingestion_job(queue.enqueued[0], ingestion_deps).status == "succeeded"

    repo = (await db_client.get(f"{API}/repositories/{repo_id}", headers=headers)).json()
    assert repo["active_version"]["commit_sha"] == SHA1
    assert repo["latest_job"]["status"] == "succeeded"

    tree = (await db_client.get(f"{API}/repositories/{repo_id}/tree", headers=headers)).json()
    entries = {e["path"]: e for e in tree["entries"]}
    assert set(entries) == {"README.md", "app/main.py", "logo.png"}
    assert entries["logo.png"]["skip_reason"] == "binary"

    f = await db_client.get(
        f"{API}/repositories/{repo_id}/files", params={"path": "app/main.py"}, headers=headers
    )
    assert f.status_code == 200
    assert f.json()["content"] == "def main():\n    return 1\n"
    assert f.json()["line_count"] == 2

    for evil in ("../../etc/passwd", "/etc/passwd", "app/../app/main.py"):
        r = await db_client.get(
            f"{API}/repositories/{repo_id}/files", params={"path": evil}, headers=headers
        )
        assert r.status_code == 404

    langs = (await db_client.get(f"{API}/repositories/{repo_id}/languages", headers=headers)).json()
    assert {lang["language"] for lang in langs["languages"]} == {"python", "markdown"}
    assert langs["skipped"]["binary"] == 1


async def test_delete_cascades(
    db_client: httpx.AsyncClient,
    demo: FakeGitHub,
    queue: RecordingQueue,
    ingestion_deps: IngestionDeps,
    sync_session_factory: sessionmaker[Session],
) -> None:
    from sqlalchemy import func, select

    from app.modules.repositories.models import File

    headers = await auth_headers(db_client)
    repo_id = (await connect(db_client, headers, "octo/demo")).json()["repository"]["id"]
    run_ingestion_job(queue.enqueued[0], ingestion_deps)

    resp = await db_client.delete(f"{API}/repositories/{repo_id}", headers=headers)
    assert resp.status_code == 204
    with sync_session_factory() as s:
        assert s.scalar(select(func.count()).select_from(File)) == 0
    assert (
        await db_client.get(f"{API}/repositories/{repo_id}", headers=headers)
    ).status_code == 404
