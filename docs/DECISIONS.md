# Architecture Decision Records

Format: context, decision, alternatives, consequences. Status is Accepted unless noted.

## ADR-001: Modular monolith

* **Context:** Single developer/team, one database, no independent scaling needs.
* **Decision:** One FastAPI app + one worker image from the same codebase, organized as feature modules.
* **Alternatives:** Microservices (network failures, distributed transactions, ops overhead for no current benefit).
* **Consequences:** Simple deploy and debugging; boundaries enforced by convention and review.

## ADR-002: PostgreSQL + pgvector as the only datastore

* **Context:** Need relational data, full-text search, vectors and a graph with tenant-scoped joins.
* **Decision:** PostgreSQL 16 with pgvector, pg_trgm, citext. Graph edges in relational tables.
* **Alternatives:** Dedicated vector DB (Qdrant/Weaviate) - second system to keep consistent;
  Neo4j - unjustified at this scale; graph traversals are bounded-depth recursive CTEs.
* **Consequences:** Transactions span vectors and metadata; filtered-ANN recall must be measured.

## ADR-003: Celery + Redis for background jobs; job state in Postgres

* **Context:** Ingestion is long-running, must be retryable and observable.
* **Decision:** Celery with a Redis broker. Postgres `ingestion_jobs` is the source of truth;
  duplicate execution prevented by a partial unique index + advisory lock + idempotent steps.
* **Alternatives:** arq (async-native, smaller ecosystem); Postgres `SKIP LOCKED` queue (fewer
  moving parts, very defensible). Celery chosen per project brief and ecosystem maturity.
* **Consequences:** Workers use sync SQLAlchemy; Windows hosts run workers in containers.

## ADR-004: Content-addressed file storage

* **Context:** Incremental re-indexing must avoid reprocessing unchanged files.
* **Decision:** `files` keyed by `(repository_id, path, git_blob_sha)`; versions link to files via
  `version_files`. Symbols/chunks/embeddings attach to `files`.
* **Alternatives:** Per-version copies (simple, but re-index = full reprocess); diff via the GitHub
  compare API (network-dependent, truncation limits).
* **Consequences:** Incremental indexing becomes a hash set difference; old versions stay
  queryable; retrieval needs one extra join.

## ADR-005: Async API engine, sync worker engine

* **Decision:** asyncpg for FastAPI; psycopg 3 (sync) for Alembic and Celery.
* **Why:** Non-blocking request handling; avoids running asyncio inside Celery tasks.

## ADR-006: RFC 9457 problem details for all errors

* **Decision:** Every error is `application/problem+json` with a stable `code` and the `request_id`.
* **Why:** One client-side error path; codes are a stable contract while messages can change.

## ADR-007: Pure ASGI middleware for request context

* **Decision:** Request-id/access-log middleware implemented as raw ASGI, not `BaseHTTPMiddleware`.
* **Why:** `BaseHTTPMiddleware` interferes with streaming responses (needed for SSE answers) and
  adds per-request overhead.

## ADR-008: Liveness vs readiness

* **Decision:** `/health/live` never checks dependencies; `/health/ready` checks Postgres and Redis
  concurrently with a timeout.
* **Why:** A database outage should take instances out of rotation, not restart them in a loop.

## ADR-009: Migrations as a one-shot job

* **Decision:** Alembic runs in a dedicated `migrate` container before the API starts.
* **Why:** Running migrations on API startup races when multiple replicas boot simultaneously.

## ADR-013: UUIDv7 primary keys

* **Context:** Need non-enumerable, globally unique IDs that also index well.
* **Decision:** UUIDv7 (RFC 9562), generated in the app (`app/shared/ids.py`).
* **Alternatives:** bigserial (enumerable in URLs, leaks volume); uuid4 (random inserts fragment
  the B-tree index and hurt cache locality).
* **Consequences:** Insert locality close to a sequence; creation time is embedded in the id
  (acceptable: not sensitive here).

## ADR-014: Access JWT + rotating opaque refresh token

