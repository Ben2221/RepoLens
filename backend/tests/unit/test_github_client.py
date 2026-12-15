import io
import time

import httpx
import pytest
import respx

from app.modules.ingestion.errors import (
    CommitNotFound,
    DisallowedHost,
    GitHubRateLimited,
    GitHubUnavailable,
    IngestionError,
    RepositoryNotFound,
    RepositoryTooLarge,
)
from app.modules.ingestion.github import GitHubClient, RepoRef

API = "https://api.github.com"
REF = RepoRef("octo", "demo")
SHA = "a" * 40

REPO_JSON = {
    "id": 42,
    "full_name": "octo/demo",
    "default_branch": "main",
    "private": False,
    "size": 1234,
    "description": "Demo",
}


@pytest.fixture
def gh() -> GitHubClient:
    return GitHubClient(api_url=API, token="ghp_secret")


@respx.mock
def test_get_repository(gh: GitHubClient) -> None:
    route = respx.get(f"{API}/repos/octo/demo").respond(json=REPO_JSON)
    meta = gh.get_repository(REF)
    assert meta.id == 42
    assert meta.default_branch == "main"
    assert meta.size_kb == 1234
    assert route.calls[0].request.headers["authorization"] == "Bearer ghp_secret"


@respx.mock
def test_get_repository_404(gh: GitHubClient) -> None:
    respx.get(f"{API}/repos/octo/demo").respond(404)
    with pytest.raises(RepositoryNotFound):
        gh.get_repository(REF)


@respx.mock
def test_rate_limit_is_transient_with_retry_after(gh: GitHubClient) -> None:
    reset = int(time.time()) + 120
    respx.get(f"{API}/repos/octo/demo").respond(
        403, headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(reset)}
    )
    with pytest.raises(GitHubRateLimited) as info:
        gh.get_repository(REF)
    assert info.value.transient
    assert info.value.retry_after_s is not None
    assert 100 <= info.value.retry_after_s <= 121


@respx.mock
def test_server_error_is_transient(gh: GitHubClient) -> None:
    respx.get(f"{API}/repos/octo/demo").respond(502)
    with pytest.raises(GitHubUnavailable) as info:
        gh.get_repository(REF)
    assert info.value.transient


@respx.mock
def test_other_4xx_is_permanent(gh: GitHubClient) -> None:
    respx.get(f"{API}/repos/octo/demo").respond(451)
    with pytest.raises(IngestionError) as info:
        gh.get_repository(REF)
    assert not info.value.transient


@respx.mock
def test_network_error_is_transient(gh: GitHubClient) -> None:
    respx.get(f"{API}/repos/octo/demo").mock(side_effect=httpx.ConnectError("boom"))
    with pytest.raises(GitHubUnavailable):
        gh.get_repository(REF)


@respx.mock
def test_resolve_commit(gh: GitHubClient) -> None:
    route = respx.get(f"{API}/repos/octo/demo/commits/main").respond(text=SHA + "\n")
    assert gh.resolve_commit(REF, "main") == SHA
    assert route.calls[0].request.headers["accept"] == "application/vnd.github.sha"


@respx.mock
def test_resolve_commit_rejects_garbage(gh: GitHubClient) -> None:
    respx.get(f"{API}/repos/octo/demo/commits/main").respond(text="<html>")
    with pytest.raises(GitHubUnavailable):
        gh.resolve_commit(REF, "main")


@respx.mock
def test_resolve_commit_missing_ref(gh: GitHubClient) -> None:
    respx.get(f"{API}/repos/octo/demo/commits/nope").respond(422)
    with pytest.raises(CommitNotFound):
        gh.resolve_commit(REF, "nope")


@respx.mock
def test_tarball_follows_redirect_without_leaking_token(gh: GitHubClient) -> None:
    respx.get(f"{API}/repos/octo/demo/tarball/{SHA}").respond(
        302, headers={"location": f"https://codeload.github.com/octo/demo/legacy.tar.gz/{SHA}"}
    )
    codeload = respx.get(f"https://codeload.github.com/octo/demo/legacy.tar.gz/{SHA}").respond(
        content=b"x" * 1000
    )
    progress: list[int] = []
    dest = io.BytesIO()
    written = gh.download_tarball(
        REF, SHA, dest=dest, max_bytes=10_000, on_progress=progress.append
    )
    assert written == 1000
    assert dest.read() == b"x" * 1000  # rewound for the reader
    assert progress[-1] == 1000
    assert "authorization" not in codeload.calls[0].request.headers


@respx.mock
def test_redirect_to_foreign_host_is_blocked(gh: GitHubClient) -> None:
    respx.get(f"{API}/repos/octo/demo/tarball/{SHA}").respond(
        302, headers={"location": "https://169.254.169.254/latest/meta-data"}
    )
    with pytest.raises(DisallowedHost):
        gh.download_tarball(REF, SHA, dest=io.BytesIO(), max_bytes=10_000)


@respx.mock
def test_tarball_cap_from_content_length(gh: GitHubClient) -> None:
    respx.get(f"{API}/repos/octo/demo/tarball/{SHA}").respond(
        content=b"x" * 50, headers={"content-length": "999999"}
    )
    with pytest.raises(RepositoryTooLarge):
        gh.download_tarball(REF, SHA, dest=io.BytesIO(), max_bytes=1000)


@respx.mock
def test_tarball_cap_while_streaming(gh: GitHubClient) -> None:
    # No trustworthy Content-Length: the cap must still hold.
    def stream(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=httpx.ByteStream(b"x" * 5000))

    respx.get(f"{API}/repos/octo/demo/tarball/{SHA}").mock(side_effect=stream)
    with pytest.raises(RepositoryTooLarge):
        gh.download_tarball(REF, SHA, dest=io.BytesIO(), max_bytes=1000)


def test_tarball_rejects_non_sha_ref(gh: GitHubClient) -> None:
    with pytest.raises(CommitNotFound):
        gh.download_tarball(REF, "main", dest=io.BytesIO(), max_bytes=10)
