"""Database engine, session factory and declarative base.

Design notes
------------
* The API uses an *async* engine (asyncpg) so a slow query never blocks the
  event loop. Workers and Alembic use a *sync* engine (psycopg 3) -- Celery
  tasks are synchronous, and mixing asyncio into Celery is fragile.
* Engines are created in the app lifespan (not at import time) so tests can
  build an app against a different database and nothing connects on import.
* ``statement_timeout`` is set per connection: a runaway query is cancelled by
  Postgres instead of holding a pool connection forever.
* Transactions are explicit: services call ``session.commit()``. If a request
  fails, the session is closed without commit, which rolls back.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any

from fastapi import Request
from sqlalchemy import DateTime, MetaData, create_engine, func
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.core.config import Settings

# Deterministic constraint names. Without this, Postgres auto-generates names
# and Alembic cannot reliably drop/alter constraints in later migrations.
NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class TimestampMixin:
    """created_at/updated_at set by the database clock, not app hosts' clocks."""

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


def create_api_engine(settings: Settings) -> AsyncEngine:
    return create_async_engine(
        settings.database_url,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_pre_ping=True,
        connect_args={
            "server_settings": {
                "statement_timeout": str(settings.db_statement_timeout_ms),
                "application_name": "repolens-api",
            }
        },
    )


def create_sync_engine(settings: Settings, *, application_name: str = "repolens-worker") -> Engine:
    connect_args: dict[str, Any] = {
        "options": f"-c statement_timeout={settings.db_statement_timeout_ms}",
        "application_name": application_name,
    }
    return create_engine(settings.sync_database_url, pool_pre_ping=True, connect_args=connect_args)


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    # expire_on_commit=False: objects stay usable after commit (we often return
    # them in the response), avoiding surprise lazy reloads in async code.
    return async_sessionmaker(engine, expire_on_commit=False)


async def get_db_session(request: Request) -> AsyncIterator[AsyncSession]:
    """FastAPI dependency: one session per request, always closed."""
    factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    async with factory() as session:
        yield session