* **Decision:** 15-minute HS256 access JWT in the `Authorization` header; 14-day opaque refresh
  token in an HttpOnly, SameSite=Strict, path-scoped cookie; rotation on every use with
  family-wide revocation on reuse.
* **Alternatives:** Server-side sessions in Redis (simple revocation, but a lookup on every call
  and cookie auth on every endpoint, so CSRF exposure everywhere); long-lived JWT only (cannot be
  revoked); refresh token in localStorage (stealable by any XSS).
* **Consequences:** Only two endpoints are cookie-authenticated (CSRF surface is small); the
  frontend must serialize refresh calls; the user row is still loaded per request so
  deactivation is immediate.

## ADR-015: Sliding-window-log rate limiter in Redis (Lua)

* **Decision:** Exact sliding window via a sorted set, executed atomically in Lua using Redis
  `TIME`. Fails open if Redis is unavailable.
* **Alternatives:** Fixed window (2x burst at boundaries); token bucket/GCRA (O(1) memory, better
  for high-volume API limits, likely added for Phase 6 LLM endpoints); in-process limiter (wrong
  with multiple API instances).
* **Consequences:** O(limit) memory per key, fine for small auth limits.

## ADR-016: Job execution via lease + fencing token

* **Context:** Celery delivers at-least-once (acks_late); workers can crash or stall mid-job.
* **Decision:** Claim with a compare-and-set `UPDATE` (from `queued`, or from `running` with an
  expired heartbeat lease). The incremented `attempts` value is a fencing token required by every
  subsequent job write. Heartbeats every batch / 10 s of download.
* **Alternatives:** Postgres advisory locks (released automatically if the connection dies, but
  tie a connection up for the whole job and cannot fence a stalled-but-connected worker);
  Celery-only state (lost on broker failure, no single source of truth).
* **Consequences:** Duplicate deliveries are no-ops; a crashed worker's job is taken over after
  the lease; a zombie worker cannot corrupt the newer attempt.

## ADR-017: Jobs table as outbox + sweeper

* **Context:** Committing a job row and publishing to Redis are two non-atomic writes.
* **Decision:** Commit first, publish second, log publish failures. A beat task re-publishes
  queued jobs older than `job_requeue_after_s` and running jobs with expired leases.
* **Alternatives:** Full transactional outbox table + relay (more moving parts for the same
  guarantee here, because the jobs table already records intent).
* **Consequences:** Worst case a lost message delays a job by about 2 minutes.

## ADR-018: Stream archives in memory, never extract

* **Decision:** Read `.tar.gz` members sequentially from a `GzipFile` stream; keep content in memory
  only up to `max_file_bytes`; never write members to disk.
* **Why:** Eliminates the path traversal / symlink / device-file class of extraction bugs entirely
  instead of defending against each one; bounded memory; and `GzipFile` verifies the CRC trailer,
  which `tarfile`'s `r|gz` mode does not (found by a failing test).

## ADR-019: GitHub metadata check on connect, everything else in the worker

* **Decision:** `POST /repositories` makes exactly one GitHub call (repository metadata) so the
  user gets an immediate 404 / private / too-large error; commit resolution and download happen in
  the worker.
* **Trade-off:** One external call on the request path (bounded by a timeout, mapped to 503 on
  failure) in exchange for much better UX than a job that fails seconds later.

## ADR-020: Tree-sitter with one scoped walk per file (not queries, not LSP)

* **Context:** Need definitions, imports, calls and inheritance for 6 languages, robust to broken
  code, without executing or building anything.
* **Decision:** tree-sitter grammars (Python packages, no compilation step) and one iterative
  depth-first walk per file carrying the enclosing-symbol *scope*; each language implements a
  single `visit` hook.
* **Alternatives:** tree-sitter `.scm` queries (declarative and fast for "find all X", but nesting
  context such as method-vs-function and qualified names needs a walk anyway); language servers /
  compilers (precise types, but need builds, dependencies and per-language toolchains: slow and an
  execution risk); regex (breaks on nesting and strings).
