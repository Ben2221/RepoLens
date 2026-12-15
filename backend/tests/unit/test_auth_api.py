"""HTTP-layer tests for auth: validation, cookies, CSRF, rate limits, bearer auth.

The service is replaced by a fake, and the DB session by an in-memory stub, so
these run without PostgreSQL. Real DB behaviour (constraints, row locks,
rotation) is covered in tests/integration/test_auth_flow.py.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from app.core.config import Settings
from app.core.errors import UnauthorizedError
from app.core.security import create_access_token
from app.modules.auth.dependencies import get_auth_service
from app.modules.auth.models import User
from app.modules.auth.service import TokenPair

API = "/api/v1"
CSRF = {"X-Requested-With": "XMLHttpRequest"}


def make_user(**kw: Any) -> User:
    return User(
        id=kw.get("id", uuid.uuid4()),
        email=kw.get("email", "dev@example.com"),
        password_hash="x",
        display_name=kw.get("display_name", "Dev"),
        is_active=kw.get("is_active", True),
        created_at=datetime.now(UTC),
    )


class FakeAuthService:
    def __init__(self) -> None:
        self.refresh_error: UnauthorizedError | None = None
        self.logged_out: list[str] = []

    def _pair(self) -> TokenPair:
        return TokenPair("access.jwt", 900, "raw-refresh", datetime.now(UTC) + timedelta(days=1))

    async def register(self, *, email: str, password: str, display_name: str | None) -> User:
        return make_user(email=email, display_name=display_name)

    async def login(self, *, email: str, password: str) -> TokenPair:
        if password != "correct-password":
            raise UnauthorizedError("Invalid email or password", code="invalid_credentials")
        return self._pair()

    async def refresh(self, raw: str) -> TokenPair:
        if self.refresh_error:
            raise self.refresh_error
        return self._pair()

    async def logout(self, raw: str) -> None:
        self.logged_out.append(raw)


class FakeSession:
    def __init__(self, users: dict[uuid.UUID, User]) -> None:
        self.users = users
        self.info: dict[str, str] = {}

    def in_transaction(self) -> bool:
        return False

    async def get(self, _model: type, key: uuid.UUID) -> User | None:
        return self.users.get(key)


@pytest.fixture
def users() -> dict[uuid.UUID, User]:
    return {}


@pytest.fixture
def fake_service() -> FakeAuthService:
    return FakeAuthService()


@pytest.fixture
def wired_app(app: FastAPI, fake_service: FakeAuthService, users: dict[uuid.UUID, User]) -> FastAPI:
    @asynccontextmanager
    async def session_factory() -> AsyncIterator[FakeSession]:
        yield FakeSession(users)

    app.state.session_factory = session_factory
    app.dependency_overrides[get_auth_service] = lambda: fake_service
    return app


# --- register -----------------------------------------------------------------------


async def test_register_returns_201_without_secrets(
    wired_app: FastAPI, client: httpx.AsyncClient
) -> None:
    resp = await client.post(
        f"{API}/auth/register",
        json={"email": "dev@example.com", "password": "a-long-password", "display_name": " Dev "},
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["email"] == "dev@example.com"
    assert body["display_name"] == "Dev"  # whitespace stripped
    assert "password" not in resp.text


@pytest.mark.parametrize(
    "payload",
    [
        {"email": "not-an-email", "password": "a-long-password"},
        {"email": "dev@example.com", "password": "short"},
        {"email": "dev@example.com", "password": "x" * 129},
        {"email": "dev@example.com", "password": "a-long-password", "is_admin": True},
    ],
)
async def test_register_validation(
    wired_app: FastAPI, client: httpx.AsyncClient, payload: dict[str, Any]
) -> None:
    resp = await client.post(f"{API}/auth/register", json=payload)
    assert resp.status_code == 422
    assert resp.json()["code"] == "validation_error"


async def test_register_rate_limited_per_ip(
    wired_app: FastAPI, client: httpx.AsyncClient, settings: Settings
) -> None:
    payload = {"email": "dev@example.com", "password": "a-long-password"}
    for _ in range(settings.rl_register_per_ip):
        assert (await client.post(f"{API}/auth/register", json=payload)).status_code == 201
    resp = await client.post(f"{API}/auth/register", json=payload)
    assert resp.status_code == 429
    assert resp.json()["code"] == "rate_limited"
    assert int(resp.headers["retry-after"]) > 0


# --- login --------------------------------------------------------------------------


async def test_login_sets_hardened_refresh_cookie(
    wired_app: FastAPI, client: httpx.AsyncClient
) -> None:
    resp = await client.post(
        f"{API}/auth/login", json={"email": "dev@example.com", "password": "correct-password"}
    )
    assert resp.status_code == 200
    assert resp.json() == {"access_token": "access.jwt", "token_type": "bearer", "expires_in": 900}
    assert resp.headers["cache-control"] == "no-store"
    cookie = resp.headers["set-cookie"].lower()
    assert cookie.startswith("repolens_refresh=raw-refresh")
    assert "httponly" in cookie
    assert "samesite=strict" in cookie
    assert "path=/api/v1/auth" in cookie


async def test_login_wrong_password_401(wired_app: FastAPI, client: httpx.AsyncClient) -> None:
    resp = await client.post(
        f"{API}/auth/login", json={"email": "dev@example.com", "password": "nope"}
    )
    assert resp.status_code == 401
    assert resp.json()["code"] == "invalid_credentials"
    assert resp.headers["www-authenticate"] == "Bearer"


async def test_login_rate_limited_per_account(
    wired_app: FastAPI, client: httpx.AsyncClient, settings: Settings
) -> None:
    body = {"email": "Victim@Example.com", "password": "nope"}
    for _ in range(settings.rl_login_per_email):
        assert (await client.post(f"{API}/auth/login", json=body)).status_code == 401
    # Different casing of the same account shares the bucket.
    body["email"] = "victim@example.com"
    resp = await client.post(f"{API}/auth/login", json=body)
    assert resp.status_code == 429


# --- refresh / logout ---------------------------------------------------------------


async def test_refresh_requires_csrf_header(wired_app: FastAPI, client: httpx.AsyncClient) -> None:
    resp = await client.post(f"{API}/auth/refresh", headers={"Cookie": "repolens_refresh=t"})
    assert resp.status_code == 403
    assert resp.json()["code"] == "csrf_header_missing"


async def test_refresh_without_cookie_401(wired_app: FastAPI, client: httpx.AsyncClient) -> None:
    resp = await client.post(f"{API}/auth/refresh", headers=CSRF)
    assert resp.status_code == 401
    assert resp.json()["code"] == "missing_refresh_token"


async def test_refresh_success_rotates_cookie(
    wired_app: FastAPI, client: httpx.AsyncClient
) -> None:
    resp = await client.post(
        f"{API}/auth/refresh", headers={**CSRF, "Cookie": "repolens_refresh=old"}
    )
    assert resp.status_code == 200
    assert "repolens_refresh=raw-refresh" in resp.headers["set-cookie"]


async def test_refresh_failure_clears_cookie(
    wired_app: FastAPI, client: httpx.AsyncClient, fake_service: FakeAuthService
) -> None:
    fake_service.refresh_error = UnauthorizedError("reused", code="refresh_token_reused")
    resp = await client.post(
        f"{API}/auth/refresh", headers={**CSRF, "Cookie": "repolens_refresh=stolen"}
    )
    assert resp.status_code == 401
    assert resp.json()["code"] == "refresh_token_reused"
    cookie = resp.headers["set-cookie"].lower()
    assert cookie.startswith('repolens_refresh=""') or "max-age=0" in cookie


async def test_logout_revokes_and_clears(
    wired_app: FastAPI, client: httpx.AsyncClient, fake_service: FakeAuthService
) -> None:
    resp = await client.post(
        f"{API}/auth/logout", headers={**CSRF, "Cookie": "repolens_refresh=tok"}
    )
    assert resp.status_code == 204
    assert fake_service.logged_out == ["tok"]
    assert "max-age=0" in resp.headers["set-cookie"].lower()


# --- bearer auth (/me) ---------------------------------------------------------------


async def test_me_requires_token(wired_app: FastAPI, client: httpx.AsyncClient) -> None:
    resp = await client.get(f"{API}/me")
    assert resp.status_code == 401
    assert resp.json()["code"] == "missing_token"


async def test_me_rejects_garbage_token(wired_app: FastAPI, client: httpx.AsyncClient) -> None:
    resp = await client.get(f"{API}/me", headers={"Authorization": "Bearer abc.def.ghi"})
    assert resp.status_code == 401
    assert resp.json()["code"] == "invalid_token"


async def test_me_with_valid_token(
    wired_app: FastAPI,
    client: httpx.AsyncClient,
    settings: Settings,
    users: dict[uuid.UUID, User],
) -> None:
    user = make_user()
    users[user.id] = user
    token = create_access_token(user.id, settings=settings, now=datetime.now(UTC))
    resp = await client.get(f"{API}/me", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    assert resp.json()["id"] == str(user.id)


async def test_me_expired_token(
    wired_app: FastAPI,
    client: httpx.AsyncClient,
    settings: Settings,
    users: dict[uuid.UUID, User],
) -> None:
    user = make_user()
    users[user.id] = user
    past = datetime.now(UTC) - timedelta(hours=2)
    token = create_access_token(user.id, settings=settings, now=past)
    resp = await client.get(f"{API}/me", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 401
    assert resp.json()["code"] == "token_expired"


@pytest.mark.parametrize("state", ["deleted", "disabled"])
async def test_me_rejects_deleted_or_disabled_user(
    wired_app: FastAPI,
    client: httpx.AsyncClient,
    settings: Settings,
    users: dict[uuid.UUID, User],
    state: str,
) -> None:
    user = make_user(is_active=False)
    if state == "disabled":
        users[user.id] = user
    token = create_access_token(user.id, settings=settings, now=datetime.now(UTC))
    resp = await client.get(f"{API}/me", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 401
