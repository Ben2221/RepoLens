"""Fixtures for tests that need a real PostgreSQL (+ pgvector).

* The schema is migrated to head once per session with Alembic (the same path
  production uses), not ``metadata.create_all`` -- so the migrations themselves
  are exercised by every integration run.
* Each test gets an app wired to the real database; tables are truncated
  afterwards so tests are independent and order does not matter.
* Redis is faked (fakeredis runs our Lua scripts) and GitHub is faked;
  Postgres is the system whose semantics we must not fake.
"""

from __future__ import annotations

from argparse import Namespace
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import fakeredis
import httpx
import pytest
from alembic import command
from alembic.config import Config
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.infra.db import create_api_engine, create_session_factory, create_sync_engine
from app.infra.rate_limit import RateLimiter
from app.main import create_app
from app.modules.ingestion.filters import FileFilter
from app.modules.ingestion.pipeline import IngestionDeps
from tests.conftest import TEST_DATABASE_URL
from tests.fakes import FakeGitHub, RecordingQueue

BACKEND_DIR = Path(__file__).resolve().parents[2]
TRUNCATE_TABLES = (
    "llm_usage",
    "message_citations",
    "messages",
    "conversations",
    "chunk_embeddings",
    "embedding_models",
    "code_chunks",
    "resolved_edges",
    "symbol_references",
    "code_symbols",
    "version_files",
    "files",
    "github_accounts",
    "ingestion_jobs",
    "repository_versions",
    "repositories",
    "refresh_tokens",
    "users",
)


def alembic_config(db_url: str) -> Config:
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "migrations"))
    cfg.cmd_opts = Namespace(x=[f"db_url={db_url}"])
    return cfg


@pytest.fixture(scope="session")
def migrated_db() -> str:
    assert TEST_DATABASE_URL is not None
    command.upgrade(alembic_config(TEST_DATABASE_URL), "head")
    return TEST_DATABASE_URL


@pytest.fixture
def db_settings(settings: Settings, migrated_db: str) -> Settings:
    # The fake embedder has no vote by default; tests of the fusion need three voters.
    return settings.model_copy(update={"database_url": migrated_db, "search_vector_weight": 1.0})


@pytest.fixture
async def engine(db_settings: Settings) -> AsyncIterator[AsyncEngine]:
    engine = create_api_engine(db_settings)
    yield engine
    async with engine.begin() as conn:
        await conn.execute(text(f"TRUNCATE {', '.join(TRUNCATE_TABLES)} CASCADE"))
    await engine.dispose()


@pytest.fixture
def session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return create_session_factory(engine)


@pytest.fixture
def sync_session_factory(
    db_settings: Settings, engine: AsyncEngine
) -> Iterator[sessionmaker[Session]]:
    # Depends on `engine` so truncation runs after the sync engine is disposed.
    sync_engine = create_sync_engine(db_settings, application_name="repolens-tests")
    yield sessionmaker(sync_engine, expire_on_commit=False)
    sync_engine.dispose()


@pytest.fixture
def fake_github() -> FakeGitHub:
    return FakeGitHub()


@pytest.fixture
def queue() -> RecordingQueue:
    return RecordingQueue()


@pytest.fixture
def ingestion_deps(
    db_settings: Settings, sync_session_factory: sessionmaker[Session], fake_github: FakeGitHub
) -> IngestionDeps:
    return IngestionDeps(
        settings=db_settings,
        session_factory=sync_session_factory,
        github_factory=lambda: fake_github,  # type: ignore[arg-type, return-value]
        file_filter=FileFilter(),
    )


@pytest.fixture
def db_app(
    db_settings: Settings,
    engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    fake_github: FakeGitHub,
    queue: RecordingQueue,
) -> FastAPI:
    app = create_app(db_settings)
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    app.state.engine = engine
    app.state.session_factory = session_factory
    app.state.redis = redis
    app.state.rate_limiter = RateLimiter(redis)
    app.state.github = fake_github
    app.state.job_queue = queue
    return app


@pytest.fixture
async def db_client(db_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=db_app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def auth_headers(client: httpx.AsyncClient, email: str = "dev@example.com") -> dict[str, str]:
    password = "correct horse battery"
    r = await client.post("/api/v1/auth/register", json={"email": email, "password": password})
    assert r.status_code == 201, r.text
    r = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    client.cookies.clear()
    return {"Authorization": f"Bearer {r.json()['access_token']}"}
