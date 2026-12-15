# Development

## Prerequisites

* Python 3.12 and [uv](https://docs.astral.sh/uv/) (`uv` manages the virtualenv and lockfile)
* Docker with Compose v2 (Postgres + pgvector, Redis)
* Node 22+ (frontend; CI uses 24)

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
| Local demo without a database | `uv run python scripts/demo_local.py <folder> "<query>" [--answer] [--show-file rel/path.py]` (parse, chunk, fake-embed, in-memory cosine search; `--answer` streams an answer with citations, from the fake model unless `REPOLENS_LLM_PROVIDER` is `ollama` (local, free) or `anthropic` (billed)) |
| Search benchmark | `uv run python -m eval.run --source <fastapi checkout> --dataset eval/datasets/fastapi-0.140.0.json` (add `--modes hybrid,hybrid+rerank`; needs a database) |
| Answer quality (**billed**) | `REPOLENS_LLM_PROVIDER=anthropic uv run python -m eval.answers --source <fastapi checkout> --dataset eval/datasets/fastapi-0.140.0-answers.json --limit 3` |
| Load and scale test | `uv run python -m eval.load --source <fastapi checkout> --dataset eval/datasets/fastapi-0.140.0.json` (an empty database: it writes many rows) |
| Local embeddings | `uv sync --extra local`, then `REPOLENS_EMBEDDING_PROVIDER=local` for API **and** worker |
| Retrieval benchmark | needs a migrated database: `uv run python -m eval.run --source <checkout> --dataset eval/datasets/fastapi-0.140.0.json` |

All commands run from `backend/`: `uv` finds the project through `backend/pyproject.toml`. Run
from the repository root, `uv run` falls back to a global Python without the dependencies
(`ModuleNotFoundError: No module named 'pydantic'`); use `uv run --project backend ...` there.

## Frontend (run in `frontend/`)

| Task | Command |
|---|---|
| Dev server | `npm run dev` (http://localhost:5173; forwards `/api` to `REPOLENS_API_URL`, default `http://localhost:8000`) |
| Mock API, when there is no backend | `node e2e/mock-api.ts` (port 8000; sign in with `demo@example.com` / `correct horse battery`; the words "slow", "fail" or "refuse" in a question change the answer) |
| Unit tests | `npm test` |
| Browser tests against the mock API | `npx playwright install chromium` once, then `npm run e2e`; with an installed Chrome set `PLAYWRIGHT_CHANNEL=chrome` instead of installing |
| Browser tests against the Docker stack | `docker compose up -d --build`, seed it (below), `npm run e2e:full` |
| Types, lint, format | `npm run typecheck`, `npm run lint`, `npm run format` |

**After changing an API schema:** run `uv run python scripts/export_openapi.py` in `backend/` and
`npm run api:types` in `frontend/`, and commit both files. CI fails if either is out of date.

**Demo data without GitHub** (user plus indexed local folder):

```bash
docker compose exec api python scripts/seed_demo.py --source . --include app --name demo/repolens \
  --email e2e@example.com --password "correct horse battery"
```

## Conventions

* Feature code goes in `app/modules/<feature>/` (router, schemas, service, models).
* Domain code raises `AppError` subclasses (`app/core/errors.py`); it never builds HTTP responses.
* Services commit transactions explicitly; a failed request rolls back automatically.
* New tables are imported in `migrations/env.py` so autogenerate sees them.
* Every phase: implement, test, run the full check suite, update docs.
