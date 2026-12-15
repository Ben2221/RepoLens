"""Incremental indexing: change report on jobs, versions protected by conversations.

* ``ingestion_jobs.changes``: what a sync changed (nullable, no table rewrite).
* ``conversations.version_id`` loses ``ON DELETE CASCADE``. Old versions are now
  garbage collected, and a mistake there must not delete somebody's
  conversations. NO ACTION (not RESTRICT) is checked after all cascades of a
  statement, so deleting a whole repository or user still works.

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-15
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

FK = "fk_conversations_version_id_repository_versions"


def _replace_fk(ondelete: str | None) -> None:
    op.drop_constraint(op.f(FK), "conversations", type_="foreignkey")
    op.create_foreign_key(
        op.f(FK), "conversations", "repository_versions", ["version_id"], ["id"], ondelete=ondelete
    )


def upgrade() -> None:
    op.add_column(
        "ingestion_jobs",
        sa.Column("changes", postgresql.JSONB(none_as_null=True), nullable=True),
    )
    _replace_fk(None)


def downgrade() -> None:
    _replace_fk("CASCADE")
    op.drop_column("ingestion_jobs", "changes")
