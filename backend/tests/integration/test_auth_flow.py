"""End-to-end auth behaviour against real PostgreSQL.

These cover what unit tests cannot: unique constraints, citext semantics,
row locking under concurrent refresh, and cascading deletes.
"""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.errors import UnauthorizedError
from app.modules.auth.models import RefreshToken, User
from app.modules.auth.service import AuthService

pytestmark = pytest.mark.integration

API = "/api/v1"
CSRF = {"X-Requested-With": "XMLHttpRequest"}
PASSWORD = "correct horse battery"
_COOKIE_RE = re.compile(r"repolens_refresh=([^;]*)")


def refresh_cookie(resp: httpx.Response) -> str:
    match = _COOKIE_RE.search(resp.headers.get("set-cookie", ""))
    assert match, resp.headers
    return match.group(1)


async def register_and_login(
    client: httpx.AsyncClient, email: str = "dev@example.com"
) -> tuple[str, str]:
    r = await client.post(f"{API}/auth/register", json={"email": email, "password": PASSWORD})
    assert r.status_code == 201, r.text
    r = await client.post(f"{API}/auth/login", json={"email": email, "password": PASSWORD})
    assert r.status_code == 200, r.text
    client.cookies.clear()  # send cookies explicitly so each test controls them
    return r.json()["access_token"], refresh_cookie(r)


async def do_refresh(client: httpx.AsyncClient, token: str) -> httpx.Response:
    resp = await client.post(
        f"{API}/auth/refresh", headers={**CSRF, "Cookie": f"repolens_refresh={token}"}
    )
    client.cookies.clear()
    return resp


async def test_register_login_me(db_client: httpx.AsyncClient) -> None:
    access, _ = await register_and_login(db_client)
    resp = await db_client.get(f"{API}/me", headers={"Authorization": f"Bearer {access}"})
    assert resp.status_code == 200
    assert resp.json()["email"] == "dev@example.com"
    assert resp.json()["created_at"]  # server default loaded via RETURNING


async def test_duplicate_email_is_case_insensitive(db_client: httpx.AsyncClient) -> None:
    await register_and_login(db_client, "Dev@Example.com")
    resp = await db_client.post(
        f"{API}/auth/register", json={"email": "dev@example.com", "password": PASSWORD}
    )
    assert resp.status_code == 409
    assert resp.json()["code"] == "email_taken"


async def test_unknown_email_and_wrong_password_look_identical(
    db_client: httpx.AsyncClient,
) -> None:
    await register_and_login(db_client)
    wrong_pw = await db_client.post(
        f"{API}/auth/login", json={"email": "dev@example.com", "password": "wrong password!"}
    )
    unknown = await db_client.post(
        f"{API}/auth/login", json={"email": "nobody@example.com", "password": "wrong password!"}
    )
    assert wrong_pw.status_code == unknown.status_code == 401
    strip = lambda r: {k: v for k, v in r.json().items() if k != "request_id"}  # noqa: E731
    assert strip(wrong_pw) == strip(unknown)


async def test_refresh_rotates_and_reuse_revokes_family(db_client: httpx.AsyncClient) -> None:
    _, t1 = await register_and_login(db_client)

    r = await do_refresh(db_client, t1)
    assert r.status_code == 200
    t2 = refresh_cookie(r)
    assert t2 != t1

    # Replaying the old token = theft signal -> whole family revoked.
    replay = await do_refresh(db_client, t1)
    assert replay.status_code == 401
    assert replay.json()["code"] == "refresh_token_reused"

    # ...so even the legitimate newest token is now dead.
    after = await do_refresh(db_client, t2)
    assert after.status_code == 401


async def test_other_sessions_survive_reuse_revocation(db_client: httpx.AsyncClient) -> None:
    _, device_a = await register_and_login(db_client)
    r = await db_client.post(
        f"{API}/auth/login", json={"email": "dev@example.com", "password": PASSWORD}
    )
    device_b = refresh_cookie(r)
    db_client.cookies.clear()

    assert (await do_refresh(db_client, device_a)).status_code == 200
    assert (await do_refresh(db_client, device_a)).status_code == 401  # reuse on device A
    assert (await do_refresh(db_client, device_b)).status_code == 200  # device B unaffected


async def test_logout_revokes_session(db_client: httpx.AsyncClient) -> None:
    _, token = await register_and_login(db_client)
    resp = await db_client.post(
        f"{API}/auth/logout", headers={**CSRF, "Cookie": f"repolens_refresh={token}"}
    )
    assert resp.status_code == 204
    assert (await do_refresh(db_client, token)).status_code == 401


async def test_concurrent_refresh_exactly_one_wins(
    db_client: httpx.AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    db_settings: Settings,
) -> None:
    _, token = await register_and_login(db_client)

    async def attempt() -> str:
        async with session_factory() as session:
            try:
                await AuthService(session, db_settings).refresh(token)
                return "ok"
            except UnauthorizedError as exc:
                return exc.code

    results = sorted(await asyncio.gather(attempt(), attempt()))
    # FOR UPDATE serialises them: one rotates, the other sees a revoked token.
    assert results == ["ok", "refresh_token_reused"]


async def test_expired_refresh_token_rejected(
    db_client: httpx.AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    db_settings: Settings,
) -> None:
    _, token = await register_and_login(db_client)
    future = datetime.now(UTC) + timedelta(seconds=db_settings.refresh_token_ttl_s + 1)
    async with session_factory() as session:
        service = AuthService(session, db_settings, clock=lambda: future)
        with pytest.raises(UnauthorizedError) as info:
            await service.refresh(token)
    assert info.value.code == "refresh_token_expired"


async def test_disabled_user_locked_out_immediately(
    db_client: httpx.AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    access, token = await register_and_login(db_client)
    async with session_factory() as session:
        await session.execute(update(User).values(is_active=False))
        await session.commit()

    me = await db_client.get(f"{API}/me", headers={"Authorization": f"Bearer {access}"})
    assert me.status_code == 401
    assert (await do_refresh(db_client, token)).status_code == 401
    login = await db_client.post(
        f"{API}/auth/login", json={"email": "dev@example.com", "password": PASSWORD}
    )
    assert login.status_code == 401
    assert login.json()["code"] == "account_disabled"


async def test_deleting_user_cascades_tokens(
    db_client: httpx.AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    await register_and_login(db_client)
    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(RefreshToken)) == 1
        await session.execute(delete(User))
        await session.commit()
        assert await session.scalar(select(func.count()).select_from(RefreshToken)) == 0


async def test_refresh_token_stored_only_as_hash(
    db_client: httpx.AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    _, token = await register_and_login(db_client)
    async with session_factory() as session:
        stored = await session.scalar(select(RefreshToken.token_hash))
    assert stored is not None
    assert token.encode() not in stored
    assert len(stored) == 32
