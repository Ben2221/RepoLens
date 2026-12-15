"""The GitHub App against mocked HTTP: identity, installation tokens, the user's own access."""

from __future__ import annotations

import json
from collections.abc import Iterator
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
import respx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from app.core.config import Settings
from app.modules.github.app_client import (
    AuthorizationRejectedError,
    GitHubApp,
    create_github_app,
)
from app.modules.ingestion.errors import GitHubRateLimited, GitHubUnavailable
from app.modules.ingestion.github import RepoRef

API = "https://api.github.com"
WEB = "https://github.com"
REF = RepoRef("octo", "secret")
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PEM = KEY.private_bytes(
    serialization.Encoding.PEM,
    serialization.PrivateFormat.PKCS8,
    serialization.NoEncryption(),
).decode()


@pytest.fixture
def github_app() -> Iterator[GitHubApp]:
    app = GitHubApp(
        slug="repolens-test",
        client_id="Iv1.client",
        client_secret="client-secret",
        private_key=PEM,
        redirect_uri="https://lens.example.com/github/callback",
    )
    yield app
    app.close()


def mock_installation() -> tuple[respx.Route, respx.Route]:
    found = respx.get(f"{API}/repos/octo/secret/installation").respond(json={"id": 77})
    token = respx.post(f"{API}/app/installations/77/access_tokens").respond(
        201, json={"token": "ghs_installation"}
    )
    return found, token


def mock_permission(permission: str, *, user_id: int = 5) -> None:
    respx.get(f"{API}/user/5").respond(json={"id": 5, "login": "dev"})
    respx.get(f"{API}/repos/octo/secret/collaborators/dev/permission").respond(
        json={"permission": permission, "user": {"id": user_id, "login": "dev"}}
    )


def test_authorize_url(github_app: GitHubApp) -> None:
    url = urlsplit(github_app.authorize_url(state="s t", code_challenge="c"))
    assert url.hostname == "github.com"
    query = parse_qs(url.query)
    assert query["state"] == ["s t"]
    assert query["code_challenge_method"] == ["S256"]
    assert query["redirect_uri"] == ["https://lens.example.com/github/callback"]


@respx.mock
def test_identify_revokes_the_token(github_app: GitHubApp) -> None:
    exchange = respx.post(f"{WEB}/login/oauth/access_token").respond(
        json={"access_token": "ghu_user"}
    )
    me = respx.get(f"{API}/user").respond(json={"id": 5, "login": "dev"})
    revoke = respx.delete(f"{API}/applications/Iv1.client/token").respond(204)

    identity = github_app.identify(code="abc", code_verifier="v")

    assert (identity.id, identity.login) == (5, "dev")
    assert parse_qs(exchange.calls[0].request.content.decode())["code_verifier"] == ["v"]
    assert me.calls[0].request.headers["authorization"] == "Bearer ghu_user"
    assert json.loads(revoke.calls[0].request.content) == {"access_token": "ghu_user"}


@respx.mock
def test_identify_survives_a_failed_revocation(github_app: GitHubApp) -> None:
    respx.post(f"{WEB}/login/oauth/access_token").respond(json={"access_token": "t"})
    respx.get(f"{API}/user").respond(json={"id": 5, "login": "dev"})
    respx.delete(f"{API}/applications/Iv1.client/token").mock(side_effect=GitHubUnavailable("x"))
    assert github_app.identify(code="abc", code_verifier="v").id == 5


@respx.mock
def test_rejected_code(github_app: GitHubApp) -> None:
    # GitHub reports this with status 200.
    respx.post(f"{WEB}/login/oauth/access_token").respond(json={"error": "bad_verification_code"})
    with pytest.raises(AuthorizationRejectedError):
        github_app.identify(code="old", code_verifier="v")


@respx.mock
def test_open_repository_uses_a_narrow_token(github_app: GitHubApp) -> None:
    found, token = mock_installation()
    mock_permission("read")
    client = github_app.open_repository(REF, github_user_id=5, repository_id=42)
    assert client is not None
    client.close()

    bearer = found.calls[0].request.headers["authorization"].removeprefix("Bearer ")
    claims = jwt.decode(bearer, KEY.public_key(), algorithms=["RS256"])
    assert claims["iss"] == "Iv1.client"
    assert claims["exp"] - claims["iat"] <= 600  # GitHub's maximum
    assert json.loads(token.calls[0].request.content) == {
        "repository_ids": [42],
        "permissions": {"contents": "read", "metadata": "read"},
    }