* **Consequences:** O(nodes) per file, error-tolerant (`partial` instead of failing), unit-testable
  with source strings. Names are syntactic: no type inference, so `obj.save()` is recorded as
  text and resolved later (Phase 9, ADR-039). C/C++ macros are not expanded.

## ADR-021: Versioned parse results on content-addressed files

* **Context:** Content addressing (ADR-004) reuses a file's results forever, but adapters will
  improve.
* **Decision:** `files.parser_version` stores which adapter version produced the rows. "Needs
  parsing" = `parser_version IS DISTINCT FROM current`. Re-parse replaces a file's rows in one
  transaction. Even a sync of an unchanged commit re-parses outdated files.
* **Alternatives:** Global re-index on deploy (wasteful, operationally manual); results keyed by
  `(blob_sha, parser_version)` with both kept (allows A/B comparison, doubles storage).
* **Consequences:** Upgrades are incremental and per language; the stage is resumable because the
  progress marker *is* the data (no separate checkpoint table).

## ADR-022: Parse outside transactions, write per batch under the job fence

* **Decision:** CPU-bound parsing runs with no open transaction; each batch of 50 files is then
  written in one short transaction that first performs the fenced job update (ADR-016).
* **Why:** Holding a transaction (and the job row lock) during seconds of CPU work would block the
  sweeper and API reads of the job; writing under the fence means a worker that lost its lease
  cannot write symbols.
* **Consequences:** A crash loses at most one batch of work. While a same-commit re-parse runs,
  readers of the active version see each file's old or new symbols, never a mix within a file.

## ADR-023: Structural chunks with context headers

* **Context:** Retrieval quality depends on chunks being meaningful units; a method body alone
  often lacks the class and file it belongs to.
* **Decision:** Chunk along symbol boundaries (whole function/class when it fits; folded class
  summary + per-method chunks when it does not; windows only as a last resort). Prefix each
  embedding input with a short header (file, language, qualified symbol, enclosing class).
* **Alternatives:** Fixed-size line/token windows (simple, but cut functions in half and mix
  unrelated code); one chunk per file (too coarse to rank, exceeds budgets); LLM-written chunk
  summaries (better recall in some reports, but an LLM call per chunk: cost, latency, and a
  hallucination surface in the index).
* **Consequences:** Citations map to real line ranges; summaries make "what does this class do"
  answerable; granularity is a tunable to validate with the Phase 5 evaluation, not assumed.

## ADR-024: Estimated token counts instead of the provider's tokenizer

* **Decision:** A deterministic regex-based estimate, calibrated against tiktoken `cl100k_base` on
  FastAPI's repository (21,916 twenty-line blocks): real/estimate median 0.75, p99 1.01, max 2.35.
* **Why:** No runtime download, no per-provider tokenizer, fast. Sizing only needs a reliable
  upper bound; the worst observed underestimate on a 512-token chunk is ~1,200 real tokens, far
  below every supported model's input limit (8k+).
* **Consequences:** Chunks are ~25% smaller than the nominal budget on average. Re-calibrate if
  the formula or chunk size changes; the measured figures apply to that corpus only.

## ADR-025: One vector column, one partial HNSW index per model

* **Decision:** Untyped `vector` column; per-model expression index created when the model is
  registered; queries inline the model id.
* **Alternatives:** One table per model (DDL per model as well, plus dynamic table names in every
  query); fixed dimension for all models (forces truncation or padding; blocks model comparison);
  a separate vector database (ADR-002).
* **Consequences:** Model switches and side-by-side evaluation are possible without migrations;
  index creation is runtime DDL (guarded by an advisory lock, `CONCURRENTLY`); query code must keep
  the cast, operator and literal predicate in sync with the index (tested via `EXPLAIN`).

## ADR-026: Embedding dedupe by content hash, across repositories

* **Decision:** Before calling the provider, reuse any existing vector whose chunk has the same
  `sha256(header + content)` and model, regardless of repository.
