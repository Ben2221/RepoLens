"""Parsing: code_symbols, symbol_references, files.parse_status, 'parsing' job stage.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-14
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SYMBOL_KINDS = (
    "'class', 'interface', 'struct', 'enum', 'type_alias', 'function', 'method', "
    "'constructor', 'namespace', 'macro'"
)
REFERENCE_KINDS = "'import', 'call', 'inherit'"
OLD_STAGES = "'queued', 'resolving', 'downloading', 'processing', 'finalizing', 'done'"
NEW_STAGES = "'queued', 'resolving', 'downloading', 'processing', 'parsing', 'finalizing', 'done'"


def upgrade() -> None:
    # --- files: parse bookkeeping (nullable columns: no table rewrite) ---------
    op.add_column("files", sa.Column("parse_status", sa.String(length=16), nullable=True))
    op.add_column("files", sa.Column("parser_version", sa.SmallInteger(), nullable=True))
    op.create_check_constraint(
        op.f("ck_files_parse_status_valid"),
        "files",
        "parse_status IN ('parsed', 'partial', 'failed') OR parse_status IS NULL",
    )
    op.create_check_constraint(
        op.f("ck_files_parse_status_version"),
        "files",
        "(parse_status IS NULL) = (parser_version IS NULL)",
    )

    # --- jobs: new stage -------------------------------------------------------
    op.drop_constraint(op.f("ck_ingestion_jobs_stage_valid"), "ingestion_jobs", type_="check")
    op.create_check_constraint(
        op.f("ck_ingestion_jobs_stage_valid"), "ingestion_jobs", f"stage IN ({NEW_STAGES})"
    )

    # --- code_symbols ------------------------------------------------------------
    op.create_table(
        "code_symbols",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("file_id", sa.BigInteger(), nullable=False),
        sa.Column("parent_id", sa.BigInteger(), nullable=True),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("qualified_name", sa.Text(), nullable=False),
        sa.Column("start_line", sa.Integer(), nullable=False),
        sa.Column("end_line", sa.Integer(), nullable=False),
        sa.Column("start_byte", sa.Integer(), nullable=False),
        sa.Column("end_byte", sa.Integer(), nullable=False),
        sa.Column("signature", sa.Text(), nullable=True),
        sa.Column("docstring", sa.Text(), nullable=True),
        sa.Column("extra", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.CheckConstraint(f"kind IN ({SYMBOL_KINDS})", name=op.f("ck_code_symbols_kind_valid")),
        sa.CheckConstraint(
            "start_line >= 1 AND end_line >= start_line",
            name=op.f("ck_code_symbols_line_range_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["file_id"],
            ["files.id"],
            name=op.f("fk_code_symbols_file_id_files"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["parent_id"],
            ["code_symbols.id"],
            name=op.f("fk_code_symbols_parent_id_code_symbols"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_code_symbols")),
    )
    op.create_index("ix_code_symbols_file_id_start_line", "code_symbols", ["file_id", "start_line"])
    op.create_index(op.f("ix_code_symbols_parent_id"), "code_symbols", ["parent_id"])
    op.create_index(
        "ix_code_symbols_name_trgm",
        "code_symbols",
        ["name"],
        postgresql_using="gin",
        postgresql_ops={"name": "gin_trgm_ops"},
    )

    # --- symbol_references ---------------------------------------------------------
    op.create_table(
        "symbol_references",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("file_id", sa.BigInteger(), nullable=False),
        sa.Column("source_symbol_id", sa.BigInteger(), nullable=True),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("target", sa.Text(), nullable=False),
        sa.Column("line", sa.Integer(), nullable=False),
        sa.Column("extra", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.CheckConstraint(
            f"kind IN ({REFERENCE_KINDS})", name=op.f("ck_symbol_references_kind_valid")
        ),
        sa.ForeignKeyConstraint(
            ["file_id"],
            ["files.id"],
            name=op.f("fk_symbol_references_file_id_files"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["source_symbol_id"],
            ["code_symbols.id"],
            name=op.f("fk_symbol_references_source_symbol_id_code_symbols"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_symbol_references")),
    )
    op.create_index(op.f("ix_symbol_references_file_id"), "symbol_references", ["file_id"])
    op.create_index(
        op.f("ix_symbol_references_source_symbol_id"), "symbol_references", ["source_symbol_id"]
    )


def downgrade() -> None:
    op.drop_table("symbol_references")
    op.drop_table("code_symbols")
    # Rows in the new stage would violate the old constraint.
    op.execute("UPDATE ingestion_jobs SET stage = 'processing' WHERE stage = 'parsing'")
    op.drop_constraint(op.f("ck_ingestion_jobs_stage_valid"), "ingestion_jobs", type_="check")
    op.create_check_constraint(
        op.f("ck_ingestion_jobs_stage_valid"), "ingestion_jobs", f"stage IN ({OLD_STAGES})"
    )
    op.drop_constraint(op.f("ck_files_parse_status_version"), "files", type_="check")
    op.drop_constraint(op.f("ck_files_parse_status_valid"), "files", type_="check")
    op.drop_column("files", "parser_version")
    op.drop_column("files", "parse_status")
