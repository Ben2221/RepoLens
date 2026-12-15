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
`chunking`, `embeddings`, `retrieval`, `rag`, `conversations`, `graph`.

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
  W->>DB: claim job, advisory lock on repository
  W->>G: stream tarball (size-capped)
  W->>W: safe extract, filter, compute git blob sha
  W->>DB: reuse unchanged file rows (content addressing)
  W->>W: parse new/changed files only (Phase 3), chunk (Phase 4)
  W->>DB: symbols + references per batch (fenced), chunks, embeddings
  W->>DB: resolve graph edges, flip active_version_id [one transaction]
```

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
  version and belongs to Phase 9.
* **Reuse:** results attach to content-addressed `files`, so a sync parses only changed blobs.
  `parser_version` makes adapter improvements take effect on the next job, even for the same
  commit.
* **Failure model:** syntax errors give `partial` results (tree-sitter is error-tolerant); a
  timeout or adapter crash marks just that file `failed`; the job continues.

### Question answering (Phase 6)

```
query -> normalize + extract identifiers
      -> [vector top-k | full-text top-k | symbol trigram]  -> RRF fusion -> filters
      -> optional rerank -> bounded 1-hop graph expansion
      -> token-budgeted context (deduplicated line ranges)
      -> LLM (system prompt + delimited untrusted context)
      -> parse [C<n>] citations -> validate against context -> stream answer
```

Key decisions behind these pipelines are recorded in [DECISIONS.md](DECISIONS.md).
