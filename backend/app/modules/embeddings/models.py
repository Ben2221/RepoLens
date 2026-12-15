"""Embedding models and per-chunk vectors (pgvector).

Why one ``embedding`` column without fixed dimensions? Different models have
different sizes (256 / 1024 / 1536). pgvector indexes need a fixed size, so
each model gets its own *partial expression* HNSW index::

    CREATE INDEX ... USING hnsw ((embedding::vector(1024)) vector_cosine_ops)
    WHERE model_id = 2

created when the model is first registered (see ``registry.py``). Queries
must use the same expression and predicate to hit it. Switching models never
mixes vectors of different spaces, and old vectors stay until garbage
collected.
"""

from __future__ import annotations

from datetime import datetime

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Integer,
    SmallInteger,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.infra.db import Base


class EmbeddingModel(Base):
    __tablename__ = "embedding_models"
    __table_args__ = (
        UniqueConstraint("provider", "name", "dimensions"),
        # pgvector's HNSW index supports at most 2000 dimensions for `vector`.
        CheckConstraint("dimensions BETWEEN 1 AND 2000", name="dimensions_range"),
    )

    id: Mapped[int] = mapped_column(SmallInteger, Identity(), primary_key=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    dimensions: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class ChunkEmbedding(Base):
    __tablename__ = "chunk_embeddings"

    chunk_id: Mapped[int] = mapped_column(
        ForeignKey("code_chunks.id", ondelete="CASCADE"), primary_key=True
    )
    # RESTRICT: a model cannot be deleted while vectors still reference it.
    model_id: Mapped[int] = mapped_column(
        ForeignKey("embedding_models.id", ondelete="RESTRICT"), primary_key=True
    )
    embedding: Mapped[list[float]] = mapped_column(Vector(), nullable=False)
