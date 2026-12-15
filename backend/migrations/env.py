"""Alembic environment.

Uses the synchronous psycopg driver: migrations are a one-shot batch process,
async buys nothing here. The URL comes from application settings (env vars),
or from ``-x db_url=...`` so the test suite can target a throwaway database.
"""

from __future__ import annotations

from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, pool

# Import every model module so autogenerate / `alembic check` see all tables.
import app.modules.auth.models
import app.modules.chunking.models
import app.modules.conversations.models
import app.modules.embeddings.models
import app.modules.github.models
import app.modules.graph.models
import app.modules.jobs.models
import app.modules.parsing.models
import app.modules.repositories.models  # noqa: F401
from app.core.config import get_settings
from app.infra.db import Base
from app.modules.embeddings.registry import HNSW_INDEX_PREFIX

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def _database_url() -> str:
    override = context.get_x_argument(as_dictionary=True).get("db_url")
    if override:
        return override.replace("+asyncpg", "+psycopg", 1)
    return get_settings().sync_database_url


def run_migrations_offline() -> None:
    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def include_object(
    obj: object, name: str | None, type_: str, reflected: bool, compare_to: object
) -> bool:
    """Per-embedding-model HNSW indexes are created at runtime when a model is
    registered (they depend on its id and dimensions), so autogenerate must
    not report them as drift."""
    return not (type_ == "index" and reflected and (name or "").startswith(HNSW_INDEX_PREFIX))


def run_migrations_online() -> None:
    engine = create_engine(_database_url(), poolclass=pool.NullPool)
    with engine.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
            include_object=include_object,
        )
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
