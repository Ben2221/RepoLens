# Roadmap

Each phase ends with: tests passing, docs updated, summary, and approval before the next phase.

| # | Phase | Deliverable | MVP | Status |
|---|---|---|---|---|
| 0 | Foundation | Monorepo, compose (pgvector, redis), config, logging, errors, health, Alembic baseline, CI, docs | Yes | **Done**; verified in CI |
| 1 | Auth | Users, argon2id, JWT + refresh rotation, `current_user`, rate limiting | Yes | **Done**; verified in CI |
| 2 | Repos + ingestion | GitHub client, job state machine, Celery, safe fetch/extract, filters, content-addressed files | Yes | **Done**; verified in CI. Progress is polled, not streamed (ADR-036). |
| 3 | Parsing | Adapter protocol; Python, then JS/TS, Java, C++; symbols, imports, call sites | Yes | **Done**; verified in CI |
| 4 | Chunking + embeddings | Structural chunker, token-aware splitting, dedupe, providers (2 real + fake), HNSW | Yes | **Done**; verified in CI. Real providers tested against mocked HTTP only (no API keys yet). |
| 5 | Retrieval + eval v1 | Vector, FTS, trigram, RRF hybrid, filters, search API, benchmark dataset, comparison | Yes | **Done**; verified in CI, two benchmark runs recorded in TESTING.md. Benchmark uses the fake embedder until an API key is configured. Open: natural-language ranking (held-out MRR@10 0.302). |
| 6 | RAG Q&A | Prompt registry, context packing, validated citations, streaming, conversations | Yes | **Done**; verified in CI. Claude tested against mocked HTTP only: answer quality not measured yet (Phase 10). |
| 7 | Frontend MVP | Auth, dashboard, explorer, search, chat with citations, Playwright | Yes | **Done**; verified in CI, including a browser test of the whole Docker stack. Connecting a real GitHub repository from the browser has no automated test. |
| 8 | Incremental indexing | Sync, hash diff, reuse, GC, concurrency tests | Yes | **Done**; verified in CI |
| 9 | Graph | Resolution, `resolved_edges`, recursive CTE traversal, impact, explorer UI | Post-MVP | **Done**; verified in CI. Adding graph neighbours to the context of answers moved to Phase 10, where its effect can be measured. |
| 10 | Eval v2 + performance | Reranking, graph expansion of the context, faithfulness, load tests, documented results | Post-MVP | **Done**; verified in CI, results in TESTING.md. The load test found that the new full-text query is slow; the cause is found and fixed, its measurement waits for CI. Open: answer quality (needs a Claude API key). |
| 11 | Hardening + deploy | Private repos (GitHub App), no stored GitHub tokens (instead of encrypting them), RLS, deployment, screenshots | Post-MVP | **Done**; verified in CI, including backup and restore. Not tried with a real GitHub App or on a public server. |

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
