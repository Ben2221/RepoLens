"""Migration round-trip against a real PostgreSQL + pgvector.

upgrade head -> downgrade base -> upgrade head proves every migration is
reversible and that the downgrade path really removes what upgrade created.
"""

from __future__ import annotations

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect, text

from tests.conftest import TEST_DATABASE_URL
from tests.integration.conftest import alembic_config

pytestmark = pytest.mark.integration

EXTENSIONS = {"vector", "pg_trgm", "citext"}
TABLES = {
    "users",
    "refresh_tokens",
    "repositories",
    "repository_versions",
    "files",
    "version_files",
    "ingestion_jobs",
    "code_symbols",
    "symbol_references",
    "resolved_edges",
    "code_chunks",
    "embedding_models",
    "chunk_embeddings",
    "conversations",
    "messages",
    "message_citations",
    "llm_usage",
    "github_accounts",
}


def _snapshot(db_url: str) -> tuple[set[str], set[str]]:
    engine = create_engine(db_url.replace("+asyncpg", "+psycopg", 1))
    try:
        with engine.connect() as conn:
            exts = set(conn.execute(text("SELECT extname FROM pg_extension")).scalars())
            tables = set(inspect(conn).get_table_names()) - {"alembic_version"}
            return exts, tables
    finally:
        engine.dispose()


def test_migrations_round_trip() -> None:
    assert TEST_DATABASE_URL is not None
    cfg = alembic_config(TEST_DATABASE_URL)

    command.upgrade(cfg, "head")
    exts, tables = _snapshot(TEST_DATABASE_URL)
    assert exts >= EXTENSIONS
    assert tables >= TABLES

    command.downgrade(cfg, "base")
    exts, tables = _snapshot(TEST_DATABASE_URL)
    assert not (exts & EXTENSIONS)
    assert not (tables & TABLES)

    command.upgrade(cfg, "head")
    exts, tables = _snapshot(TEST_DATABASE_URL)
    assert exts >= EXTENSIONS
    assert tables >= TABLES
