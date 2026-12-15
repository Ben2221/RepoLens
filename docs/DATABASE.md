# Database

PostgreSQL 16 with the `vector` (pgvector), `pg_trgm` and `citext` extensions.

## Current state (Phase 11)

| Migration | Content |
|---|---|
| `0001` baseline | Enables `vector`, `pg_trgm`, `citext`. |
| `0002` auth | `users`, `refresh_tokens` |
| `0003` repositories + ingestion | `repositories`, `repository_versions`, `files`, `version_files`, `ingestion_jobs` |
| `0004` parsing | `code_symbols`, `symbol_references`; `files.parse_status`, `files.parser_version`; `parsing` job stage |
| `0005` chunks + embeddings | `code_chunks`, `embedding_models`, `chunk_embeddings`; `files.chunker_version`; `chunking`/`embedding` stages |
| `0006` chunk full-text | SQL function `repolens_code_text(text)`; `code_chunks.tsv` (stored generated `tsvector`); GIN index `ix_code_chunks_tsv` |
| `0007` conversations | `conversations`, `messages`, `message_citations`, `llm_usage` |
| `0008` incremental | `ingestion_jobs.changes` (jsonb); `conversations.version_id` without `ON DELETE CASCADE` |
| `0009` code graph | `resolved_edges`; `repository_versions.graph_version`; reference kind `use`; `linking` job stage |
| `0010` private repositories + RLS | `github_accounts`; `repositories.private`, `repositories.access_lost_at`; role `repolens_app` with policies |

### Row-level security (Phase 11)

For a signed-in user, every API transaction starts by switching to the role `repolens_app` and setting
`app.user_id` (`bind_tenant` in `infra/db.py`); both end with the transaction. The role cannot log in and sees:

| Tables | Rows |
|---|---|
| `github_accounts`, `repositories`, `conversations`, `llm_usage` | the user's own |
| `ingestion_jobs`, `repository_versions`, `version_files`, `resolved_edges`, `messages`, `message_citations` | those below a visible row |
| `files`, `code_symbols`, `symbol_references`, `code_chunks`, `chunk_embeddings`, `embedding_models` | all; queries must join `version_files` (ADR-046) |
| `users`, `refresh_tokens` | none |

Workers and migrations connect as the owner of the tables, whom policies do not restrict. **A new table needs a
`GRANT`, and a policy if it belongs to users**; `test_every_table_is_accounted_for` fails otherwise. Creating the role
needs a superuser or `CREATEROLE`, and the migration needs PostgreSQL 16. Roles are not part of a dump (`deploy/restore.sh` creates it).

### Phase 2 tables

| Table | Key columns | Constraints / indexes |
|---|---|---|
| `repositories` | `owner_id`, `external_id` (GitHub numeric id), `full_name`, `default_branch`, `active_version_id` | `UNIQUE (owner_id, provider, external_id)` (also serves owner lookups); `active_version_id` FK `ON DELETE SET NULL`, added with `ALTER TABLE` (circular reference) |
| `repository_versions` | `commit_sha`, `status` (pending/ready/failed), counts, `stats` JSONB | `UNIQUE (repository_id, commit_sha)`; CHECK sha format and status |
| `files` | bigint identity id, `path`, `blob_sha` (git object id), `language`, `size_bytes`, `line_count`, `content`, `skip_reason` | `UNIQUE (repository_id, path, blob_sha)`; CHECK `(content IS NULL) = (skip_reason IS NOT NULL)` |
| `version_files` | `(version_id, file_id)` PK | index on `file_id` for reverse lookups / GC |
| `ingestion_jobs` | `status`, `stage`, `attempts` (fencing token), `run_after`, `heartbeat_at`, progress counters, `error_code` | **partial unique** `(repository_id) WHERE status IN ('queued','running')`; `(repository_id, id)` for history; CHECKs on enums |

### Phase 4 tables

