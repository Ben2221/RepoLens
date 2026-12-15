# Testing

## Layers

| Layer | Tooling | Runs where |
|---|---|---|
| Unit | pytest, httpx `ASGITransport`, dependency overrides | Locally and CI; no infrastructure needed |
| Integration | pytest against real Postgres + pgvector and Redis (`@pytest.mark.integration`) | CI service containers; locally with `docker compose up -d db redis` |
| Property-based | Hypothesis (chunker invariants, RRF) | From Phase 4 |
| Contract | Recorded GitHub responses (respx) | From Phase 2 |
| End-to-end | Playwright | From Phase 7 |
| Performance | Locust/k6 + ingestion timing harness | Phase 10 |
| AI evaluation | `backend/eval/`: P@K, R@K, MRR, citation correctness, faithfulness | From Phase 5 |

Integration tests are **skipped with a visible reason** (in the `-ra` summary) when
`REPOLENS_TEST_DATABASE_URL` is not set. CI always sets it, so they always run there.

## Current suite

| File | Covers |
|---|---|
| `tests/unit/test_config.py` | Env parsing, driver URL derivation, production secret/CORS validation, secret not in repr |
| `tests/unit/test_health.py` | Liveness; readiness ok / failing probe / timed-out probe (503) |
| `tests/unit/test_errors.py` | Problem+json shape, custom codes, 500 leaks nothing, 422 does not echo input, unknown route |
| `tests/unit/test_middleware.py` | Request id generation, safe passthrough, unsafe replacement, CORS allow/deny |
| `tests/unit/test_logging.py` | Secret redaction |
| `tests/unit/test_ids.py` | UUIDv7 bit layout, embedded timestamp, monotonicity |
| `tests/unit/test_security.py` | argon2id roundtrip, unique salts, JWT roundtrip/expiry/wrong key/`alg=none`/claim checks, refresh token hashing |
| `tests/unit/test_rate_limit.py` | Sliding window limit, key isolation, window sliding, concurrency, Retry-After, fail-open |
| `tests/unit/test_auth_api.py` | Auth HTTP layer with a fake service: validation, cookie flags, CSRF header, rate limits, bearer auth paths |
| `tests/unit/test_github_url.py` | Valid URL forms; SSRF-style and malformed inputs rejected |
| `tests/unit/test_github_client.py` | (respx) metadata, 404, rate limit + retry-after, 5xx/network transient, other 4xx permanent, commit resolution, redirect to codeload **without token**, redirect to foreign host blocked, download caps (header and streaming) |
| `tests/unit/test_archive.py` | git blob sha matches `git hash-object`; traversal/absolute/dot paths, links, FIFOs skipped; excluded dirs not read; large files hashed not kept; duplicates; entry and uncompressed (bomb) limits; garbage, **truncated** and bad-CRC archives rejected |
| `tests/unit/test_filters_languages.py` | Excluded dirs, skip classification, BOM, binary/minified/generated heuristics, language detection incl. shebangs |
| `tests/unit/test_parsing_python.py` | Kinds (function/method/constructor/nested), parents, decorated ranges, docstrings, signatures, every import form incl. relative levels and wildcard, call attribution to the enclosing symbol, keyword-arg bases skipped, syntax errors -> `partial` |
| `tests/unit/test_parsing_javascript.py` | ES imports (default/named/namespace/side effect), re-exports, `require`, dynamic `import()`, arrow-function variables and class fields, accessors/static, JSDoc, `new`, extends/implements; TS interfaces/types/enums/namespaces/abstract; TSX needs the TSX grammar |
| `tests/unit/test_parsing_java_cpp.py` | Java package-qualified names, records, modifiers/annotations, static/wildcard imports, generics stripped; C++ namespaces, templates, out-of-line `Foo::bar`, prototypes vs definitions, destructors, operators, includes, `std::`/`->` calls; C grammar with typedefs and pointer declarators |
| `tests/unit/test_parsing_base.py` | Timeout -> `failed`, symbol/reference caps -> `partial`, 3000-level nesting without recursion error, non-ASCII byte offsets, empty file, doc comment adjacency, registry mapping, adapter crash isolated per file, helpers, LIKE escaping |
| `tests/integration/test_parsing.py` | Symbols/references stored with real parent FKs, file statuses and version stats; **only changed files re-parsed on a new commit**; adapter version bump re-parses on the same commit (rows replaced, not duplicated); crashing adapter fails one file only; outline/search API (ranking, kind filter, literal `_`/`%`, validation); **tenant isolation** |
| `tests/unit/test_chunker.py` | Whole-symbol chunks, module gaps, leading comments (not C preprocessor lines), headers, folded class summaries, balanced overlapping windows with full coverage, budget never exceeded (3 budgets), giant single line, namespaces/declarations, Markdown headings and fences, text fallback, empty files, chunk cap, hash determinism, estimator basics |
| `tests/unit/test_embedding_providers.py` | Identifier tokenizer, fake determinism/normalisation/lexical similarity; OpenAI and Voyage request shapes, out-of-order responses, retries with Retry-After, long Retry-After deferred to the job, 5xx/network transient, 401 permanent without retry or body echo, malformed responses, defaults, key required, dimension limit, request grouping |
| `tests/integration/test_chunking_embedding.py` | Chunks stored with symbols, every chunk embedded, HNSW index valid, **ANN query uses the partial index (`EXPLAIN`)**, **unchanged files reuse chunks and vectors across commits**, **cross-repository dedupe (zero provider calls)**, parser upgrade keeps chunk ids and vectors (**regression from the first CI run**), chunker change replaces only the changed chunk, budget stop then completion, provider outage retry keeps progress, idempotent model registration, chunks API + stats, tenant isolation |
| `tests/integration/test_migrations.py` | Alembic upgrade -> downgrade -> upgrade; extensions and tables present/absent |
| `tests/integration/test_repositories_api.py` | Connect (202 + enqueue), error mapping, duplicates by GitHub id, per-user independence, **tenant isolation**, quota, keyset pagination, sync conflict, tree/file/languages after ingestion, traversal-looking paths 404, cascade delete |
| `tests/integration/test_ingestion_pipeline.py` | Full ingest, same-commit no-op, **content-addressed reuse across commits**, duplicate delivery, live-lease exclusion, **expired-lease takeover with fencing**, transient retry + backoff, bounded retries, permanent failure keeps previous index, DB-enforced single active job, sweeper |
| `tests/integration/test_auth_flow.py` | Real Postgres: register/login/me, citext uniqueness, enumeration-safe errors, rotation + reuse detection, per-session revocation, logout, **concurrent refresh (row lock)**, expiry, disabled users, cascade delete, hash-only storage |

