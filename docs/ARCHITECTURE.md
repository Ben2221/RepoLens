# Architecture

## Style: modular monolith

One FastAPI application and one Celery worker image, built from the same codebase with different
entrypoints. Modules communicate through service interfaces, not each other's tables.

**Why not microservices?** One team, one database, no independent scaling requirement yet.
Microservices would add network failure modes, distributed transactions and deployment overhead
without solving a current problem. Clean module boundaries keep a later split possible. See
[DECISIONS.md](DECISIONS.md) ADR-001.

## System diagram

```mermaid
flowchart LR
  subgraph Client
    UI[React SPA<br/>Vite + TS + Tailwind]
  end

  subgraph API["FastAPI app (api process)"]
    MW[Middleware<br/>request-id, logging, rate limit, CORS]
    AUTH[auth]
    REPO[repositories]
    JOBS[jobs]
    SEARCH[retrieval]
    CHAT[rag / conversations]
    GRAPH[graph]
  end

  subgraph Worker["Celery worker (same codebase)"]
    ING[ingestion]
    PARSE[parsing<br/>tree-sitter adapters]
    CHUNK[chunking]
    EMB[embedding]
    RES[graph resolution]
  end

  PG[(PostgreSQL 16<br/>pgvector + pg_trgm)]
  RD[(Redis<br/>broker, rate limit, cache)]
  GH[GitHub]
  LLM[LLM provider]
  EP[Embedding provider]

  UI -->|REST + SSE| MW --> AUTH & REPO & JOBS & SEARCH & CHAT & GRAPH
  REPO -->|enqueue| RD
  RD --> ING --> PARSE --> CHUNK --> EMB --> RES
  ING --> GH
  EMB --> EP
  CHAT --> LLM
  SEARCH --> EP
  AUTH & REPO & JOBS & SEARCH & CHAT & GRAPH --> PG
  ING & PARSE & CHUNK & EMB & RES --> PG
```

## Backend layout

```
backend/app/
  main.py            app factory (create_app) + lifespan (engine/redis created here, not at import)
  core/              config, logging, errors (RFC 9457), middleware, request context
  infra/             db engines + sessions, redis client
  modules/<feature>/ router, schemas, service, models -- one vertical slice per feature
```

Feature modules are added phase by phase: `auth`, `repositories`, `jobs`, `ingestion`, `parsing`,
`chunking`, `embeddings`, `retrieval`, `rag`, `conversations`, `graph`, `github`.

## Frontend layout

```
frontend/src/
  app.tsx            routes, sign-in guard, clean-up on sign-out
  api/               client.ts (session, errors), answers.ts (running answers), queries.ts (TanStack
                     Query hooks), schema.d.ts (generated from the API's OpenAPI schema)
  pages/             one file per page
  components/, lib/  shared parts, pure functions
```

* **One origin.** The browser only talks to the server that delivered the app; `/api` is forwarded by
  Vite in development and by nginx in the container. The `SameSite=Strict` cookie works and no CORS
  request is made.
* **The URL is the state:** search words, filters, open file, marked lines and commit are in the URL, so
  reload, back and sharing a link with oneself work.
* **Server data lives in TanStack Query**, with one exception: a running answer is kept in a small store
  outside React (ADR-037).
* **A citation opens the file at the commit the answer was based on**, not at the newest one, so that
  the marked lines are the ones the model saw.
* **Yellow means evidence.** The accent colour is used only for citations and cited lines.

## Cross-cutting concerns (implemented in Phase 0)

| Concern | Implementation | Why |
|---|---|---|
| Configuration | `pydantic-settings`, `REPOLENS_` env prefix, validated at startup | Fail fast on bad config; secrets never in code |
| Logging | `structlog`, JSON in production, contextvars for `request_id` | Machine-parseable logs that can be correlated per request |
| Request id | Pure ASGI middleware; accepts a safe incoming `X-Request-ID` or generates one | Pure ASGI does not break streaming (SSE) responses, unlike `BaseHTTPMiddleware` |
| Errors | `AppError` hierarchy mapped to `application/problem+json` with a stable `code` | One error shape for every endpoint; internals never leak |
| Health | `/health/live` (process) vs `/health/ready` (Postgres + Redis, concurrent, with timeout) | Separating liveness from readiness avoids restart loops during a DB outage |
| DB access | Async engine (asyncpg) for the API, sync engine (psycopg) for workers and Alembic | Non-blocking API; simple, robust synchronous workers |