* **Why:** Unchanged files across commits, re-chunking that produces identical text, forks and
  vendored code would otherwise be paid for again. A vector is a pure function of (text, model),
  so reuse reveals nothing the requesting tenant does not already have; retrieval remains scoped
  by the tenant's own `version_id`.
* **Consequences:** Provider cost scales with *distinct* text. Dedupe only works while some copy of
  the vector exists, so re-chunking must not delete unchanged chunks: chunks are stored as a diff by
  content hash (see DATABASE.md). Embeddings are still stored per chunk
  (see DATABASE.md for the trade-off). If providers ever become non-deterministic for the same
  input, reuse is still acceptable: vectors would differ only by noise.

## ADR-027: Full-text search with a generated tsvector and SQL-side identifier splitting

* **Decision:** `code_chunks.tsv` is a stored generated column built by an immutable SQL function
  that splits identifiers (`getUserById` -> `get User By Id`, punctuation -> spaces), English
  config, header weighted A over content B. Queries run through the same function; their lexemes
  are OR-ed and ranked by `ts_rank_cd` with length normalisation.
* **Alternatives:** BM25 via an extension (ParadeDB `pg_search`) has IDF but is not in the stock
  pgvector image; computing the text in Python and storing it (two tokenizers that can drift);
  the `simple` config (no stemming: "hashing" would not match `hash`); AND semantics
  (`plainto_tsquery`: a natural question rarely has every word in one chunk).
* **Consequences:** One tokenizer for both sides, no application code on the write path. No IDF:
  common words count as much as rare ones, which the RRF fusion and the other retrievers partly
  offset; measured by the benchmark's `fulltext` row. **Changed in Phase 10:** ADR-041 adds IDF.

## ADR-028: Symbol retriever only for code-like identifiers

* **Decision:** Run trigram symbol search only for query words that look like code (underscore,
  inner capital, dot, `call()`, backticks) or for a single-word query; map each matched symbol to
  the chunk containing its first line (prefer the chunk built for it).
* **Why:** Ordinary words ("route", "token") are similar to hundreds of short names; their results
  would enter the fusion as confident-looking noise.
* **Consequences:** A natural-language query never uses this retriever (reported as `skipped`).
  A plain lowercase word inside a sentence (`router`) is missed unless quoted with backticks.

## ADR-029: Benchmark with the production pipeline on a pinned public repository

* **Decision:** Evaluate on FastAPI 0.140.0 indexed by the real ingestion pipeline, in CI, with
  hand-written queries whose targets are validated against the parsed repository on every run.