| Table | Key columns | Constraints / indexes |
|---|---|---|
| `code_chunks` | bigint id, `file_id`, `symbol_id` (SET NULL), `kind`, line range, `header`, `content`, `token_count` (estimate), `content_hash` (sha256 of header + content), `extra` | CHECK kind, line range, hash length 32; `(file_id, start_line)`; `(content_hash)` for dedupe; `(symbol_id)` |
| `embedding_models` | smallint id, `provider`, `name`, `dimensions` | `UNIQUE (provider, name, dimensions)`; CHECK `dimensions BETWEEN 1 AND 2000` (HNSW limit for `vector`) |
| `chunk_embeddings` | `(chunk_id, model_id)` PK, `embedding vector` (untyped) | chunk FK CASCADE, model FK RESTRICT; **one partial HNSW index per model**, created at runtime |
| `files` (new column) | `chunker_version` smallint | NULL = not chunked; reset to NULL when the file is re-parsed |

Design notes:

* **Untyped `vector` column + partial expression index per model.**
  `CREATE INDEX CONCURRENTLY ix_chunk_embeddings_hnsw_m{id} ON chunk_embeddings USING hnsw
  ((embedding::vector(D)) vector_cosine_ops) WITH (m = 16, ef_construction = 64) WHERE model_id = {id}`
  is issued by `embeddings/registry.py` when a model is first used (advisory lock, rebuilds an
  INVALID leftover). One table serves models of any size; switching models never mixes vector
  spaces. Alembic's autogenerate ignores these indexes (`include_object` in `migrations/env.py`).
* **Queries must match the index exactly:** same cast `embedding::vector(D)`, same operator class
  (`<=>`, cosine), and `model_id = <literal>`. A *bound* model id breaks it: once a driver switches
  to a generic prepared plan (psycopg/asyncpg do after a few executions), the planner cannot prove
  `model_id = $1` implies the index predicate and falls back to a sequential scan. The model id is
  our own integer, so it is inlined. Covered by an integration test that checks `EXPLAIN`.
* **Vectors are stored per chunk, but computed once per distinct text.** The provider is only
  called for `content_hash` values that have no vector yet for that model (any repository);
  duplicates copy the existing vector. Storage is duplicated (4 bytes x dimensions per chunk),
  provider cost and latency are not. Keying the vector table by hash instead would make ANN results
  hashes that then fan out to chunks, complicating retrieval and filtered recall.
* **No unique constraint on chunk ranges.** The planned `UNIQUE (file_id, start_line, end_line,
  kind)` does not hold: parts of a split class summary share the class's range. Idempotency comes
  from re-computing a file's chunks under the job fence and applying them as a **diff keyed by
  `(file_id, content_hash)`**: unchanged text keeps its row, id and vector; new text is inserted;
  vanished text is deleted. (The first CI run caught the earlier delete-and-insert design throwing
  away vectors on every parser upgrade.)
* **Re-parsing does not delete chunks.** It resets `files.chunker_version`; chunk `symbol_id`s are
  NULL (`ON DELETE SET NULL`) until the chunking stage of the same job re-links them.
### Phase 5: full-text column

```sql
CREATE FUNCTION repolens_code_text(t text) RETURNS text IMMUTABLE ...
  -- getUserById -> "get User By Id", HTTPServer -> "HTTP Server", punctuation -> spaces
tsv tsvector GENERATED ALWAYS AS (
  setweight(to_tsvector('english', repolens_code_text(<header without "File:" etc. labels>)), 'A') ||
  setweight(to_tsvector('english', repolens_code_text(content)), 'B')) STORED NOT NULL
```

* **Generated, not written by the application:** it can never drift from `header`/`content`, and
  every existing row got it when the migration ran. Cost: the `ADD COLUMN` rewrote `code_chunks`
  under an ACCESS EXCLUSIVE lock. On a large live table the online alternative is a nullable
  column + batched backfill + trigger, then `SET NOT NULL`.
* **Header words weigh more (A) than body words (B):** the path and symbol name describe the chunk.
  The constant labels (`File:`, `Language:`, `Symbol:`, `In:`, `Section:`) are stripped so they do
  not match every chunk.
