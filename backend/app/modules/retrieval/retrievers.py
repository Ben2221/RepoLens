"""The three first-stage retrievers. Each returns chunk ids of one repository
version, best first, with its own (incomparable) score.

* **vector** -- cosine distance on the per-model partial HNSW index.
* **fulltext** -- ``code_chunks.tsv @@ query``, each word weighted by its rarity (IDF).
* **symbol** -- trigram similarity of query identifiers to symbol names
  (GIN ``gin_trgm_ops`` index), mapped to the chunk that holds the symbol.

Every query is scoped by ``version_files.version_id`` (the tenant boundary:
the caller has already checked that the user owns the version) and by the
optional filters. Statements are hand-written SQL because two of them rely on
Postgres features the ORM does not model well (per-model index expressions,
``tsquery`` construction); every user value is a bind parameter. The only
values formatted into SQL text are integers from our own tables (model id,
dimensions), which a partial index needs as literals -- see ``vector_search``.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.parsing.service import escape_like
from app.modules.retrieval.query import Identifier


@dataclass(frozen=True, slots=True)
class SearchFilters:
    languages: tuple[str, ...] = ()
    path_prefix: str | None = None


@dataclass(frozen=True, slots=True)
class Hit:
    chunk_id: int
    score: float  # retriever-specific; higher is better
    # symbol retriever only: the chunk holds an exact definition of a query
    # identifier (qualified match for dotted identifiers, else same name).
    exact: bool = False


@dataclass(frozen=True, slots=True)
class ModelRef:
    id: int
    dimensions: int


def _filter_sql(filters: SearchFilters, params: dict[str, Any]) -> str:
    """Extra WHERE terms on ``files f``; values go into ``params``."""
    sql = ""
    if filters.languages:
        sql += " AND f.language = ANY(:languages)"
        params["languages"] = list(filters.languages)
    if filters.path_prefix:
        sql += " AND f.path LIKE :path_prefix ESCAPE '\\'"
        params["path_prefix"] = escape_like(filters.path_prefix) + "%"
    return sql


# --- Vector -----------------------------------------------------------------------

_pgvector_iterative: bool | None = None


async def supports_iterative_scan(session: AsyncSession) -> bool:
    """pgvector >= 0.8 can keep scanning the HNSW graph until enough rows pass
    the version/filter predicates; older versions stop after ``ef_search``
    candidates and can return fewer than ``limit`` rows. Checked once per
    process (setting an unknown ``hnsw.*`` parameter is an error)."""
    global _pgvector_iterative
    if _pgvector_iterative is None:
        version = await session.scalar(
            text("SELECT extversion FROM pg_extension WHERE extname = 'vector'")
        )
        parts = tuple(int(p) for p in str(version or "0").split(".")[:2] if p.isdigit())
        _pgvector_iterative = parts >= (0, 8)
    return _pgvector_iterative


async def vector_search(
    session: AsyncSession,
    *,
    version_id: uuid.UUID,
    model: ModelRef,
    vector: list[float],
    filters: SearchFilters,
    limit: int,
    ef_search: int,
) -> list[Hit]:
    # set_config(..., true) == SET LOCAL: lasts until the transaction ends.
    await session.execute(
        text("SELECT set_config('hnsw.ef_search', :v, true)"), {"v": str(max(ef_search, limit))}
    )
    if await supports_iterative_scan(session):
        # relaxed_order: results may come slightly out of order; we sort below.
        await session.execute(
            text("SELECT set_config('hnsw.iterative_scan', 'relaxed_order', true)")
        )
    # The query vector is bound as text and cast in SQL: asyncpg has no codec
    # for the pgvector type. The partial index is ``WHERE model_id = N`` on
    # ``embedding::vector(D)``.
    # The planner must *prove* the predicate when planning, which it cannot do
    # for a bind parameter under a generic prepared plan (asyncpg prepares
    # statements), so N and D are inlined. Both are ints from embedding_models.
    model_id, dims = int(model.id), int(model.dimensions)
    distance = f"e.embedding::vector({dims}) <=> CAST(CAST(:qv AS text) AS vector({dims}))"
    params: dict[str, Any] = {
        "qv": "[" + ",".join(repr(float(x)) for x in vector) + "]",
        "version_id": version_id,
        "limit": limit,
    }
    sql = (
        f"SELECT e.chunk_id, {distance} AS distance "  # noqa: S608 - ints only
        "FROM chunk_embeddings e "
        "JOIN code_chunks c ON c.id = e.chunk_id "
        "JOIN version_files vf ON vf.file_id = c.file_id "
        "JOIN files f ON f.id = c.file_id "
        f"WHERE e.model_id = {model_id} AND vf.version_id = :version_id"
        f"{_filter_sql(filters, params)} "
        f"ORDER BY {distance} LIMIT :limit"
    )
    rows = sorted(
        (await session.execute(text(sql), params)).all(), key=lambda r: (r.distance, r.chunk_id)
    )
    return [Hit(r.chunk_id, 1.0 - float(r.distance)) for r in rows]


# --- Full text ------------------------------------------------------------------------

# The query text goes through the same normalisation as the indexed text
# (repolens_code_text + English stemming), then its lexemes are OR-ed: an AND
# of every word ("how are passwords hashed") would rarely match one chunk.
# 'simple' parses the already-stemmed lexemes without stemming them again.
#
# Postgres has no corpus statistics: for ts_rank and ts_rank_cd, "request" (in every
# second chunk of a web framework) counts as much as "multipart". With an OR query that
# decides the ranking, so each lexeme is scored alone and weighted by its inverse
# document frequency *within this version and filter* (BM25's formula). ts_rank adds up
# occurrences with falling weight, which is the saturation BM25 has too. No length
# normalisation: chunks have a maximum size, and dividing by length favoured tiny ones.
# Measured effect: docs/TESTING.md and ADR-041.
#
# MATERIALIZED is essential here, not a detail. The planner expects one scored row, gets
# thousands, and would otherwise count the version's chunks again for each of them.
FULLTEXT_SQL = """
WITH lex AS MATERIALIZED (
  SELECT word_no, to_tsquery('simple', lexeme) AS term
  FROM unnest(tsvector_to_array(
    to_tsvector('english'::regconfig, repolens_code_text(:q))
  )) WITH ORDINALITY AS words(lexeme, word_no)
),
q AS (
  SELECT to_tsquery('simple', coalesce(string_agg(term::text, ' | '), '')) AS query FROM lex
),
matched AS MATERIALIZED (
  -- `|| ''` unpacks the stored, compressed vector once per chunk. Without it every use
  -- below unpacks it again, once per word of the question.
  SELECT c.id, c.tsv || ''::tsvector AS tsv
  FROM q, code_chunks c
  JOIN version_files vf ON vf.file_id = c.file_id
  JOIN files f ON f.id = c.file_id
  WHERE c.tsv @@ q.query AND vf.version_id = :version_id {filters}
),
total AS MATERIALIZED (
  SELECT count(*) AS n
  FROM code_chunks c
  JOIN version_files vf ON vf.file_id = c.file_id
  JOIN files f ON f.id = c.file_id
  WHERE vf.version_id = :version_id {filters}
),
scored AS MATERIALIZED (
  SELECT m.id, lex.word_no, ts_rank(m.tsv, lex.term) AS tf
  FROM matched m JOIN lex ON m.tsv @@ lex.term
),
weighted AS MATERIALIZED (
  SELECT d.word_no, ln(1 + (total.n - d.df + 0.5)::float8 / (d.df + 0.5)::float8) AS idf
  FROM total, (SELECT word_no, count(*) AS df FROM scored GROUP BY word_no) d
)
SELECT s.id AS chunk_id, sum(w.idf * s.tf) AS rank
FROM scored s JOIN weighted w USING (word_no)
GROUP BY s.id
ORDER BY rank DESC, s.id
LIMIT :limit
"""


async def fulltext_search(
    session: AsyncSession,
    *,
    version_id: uuid.UUID,
    query: str,
    filters: SearchFilters,
    limit: int,
) -> list[Hit]:
    params: dict[str, Any] = {"q": query, "version_id": version_id, "limit": limit}
    sql = FULLTEXT_SQL.format(filters=_filter_sql(filters, params))
    rows = (await session.execute(text(sql), params)).all()
    return [Hit(r.chunk_id, float(r.rank)) for r in rows]


# --- Symbols ----------------------------------------------------------------------------

_SYMBOL_SQL = """
WITH s AS (
  SELECT cs.id, cs.file_id, cs.start_line,
         similarity(cs.name, :name) AS sim,
         lower(cs.name) = lower(:name) AS name_exact,
         (:qualified_wanted AND (cs.qualified_name = :qualified
              OR cs.qualified_name LIKE :qualified_suffix ESCAPE '\\')) AS qualified_match
  FROM code_symbols cs
  JOIN version_files vf ON vf.file_id = cs.file_id
  JOIN files f ON f.id = cs.file_id
  WHERE vf.version_id = :version_id AND cs.name % :name {filters}
  ORDER BY qualified_match DESC, sim DESC, length(cs.name), cs.id
  LIMIT :limit
)
SELECT DISTINCT ON (s.id) s.id AS symbol_id, s.sim, s.qualified_match, s.name_exact,
       c.id AS chunk_id
