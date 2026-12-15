"""Shared test fixtures.

Unit tests never touch real infrastructure: the app is built with test
settings and dependencies (DB/Redis probes) are overridden.

Integration tests (``@pytest.mark.integration``) need a real PostgreSQL with
pgvector. They are skipped -- loudly, with a reason in the ``-ra`` summary --
unless ``REPOLENS_TEST_DATABASE_URL`` is set. CI always sets it.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator

import fakeredis
import httpx
import pytest
from fastapi import FastAPI

from app.core.config import Settings
from app.infra.rate_limit import RateLimiter
from app.main import create_app

TEST_DATABASE_URL = os.environ.get("REPOLENS_TEST_DATABASE_URL")


@pytest.fixture
def settings() -> Settings:
    return Settings(
        env="test",
        log_json=False,
        log_level="WARNING",
        secret_key="test-secret-" + "x" * 40,
        _env_file=None,  # type: ignore[call-arg]
    )


@pytest.fixture
def fake_redis() -> fakeredis.FakeAsyncRedis:
    # fakeredis[lua] executes our Lua scripts, so the real limiter logic runs.
    return fakeredis.FakeAsyncRedis(decode_responses=True)


@pytest.fixture
def app(settings: Settings, fake_redis: fakeredis.FakeAsyncRedis) -> FastAPI:
    app = create_app(settings)
    app.state.redis = fake_redis
    app.state.rate_limiter = RateLimiter(fake_redis)
    return app


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    # ASGITransport does not run lifespan, so app.state.engine/redis are not
    # created: unit tests must override anything that would use them.
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if TEST_DATABASE_URL:
        return
    skip = pytest.mark.skip(reason="integration: REPOLENS_TEST_DATABASE_URL not set")
    for item in items:
        if "integration" in item.keywords:
            item.add_marker(skip)