* **English stemming and stopwords** ("hashing passwords" matches `hash_password`). Non-Latin
  letters survive (`[[:alnum:]]`), but get no stemming.
* The query side calls the same function, then ORs the lexemes (`to_tsquery('simple', 'a | b')`,
  'simple' so stems are not stemmed twice) and ranks by the sum of `ts_rank(tsv, word)`
  times the word's inverse document frequency. PostgreSQL has no IDF of its own, so the query counts
  it from the matching rows of the version (ADR-041).

### Phase 3 tables

| Table | Key columns | Constraints / indexes |
|---|---|---|
| `code_symbols` | bigint identity id, `file_id`, `parent_id` (self FK), `kind`, `name`, `qualified_name`, line and byte ranges, `signature`, `docstring`, `extra` JSONB | CHECK kind, CHECK `1 <= start_line <= end_line`; `(file_id, start_line)` for outlines; GIN `gin_trgm_ops` on `name` for substring/fuzzy search; `(parent_id)` for the self-cascade |
| `symbol_references` | `file_id`, `source_symbol_id` (enclosing symbol, NULL = file level), `kind` (import/call/inherit/use), `name` (last segment), `target` (as written), `line`, `extra` JSONB | CHECK kind; `(file_id)`, `(source_symbol_id)` |
| `files` (new columns) | `parse_status` (parsed/partial/failed/NULL), `parser_version` smallint | CHECK status; CHECK both NULL or both set |

Design notes:

* **Parent ids before insert.** A batch's symbol ids are reserved with
  `SELECT nextval(...) FROM generate_series(1, n)` so parent links are known before the single
  multi-row insert. Relying on `INSERT ... RETURNING` order would work in practice but is not
  guaranteed by PostgreSQL.
* **`extra`, not `metadata`.** `metadata` is reserved by SQLAlchemy's declarative base; the API
  still exposes the field as `metadata`.
* **No index on `symbol_references.name`.** Graph resolution reads all references of a version and
  looks names up in memory, so no query needs one.
* **Trigram index is global, not per repository.** The GIN index finds candidate names across all
  tenants, then the `version_files` join filters to one version. Fine at MVP scale; if it becomes
  a hotspot, options are a composite `btree_gin (file_id, name)` index or partitioning (same
  trade-off as filtered ANN in Phase 5).

Why `files.id` is `bigint` and not UUID: it is the highest-volume table, referenced by
`version_files` (and, later, symbols/chunks); 8-byte keys keep those indexes small, and file ids
are never exposed alone in the API (always repository + path).

Why `content` lives in Postgres: TOAST compresses large text transparently, and keeping source in
the same database lets chunking/FTS read it transactionally. An object store becomes worthwhile
only at much larger scale.

### resolved_edges (Phase 9)

| Column | Meaning |
|---|---|
| `version_id` | FK to `repository_versions`, `ON DELETE CASCADE` |
| `kind` | `call`, `use`, `inherit`, `import` |
| `source_file_id`, `source_symbol_id` | Where the reference is written; symbol NULL = top level of the file |
| `target_file_id`, `target_symbol_id` | What it means; symbol NULL = the file (imports) |
| `line`, `count` | First occurrence, number of occurrences (repeated references are one row) |
| `resolution` | `exact` or `likely` (ADR-039). Unresolved references are counted, not stored |

* **No foreign keys to files and symbols** (ADR-040). `repository_versions.graph_version` says whether a
  version's edges are valid: NULL means not built, or a file was parsed again since.
* **Indexes:** `(version_id, source_symbol_id)`, `(version_id, target_symbol_id)`, and `(version_id)
  WHERE kind = 'import'` for the folder diagram.

### users

| Column | Type | Notes |
|---|---|---|
| `id` | uuid PK | UUIDv7 (time-ordered, see ADR-013) |
| `email` | citext UNIQUE | Case-insensitive uniqueness |
| `password_hash` | text | argon2id encoded hash |
| `display_name` | varchar(100) null | |
| `is_active` | bool default true | Disabling locks the user out immediately |
| `created_at`, `updated_at` | timestamptz default now() | Database clock |

