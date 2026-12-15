"""Registers an embedding model and makes sure its ANN index exists.

The HNSW index is partial (``WHERE model_id = N``) and typed by an expression
cast (``embedding::vector(D)``) because the column itself is untyped (see
models.py). It therefore cannot live in a migration: N and D are only known
when a model is first used.

Index creation runs ``CREATE INDEX CONCURRENTLY`` (no write lock on
``chunk_embeddings``) in an autocommit connection, serialised across workers
with a Postgres advisory lock. A concurrent build that crashed leaves an
INVALID index behind; that case is detected and rebuilt.
"""

from __future__ import annotations

from sqlalchemy import Engine, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.modules.embeddings.models import EmbeddingModel
from app.modules.embeddings.providers import ModelSpec

log = get_logger(__name__)

HNSW_INDEX_PREFIX = "ix_chunk_embeddings_hnsw_m"
_LOCK_NAMESPACE = 0x52454D42  # "REMB": keeps our advisory lock keys apart
_LOCK = text("SELECT pg_advisory_lock(CAST(:ns AS integer), CAST(:id AS integer))")
_UNLOCK = text("SELECT pg_advisory_unlock(CAST(:ns AS integer), CAST(:id AS integer))")


def hnsw_index_name(model_id: int) -> str:
    return f"{HNSW_INDEX_PREFIX}{model_id}"


def get_model_id(session: Session, spec: ModelSpec) -> int | None:
    return session.scalar(
        select(EmbeddingModel.id).where(
            EmbeddingModel.provider == spec.provider,
            EmbeddingModel.name == spec.name,
            EmbeddingModel.dimensions == spec.dimensions,
        )
    )


def ensure_model(engine: Engine, spec: ModelSpec) -> int:
    with Session(engine) as session:
        session.execute(
            pg_insert(EmbeddingModel)
            .values(provider=spec.provider, name=spec.name, dimensions=spec.dimensions)
            .on_conflict_do_nothing(index_elements=["provider", "name", "dimensions"])
        )
        model_id = get_model_id(session, spec)
        session.commit()
    if model_id is None:  # cannot happen: inserted or already present
        raise RuntimeError(f"Embedding model {spec.label} could not be registered")
    _ensure_hnsw_index(engine, model_id, spec.dimensions)
    return model_id


def _ensure_hnsw_index(engine: Engine, model_id: int, dimensions: int) -> None:
    # model_id and dimensions are integers from our own table (CHECK-bounded),
    # so formatting them into DDL is safe; DDL cannot take bind parameters.
    model_id, dimensions = int(model_id), int(dimensions)
    name = hnsw_index_name(model_id)
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.execute(
            text("SELECT pg_advisory_lock(CAST(:ns AS integer), CAST(:id AS integer))"),
            {"ns": _LOCK_NAMESPACE, "id": model_id},
        )
        try:
            valid = conn.scalar(
                text(
                    "SELECT i.indisvalid FROM pg_class c "
                    "JOIN pg_index i ON i.indexrelid = c.oid WHERE c.relname = :name"
                ),
                {"name": name},
            )
            if valid is True:
                return
            if valid is False:  # leftover from a crashed concurrent build
                log.warning("hnsw_index_invalid_rebuilding", index=name)
                conn.execute(text(f"DROP INDEX CONCURRENTLY IF EXISTS {name}"))
            # m / ef_construction: pgvector defaults (16 / 64), stated explicitly
            # so a later tuning change is a visible diff.
            conn.execute(
                text(
                    f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON chunk_embeddings "
                    f"USING hnsw ((embedding::vector({dimensions})) vector_cosine_ops) "
                    f"WITH (m = 16, ef_construction = 64) WHERE model_id = {model_id}"
                )
            )
            log.info("hnsw_index_created", index=name, dimensions=dimensions)
        finally:
            conn.execute(
                text("SELECT pg_advisory_unlock(CAST(:ns AS integer), CAST(:id AS integer))"),
                {"ns": _LOCK_NAMESPACE, "id": model_id},
            )