* **Why:** Fixture corpora written alongside the code tend to pass; a real repository with
  distractors (FastAPI's examples) exposes ranking problems. Pinning the tag keeps runs comparable.
* **Consequences:** One repository and 36 queries: useful for comparing modes and catching
  regressions, not for claims about code search in general. Real-model numbers need an API key.

## ADR-030: Collapse split functions and pin exact definitions around RRF

* **Context:** The first benchmark run (TESTING.md, run 1) had hybrid search below full-text and
  symbol search on identifier queries (MRR@10 0.724 vs 0.806 and 1.000), with two definitions
  ranked 1st by two retrievers missing from hybrid's top 10.
* **Decision:** (1) Before fusion, all windows of one split function are replaced by their
  best-ranked window, so retrievers that pick different windows still agree. (2) After fusion,
  chunks holding an *exact* definition of a query identifier (same name, or qualified match for
  dotted identifiers) move to the front, at most 3, in fused order.
* **Why not tune weights instead:** a higher symbol weight also boosts fuzzy matches; an exact
  identifier in the query is explicit intent ("go to definition"), so it is applied as a rule and
  flagged in the response (`exact_symbol`), not hidden in a score.
* **Consequences:** Queries that name a symbol get its definition first, even when example code
  mentions it more often. Re-measured on the same 36 queries: hybrid MRR@10 0.586 to 0.756, but
  natural-language queries got slightly worse (0.523 to 0.492, 4 queries down). Designed and
  measured on the same set, so this is not proof of a general improvement (TESTING.md, run 2).

## ADR-010: Tarball download instead of git clone (Phase 2, accepted in planning)

* **Decision:** Stream the GitHub tarball with size caps; compute git blob SHAs locally.
* **Why:** No git hooks/config attack surface, no git binary dependency, streaming caps.

## ADR-011: Hybrid retrieval with Reciprocal Rank Fusion (implemented in Phase 5)

* **Decision:** Fuse vector, full-text and symbol-trigram rankings with RRF (`sum 1/(k + rank)`,
  k = 60, equal weights), 50 candidates per retriever.
* **Why:** Scores from different retrievers are not comparable (cosine distance, `ts_rank_cd`,
  trigram similarity); RRF needs no calibration and rewards agreement between retrievers.
* **Alternatives:** weighted score sums (need per-retriever normalisation that shifts with the
  corpus); a reranker (tried in Phase 10, ADR-043).
* **Consequences:** k and weights are settings to tune against the benchmark, not assumed optimal.

## ADR-012: Server-side citation validation (implemented in Phase 6)

* **Decision:** The LLM cites opaque context ids (`[C3]`); the server maps them to paths/lines and
  drops ids not present in the context. This happens on the stream: a marker can be split across
  chunks, so the filter holds back the few characters that could still become one.
* **Why:** The model never writes the location of a citation, so it cannot invent one.
* **Alternatives:** the Claude API's built-in citations (stronger: they quote the exact passage, but
  tie the format to one provider); letting the model write `path:line` and checking it afterwards
  (the reader would already have seen the wrong one).
* **Consequences:** A citation proves that the source exists and was shown to the model, *not* that it
  supports the sentence. That is what `eval/answers.py` is for (Phase 10). Dropped ids are counted per
  message (`invalid_citations`), so a bad prompt or model shows up in the data.

## ADR-031: An answer is stored before it is generated (Phase 6)

* **Decision:** Insert the answer as `streaming`, commit, stream without a database connection, then
  store the final status in a new transaction. A partial unique index allows one streaming answer per
  conversation.
* **Why:** Holding a connection for the length of an answer would exhaust the pool. The row makes the
  concurrency rule hold across API processes and leaves a trace if a process dies.
* **Alternatives:** generate in a Celery worker and relay through Redis (survives API restarts and
  lets a client reconnect, but adds a second streaming hop; worth it if answers get much longer);
  store only finished answers (a crash loses the question, and double clicks are not caught).
* **Consequences:** An API restart ends running answers; the next question marks them `interrupted`.
  Clients cannot resume a broken stream, only reload what was saved.

## ADR-032: SSE over POST, not WebSockets (Phase 6)

* **Decision:** `POST .../messages` answers with `text/event-stream`.
* **Why:** The traffic is one request and a one-way stream. Plain HTTP keeps the existing auth, rate
  limits, error format and proxies.
* **Consequences:** Browsers must use `fetch` (EventSource only does GET without headers). After the
  first byte the status is fixed at 200, so later failures are an `error` event.

## ADR-033: Fake model by default, Claude optional (Phase 6)

* **Decision:** One small streaming interface (`LLMProvider`), implemented by an offline fake and by the
  Claude API. The default is the fake.
* **Why:** Development, tests and CI need no key and cost nothing. The fake does not pretend to
  understand the question: it lists the sources it was given.
* **Cost guards:** requests per minute and tokens per 24 hours per user, a context budget, an output
  limit and a deadline. The daily budget is checked *before* a question, so answers already running
  can overshoot it; interrupted answers are counted with an estimate that does not include the
  model's hidden thinking.
* **Alternatives:** a local model (nothing leaves the machine and no per-token cost, but needs suitable
  hardware and is usually weaker); it would be a third implementation of the same interface.

## ADR-034: Access token in memory, one refresh at a time (Phase 7)

* **Decision:** The web app keeps the access token in a variable. After a reload it gets a new one
  through the HttpOnly refresh cookie. Refreshes are serialised: one per tab, and across tabs with the
  Web Locks API.