### refresh_tokens

| Column | Type | Notes |
|---|---|---|
| `id` | uuid PK | UUIDv7 |
| `user_id` | uuid FK users ON DELETE CASCADE, indexed | |
| `family_id` | uuid, indexed | One family per login session; revoked as a unit |
| `token_hash` | bytea(32) UNIQUE | SHA-256 of the opaque token; the raw token is never stored |
| `expires_at` | timestamptz | |
| `revoked_at` | timestamptz null | Set on rotation, logout or reuse detection |
| `replaced_by_id` | uuid FK refresh_tokens ON DELETE SET NULL | Rotation chain, for auditing |
| `created_at` | timestamptz default now() | |

Index rationale: `token_hash` (unique) serves the refresh lookup; `family_id` serves
"revoke all tokens of this session"; `user_id` serves the cascade delete and future "sessions" UI.

Tables are introduced by the phase that first needs them, so every table ships with the code and
tests that use it.

### conversations, messages, message_citations, llm_usage (Phase 6)

| Table | Main columns | Notes |
|---|---|---|
| `conversations` | `user_id`, `repository_id`, `version_id`, `title` | User and repository FKs `ON DELETE CASCADE`; the version FK has no action, so deleting a version cannot delete a conversation (the whole repository can still be deleted: the check runs after the cascades). Pinned to a version, so old answers keep correct line numbers after a sync |
| `messages` | `conversation_id`, `role`, `content`, `status`, `error_code`, `stop_reason`, `model`, `prompt_version`, `input_tokens`, `output_tokens`, `invalid_citations`, `retrieval` (jsonb) | `retrieval` records the search query and the sources the model saw, to debug an answer later |
| `message_citations` | PK `(message_id, label)`, `chunk_id` null, `path`, `start_line`, `end_line`, `symbol` | Location is copied: re-chunking deletes chunks (`chunk_id` becomes NULL), the citation still works |
| `llm_usage` | `user_id`, `created_at`, `model`, `input_tokens`, `output_tokens` | Append-only, not linked to messages: deleting a conversation does not refund the daily budget |

Partial unique index `messages (conversation_id) WHERE status = 'streaming'`: at most one answer in
progress per conversation, also when two API processes race.

## Target schema

```mermaid
erDiagram
  users ||--o{ refresh_tokens : has
  users ||--o{ repositories : owns
  users ||--o{ conversations : has
  users ||--o{ llm_usage : spends
  repositories ||--o{ repository_versions : has
  repositories ||--o{ ingestion_jobs : has
  repositories ||--o{ files : contains
  repository_versions ||--o{ version_files : includes
  files ||--o{ version_files : "linked by"
  files ||--o{ code_symbols : defines
  files ||--o{ code_chunks : split_into
  files ||--o{ symbol_references : emits
  code_symbols ||--o{ code_symbols : parent_of
  code_symbols ||--o{ code_chunks : covers
  code_chunks ||--o{ chunk_embeddings : embedded_as
  embedding_models ||--o{ chunk_embeddings : produced
  repository_versions ||--o{ resolved_edges : has
  code_symbols ||--o{ resolved_edges : "source/target"
  conversations ||--o{ messages : has
  messages ||--o{ message_citations : cites
  code_chunks ||--o{ message_citations : "cited by"
```

