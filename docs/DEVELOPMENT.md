# Development

## Prerequisites

* Python 3.12 and [uv](https://docs.astral.sh/uv/) (`uv` manages the virtualenv and lockfile)
* Docker with Compose v2 (Postgres + pgvector, Redis)
* Node 20+ (frontend, from Phase 7)

On Windows, run Docker Desktop with the WSL2 backend. Celery's default prefork pool does not
support Windows, so workers run in containers.

## Setup

```bash
cp .env.example .env
docker compose up -d db redis
cd backend
uv sync                                 # creates .venv from uv.lock
uv run alembic upgrade head
uv run uvicorn app.main:app --reload
```

## Everyday commands (run in `backend/`)

| Task | Command |
|---|---|
| Unit tests | `uv run pytest` |
| Integration tests | set `REPOLENS_TEST_DATABASE_URL`, then `uv run pytest -m integration` |
| Lint | `uv run ruff check .` |
| Format | `uv run ruff format .` |
| Type check | `uv run mypy` (strict mode) |
| New migration | `uv run alembic revision --autogenerate -m "describe change"`, then review it |
| Apply migrations | `uv run alembic upgrade head` |
| Add dependency | `uv add <pkg>` / `uv add --dev <pkg>` |
| Local demo without a database | `uv run python scripts/demo_local.py <folder> "<query>" [--answer] [--show-file rel/path.py]` (parse, chunk, fake-embed, in-memory cosine search; `--answer` streams an answer with citations, from the fake model unless `REPOLENS_LLM_PROVIDER=anthropic`) |
| Retrieval benchmark | needs a migrated database: `uv run python -m eval.run --source <checkout> --dataset eval/datasets/fastapi-0.140.0.json` |

All commands run from `backend/`: `uv` finds the project through `backend/pyproject.toml`. Run
from the repository root, `uv run` falls back to a global Python without the dependencies
(`ModuleNotFoundError: No module named 'pydantic'`); use `uv run --project backend ...` there.

## Conventions

* Feature code goes in `app/modules/<feature>/` (router, schemas, service, models).
* Domain code raises `AppError` subclasses (`app/core/errors.py`); it never builds HTTP responses.
* Services commit transactions explicitly; a failed request rolls back automatically.
* New tables are imported in `migrations/env.py` so autogenerate sees them.
* Every phase: implement, test, run the full check suite, update docs.
