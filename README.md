# RepoLens

AI-powered repository intelligence: connect a GitHub repository and ask questions about its
architecture, data flow and dependencies. Every answer is grounded in the actual code, with file
paths and line references.

> **Status:** All planned phases (0-11) are done and verified in CI. Not tried yet: a real GitHub App, a
> public server, and answer quality, which needs a Claude API key to measure.
>
> There is no public demo.

![An answer with its citations next to the marked lines of code](docs/images/ask.png)

*The web app with sample data from the mock API; the answer is canned.*

## Features

| Feature | Status |
|---|---|
| Service skeleton: config, structured logging, error model, health probes | Done (Phase 0) |
| Authentication (argon2id, JWT + rotating refresh tokens, rate limiting) | Done (Phase 1) |
| Public GitHub repository ingestion (async jobs, streaming archive reader, content-addressed files) | Done (Phase 2) |
| Tree-sitter parsing: Python, JS/JSX, TS/TSX, Java, C, C++ (symbols, imports, calls, inheritance) + symbol search/outline API | Done (Phase 3) |
| Structural chunking + embeddings in pgvector (fake/OpenAI/Voyage providers, dedupe, per-model HNSW) | Done (Phase 4) |
| Hybrid code search: vector + full-text + symbol trigram, fused with RRF; filters; benchmark harness on FastAPI | Done (Phase 5) |
| Source-grounded Q&A: streamed answers, server-validated citations, saved conversations; offline fake model by default, Claude API optional | Done (Phase 6) |
| Web app: sign-in, repositories, file explorer, search, streamed chat whose citations open the marked lines | Done (Phase 7) |
| Incremental re-indexing: only changed files are parsed and embedded, change report, garbage collection of old versions | Done (Phase 8) |
| Code graph: who calls, uses or extends a symbol, what a change can affect, imports between folders | Done (Phase 9) |
| Better ranking (rare words count more), local embeddings without an API key, optional reranker, callers and callees as context for answers; benchmarks for search, answers and load | Done (Phase 10) |
| Private repositories through a GitHub App, row-level security in Postgres, production setup with TLS, backup and restore | Done (Phase 11) |

## Technology stack

FastAPI, Pydantic v2, SQLAlchemy 2, Alembic, PostgreSQL 16 + pgvector, Redis, Celery,
tree-sitter, React + TypeScript + Vite + Tailwind, Docker Compose, GitHub Actions, pytest, Playwright.

## Architecture

```mermaid
flowchart LR
  UI[React SPA] -->|REST + SSE| API[FastAPI modular monolith]
  API --> PG[(PostgreSQL + pgvector)]
  API --> RD[(Redis)]
  RD --> W[Celery workers<br/>ingest, parse, chunk, embed, link]
  W --> PG
  W --> GH[GitHub]
  API --> LLM[LLM provider]
```

Details: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Quick start

Prerequisites: Docker (with Compose v2), Python 3.12, [uv](https://docs.astral.sh/uv/).

```bash
cp .env.example .env
docker compose up -d db redis          # Postgres+pgvector and Redis
cd backend
uv sync
uv run alembic upgrade head
uv run uvicorn app.main:app --reload   # http://localhost:8000/docs
```

In a second terminal, the web app (needs Node 22+):

```bash
cd frontend
npm ci
npm run dev                            # http://localhost:5173
```

Or the whole stack, including the worker that indexes repositories:
`docker compose up --build`, then open http://localhost:8080.

Without an API key, search matches words and names. To add search by meaning, still without a key,
set `REPOLENS_EMBEDDING_PROVIDER=local` and `REPOLENS_UV_EXTRAS=--extra local` in `.env` before
building: a small open model then runs on your CPU.

**No Docker?** The web app also runs against a small mock API with canned answers: run
`node e2e/mock-api.ts` and `npm run dev` in `frontend/` (two terminals), and sign in with
`demo@example.com` / `correct horse battery`.

## Configuration

All settings are environment variables with the prefix `REPOLENS_`. See [.env.example](.env.example)
and [backend/app/core/config.py](backend/app/core/config.py). In production the app refuses to start
with a default or short `REPOLENS_SECRET_KEY`.

### Language model

By default no language model is called: `REPOLENS_LLM_PROVIDER=fake` runs offline and only lists the
code that search found. For real answers set `REPOLENS_LLM_PROVIDER=anthropic` and sign in with
`ant auth login`, or set `REPOLENS_ANTHROPIC_API_KEY` (needed in Docker). This uses the Claude API:
it is billed per token, and the question, recent chat turns and retrieved code are sent to Anthropic.

To run a model on your own machine instead, free and without sending code anywhere, install
[Ollama](https://ollama.com), then:

```bash
ollama pull qwen2.5-coder:1.5b         # 1 GB
export REPOLENS_LLM_PROVIDER=ollama    # PowerShell: $env:REPOLENS_LLM_PROVIDER = "ollama"
```

Larger models answer better (`REPOLENS_OLLAMA_MODEL=qwen2.5-coder:7b`, 4.7 GB). Small ones make more
mistakes and forget citations. Without a graphics card, reading the code takes most of the time: give
the model less of it with `REPOLENS_ANSWER_CONTEXT_TOKENS=2500`, and raise `REPOLENS_ANSWER_DEADLINE_S`
if answers end with `llm_timeout`. With Docker Compose on Linux, Ollama must also listen outside
localhost (`OLLAMA_HOST`); keep that port closed to the network, because Ollama has no login.

## Testing

```bash
cd backend
uv run pytest                          # unit tests; integration tests skip without a DB
REPOLENS_TEST_DATABASE_URL=postgresql+asyncpg://repolens:repolens@localhost:5432/repolens_test \
  uv run pytest -m integration

cd ../frontend
npm test                               # unit tests
npm run e2e                            # browser tests against the mock API
```

See [docs/TESTING.md](docs/TESTING.md). Retrieval quality is measured by a benchmark
(`backend/eval/`, run by the `Retrieval benchmark` workflow); see
[docs/TESTING.md](docs/TESTING.md#retrieval-benchmark).

## Documentation

[Architecture](docs/ARCHITECTURE.md) · [Database](docs/DATABASE.md) · [API](docs/API.md) ·
[Development](docs/DEVELOPMENT.md) · [Security](docs/SECURITY.md) · [Testing](docs/TESTING.md) ·
[Deployment](docs/DEPLOYMENT.md) · [Roadmap](docs/ROADMAP.md) · [Decisions](docs/DECISIONS.md)

## Deployment

One server, Docker Compose, automatic TLS: [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md).

![Imports between the folders of a repository](docs/images/graph.png)

*Code graph, sample data.*