## Planned pipelines

### Ingestion (Phase 2+)

```mermaid
sequenceDiagram
  participant U as User
  participant A as API
  participant DB as Postgres
  participant Q as Redis
  participant W as Worker
  participant G as GitHub
  U->>A: POST /repositories {url}
  A->>G: repo metadata + HEAD sha
  A->>DB: insert repository, version(pending), job(queued) [one transaction]
  A->>Q: enqueue job_id (after commit)
  A-->>U: 202 {job_id}
  W->>DB: claim job (lease + fencing token)
  W->>G: stream tarball (size-capped)
  W->>W: safe extract, filter, compute git blob sha
  W->>DB: reuse unchanged file rows (content addressing)
  W->>W: parse + chunk new/changed files only; embed chunks lacking a vector (dedupe by hash)
  W->>DB: symbols + references per batch (fenced), chunks, embeddings
  W->>DB: link references to definitions for the whole version
  W->>DB: compare with the previous version, flip active_version_id [one transaction]
```

### Incremental sync and garbage collection (Phase 8)

* **What a sync costs:** one archive download, then parsing, chunking and embedding of only the files
  whose `(path, blob_sha)` is new. The same commit again costs no download.
* **What it reports:** a `FULL JOIN` of the old and new version's files, stored on the job.
* **Renames are not free.** The path is part of every chunk's header, and so of the text that is embedded.
* **Publishing is atomic**, so readers use the old version until the new one is complete.
* **Garbage collection** (`ingestion/gc.py`, hourly) deletes versions that are not active, not used by a
  conversation, not among the newest two and older than a day, together with the files only they contain.
  It works in small transactions and can be interrupted anywhere.
* **Who waits for whom:** garbage collection locks the repository row and skips busy repositories. Workers
  and repository deletion both lock the job row first, then rows below the repository.

### Private repositories (Phase 11)

* **Link:** the user confirms their identity at GitHub (OAuth with PKCE and a signed `state`). RepoLens keeps the
  numeric account id and no token (ADR-045).
* **Read:** for each connect or sync, the App asks GitHub for a token limited to this one repository, read-only and
  valid for an hour, and with it asks whether this *user* may read the repository.
* **Losing access:** checked before each sync and every six hours. `repositories.access_lost_at` then blocks every read
  (`ensure_access`), until a check succeeds again. If GitHub cannot be reached, nothing changes.

### Parsing (Phase 3, implemented)

```
files of version V where language is supported AND parser_version IS DISTINCT FROM adapter.version
  -> keyset batches of 50 (by files.id)
  -> parse each file OUTSIDE a transaction (tree-sitter, timeout, caps)
  -> one transaction per batch: fence(job) -> delete old rows -> reserve ids -> insert symbols
     + references -> set files.parse_status / parser_version
  -> finalize: stats.parsing computed from the version's files
```

* **Adapters** (`app/modules/parsing/`): `TreeSitterAdapter` does parsing, limits and one
  iterative walk; each language implements a single `visit(node, scope, out)` hook. Python, JS
  (JSX), TS, TSX, Java, C and C++ are supported (C uses its own grammar; TSX its own, because
  `<T>x` means different things in `.ts` and `.tsx`).
* **What is extracted:** definitions with line/byte ranges, parent, qualified name, signature,
  doc comment and language facts (`metadata`); raw references (imports, calls, inheritance) with
  the enclosing symbol. References are *not* resolved here: resolution depends on the whole
  version (see "Code graph").
* **Reuse:** results attach to content-addressed `files`, so a sync parses only changed blobs.
  `parser_version` makes adapter improvements take effect on the next job, even for the same
  commit.
* **Failure model:** syntax errors give `partial` results (tree-sitter is error-tolerant); a
  timeout or adapter crash marks just that file `failed`; the job continues.

### Code graph (Phase 9)

```
all files, symbols and references of version V (batches of 200 files)
  -> Resolver: pure Python, in memory, no parsing
  -> one transaction: fence(job) -> replace V's resolved_edges -> set graph_version, stats.graph
```