* **Why:** Nothing that a script could copy is stored for later. Refresh tokens rotate and the API treats
  a reused one as theft, so two parallel refreshes would sign the user out.
* **Alternatives:** `localStorage` (simpler, but a stolen token outlives the page); a cookie for the
  access token too (then every endpoint needs CSRF protection).
* **Consequences:** Every page load starts with one refresh request. Browsers without Web Locks can, rarely,
  sign out when two tabs refresh at the same moment.

## ADR-035: API types are generated and committed (Phase 7)

* **Decision:** `backend/scripts/export_openapi.py` writes `frontend/openapi.json`; `openapi-typescript`
  turns it into `schema.d.ts`. Both are in git; CI regenerates and compares them.
* **Why:** A changed response breaks the frontend's type check instead of the running app. API changes are
  visible in the diff, and building the frontend needs no Python.
* **Alternatives:** hand-written types (drift); a generated client (more code than the few calls need).

## ADR-036: Indexing progress is polled (Phase 7)

* **Decision:** The app asks every 2 s while a job runs. The planned `GET /jobs/{id}/events` is dropped.
* **Why:** Progress changes every few seconds and is written to Postgres by the worker. Streaming would
  need either the API polling the database on the client's behalf or a Redis channel, and one open
  connection per viewer, to show the same bar about a second earlier.
* **When to revisit:** many people watching jobs, or progress that has to be immediate.

## ADR-037: A running answer lives outside React (Phase 7)

* **Decision:** The stream is read by a module-level store; components subscribe to it.
* **Why:** Leaving the chat page must not stop an answer: the API stops the model when the client
  disconnects. The store also keeps the fast updates away from the query cache.
* **Consequences:** Reloading the page still stops the answer; the part written so far is saved.

## ADR-038: Old versions are garbage collected under one lock (Phase 8)

* **Context:** Every synced commit adds a version. Unchanged files are shared, but links, changed files and
  their vectors add up. Deleting them can collide with a job that is about to reuse a file, or with a new
  conversation on the old version.
* **Decision:** An hourly task keeps the active version, versions with conversations, the newest two and
  everything younger than a day; it deletes the rest in batches. Each batch holds `FOR UPDATE` on the
  repository row and first checks that no job is active. Inserting a job or a conversation needs a share
  lock on that row, so neither can slip in between check and delete.
* **Why not a check alone:** "no conversation uses it" can become false before the `DELETE` runs, and
  Postgres does not repeat a subquery when the row itself was only locked, not changed.
* **Second safety net:** the conversation's foreign key no longer cascades, so a bug here raises an error
  instead of deleting a conversation.
* **Alternatives:** reference counts on files (every writer must maintain them; they drift); deleting in the
  sync job (slower syncs, and nothing cleans up repositories that are never synced again); partitions per
  version (files are shared between versions).
* **Consequences:** New syncs and conversations of a repository wait while one batch is deleted. Vectors of
  an embedding model that is no longer used are *not* deleted: switching back would mean paying again.

## ADR-039: A missing link is better than a wrong one (Phase 9)

* **Context:** `repo.save()` can only be linked with certainty if the type of `repo` is known. There is no
  compiler here. Matching by method name alone links far too much.
* **Decision:** Follow the language's naming rules, plus variable types that are written in the code; such
  links are `exact`. If the type is unknown, link only when exactly one class that the file defines or
  imports (or a base of one) has that method and the name is not a common one such as `get`: `likely`.
  Everything else stays unresolved and is only counted. The UI labels likely links and explains them.
* **What measuring changed:** the first version had no variable types. On FastAPI, about a quarter of its
  sampled likely links were wrong in the same way: `client.post()` of a test client linked to `FastAPI.post`.
  Recording stated types fixed that and turned most likely links into exact ones (numbers in TESTING.md).
