"""Chunks and embeddings: code_chunks, embedding_models, chunk_embeddings,
files.chunker_version, 'chunking'/'embedding' job stages.

Per-model HNSW indexes are NOT created here: they depend on the model's id and
dimensions and are created when a model is registered
(app/modules/embeddings/registry.py).

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-15
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects import postgresql

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CHUNK_KINDS = "'function', 'class', 'class_summary', 'module', 'section', 'text'"
OLD_STAGES = "'queued', 'resolving', 'downloading', 'processing', 'parsing', 'finalizing', 'done'"
NEW_STAGES = (
    "'queued', 'resolving', 'downloading', 'processing', 'parsing', 'chunking', 'embedding', "
    "'finalizing', 'done'"
)


def upgrade() -> None:
    op.add_column("files", sa.Column("chunker_version", sa.SmallInteger(), nullable=True))

    op.drop_constraint(op.f("ck_ingestion_jobs_stage_valid"), "ingestion_jobs", type_="check")
    op.create_check_constraint(
        op.f("ck_ingestion_jobs_stage_valid"), "ingestion_jobs", f"stage IN ({NEW_STAGES})"
    )

    op.create_table(
        "code_chunks",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("file_id", sa.BigInteger(), nullable=False),
        sa.Column("symbol_id", sa.BigInteger(), nullable=True),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("start_line", sa.Integer(), nullable=False),
        sa.Column("end_line", sa.Integer(), nullable=False),
        sa.Column("header", sa.Text(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("token_count", sa.Integer(), nullable=False),
        sa.Column("content_hash", sa.LargeBinary(), nullable=False),
        sa.Column("extra", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.CheckConstraint(f"kind IN ({CHUNK_KINDS})", name=op.f("ck_code_chunks_kind_valid")),
        sa.CheckConstraint(
            "start_line >= 1 AND end_line >= start_line",
            name=op.f("ck_code_chunks_line_range_valid"),
        ),
        sa.CheckConstraint(
            "octet_length(content_hash) = 32", name=op.f("ck_code_chunks_content_hash_sha256")
        ),
        sa.ForeignKeyConstraint(
            ["file_id"], ["files.id"], name=op.f("fk_code_chunks_file_id_files"), ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["symbol_id"],
            ["code_symbols.id"],
            name=op.f("fk_code_chunks_symbol_id_code_symbols"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_code_chunks")),
    )
    op.create_index("ix_code_chunks_file_id_start_line", "code_chunks", ["file_id", "start_line"])
    op.create_index(op.f("ix_code_chunks_symbol_id"), "code_chunks", ["symbol_id"])
    op.create_index(op.f("ix_code_chunks_content_hash"), "code_chunks", ["content_hash"])

    op.create_table(
        "embedding_models",
        sa.Column("id", sa.SmallInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("dimensions", sa.Integer(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "dimensions BETWEEN 1 AND 2000", name=op.f("ck_embedding_models_dimensions_range")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_embedding_models")),
        sa.UniqueConstraint(
            "provider",
            "name",
            "dimensions",
            name=op.f("uq_embedding_models_provider_name_dimensions"),
        ),
    )

    op.create_table(
        "chunk_embeddings",
        sa.Column("chunk_id", sa.BigInteger(), nullable=False),
        sa.Column("model_id", sa.SmallInteger(), nullable=False),
        sa.Column("embedding", Vector(), nullable=False),
        sa.ForeignKeyConstraint(
            ["chunk_id"],
            ["code_chunks.id"],
            name=op.f("fk_chunk_embeddings_chunk_id_code_chunks"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["model_id"],
            ["embedding_models.id"],
            name=op.f("fk_chunk_embeddings_model_id_embedding_models"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("chunk_id", "model_id", name=op.f("pk_chunk_embeddings")),
    )


def downgrade() -> None:
    op.drop_table("chunk_embeddings")  # also drops the runtime HNSW indexes on it
    op.drop_table("embedding_models")
    op.drop_table("code_chunks")
    op.execute(
        "UPDATE ingestion_jobs SET stage = 'parsing' WHERE stage IN ('chunking', 'embedding')"
    )
    op.drop_constraint(op.f("ck_ingestion_jobs_stage_valid"), "ingestion_jobs", type_="check")
    op.create_check_constraint(
        op.f("ck_ingestion_jobs_stage_valid"), "ingestion_jobs", f"stage IN ({OLD_STAGES})"
    )
    op.drop_column("files", "chunker_version")
