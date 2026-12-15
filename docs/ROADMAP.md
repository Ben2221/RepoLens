# Roadmap

Each phase ends with: tests passing, docs updated, summary, and approval before the next phase.

| # | Phase | Deliverable | MVP | Status |
|---|---|---|---|---|
| 0 | Foundation | Monorepo, compose (pgvector, redis), config, logging, errors, health, Alembic baseline, CI, docs | Yes | **Done** (integration tests pending a local Docker install; run in CI) |
| 1 | Auth | Users, argon2id, JWT + refresh rotation, `current_user`, rate limiting | Yes | **Implemented**; unit-verified, integration tests pending a Postgres run |
| 2 | Repos + ingestion | GitHub client, job state machine, Celery, safe fetch/extract, filters, content-addressed files | Yes | **Implemented**; unit-verified, integration tests pending. SSE progress moved to Phase 7 (polling `GET /jobs/{id}` meanwhile). Sync endpoint already reuses unchanged files. |
| 3 | Parsing | Adapter protocol; Python, then JS/TS, Java, C++; symbols, imports, call sites | Yes | **Implemented**; adapters unit-verified (incl. C and TSX), DB integration tests pending. Symbol search API pulled forward from Phase 5 (name substring; trigram ranking/fusion stays in Phase 5). |
| 4 | Chunking + embeddings | Structural chunker, token-aware splitting, dedupe, providers (2 real + fake), HNSW | Yes | **Implemented**; unit-verified, DB integration tests pending. Real providers tested against mocked HTTP only (no API keys yet). |
| 5 | Retrieval + eval v1 | Vector, FTS, trigram, RRF hybrid, filters, search API, benchmark dataset, comparison | Yes | Next. Carry-overs: `tsvector` column on chunks (deferred from Phase 4), inline `model_id` in ANN queries (partial index), async query embedding |
| 6 | RAG Q&A | Prompt registry, context packing, validated citations, streaming, conversations | Yes | |
| 7 | Frontend MVP | Auth, dashboard, explorer, search, chat with citations, Playwright | Yes | |
| 8 | Incremental indexing | Sync, hash diff, reuse, re-resolution, GC, concurrency tests | Yes | |
| 9 | Graph | Resolution, `resolved_edges`, recursive CTE traversal, impact, explorer UI | Post-MVP | |
| 10 | Eval v2 + performance | Reranking, faithfulness, load tests, documented results | Post-MVP | |
| 11 | Hardening + deploy | Private repos (GitHub App), token encryption, RLS, deployment, screenshots | Post-MVP | |

Later ideas: webhooks for auto-sync, shared public-repo cache, more languages, code-quality
analysis, LSP-grade resolution.

## Technical risks

1. Cross-file symbol resolution (dynamic dispatch, re-exports, C++ overloads): confidence levels + honest UI.
2. C++ macros invisible to tree-sitter: best effort, documented.
3. Filtered ANN recall with HNSW: measure, iterative scans, partitioning.
4. Chunk granularity: class-summary + method chunks; tune with eval.
5. Broad "architecture" questions: deterministic repo-overview context.
6. Evaluation effort and LLM-judge noise: manual spot grading.
7. Embedding cost/throughput: batching, dedupe, caps.
8. Windows dev environment: Docker/WSL2 required for workers.
