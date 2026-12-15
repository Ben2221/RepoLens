# RepoLens

AI-powered repository intelligence: connect a GitHub repository and ask questions about its
architecture, data flow and dependencies. Every answer is grounded in the actual code, with file
paths and line references.

> **Status:** Phase 2 (repository ingestion) implemented. See [docs/ROADMAP.md](docs/ROADMAP.md).
> Features listed below are *planned* unless marked done; nothing is claimed to work until it is tested.

## Features

| Feature | Status |
|---|---|
| Service skeleton: config, structured logging, error model, health probes | Done (Phase 0) |
| Authentication (argon2id, JWT + rotating refresh tokens, rate limiting) | Implemented (Phase 1); DB integration tests pending |
| Public GitHub repository ingestion (async jobs, streaming archive reader, content-addressed files) | Implemented (Phase 2); DB integration tests pending |
| Tree-sitter parsing: Python, JS/JSX, TS/TSX, Java, C, C++ (symbols, imports, calls, inheritance) + symbol search/outline API | Implemented (Phase 3); DB integration tests pending |
| Structural chunking + embeddings in pgvector (fake/OpenAI/Voyage providers, dedupe, per-model HNSW) | Implemented (Phase 4); DB integration tests pending |
| Hybrid retrieval (vector + full-text + RRF) with evaluation | Planned (Phase 5) |
| Source-grounded Q&A with validated citations | Planned (Phase 6) |
| React frontend | Planned (Phase 7) |
| Incremental re-indexing | Planned (Phase 8) |
| Dependency / call graph explorer | Planned (Phase 9) |

## Technology stack

FastAPI, Pydantic v2, SQLAlchemy 2, Alembic, PostgreSQL 16 + pgvector, Redis, Celery,
tree-sitter, React + TypeScript + Vite + Tailwind, Docker Compose, GitHub Actions, pytest, Playwright.

## Architecture

```mermaid
flowchart LR
  UI[React SPA] -->|REST + SSE| API[FastAPI modular monolith]
  API --> PG[(PostgreSQL + pgvector)]
  API --> RD[(Redis)]
  RD --> W[Celery workers<br/>ingest, parse, chunk, embed]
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

Or the whole stack: `docker compose up --build`.

## Configuration

All settings are environment variables with the prefix `REPOLENS_`. See [.env.example](.env.example)
and [backend/app/core/config.py](backend/app/core/config.py). In production the app refuses to start
with a default or short `REPOLENS_SECRET_KEY`.

## Testing

```bash
cd backend
uv run pytest                          # unit tests; integration tests skip without a DB
REPOLENS_TEST_DATABASE_URL=postgresql+asyncpg://repolens:repolens@localhost:5432/repolens_test \
  uv run pytest -m integration
```

See [docs/TESTING.md](docs/TESTING.md).

## Documentation

[Architecture](docs/ARCHITECTURE.md) · [Database](docs/DATABASE.md) · [API](docs/API.md) ·
[Development](docs/DEVELOPMENT.md) · [Security](docs/SECURITY.md) · [Testing](docs/TESTING.md) ·
[Roadmap](docs/ROADMAP.md) · [Decisions](docs/DECISIONS.md)

## Screenshots and deployment

Added once the frontend (Phase 7) and deployment (Phase 11) exist.