| Table | Phase | Purpose |
|---|---|---|
| `users`, `refresh_tokens` | 1 | Accounts; hashed refresh tokens with rotation families |
| `repositories` | 2 | Owned by a user; points to its `active_version_id` |
| `repository_versions` | 2 | One row per indexed commit SHA |
| `ingestion_jobs` | 2 | Job state machine (source of truth, not Celery's result backend) |
| `files` | 2 | Content-addressed: unique `(repository_id, path, blob_sha)` |
| `version_files` | 2 | Many-to-many link: which file rows make up a version |
| `code_symbols` | 3 | Functions, classes, methods with line ranges and parent |
| `symbol_references` | 3 | Raw, unresolved references emitted by a file (calls, imports, inheritance) |
| `code_chunks` | 4 | Retrieval units with metadata and `tsvector` |
| `embedding_models`, `chunk_embeddings` | 4 | Vectors keyed by `(chunk_id, model_id)` |
| `conversations`, `messages`, `message_citations` | 6 | Chat history, pinned to a version |
| `llm_usage` | 6 | Tokens spent per user, for the daily budget |
| `resolved_edges` | 9 | Per-version resolved graph, with `resolution` = exact / likely |

## Key design points

**Content addressing (ADR-004).** Symbols, chunks, embeddings and references hang off `files`
rows identified by git blob SHA. An unchanged file in a new commit reuses its existing row, so
incremental indexing is a set difference of hashes.

**Tenant isolation.** Every query enters through `repositories.owner_id`. Public repositories are
not shared across users in the MVP. Resources belonging to another user return 404.

**Two-layer graph.** `symbol_references` is immutable per file; `resolved_edges` is computed per
version because resolution depends on the other files in that version: after a commit that only
touches `repo.py`, an unchanged call in `service.py` can mean another function.

## Constraints and cascades

| Constraint | Purpose |
|---|---|
| `UNIQUE (owner_id, provider, gh_owner, gh_name)` on repositories | No duplicate connections |
| `UNIQUE (repository_id, commit_sha)` on versions | Idempotent version creation |
| `UNIQUE (repository_id, path, blob_sha)` on files | Content-addressing key |
| Partial `UNIQUE (repository_id) WHERE status IN ('queued','running')` on jobs | At most one active job per repository |
| `ON DELETE CASCADE` below `repositories` | Deleting a repository removes its data (run as a background job) |
| `ON DELETE RESTRICT` on `embedding_models` | Cannot drop a model that still has vectors |
| `CHECK` constraints for enum-like text columns | Easier to evolve than native ENUM types |

## Indexing strategy

| Index | Query served |
|---|---|
| `repositories (owner_id)` | Dashboard listing |
| `files (repository_id, blob_sha)` | Incremental diff |
| `version_files (file_id)` | Garbage collection reverse lookup |
| `code_symbols (file_id, start_line)`, GIN trigram on `name` | File outline; symbol substring / fuzzy identifier match |
| GIN on `code_chunks.tsv` | Full-text search |
| HNSW partial expression index per embedding model (runtime-created) | Approximate nearest neighbour search |
| `code_chunks (content_hash)` | Embedding dedupe lookup |
| `resolved_edges (version_id, source_symbol_id)` and `(version_id, target_symbol_id)` | Outgoing / incoming traversal |
| `conversations (user_id, id)`, `messages (conversation_id, id)` | Keyset pagination (UUIDv7 ids are time-ordered) |
| `llm_usage (user_id, created_at)` | Tokens spent in the last 24 hours |

Filtered ANN recall (HNSW filters *after* the index scan): Phase 5 enables pgvector iterative scans
(`relaxed_order`, pgvector >= 0.8) and `ef_search = 100`. With many repositories, the remaining
options are partitioning `chunk_embeddings` by repository or per-tenant partial indexes. Full-text
has the same shape: the GIN index finds matches in all repositories, then the version join filters
them, which costs more for common words in a large multi-tenant table (measured by `eval.load`).

## Migration strategy

* Alembic, one migration per schema change; autogenerate output is always reviewed.
* Constraint names are deterministic (naming convention in `app/infra/db.py`) so later migrations
  can reference them.
* Breaking changes use expand / migrate / contract across releases.
* Large indexes use `CREATE INDEX CONCURRENTLY` in an autocommit block.
* Migrations run as a one-shot job before the API starts (Compose `migrate` service), never inside
  API startup, to avoid races between replicas.
* CI runs `upgrade head -> downgrade base -> upgrade head` and `alembic check` (model drift).