### Verification status

| Check | Status (2026-12-14) |
|---|---|
| Unit tests | 233 passed (Windows, Python 3.12) |
| ruff, ruff format, mypy --strict | Pass |
| Migration SQL vs model DDL (0002-0005) | Compared offline (`alembic upgrade --sql` vs compiled metadata): identical apart from ordering and the deferred circular FK |
| Celery app | Imports without a broker; 3 tasks registered; acks_late, prefetch=1, beat schedule verified |
| Integration tests (53) | Run in CI (Postgres + pgvector service); the development laptop cannot run PostgreSQL. First CI runs found 2 real bugs, both fixed with regression coverage: `dict(Result)` crash in parse stats (every ingestion failed), and re-parse deleting chunks + vectors (defeated dedupe). Phases 1-4 count as verified once CI is green on the latest commit. |
| Real embedding providers | Tested against mocked HTTP only; no live OpenAI/Voyage call has been made (no API keys configured). |
| Parser on a real codebase | Smoke run over FastAPI's source (1,130 Python files): all `parsed`, no errors. No throughput figure is published until measured under controlled conditions (Phase 10). |
| Worker against real Redis + GitHub | **Not yet run** (manual smoke test via `docker compose up`) |

## Running

```bash
cd backend
uv run pytest                     # unit
uv run pytest -m integration      # needs REPOLENS_TEST_DATABASE_URL
```

## Rules

* No feature is reported as working without a test that exercises it.
* No performance number is reported without a reproducible measurement (hardware + dataset noted).
* External services (GitHub, LLM, embeddings) are faked in unit/integration tests; real calls only
  in explicitly-marked eval runs.
