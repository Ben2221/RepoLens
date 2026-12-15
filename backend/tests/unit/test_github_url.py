import pytest

from app.modules.ingestion.errors import InvalidRepositoryUrl
from app.modules.ingestion.github import RepoRef, parse_github_url


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://github.com/fastapi/fastapi", RepoRef("fastapi", "fastapi")),
        ("https://github.com/fastapi/fastapi.git", RepoRef("fastapi", "fastapi")),
        ("https://github.com/fastapi/fastapi/", RepoRef("fastapi", "fastapi")),
        ("https://github.com/pallets/flask/tree/main/src", RepoRef("pallets", "flask")),
        ("http://www.github.com/a-b/c.d_e", RepoRef("a-b", "c.d_e")),
        ("HTTPS://GitHub.com/Owner/Repo", RepoRef("Owner", "Repo")),
        ("github.com/pallets/flask", RepoRef("pallets", "flask")),
        ("pallets/flask", RepoRef("pallets", "flask")),
        ("  pallets/flask  ", RepoRef("pallets", "flask")),
    ],
)
def test_valid_urls(raw: str, expected: RepoRef) -> None:
    assert parse_github_url(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "flask",
        "https://gitlab.com/a/b",
        "https://github.com.evil.com/a/b",  # suffix trick
        "https://evil.com/github.com/a/b",
        "https://user:pass@github.com/a/b",  # credentials
        "https://github.com:8443/a/b",  # explicit port
        "http://169.254.169.254/latest/meta-data",  # cloud metadata SSRF
        "ftp://github.com/a/b",
        "file:///etc/passwd",
        "https://github.com/a",
        "https://github.com/-bad/repo",
        "https://github.com/bad-/repo",
        "https://github.com/ba--d/repo",
        "https://github.com/" + "a" * 40 + "/repo",
        "https://github.com/owner/..",
        "https://github.com/owner/re po",
        "https://github.com/owner/repo$",
        "owner/" + "r" * 101,
    ],
)
def test_invalid_urls(raw: str) -> None:
    with pytest.raises(InvalidRepositoryUrl):
        parse_github_url(raw)