* **The parser prepares, the resolver decides.** Per file, the parser also records *uses* (a function passed
  as a callback, a type annotation, a decorator), which names are parameters or local variables, and the
  type of a variable where the code states it (`repo: Repo`, `repo = Repo()`, `Repo repo;`).
* **Lookup** follows the language: enclosing functions and classes, the file, imports (through re-exports
  such as `__init__.py` and `index.ts`), then members including those of base classes. Java uses packages,
  C and C++ use includes and prefer a definition over its prototype.
* **Links are `exact`, `likely` or absent** (ADR-039).
* **Rebuilt per version as a whole** (ADR-040); skipped when `graph_version` is current.
* **Impact** is a recursive CTE over the incoming edges. `UNION` on `(symbol, depth, exact)` visits a symbol at
  most twice per depth whatever the number of paths, and the depth limit ends cycles.
* **The folder diagram** is laid out in the browser (`lib/graph.ts`): rows by longest import path, the
  lightest edge of a cycle turned around and dashed, and lanes for long arrows. No graph library.

Known limits: no type inference beyond what is written; variables and constants are not symbols, so calls
through them (`const useStore = create(...)`) are unresolved; macros and templates as in the parser;
path aliases other than `@/` and `~/` are treated as external.

### Chunking and embedding (Phase 4, implemented)

```
parse (Phase 3) -> chunk files whose chunker_version is outdated (batches of 100; diff old vs new
                   chunks by content_hash: unchanged rows and their vectors are kept)
               -> embed chunks of the version that have no vector for the active model:
                    batch of 256 chunks -> look up vectors by content_hash (dedupe)
                    -> provider calls for the rest (<= 64 inputs / 50k est. tokens per request,
                       outside any transaction) -> insert under the job fence
               -> finalize: stats.chunking / stats.embedding
```

* **Chunker** (`app/modules/chunking/chunker.py`, pure): whole symbols when they fit the budget
  (512 estimated tokens), folded class summaries for big classes, balanced line windows for big
  functions (cut at blank lines, 2-line overlap, no tiny tail), module chunks for code between
  symbols (leading comments stay with their definition), heading sections for Markdown, line
  windows for everything else. Every chunk has a context header (file, language, symbol, enclosing
  class or heading path) that is embedded with the code but not quoted in citations.
* **Token estimate** (`tokens.py`): offline formula calibrated against cl100k on FastAPI
  (upper bound for ~99% of blocks); see ADR-024.
* **Providers** (`app/modules/embeddings/providers.py`): `fake` (default, deterministic feature
  hashing), OpenAI `text-embedding-3-small`, Voyage `voyage-code-3`; transient/permanent error
  mapping feeds the job retry machinery, so an outage pauses a job and it resumes where it stopped.
* **Cost guard:** `max_embedding_tokens_per_job`; when hit, the version is still published (symbol
  and full-text search work) and `stats.embedding.missing` says how much is left.
* **Long jobs:** a job killed by Celery's time limit is taken over after its lease expires and
  resumes from the stored progress markers (`parser_version`, `chunker_version`, existing vectors).

### Hybrid search (Phase 5, implemented)

```
POST /repositories/{id}/search  -> ownership + version check (RepositoryService)
  analyze query: code-like identifiers (snake_case, camelCase, dotted, `quoted`, single word)
  |-- start query embedding in a worker thread (network; overlaps the SQL below)
  |-- full-text:  code_chunks.tsv @@ OR-query of the query's lexemes, weighted by rarity (GIN)
  |-- symbol:     code_symbols.name % identifier (trigram), mapped to the chunk holding it
  |               (only when the query has identifiers)                             (GIN trgm)
  '-- vector:     embedding::vector(D) <=> query, model_id literal, iterative scan  (HNSW)
  -> windows of one split function count as one result (best-ranked window represents it)
  -> Reciprocal Rank Fusion (k = 60) over the three rankings
  -> exact definitions of query identifiers first (at most 3)
  -> optional: cross-encoder reorders the best 20 (REPOLENS_SEARCH_RERANKER=local)
  -> top `limit` -> load chunks
```

