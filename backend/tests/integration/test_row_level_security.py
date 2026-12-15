"""Postgres hides other users' rows even from a query without an owner check.

The API's own checks are tested elsewhere. These tests go around them: they read whole
tables in a session bound to one user, as a query with a forgotten WHERE would.
"""

from __future__ import annotations

import uuid

import httpx
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.infra.db import APP_ROLE, Base, bind_tenant
from app.modules.auth.models import User
from app.modules.conversations.models import LLMUsage
from app.modules.github.models import GitHubAccount
from app.modules.ingestion.pipeline import IngestionDeps
from tests.fakes import FakeGitHub, RecordingQueue
from tests.integration.conftest import auth_headers
from tests.integration.test_search import indexed_repo

pytestmark = pytest.mark.integration

API = "/api/v1"
# Used before the API switches to the restricted role, and not readable after it.
BEFORE_SIGN_IN = {"users", "refresh_tokens"}
# Content without an owner column. Queries reach it by joining version_files, which is
# protected; a policy here would keep Postgres from using the search indexes (ADR-046).
REACHED_THROUGH_VERSIONS = {
    "files",
    "code_symbols",
    "symbol_references",
    "code_chunks",
    "chunk_embeddings",
    "embedding_models",
}
PROTECTED = set(Base.metadata.tables) - BEFORE_SIGN_IN - REACHED_THROUGH_VERSIONS
Factory = async_sessionmaker[AsyncSession]


async def counts(session: AsyncSession) -> dict[str, int]:
    return {
        name: await session.scalar(select(func.count()).select_from(Base.metadata.tables[name]))
        or 0
        for name in sorted(PROTECTED)
    }


@pytest.fixture
async def users(
    db_client: httpx.AsyncClient,
    session_factory: Factory,
    fake_github: FakeGitHub,
    queue: RecordingQueue,
    ingestion_deps: IngestionDeps,
) -> tuple[uuid.UUID, uuid.UUID]:
    """Alice has data; Bob has none."""
    alice = await auth_headers(db_client, "alice@example.com")
    await auth_headers(db_client, "bob@example.com")
    repo_id = await indexed_repo(db_client, alice, fake_github, queue, ingestion_deps)
    r = await db_client.post(f"{API}/conversations", json={"repository_id": repo_id}, headers=alice)
    assert r.status_code == 201, r.text
    async with session_factory() as s:
        ids = dict((await s.execute(select(User.email, User.id))).tuples().all())
        a, b = ids["alice@example.com"], ids["bob@example.com"]
        s.add(LLMUsage(user_id=a, model="m", input_tokens=1, output_tokens=1))
        s.add(GitHubAccount(user_id=a, github_user_id=1, login="alice"))
        await s.commit()
    return a, b


async def test_reads_without_owner_check(
    users: tuple[uuid.UUID, uuid.UUID], session_factory: Factory
) -> None:
    alice, bob = users
    async with session_factory() as s:
        everything = await counts(s)  # the owner of the tables is not restricted
    filled = {
        "repositories",
        "repository_versions",
        "version_files",
        "ingestion_jobs",
        "conversations",
        "llm_usage",
        "github_accounts",
    }
    assert all(everything[t] > 0 for t in filled)

    async with session_factory() as s:
        await bind_tenant(s, alice)
        assert await counts(s) == everything
        await s.commit()
        assert await counts(s) == everything  # bound again in the next transaction

    async with session_factory() as s:
        await bind_tenant(s, bob)
        assert set((await counts(s)).values()) == {0}
        await s.rollback()
        assert set((await counts(s)).values()) == {0}


async def test_connections_are_returned_without_a_user(
    users: tuple[uuid.UUID, uuid.UUID], session_factory: Factory
) -> None:
    async with session_factory() as s:
        await bind_tenant(s, users[1])
        assert await s.scalar(text("SELECT current_user")) == APP_ROLE
    async with session_factory() as s:  # very likely the same pooled connection
        assert await s.scalar(text("SELECT current_user")) != APP_ROLE


async def test_role_without_a_user_sees_nothing(
    users: tuple[uuid.UUID, uuid.UUID], session_factory: Factory
) -> None:
    async with session_factory() as s:
        await s.execute(text(f"SET LOCAL ROLE {APP_ROLE}"))
        assert set((await counts(s)).values()) == {0}


async def test_writes_for_somebody_else(
    users: tuple[uuid.UUID, uuid.UUID], session_factory: Factory
) -> None:
    alice, bob = users
    async with session_factory() as s:
        await bind_tenant(s, bob)
        s.add(LLMUsage(user_id=alice, model="m", input_tokens=1, output_tokens=1))
        with pytest.raises(DBAPIError, match="row-level security"):
            await s.flush()
        await s.rollback()
        changed = await s.execute(text("UPDATE repositories SET full_name = 'x/y' RETURNING id"))
        assert changed.all() == []


async def test_every_table_is_accounted_for(migrated_db: str, session_factory: Factory) -> None:
    """Fails for a new table without GRANT (or without policy, if it belongs to users)."""
    async with session_factory() as s:
        rows = await s.execute(
            text(
                "SELECT c.relname, c.relrowsecurity, "
                "has_table_privilege(:role, c.oid, 'SELECT') FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'public' AND c.relkind = 'r'"
            ),
            {"role": APP_ROLE},
        )
        state = {name: (rls, readable) for name, rls, readable in rows}
    assert {t for t, (rls, _) in state.items() if rls} == PROTECTED
    readable = {t for t, (_, can_read) in state.items() if can_read}
    assert readable == PROTECTED | REACHED_THROUGH_VERSIONS
