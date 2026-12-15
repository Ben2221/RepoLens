"""Baseline: enable required PostgreSQL extensions.

* vector   -- pgvector, embedding storage + HNSW ANN indexes (Phase 4)
* pg_trgm  -- trigram indexes for fuzzy symbol-name lookup (Phase 5)
* citext   -- case-insensitive text for user emails (Phase 1)

Creating extensions needs elevated privileges, so it happens once here rather
than at application startup (the app's DB role should not be a superuser).

Revision ID: 0001
Revises:
Create Date: 2026-12-14
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

EXTENSIONS = ("vector", "pg_trgm", "citext")


def upgrade() -> None:
    for ext in EXTENSIONS:
        op.execute(f'CREATE EXTENSION IF NOT EXISTS "{ext}"')


def downgrade() -> None:
    for ext in reversed(EXTENSIONS):
        op.execute(f'DROP EXTENSION IF EXISTS "{ext}"')
