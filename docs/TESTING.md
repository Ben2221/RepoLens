# Testing

## Layers

| Layer | Tooling | Runs where |
|---|---|---|
| Unit | pytest, httpx `ASGITransport`, dependency overrides | Locally and CI; no infrastructure needed |
| Integration | pytest against real Postgres + pgvector and Redis (`@pytest.mark.integration`) | CI service containers; locally with `docker compose up -d db redis` |
| Property-based | Hypothesis (chunker invariants, RRF) | From Phase 4 |
| Contract | Recorded GitHub responses (respx) | From Phase 2 |
| Frontend unit | Vitest, Testing Library (jsdom) | Locally and CI |
| Browser, mocked | Playwright: the built app against `frontend/e2e/mock-api.ts` | Locally and CI |
| Browser, full stack | Playwright against the running `docker-compose.yml` stack | CI |
| Performance | `backend/eval/load.py`: indexing time, search latency and vector recall by database size, API under concurrent clients | CI (`load.yml`) |
| AI evaluation | `backend/eval/`: ranking (`run.py`), answer context, faithfulness and citation correctness (`answers.py`) | CI (`eval.yml`); `answers.yml` by hand, it costs money |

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
| `tests/unit/test_parsing_names.py` | Uses, names hidden by parameters, JSX, receiver types in Python, Java and C++, annotations incl. 5,000 nested brackets |
| `tests/unit/test_local_models.py` | Order, normalisation and dimension check of local embeddings, which load failures are worth a retry, message without the extra, reranker (models replaced, nothing is downloaded) |
| `tests/unit/test_eval_answers_load.py` | Scores computed from a verdict, no score without a judge, judge request and unusable verdicts against mocked HTTP, closed-loop client, order of callers and callees |
| `tests/unit/test_graph_resolver.py` | Small multi-file projects in Python, TS, CommonJS, Java and C++: import forms, re-exports, inheritance, `self`/`super`, stated variable types, when a guess is allowed, cycles, edge limit |
| `tests/integration/test_graph.py` | Edges stored with statistics; **an unchanged file's call follows a change elsewhere**; graph kept, rebuilt and invalidated at the right times; callers, impact with cycle and depth, folder graph, 409 before the graph exists, **tenant isolation** |
| `tests/unit/test_chunker.py` | Whole-symbol chunks, module gaps, leading comments (not C preprocessor lines), headers, folded class summaries, balanced overlapping windows with full coverage, budget never exceeded (3 budgets), giant single line, namespaces/declarations, Markdown headings and fences, text fallback, empty files, chunk cap, hash determinism, estimator basics |
| `tests/unit/test_embedding_providers.py` | Identifier tokenizer, fake determinism/normalisation/lexical similarity; OpenAI and Voyage request shapes, out-of-order responses, retries with Retry-After, long Retry-After deferred to the job, 5xx/network transient, 401 permanent without retry or body echo, malformed responses, defaults, key required, dimension limit, request grouping |
| `tests/integration/test_chunking_embedding.py` | Chunks stored with symbols, every chunk embedded, HNSW index valid, **ANN query uses the partial index (`EXPLAIN`)**, **unchanged files reuse chunks and vectors across commits**, **cross-repository dedupe (zero provider calls)**, parser upgrade keeps chunk ids and vectors (**regression from the first CI run**), chunker change replaces only the changed chunk, budget stop then completion, provider outage retry keeps progress, idempotent model registration, chunks API + stats, tenant isolation |
| `tests/unit/test_retrieval_fusion.py` | RRF worked example, agreement beats a single top rank, deterministic ties, weights; **Hypothesis properties**: output is a duplicate-free ranking of the union, scores follow the definition, ranks are first positions, retriever order irrelevant, single list order preserved; window collapsing (the benchmark's split-vote case, best-ranked representative, property: one chunk per group, order kept); pinning exact definitions |
| `tests/unit/test_retrieval_query.py` | Identifier detection: snake/camel/Pascal case, dotted, `call()`, backticks, single-word queries, plain English yields none, dedupe, cap |
| `tests/unit/test_eval_harness.py` | Metrics (hit/recall/precision/MRR, multi-target, edge cases), nearest-rank percentile, shipped dataset valid, dataset validation, local tarball source (layout, include prefixes, deterministic commit, size cap), relevance rule, report rendering |
| `tests/integration/test_search.py` | Hybrid query fused from all three retrievers; English query skips the symbol retriever; full-text stemming, camelCase splitting, stopword-only query; qualified and misspelled symbol lookups; vector mode; language and path filters (literal `%`); **provider outage degrades hybrid, 503 for vector mode**; model without vectors reported; **tenant isolation**, 409 before indexing, validation, 401; per-user rate limit; generated `tsvector` contents and `repolens_code_text`; **windows of a big function return as one result**; exact definitions listed first and flagged |
| `tests/integration/test_eval_runner.py` | Benchmark runner end to end on a tiny corpus (real pipeline + search + metrics); re-run reuses the version; dataset targets missing from the repository are rejected |
| `tests/integration/test_migrations.py` | Alembic upgrade -> downgrade -> upgrade; extensions and tables present/absent |
| `tests/integration/test_repositories_api.py` | Connect (202 + enqueue), error mapping, duplicates by GitHub id, per-user independence, **tenant isolation**, quota, keyset pagination, sync conflict, tree/file/languages after ingestion, traversal-looking paths 404, cascade delete |
| `tests/integration/test_ingestion_pipeline.py` | Full ingest, same-commit no-op, **content-addressed reuse across commits**, duplicate delivery, live-lease exclusion, **expired-lease takeover with fencing**, transient retry + backoff, bounded retries, permanent failure keeps previous index, DB-enforced single active job, sweeper |
| `tests/integration/test_incremental.py` | Change report; a file left out by the limit is indexed later; garbage collection: shared files stay, pinned/active/recent versions stay, **interrupted run continues and a half-deleted commit can be indexed again**, busy repositories skipped; concurrency: **two workers with the same message**, readers see the old version until publish, repository deleted during a job, two sync clicks at once |
| `tests/integration/test_private_repositories.py` | Linking (foreign `state`, rejected code), private looks like missing, access lost and regained, GitHub outage does not lock, private turned public |
| `tests/integration/test_row_level_security.py` | Whole-table reads and writes as another user, no user left on pooled connections, every table has a grant and a policy or is listed as an exception |
| `tests/integration/test_auth_flow.py` | Real Postgres: register/login/me, citext uniqueness, enumeration-safe errors, rotation + reuse detection, per-session revocation, logout, **concurrent refresh (row lock)**, expiry, disabled users, cascade delete, hash-only storage |

### Verification status

| Check | Status (2026-12-15) |
|---|---|
| Unit tests | 384 passed (Windows, Python 3.12) |
| ruff, ruff format, mypy --strict (`app` + `eval`) | Pass |
| Migration SQL vs model DDL (0002-0006) | 0002-0005 compared offline (`alembic upgrade --sql` vs compiled metadata): identical apart from ordering and the deferred circular FK. 0006: generated-column expression and GIN index compared against the compiled model DDL; `alembic check` runs in CI |
| Phase 5 against Postgres | All 68 integration tests green in CI (run 49477092524, commit `eb2395d`) |
| Phase 8, local | 319 backend unit tests, ruff, mypy; 24 frontend unit and 16 mocked browser tests |
| Phase 8, CI | All four jobs green (run 49491019080): 319 unit, 95 integration, 16 mocked browser tests, 2 against the running stack |
| Phase 9, local | 350 backend unit tests, ruff, mypy; 29 frontend unit and 18 mocked browser tests. The queries were only compiled, not run |
| Phase 9, CI | All four jobs green (run 49501108214): 350 unit, 107 integration, 18 mocked browser tests, 2 against the running stack; no model/migration drift. The run before it failed on a bug in a test helper |
| Phase 10, local | 366 backend unit tests, ruff, mypy; 29 frontend unit and 18 mocked browser tests. The local embedding model and the reranker were run once for real. New SQL was only parsed with Postgres's grammar, not run |
| Phase 10, CI | All jobs green (run 49509236451, commit `78e31e3`): 366 unit, 114 integration, 29 frontend unit, 18 mocked browser tests, 2 against the running stack; no drift. Benchmark run 49509236526, load run 49509236556: results below |
| Phase 11, local | 384 backend unit tests, ruff, mypy; 29 frontend unit and 20 mocked browser tests. Migration and full-text SQL only parsed with Postgres's grammar |
| Phase 11, CI | All five jobs green (run 49515885691, commit `e800f9b`): 384 unit, 126 integration, 29 frontend unit, 20 mocked browser tests, 2 against the running stack, and the production setup with backup, data loss and restore; no drift. Search quality unchanged (run 49515885367). All workflows green again after the fix of the slow full-text query (CI run 49518554133, commit `5b423cc`) |
| GitHub App | Tested against mocked HTTP and a fake; **never against GitHub itself** |
| Answer quality | **Not measured**: `answers.yml` needs an Anthropic API key |
| Ollama provider | Unit tests against mocked HTTP; **never run against a real Ollama server** |
| Phase 7, local | Backend: 319 unit tests, ruff, mypy. Frontend: 23 unit tests, 15 mocked browser tests (Chrome), types, lint, build. All mocked browser tests that existed then (14) also passed once under the production Content-Security-Policy |
| Phase 7, CI | All four jobs green (run 49488640067): 319 unit, 83 integration, 15 mocked browser tests, both Docker images, 2 browser tests against the running stack |
| Phase 6 | 318 unit and 83 integration tests green in CI (run 49481823275, commit `7ac089b`); no model/migration drift |
| Benchmark dataset | All 46 targets of `fastapi-0.140.0.json` resolve to symbols when the 0.140.0 source is parsed with our adapters (offline check) |
| Celery app | Imports without a broker; 3 tasks registered; acks_late, prefetch=1, beat schedule verified |
| Integration tests (53, phases 0-4) | Green in CI (run 49468638293, Postgres + pgvector service); the development laptop cannot run PostgreSQL. Earlier CI runs found 2 real bugs, both fixed with regression coverage: `dict(Result)` crash in parse stats (every ingestion failed), and re-parse deleting chunks + vectors (defeated dedupe). |
| Real embedding providers | Tested against mocked HTTP only; no live OpenAI/Voyage call has been made (no API keys configured). |
| Parser on a real codebase | Smoke run over FastAPI's source (1,130 Python files): all `parsed`, no errors. No throughput figure is published until measured under controlled conditions (Phase 10). |
| Worker against real Redis + GitHub | **Not yet run** (manual smoke test via `docker compose up`) |

## Questions and answers (Phase 6)

* **Unit:** citation filter (a property test checks that the result does not depend on how the stream is
  cut), packing, prompt escaping with hostile source text, every way an answer can end (complete,
  truncated, refused, provider error, timeout, client gone, failed save), disconnects on both of
  Starlette's streaming code paths, and the Claude provider against mocked HTTP.
* **Integration (CI only):** ask, stream, store and reload; concurrent questions; deletion during an
  answer; orphaned answers; token budget; tenant isolation. The model is scripted.
* **Not covered:** no live Claude call has been made, and **answer quality has not been measured**. The
  evaluation exists (see "Answer quality"), but needs an API key.

## Web app (Phase 7)

* **Unit:** session handling (one refresh for many failing requests, retry, sign-out), reading the
  answer stream whatever way it is cut, line ranges and the file tree, rendering hostile answers.
* **Browser, mocked:** every user journey, plus what is hard to cause in the real API: slow, stopped,
  failed and refused answers, an expired token, following a growing answer, no request to other
  servers, phone width. The mock's responses are typed by the generated API types, so it cannot drift
  from the schema unnoticed; its *behaviour* is still an imitation.
* **Browser, full stack:** nginx, API, Postgres, Redis and the pipeline are real, the model is the fake
  one. Checks search, an answer with citations, reload, delete, the security headers and that a new
  user sees nothing of others.
* `tests/unit/test_openapi.py` (backend): the schema can be generated. It could not after Phase 6,
  which also broke `/docs`; no test had asked for it.
* **Not covered:** connecting a real GitHub repository through the worker from the browser; browsers
  other than Chromium; screen readers.

## Code graph (Phase 9)

How many references get a link, and how many links are right. Measured on 2026-12-15 by running parser and
resolver without a database; "external" means defined outside the repository.

| Repository | References | exact | likely | external | unresolved |
|---|---|---|---|---|---|
| FastAPI (1,134 files) | 27,350 | 9,584 | 13 | 13,207 | 4,546 |
| RepoLens backend (162 files) | 11,857 | 4,278 | 34 | 4,774 | 2,771 |

* **Correctness, by reading random samples:** about 80 exact links of these two repositories and 30 of a
  TypeScript project: no wrong one found. 37 likely links: 34 right, 3 wrong or doubtful
  (for example SQLAlchemy's `.label()` linked to our `ModelSpec.label`).
* **This is a small manual check by the author of the resolver, not a benchmark.** It says little about
  *missing* links, and Java and C++ were only tested on small examples.
* Most unresolved references are built-in functions (`len`) and methods of values whose type is not stated
  (`response.json()`).

## Retrieval benchmark

`backend/eval/` measures search quality on a real codebase, not on fixtures written to pass.

* **Corpus:** FastAPI at tag `0.140.0`: the library (`fastapi/`, 48 files) plus `docs_src/`
  (461 example files). The examples are deliberate distractors: they use the same names
  (`Depends`, `OAuth2PasswordBearer`, `Query`) as the library code the queries target.
* **Queries:** 36 hand-written queries, each with one or two target definitions
  (`path` + qualified symbol): 12 `identifier` ("solve_dependencies"), 16 `natural`
  ("check whether a status code allows a response body"), 8 `mixed`
  ("how does Depends() declare a dependency"). Written by us against the source; a
  small set, so differences of one or two queries are noise.
* **Held-out queries:** `fastapi-0.140.0-heldout.json`, 24 more queries (6 / 12 / 6) with targets
  that the main set does not use. Written after ranking was tuned and before any result on them was
  seen. Ranking must not be tuned on them, or they stop being evidence for unseen queries.
* **Pipeline:** the runner indexes the checkout with the production ingestion pipeline
  (a local folder served through the GitHub client interface), then calls the same `HybridSearcher`
  the API uses, once per query per mode (`hybrid`, `vector`, `fulltext`, `symbol`).
* **Relevance:** a returned chunk is relevant to a target when it is in the target's file and was
  built for the target symbol or overlaps its lines (class summaries count only for their own
  class).
* **Metrics:** hit@1/5/10, recall@10, P@5, MRR@10, plus per-category MRR and p50/p95 latency of one
  search call (single client, CI runner; not a load test).
* **Embeddings:** the default `fake` provider (feature hashing) is a *lexical* stand-in, so the
  `vector` row measures little until a real model is configured
  (`REPOLENS_EMBEDDING_PROVIDER=voyage` + key).
* **Where:** `.github/workflows/eval.yml` (manual, or on pushes touching retrieval/indexing code);
  report on the run's summary page and as the `eval-results` artifact.

### Results

Corpus as indexed: 520 files, 1,359 symbols, 2,104 chunks, all embedded with `fake/hash-v1@256`.
Latency from a GitHub-hosted runner (single client).

**Run 1: baseline** (commit `955955a`, workflow run 49473156015)

| mode | hit@1 | hit@5 | hit@10 | recall@10 | P@5 | MRR@10 | p50 ms | p95 ms |
|---|---|---|---|---|---|---|---|---|
| hybrid | 0.44 | 0.78 | 0.89 | 0.85 | 0.22 | 0.586 | 14.0 | 21.1 |
| vector (fake) | 0.19 | 0.50 | 0.64 | 0.61 | 0.11 | 0.304 | 4.3 | 4.6 |
| fulltext | 0.36 | 0.78 | 0.89 | 0.88 | 0.27 | 0.533 | 7.4 | 13.1 |
| symbol | 0.53 | 0.58 | 0.58 | 0.57 | 0.12 | 0.556 | 4.9 | 7.5 |

MRR@10 by category (identifier / natural / mixed): hybrid 0.724 / 0.523 / 0.503;
fulltext 0.806 / 0.444 / 0.299; symbol 1.000 / 0.062 / 0.875; vector 0.322 / 0.383 / 0.121.

What it showed:

* Hybrid was best overall, but **worse than full-text and symbol search on identifier queries**.
  `get_openapi` was ranked 1st by both full-text and symbol search and missing from hybrid's top
  10; `FastAPI.setup` (exact qualified match) was missing too.
* Cause 1, split votes: `get_openapi` is stored as several windows. Full-text ranked one window
  first, symbol search another, so each got a single RRF vote, while `docs_src` example chunks
  found at middling ranks by all three retrievers summed three.
* Cause 2: an exact definition match counted like any other single vote.
* Two queries (`nl-02` JSON encoding, `nl-10` response serialisation) were missed by every mode.
  The target functions do contain words from the query ("JSON", "Pydantic", "validate",
  "serialize"), but other chunks ranked higher. Cause not investigated further.

**Run 2: windows collapsed + exact definitions first** (ADR-030; commit `eb2395d`, workflow run
49477092512)

| mode | hit@1 | hit@5 | hit@10 | recall@10 | P@5 | MRR@10 | p50 ms | p95 ms |
|---|---|---|---|---|---|---|---|---|
| hybrid | 0.67 | 0.89 | 0.92 | 0.88 | 0.21 | 0.756 | 12.0 | 17.5 |
| vector (fake) | 0.19 | 0.50 | 0.64 | 0.61 | 0.10 | 0.304 | 4.2 | 4.4 |
| fulltext | 0.36 | 0.81 | 0.89 | 0.88 | 0.21 | 0.543 | 7.1 | 13.3 |
| symbol | 0.53 | 0.58 | 0.58 | 0.57 | 0.12 | 0.556 | 3.8 | 5.8 |

Hybrid MRR@10 by category, run 1 to run 2: identifier 0.724 to 1.000, mixed 0.503 to 0.917,
**natural 0.523 to 0.492 (worse)**.

* Better (9 queries): `id-01`, `id-05`, `id-06`, `id-11`, `mx-01`, `mx-03`, `mx-04`, `mx-07`, `mx-08`.
* Worse (4 queries): `nl-01` 4 to 5, `nl-03` 2 to 3, `nl-07` 2 to 3, `nl-08` 8 to outside the top 10.
  These queries contain no identifiers, so pinning cannot affect them; the change comes from
  collapsing windows, which also raises big functions that are not the answer.
* The identifier score is 1.000 largely **by construction**: those targets are the exact
  definitions that pinning puts first. The fix was also designed on these same 36 queries, so
  the gain is not evidence for unseen queries; that needs a held-out query set.
* On natural-language queries hybrid (0.492) is only slightly ahead of full-text alone (0.462).
* Latency differences between the runs are within what separate CI machines can produce.

**Held-out queries, first run** (same ranking code as run 2; commit `7ac089b`, workflow run 49481823324)

| mode | hit@1 | hit@5 | hit@10 | recall@10 | P@5 | MRR@10 | p50 ms | p95 ms |
|---|---|---|---|---|---|---|---|---|
| hybrid | 0.58 | 0.67 | 0.71 | 0.71 | 0.18 | 0.630 | 12.3 | 17.7 |
| vector (fake) | 0.25 | 0.42 | 0.42 | 0.42 | 0.11 | 0.326 | 4.1 | 4.3 |
| fulltext | 0.38 | 0.58 | 0.71 | 0.69 | 0.16 | 0.484 | 6.9 | 11.3 |
| symbol | 0.46 | 0.50 | 0.50 | 0.50 | 0.11 | 0.479 | 4.0 | 6.4 |

MRR@10 by category (identifier / natural / mixed): hybrid 1.000 / 0.302 / 0.917;
fulltext 0.917 / 0.350 / 0.319; symbol 1.000 / 0.000 / 0.917; vector 0.583 / 0.111 / 0.500.

* Hybrid is again the best mode overall (0.630; 0.756 on the main set). The two sets contain different
  questions, so the difference mixes query difficulty with any overfitting to the main set.
* **Queries that name an identifier work on unseen queries too** (1.000 and 0.917, the same as on the
  main set). That is expected from the pinning rule, not a sign of better ranking in general.
* **Natural-language questions are weak:** MRR@10 0.302, and 7 of 12 have no correct result in the top
  10. Full-text alone scores slightly higher (0.350, one more query found).
* This limits answers too: the model can only explain code that search found. The main suspect is the
  fake embedder, which matches words and not meaning; measuring with a real embedding model
  comes before further ranking changes.

## Ranking changes of Phase 10 (offline experiments)

The laptop has no Postgres, so ranking was studied with a Python copy of the Postgres formulas. It
reproduces the CI numbers of the old ranking (full-text MRR@10 0.543 in both; hybrid 0.748 against
0.756), so its comparisons are meaningful. These are not CI results; those are in the next section. The
held-out queries were not looked at.

Two query sets: the 36 main queries, and a **development set** of 400 queries made automatically: the first
sentence of a function's docstring must find the function, with all docstrings removed from the code
(6,408 chunks of httpx, httpcore, starlette, celery, anyio and structlog). It is larger and nobody chose the
questions, but docstrings share more words with the code than real questions do.

| MRR@10 | main set | development set |
|---|---|---|
| Full-text, `ts_rank_cd` with length normalisation (before) | 0.543 | 0.187 |
| Full-text, same with IDF | 0.558 | 0.258 |
| **Full-text, `ts_rank` per word with IDF, no length normalisation (now)** | **0.838** | **0.446** |
| Full-text, BM25 | 0.693 | 0.399 |
| Hybrid before, fake embeddings | 0.748 | 0.260 |
| Hybrid now, fake embeddings voting | 0.777 | 0.332 |
| **Hybrid now, without fake embeddings (new default)** | **0.880** | **0.435** |
| Vector alone, `bge-small-en-v1.5` | 0.692 | 0.548 |
| Hybrid now, with `bge-small-en-v1.5` | 0.823 | 0.512 |

* **The weak spot was full-text, not the missing model.** Postgres does not know how rare a word is, so
  "request" counted as much as "multipart" (ADR-041).
* **The fake embeddings did harm** in hybrid search: they repeat the words, with noise (ADR-042).
* **A real model is not a clear win for these two sets:** hybrid with it is better on the development set
  and worse on the main set than without. Weights that help one set hurt the other, so fusion keeps equal
  weights. Vector search alone even beat hybrid on the development set.
* **Reranking did not convince** (ADR-043). First 100 development queries, best 20 candidates: hybrid 0.542,
  with `ms-marco-MiniLM-L-6-v2` 0.478, with `jina-reranker-v1-turbo-en` 0.527, though hit@10 rose from 0.73 to
  0.76 and 0.83. On the main set MiniLM raised MRR from 0.848 to 0.884 (measured with a BM25 stand-in for
  full-text). It took 1.1 to 1.4 s per query on the laptop.
* The formula was chosen on these sets, so the gain on them is optimistic. The held-out run decides.

## Benchmark results of Phase 10 (CI)

Run 49509236526, commit `78e31e3`. MRR@10, with hit@10 in brackets:

| mode | main, fake | main, bge-small | **held-out, fake** | **held-out, bge-small** |
|---|---|---|---|---|
| hybrid | 0.894 (1.00) | 0.889 | **0.727 (0.79)** | **0.792 (0.92)** |
| hybrid + rerank | 0.869 | 0.866 | 0.785 (0.83) | 0.764 (0.79) |
| vector | 0.304 | 0.678 | 0.326 (0.42) | 0.819 (0.96) |
| fulltext | 0.838 | 0.838 | 0.675 (0.79) | 0.675 (0.79) |
| symbol | 0.556 | 0.556 | 0.479 (0.50) | 0.479 (0.50) |

* **The gain holds on questions nobody tuned for:** held-out hybrid went from 0.630 to 0.727, full-text from 0.484
  to 0.675, natural-language questions in hybrid from 0.302 to 0.455. It is smaller than on the main set
  (0.756 to 0.894), as expected.
* **A real embedding model helps where it matters:** natural-language questions 0.584 in hybrid, 0.736 with vector
  search alone. On the held-out set vector search alone even beats hybrid (0.819 against 0.792). With 24 queries
  that is a difference of one or two ranks, and tuning the weights on this set would spoil it, so it
  stays an observation.
* **Reranking stays off:** it helped one of four columns and hurt three, and made the median search 2.5 to
  7 times slower.
* **It made full-text search slow**, see "Load and scale".

## Answer context (Phase 10)

`eval.run` also reports how often the packed sources of an answer contain the target definitions, for
`REPOLENS_ANSWER_GRAPH` = `off`, `spare` and `early`. `fastapi-0.140.0-relations.json` has 18 questions such as
"who calls ensure_multipart_is_installed", whose targets are the other end of the link. They were written
to measure this feature, so they favour it; the other two sets show what it costs elsewhere.

Run 49509236526. Share of targets covered, and the mean size of the context in tokens:

| set, embeddings | off | spare | early | tokens, off to spare |
|---|---|---|---|---|
| relations, fake | 0.833 | 0.972 | 0.972 | 3,911 to 4,641 |
| relations, bge-small | 0.731 | 0.972 | 0.972 | 3,988 to 4,790 |
| main, fake | 0.986 | 1.000 | 1.000 | 3,615 to 4,753 |
| main, bge-small | 1.000 | 1.000 | 1.000 | 3,494 to 4,688 |
| held-out, fake | 0.792 | 0.792 | 0.792 | 3,262 to 4,148 |
| held-out, bge-small | 0.917 | 0.917 | 0.917 | 3,116 to 4,045 |

Questions about relations gain, the others neither gain nor lose, and the context grows by about 19 to 34 %.
`spare` and `early` cover the same targets, so the default stays `spare`, which cannot push out a search result.
Covering a target is not the same as a better answer; that needs the next section.

## Answer quality (Phase 10)

`eval.answers` asks 20 questions through the production answer path. Six of them ask for things FastAPI does not
have. A second model call splits each answer into statements and names the sources that support each one;
faithfulness, citation correctness, uncited statements and correct refusals are computed from that list.

* **Not run yet:** it needs an API key and costs money (two calls per question with up to 8,000 tokens of code
  each). Workflow `answers.yml`, by hand, after adding the repository secret `ANTHROPIC_API_KEY`.
* **Limits:** by default the judge is the model that wrote the answers, which may be lenient with itself
  (`--judge-model`), and 20 questions are few. The JSON report lists every statement for checking by hand.

## Load and scale (Phase 10)

`eval.load` measures the first index and a sync after a one-file change; the latency of each retriever and the
recall of the approximate vector index, alone and next to 50 copies of the repository owned by somebody else;
and the API with 1, 4 and 16 clients that each wait for their answer before asking again.

* Copies are the hard case for an index that filters by tenant afterwards: every copy matches equally well.
* Client, API and database share one CI machine, and there is one API process. The numbers compare sizes and
  versions with each other; they are no capacity plan.

Run 49509236556, commit `78e31e3`, 4 CPUs, fake embeddings. First index 6.24 s (520 files, 2,104 chunks); sync
after a one-file change 0.65 s; both without the download.

| chunks in the database | fulltext p50 / p95 ms | symbol | vector | hybrid | vector recall@10 |
|---|---|---|---|---|---|
| 2,106 (alone) | 158.0 / 594.9 | 2.3 / 2.9 | 4.4 / 4.6 | 160.1 / 589.9 | 0.981 |
| 107,356 (50 copies of others) | 194.1 / 667.4 | 5.1 / 10.8 | 7.5 / 8.4 | 192.4 / 675.3 | 1.000 |

| API, with 50 copies | 1 client | 4 clients | 16 clients | p95 at 16 clients |
|---|---|---|---|---|
| search | 3.7 requests/s | 8.7 | 7.9 | 7,066 ms |
| impact | 197.9 | 299.9 | 302.9 | 58 ms |
| symbols | 169.3 | 276.9 | 278.2 | 65 ms |

No request failed.

* **Other people's data costs little:** 50 times more rows added 23 % to full-text search and about 3 ms each
  to the others. In the large database the planner did not use the HNSW index but compared
  the version's own vectors exactly, hence the recall of 1.000.
* **The new full-text query was a regression.** Before Phase 10 its median was 7 ms (run 49481823324); now it was
  20 times that, and search stopped growing at about 10 requests per second.

**First attempt, wrong.** Without a database at hand we guessed that the stored `tsvector` was unpacked too often, and
changed the query accordingly. Run 49515885385 (commit `e800f9b`) showed no gain: full-text p50 / p95 238.5 / 563.4 ms
alone and 630.5 / 1,506.3 ms with 50 copies.

**The cause,** from the plan of the slowest query that this run recorded: the planner expected one scored row and got
3,607. For each of them it counted all chunks of the version again: 3,607 times 0.6 ms, 2.2 of 2.25 seconds. Finding and
scoring the matches took about 10 ms.

**The fix** marks the counts as `MATERIALIZED`, so they are computed once. A test checks the plan for it. Run
49518554009, commit `5b423cc`:

| chunks in the database | fulltext p50 / p95 ms | hybrid p50 / p95 ms | search, 1 / 4 / 16 clients (requests/s) | p95 at 16 clients |
|---|---|---|---|---|
| 2,106 (alone) | 5.9 / 9.1 | 6.6 / 9.8 | 88.8 / 163.1 / 165.4 | 120 ms |
| 107,356 (50 copies) | 24.2 / 43.6 | 28.0 / 46.4 | 67.7 / 134.8 / 143.8 | 151 ms |

No request failed, and the search quality is the same as before (run 49518554158). What still grows with other people's
data is the full-text index scan: it returns everybody's matches (94,300 rows for the slowest query, 79 ms in
total) before the version is applied. With far more tenants, this is the next thing to change.

**Row-level security** came with the same run. With one client and no copies, symbol search went from 212.9 to 196.2
requests per second (p50 4.6 to 5.0 ms) and impact from 179.3 to 161.7 (5.5 to 6.2 ms). That fits one more short
query per transaction, but the runs used different machines, so it is an indication, not a measurement.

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
