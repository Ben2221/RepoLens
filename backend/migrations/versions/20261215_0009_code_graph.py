"""Code graph: resolved edges per version.

* ``resolved_edges`` (see app/modules/graph/models.py for the missing foreign keys).
* ``repository_versions.graph_version``: resolver version that built the edges;
  NULL = not built, or out of date. Existing versions start with NULL and get their
  graph on the next sync.
* New reference kind ``use`` and new job stage ``linking``.

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-15
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

KINDS = "'import', 'call', 'inherit'"
LINKING = "'linking', "
STAGES = (
    "'queued', 'resolving', 'downloading', 'processing', 'parsing', 'chunking', 'embedding', "
    "{linking}'finalizing', 'done'"
)


def _replace_check(table: str, name: str, condition: str) -> None:
    op.drop_constraint(op.f(name), table, type_="check")
    op.create_check_constraint(op.f(name), table, condition)


def upgrade() -> None:
    op.create_table(
        "resolved_edges",
        sa.Column("id", sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column("version_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("source_file_id", sa.BigInteger(), nullable=False),
        sa.Column("source_symbol_id", sa.BigInteger(), nullable=True),
        sa.Column("target_file_id", sa.BigInteger(), nullable=False),
        sa.Column("target_symbol_id", sa.BigInteger(), nullable=True),
        sa.Column("line", sa.Integer(), nullable=False),
        sa.Column("count", sa.Integer(), nullable=False),
        sa.Column("resolution", sa.String(8), nullable=False),
        sa.CheckConstraint(
            "kind IN ('call', 'inherit', 'use', 'import')",
            name=op.f("ck_resolved_edges_kind_valid"),
        ),
        sa.CheckConstraint(
            "resolution IN ('exact', 'likely')", name=op.f("ck_resolved_edges_resolution_valid")
        ),
        sa.ForeignKeyConstraint(
            ["version_id"],
            ["repository_versions.id"],
            name=op.f("fk_resolved_edges_version_id_repository_versions"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_resolved_edges")),
    )
    op.create_index(
        "ix_resolved_edges_version_id_source_symbol_id",
        "resolved_edges",
        ["version_id", "source_symbol_id"],
    )
    op.create_index(
        "ix_resolved_edges_version_id_target_symbol_id",
        "resolved_edges",
        ["version_id", "target_symbol_id"],
    )
    op.create_index(
        "ix_resolved_edges_imports",
        "resolved_edges",
        ["version_id"],
        postgresql_where=sa.text("kind = 'import'"),
    )
    op.add_column("repository_versions", sa.Column("graph_version", sa.SmallInteger()))
    _replace_check(
        "symbol_references", "ck_symbol_references_kind_valid", f"kind IN ({KINDS}, 'use')"
    )
    _replace_check(
        "ingestion_jobs",
        "ck_ingestion_jobs_stage_valid",
        f"stage IN ({STAGES.format(linking=LINKING)})",
    )


def downgrade() -> None:
    op.execute("UPDATE ingestion_jobs SET stage = 'embedding' WHERE stage = 'linking'")
    _replace_check(
        "ingestion_jobs", "ck_ingestion_jobs_stage_valid", f"stage IN ({STAGES.format(linking='')})"
    )
    op.execute("DELETE FROM symbol_references WHERE kind = 'use'")
    _replace_check("symbol_references", "ck_symbol_references_kind_valid", f"kind IN ({KINDS})")
    op.drop_column("repository_versions", "graph_version")
    op.drop_table("resolved_edges")