* **Alternatives:** link to every method with that name (complete, but users cannot tell which links are
  true); language servers (precise, but need each project's dependencies and build, and run per language);
  type inference (a project of its own).
* **Consequences:** "Used by" lists can be incomplete and the page says so. `exact` can still be wrong when
  code replaces names at run time.

## ADR-040: Edges belong to a version and are rebuilt as a whole (Phase 9)

* **Context:** Files and symbols are shared between versions, but a commit that changes one file can change what
  an unchanged file's calls mean.
* **Decision:** `resolved_edges` is computed per version, completely, in one transaction. Its file and symbol
  ids have no foreign keys; `repository_versions.graph_version` marks the edges valid, and parsing a file
  again resets it for every version that contains the file.
* **Why not incremental:** finding the affected references needs the reverse dependencies of names that do
  *not* resolve too. Resolving everything took 0.5 s for FastAPI (1,134 files, 27,350 references) on the
  development laptop, without the database part.
* **Why no foreign keys:** four index checks per inserted edge, and two more indexes to make deleting a symbol
  affordable. Edges are only ever replaced or deleted with their version.
* **Consequences:** The same edge is stored once per kept version (garbage collection keeps few). After a
  parser upgrade, the graph of an older version that a conversation still uses is gone (`409`); its files and
  citations are not affected.

## ADR-041: Rare words count more in full-text search (Phase 10)

* **Context:** Natural-language questions were the weak spot of the benchmark. `ts_rank_cd` knows nothing about
  the corpus, so with an OR query the chunk that repeats a common word most often wins.
* **Decision:** Score each word of the query alone with `ts_rank`, multiply by its inverse document frequency
  within the searched version and filters, add up. No length normalisation. Replaces the ranking of ADR-027.
* **Why this form:** it needs no extension and no stored statistics; the counts come from the rows that matched
  anyway. In the offline comparison it beat BM25 itself on both query sets (TESTING.md), probably
  because chunks already have a maximum size.
* **Alternatives:** a BM25 extension (ParadeDB, not available on most hosted Postgres); a separate search engine
  (another system to run and keep in sync).
* **Result:** held-out MRR@10 of full-text search 0.484 to 0.675, of hybrid search 0.630 to 0.727.
* **Consequences:** Every matching row is scored, so latency grows with the number of matches in a version. The first
  form of the query was about 20 times slower than its predecessor, because the planner repeated a count for every
  scored row. The steps are now `MATERIALIZED`; the first fix was a guess and did not help, the recorded query plan
  showed the cause (TESTING.md, "Load and scale"). Scores of different
  versions are not comparable.

## ADR-042: Local embedding model as an option; fake vectors do not vote (Phase 10)

* **Context:** Search by meaning needed a paid API. Nothing about a real model could be measured, or used, without
  a key.
* **Decision:** Provider `local`: an open ONNX model through `fastembed`, an optional dependency. The default
  stays `fake`, for a small installation and fast tests, but its vectors no longer take part in hybrid search.
* **Model:** `bge-small-en-v1.5` (384 dimensions, 67 MB). Vector search alone on the main set, MRR@10: bge-small
  0.692, `granite-embedding-small` 0.753 but clearly slower to index (not timed under equal conditions), `potion-retrieval-32M` 0.385,
  `arctic-embed-s` 0.214 (too low to be plausible; possibly a pooling problem in our setup, not investigated).
* **Result:** held-out hybrid MRR@10 0.792 with the model, 0.727 without.
* **Consequences:** Indexing is limited by the CPU (about 110 s for 2,062 chunks on the laptop). Changing the
  provider needs an update of every repository, because vectors of different models are not comparable.

## ADR-043: Reranking is available but off (Phase 10)

* **Decision:** A cross-encoder can reorder the best 20 results, behind exact definitions. Default: off.
* **Why off:** the larger development set showed no gain in MRR, the small main set did; it adds more than a
  second per query on a laptop CPU. Finding more targets in the top 10 may still help answers.
* **CI benchmark:** better on the held-out set with fake embeddings (0.727 to 0.785), worse on the three other
  combinations. Off stays right.
* **Revisit** when a GPU or a better model changes either side of that trade.

## ADR-044: Answers get callers and callees as context (Phase 10)

* **Context:** "Who calls X?" names X, and search finds X. The callers do not resemble the question.
* **Decision:** Add up to 6 chunks from the other end of the graph's links. Default `spare`: after all search
  results, so they only use tokens that would stay empty and cannot push out a result.
* **Alternative:** `early`, in front of the lower-ranked results: more callers, fewer search results. The benchmark
  found the same coverage for both (0.972 on questions about relations, 0.73 to 0.83 without the graph), so the one
  that cannot displace a result stays.
* **Consequences:** Prompts get longer, so answers cost more. Each source records in the stored trace whether it
  came from search or from the graph.

## ADR-045: GitHub App, and no stored user tokens (Phase 11)

* **Context:** Private repositories need credentials. The plan was to store users' GitHub tokens encrypted.
* **Decision:** A GitHub App. The user signs in at GitHub once to prove who they are; that token is revoked and only the
  account id is kept. Code is read with installation tokens for one repository, made from the App's key when needed.
* **The trap:** an installation token shows what the *App* may read. If one colleague installs the App, every RepoLens
  user could name the repository. So each access also asks GitHub for the permission of the linked user.
* **Why not encrypted tokens:** the server would hold the key next to them. What is not stored needs neither
  encryption nor key rotation.
* **Alternatives:** an OAuth App (its `repo` scope grants write access to everything the user has); personal access tokens
  pasted by users (long-lived, and users choose too many rights).
* **Consequences:** About five requests to GitHub per connect or sync. Users type the repository name, because a list
  would need their token. The App's private key must be guarded well.

## ADR-046: Row-level security as a second line, on the tables that lead to content (Phase 11)

* **Decision:** Keep the owner checks in the services. In addition, the API switches to a restricted role per transaction,
  and policies hide other users' rows. The role is switched with `SET LOCAL`, so there is no second password, and workers
  keep full access.
* **Not covered:** `files`, `code_chunks`, symbols and vectors. Postgres must apply a policy before any operator that is not
  marked leakproof; full-text and trigram matching are not, so it could no longer use their indexes. These tables are
  reached by joining `version_files`, which is covered.
* **Alternatives:** policies everywhere with an owner column on every table (copies of the owner, and the index problem
  stays); a schema or database per user (migrations multiply).
* **Consequences:** One more short query per transaction, about half a millisecond per request in `eval.load`
  (TESTING.md). A new table without a grant is unreadable to the API, and a test reports it.

## ADR-047: One server with Docker Compose (Phase 11)

* **Decision:** A production compose file with Caddy in front, built on the server from the checked-out source.
* **Why:** It costs one small machine, runs at any provider, and CI can test the very same file, including the restore.
* **Alternatives:** managed containers, Postgres and Redis (better availability and backups; more cost and
  provider-specific setup); Kubernetes (far too much for this load).
* **Consequences:** The server is a single point of failure and updates interrupt the service. The API is stateless and the
  workers coordinate through Postgres, so moving to several machines needs no change to the code.

## ADR-048: Ollama for answers without an API (after Phase 11)

* **Context:** Real answers needed a paid API that receives the code. ADR-033 had left room for a local model.
* **Decision:** A third `LLMProvider` that calls Ollama's own `/api/chat` with `httpx`. The default stays the fake.
* **Why not its OpenAI-compatible endpoint:** it cannot set the context size per request. Ollama silently drops what does
  not fit, and the answer would then cite sources the model never saw. The provider sets the size and turns the
  dropping off, so an oversized prompt is an error.
* **Default model:** `qwen2.5-coder:1.5b`: 1 GB, runs on a laptop without a graphics card, Apache licence. The 3b
  version has a licence for research only.
* **Timeouts:** no limit between two pieces of data, because a CPU can read the prompt for minutes before the first
  word. The deadline for the whole answer still applies, and heartbeats keep the connection open.
* **Consequences:** Citations are validated as before, so invented source ids are still removed. That says nothing about
  whether the text is right, and small models are wrong more often. Their answers have not been measured.