FROM s
JOIN code_chunks c
  ON c.file_id = s.file_id AND c.start_line <= s.start_line AND c.end_line >= s.start_line
ORDER BY s.id, (c.symbol_id = s.id) DESC NULLS LAST, (c.kind = 'class_summary'),
         (c.end_line - c.start_line), c.start_line, c.id
"""


async def symbol_search(
    session: AsyncSession,
    *,
    version_id: uuid.UUID,
    identifiers: tuple[Identifier, ...],
    filters: SearchFilters,
    limit: int,
    similarity_threshold: float,
) -> list[Hit]:
    """Chunks holding symbols whose name is close to a query identifier.

    A symbol maps to the chunk that contains its first line, preferring the
    chunk built *for* it (``symbol_id``), then the smallest one -- a method of
    a small class lives inside the class chunk; a method of a big class has
    its own. Score: 1 for a qualified match (``Router.add`` -> ``*.Router.add``)
    plus the trigram similarity of the name (1.0 when equal, case-insensitive).
    """
    if not identifiers:
        return []
    # `%` uses the GIN trigram index with this threshold (default 0.3).
    await session.execute(
        text("SELECT set_config('pg_trgm.similarity_threshold', :t, true)"),
        {"t": str(similarity_threshold)},
    )
    best: dict[int, float] = {}
    exact: set[int] = set()
    for ident in identifiers:
        dotted = "." in ident.qualified
        params: dict[str, Any] = {
            "name": ident.name,
            "qualified_wanted": dotted,
            "qualified": ident.qualified,
            "qualified_suffix": "%." + escape_like(ident.qualified),
            "version_id": version_id,
            "limit": limit,
        }
        sql = _SYMBOL_SQL.format(filters=_filter_sql(filters, params))
        for row in (await session.execute(text(sql), params)).all():
            score = float(row.sim) + (1.0 if row.qualified_match else 0.0)
            if score > best.get(row.chunk_id, -1.0):
                best[row.chunk_id] = score
            if row.qualified_match if dotted else row.name_exact:
                exact.add(row.chunk_id)
    ranked = sorted(best.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]
    return [Hit(chunk_id, score, chunk_id in exact) for chunk_id, score in ranked]