@respx.mock
def test_app_not_installed(github_app: GitHubApp) -> None:
    respx.get(f"{API}/repos/octo/secret/installation").respond(404)
    assert github_app.open_repository(REF, github_user_id=5) is None


@respx.mock
@pytest.mark.parametrize("status", [403, 404, 422])
def test_suspended_or_repository_not_selected(github_app: GitHubApp, status: int) -> None:
    respx.get(f"{API}/repos/octo/secret/installation").respond(json={"id": 77})
    respx.post(f"{API}/app/installations/77/access_tokens").respond(status)
    assert github_app.open_repository(REF, github_user_id=5) is None


@respx.mock
def test_app_may_read_but_user_may_not(github_app: GitHubApp) -> None:
    """The important case: an installation token says nothing about the user."""
    mock_installation()
    mock_permission("none")
    assert github_app.open_repository(REF, github_user_id=5) is None


@respx.mock
def test_login_taken_over_by_somebody_else(github_app: GitHubApp) -> None:
    mock_installation()
    mock_permission("admin", user_id=999)
    assert github_app.open_repository(REF, github_user_id=5) is None


@respx.mock
def test_deleted_github_account(github_app: GitHubApp) -> None:
    mock_installation()
    respx.get(f"{API}/user/5").respond(404)
    assert github_app.open_repository(REF, github_user_id=5) is None


@respx.mock
def test_rate_limit_is_not_lost_access(github_app: GitHubApp) -> None:
    respx.get(f"{API}/repos/octo/secret/installation").respond(json={"id": 77})
    respx.post(f"{API}/app/installations/77/access_tokens").respond(
        403, headers={"x-ratelimit-remaining": "0"}
    )
    with pytest.raises(GitHubRateLimited):
        github_app.open_repository(REF, github_user_id=5)


# --- settings ------------------------------------------------------------------------------

APP_SETTINGS = {
    "github_app_slug": "repolens-test",
    "github_app_client_id": "Iv1.client",
    "github_app_client_secret": "s",
    "github_app_private_key": PEM.replace("\n", "\\n"),  # as written in an .env file
}


def make_settings(**values: object) -> Settings:
    return Settings(_env_file=None, **values)  # type: ignore[arg-type, call-arg]


def test_created_from_settings() -> None:
    assert create_github_app(make_settings()) is None
    app = create_github_app(make_settings(**APP_SETTINGS))
    assert app is not None
    assert app.install_url == "https://github.com/apps/repolens-test/installations/new"
    app.close()


def test_unusable_key_stops_the_start() -> None:
    with pytest.raises((ValueError, jwt.PyJWTError)):
        create_github_app(make_settings(**APP_SETTINGS | {"github_app_private_key": "nonsense"}))


def test_half_configured_app_is_rejected() -> None:
    with pytest.raises(ValueError, match="must be set together"):
        make_settings(**APP_SETTINGS | {"github_app_client_secret": ""})


def test_private_code_and_hosted_models_need_consent() -> None:
    hosted = APP_SETTINGS | {"llm_provider": "anthropic"}
    with pytest.raises(ValueError, match="ALLOW_PRIVATE_CODE_TO_AI_PROVIDERS"):
        make_settings(**hosted)
    assert make_settings(**hosted, allow_private_code_to_ai_providers=True).github_app_enabled


def test_ollama_needs_consent_only_for_its_cloud_models() -> None:
    local = APP_SETTINGS | {"llm_provider": "ollama"}
    assert make_settings(**local).github_app_enabled
    for model in ("gpt-oss:120b-cloud", "kimi-k2:cloud"):
        with pytest.raises(ValueError, match="ALLOW_PRIVATE_CODE_TO_AI_PROVIDERS"):
            make_settings(**local, ollama_model=model)


def test_production_needs_https() -> None:
    production = APP_SETTINGS | {"env": "production", "secret_key": "x" * 40}
    with pytest.raises(ValueError, match="https"):
        make_settings(**production, public_url="http://lens.example.com")
