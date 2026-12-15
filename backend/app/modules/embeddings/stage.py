"""Embedding stage helpers (sync, worker side).

The pipeline drives the loop; this module supplies the queries:

* :func:`select_unembedded` -- the version's chunks without a vector for the
  active model (keyset on chunk id). "Has a vector" is the resume marker, so a
  crashed or rate-limited job continues where it stopped.
* :func:`existing_vectors` -- **dedupe**: vectors already computed for the
  same embedding input (same ``content_hash``, same model) anywhere. Unchanged
  files across commits, vendored copies and re-chunked-but-identical chunks
  cost no provider call. Reusing a vector across tenants leaks nothing: it is a
  pure function of text the requesting tenant already has.
* :func:`store_embeddings` -- idempotent insert (``ON CONFLICT DO NOTHING``).
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.modules.chunking.models import CodeChunk
from app.modules.embeddings.models import ChunkEmbedding
from app.modules.repositories.models import VersionFile


@dataclass(frozen=True, slots=True)
class PendingChunk:
    id: int
    text: str  # exactly what is embedded: header + blank line + content
    content_hash: bytes
    token_count: int


def select_unembedded(
    session: Session, version_id: Any, model_id: int, *, after_id: int, limit: int
) -> list[PendingChunk]:
    has_vector = (
        select(ChunkEmbedding.chunk_id)
        .where(ChunkEmbedding.chunk_id == CodeChunk.id, ChunkEmbedding.model_id == model_id)
        .exists()
    )
    rows = session.execute(
        select(
            CodeChunk.id,
            CodeChunk.header,
            CodeChunk.content,
            CodeChunk.content_hash,
            CodeChunk.token_count,
        )
        .join(VersionFile, VersionFile.file_id == CodeChunk.file_id)
        .where(VersionFile.version_id == version_id, CodeChunk.id > after_id, ~has_vector)
        .order_by(CodeChunk.id)
        .limit(limit)
    ).all()
    return [
        PendingChunk(r.id, f"{r.header}\n\n{r.content}", bytes(r.content_hash), r.token_count)
        for r in rows
    ]


def existing_vectors(session: Session, model_id: int, hashes: set[bytes]) -> dict[bytes, Any]:
    if not hashes:
        return {}
    rows = session.execute(
        # DISTINCT ON: one vector per hash is enough (they are identical).
        select(CodeChunk.content_hash, ChunkEmbedding.embedding)
        .ext(distinct_on(CodeChunk.content_hash))
        .join(ChunkEmbedding, ChunkEmbedding.chunk_id == CodeChunk.id)
        .where(ChunkEmbedding.model_id == model_id, CodeChunk.content_hash.in_(list(hashes)))
        .order_by(CodeChunk.content_hash)
    ).all()
    return {bytes(h): vec for h, vec in rows}


def store_embeddings(session: Session, model_id: int, rows: list[tuple[int, Any]]) -> None:
    if not rows:
        return
    session.execute(
        pg_insert(ChunkEmbedding)
        .values([{"chunk_id": cid, "model_id": model_id, "embedding": vec} for cid, vec in rows])
        .on_conflict_do_nothing(index_elements=["chunk_id", "model_id"])
    )


def request_groups(
    items: list[tuple[bytes, str, int]], *, max_inputs: int, max_tokens: int
) -> Iterator[list[tuple[bytes, str, int]]]:
    """Split (hash, text, tokens) items into provider requests bounded by both
    input count and estimated tokens (providers limit both per request)."""
    group: list[tuple[bytes, str, int]] = []
    used = 0
    for item in items:
        if group and (len(group) >= max_inputs or used + item[2] > max_tokens):
            yield group
            group, used = [], 0
        group.append(item)
        used += item[2]
    if group:
        yield group


def version_embedding_stats(session: Session, version_id: Any, model_id: int) -> int:
    count = session.scalar(
        select(func.count())
        .select_from(ChunkEmbedding)
        .join(CodeChunk, CodeChunk.id == ChunkEmbedding.chunk_id)
        .join(VersionFile, VersionFile.file_id == CodeChunk.file_id)
        .where(VersionFile.version_id == version_id, ChunkEmbedding.model_id == model_id)
    )
    return int(count or 0)