* **Module:** `app/modules/retrieval/`: `query.py` (identifier detection), `retrievers.py` (the
  three SQL retrievers, all scoped by `version_files.version_id` + filters), `fusion.py` (RRF),
  `searcher.py` (orchestration, no auth; reused by the benchmark), `service.py`/`router.py` (API).
* **Why three retrievers:** they fail differently. Vectors handle paraphrase ("check whether a status
  code allows a body") but blur exact names; full-text matches words that occur in the code
  and its header (path, symbol name); trigram matching finds a definition from a misspelled or
  partial identifier. RRF needs no score calibration (ADR-011).
* **Identifier splitting** is done in SQL (`repolens_code_text`) for both the stored `tsvector`
  and the query, so `getUserById`, `get_user_by_id` and "get user by id" meet (ADR-027).
* **Grouping and pinning** around RRF were added after the first benchmark run showed hybrid
  losing exact identifier matches to example code (ADR-030, TESTING.md).
* **Local models** (`core/local_models.py`, optional extra `local`): embeddings (`bge-small-en-v1.5`) and the
  reranker run as ONNX models on the CPU, without a key. Both load when the process starts; the reranker
  handles one query at a time (ADR-042, ADR-043).
* **The fake embeddings do not vote** in hybrid search (`vector` is `skipped`); `mode=vector` still works.
* **Degradation:** if the embedding provider fails, or the configured model has no vectors for the
  data, hybrid search answers from the other two and the response says so
  (`retrievers.vector.status`); `mode=vector` returns 503.
* **Filtered ANN:** HNSW applies the version and filter predicates *after* the graph walk. On
  pgvector >= 0.8 the search sets `hnsw.iterative_scan = relaxed_order` (detected once per process)
  so the scan continues until `limit` rows pass; `ef_search` defaults to 100. Results are re-sorted
  by exact distance.
* **Benchmark:** `backend/eval/` indexes a pinned public repository with the production pipeline and
  scores each mode (hit@k, recall@k, MRR, P@5, latency). See TESTING.md.

### Question answering (Phase 6, implemented)

```
POST /conversations/{id}/messages
  1. request session: rate limit -> ownership -> daily token budget -> no answer in progress?
     -> hybrid search on the conversation's pinned version (a follow-up without identifiers
        also searches with the previous question's words)
     -> other windows of a split function the question names
     -> callers and callees of the code found (code graph), in the space that is left
     -> pack sources C1..Cn into a token budget
     -> INSERT question + answer(status=streaming), COMMIT   (connection back to the pool)
  2. no database: prompt -> LLM stream -> citation filter -> SSE to the client
  3. new short session: final status, text, citations, token usage
```

* **Modules:** `app/modules/rag/` (`retrieve.py`, `context.py`, `prompts.py`, `llm.py`,
  `citations.py`, `answer.py`) knows nothing about HTTP; `app/modules/conversations/` owns the tables,
  the endpoints and SSE.
* **No connection is held while the model writes.** An answer can take minutes; holding one pooled
  connection per answer would let 20 slow answers block the whole API.
* **Every answer gets a final status** (`complete`, `failed`, `cancelled`), whatever fails. If the
  client disconnects, the provider stream is closed (no more tokens are paid for) and the partial
  text is kept. If the process dies, the orphaned row is marked `failed`/`interrupted` by the next
  question, once it is older than any running answer can be.
* **`done` is sent only after the answer is stored**, so a client that saw it can reload it.
* **Heartbeats:** the model may think before its first word. A comment line every 15 s keeps proxies
  from closing the connection and reveals clients that have gone. One deadline (300 s) bounds it all.
* **Providers:** `fake` (default, offline, lists the sources), `anthropic` (official SDK,
  `claude-opus-5-5`, effort `medium`). Server-side refusal fallback is on: if a safety classifier
  declines a request, the API retries it on a model Anthropic recommends
  (`REPOLENS_LLM_REFUSAL_FALLBACK=false` turns it off). `ollama` runs an open model on the operator's own
  machine (ADR-048).
* **Nothing found, no model call:** without sources there is nothing to ground an answer in, so a fixed
  text is returned.
* **Graph context** (`rag/neighbors.py`, ADR-044): follows the links of the definitions a question names,
  otherwise of the three best results. A caller is shown by the chunk that contains the call.

Key decisions behind these pipelines are recorded in [DECISIONS.md](DECISIONS.md).
