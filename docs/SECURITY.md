# Security

**Core principle:** repository contents are untrusted input. They are never executed, never
treated as instructions, and always sanitized before rendering.

## Implemented (Phase 0)

| Control | Where |
|---|---|
| No hardcoded secrets; config from env; `.env` gitignored | `app/core/config.py`, `.gitignore` |
| App refuses to start in production with a default/short secret or wildcard CORS | `Settings._reject_insecure_production_config` |
| `SecretStr` keeps secrets out of `repr()` and logs | `app/core/config.py` |
| Log redaction of secret-like keys (password, token, api_key, ...) | `app/core/logging.py` |
| Client request ids validated (no log injection) | `app/core/middleware.py` |
| Errors never leak exception details or stack traces; validation errors do not echo input | `app/core/errors.py` |
| CORS allow-list, explicit methods and headers | `app/main.py` |
| OpenAPI docs disabled in production | `app/main.py` |
| Per-connection `statement_timeout` | `app/infra/db.py` |
| Container runs as a non-root user | `backend/Dockerfile` |
| CI token is read-only (`permissions: contents: read`) | `.github/workflows/ci.yml` |

## Implemented (Phase 1: authentication)

| Threat | Control | Where |
|---|---|---|
| Offline password cracking after a DB leak | argon2id (memory-hard), per-hash salt, automatic re-hash on login when parameters change | `app/core/security.py` |
| Event-loop stalls from slow hashing | Hashing runs in a thread pool | `app/core/security.py` |
| Hash-DoS with huge passwords | Password length capped at 128 | `app/modules/auth/schemas.py` |
| User enumeration via login | Same error for unknown email / wrong password; dummy hash verification equalizes timing | `AuthService.authenticate` |
| JWT forgery / algorithm confusion | Algorithm pinned to HS256; `iss`, `aud`, `exp`, `type` required and checked | `decode_access_token` |
| Refresh-token theft | Opaque 256-bit tokens, stored only as SHA-256; HttpOnly + SameSite=Strict + path-scoped cookie; rotation with reuse detection revoking the whole family | `auth/service.py`, `auth/router.py` |
| Race between concurrent refreshes | `SELECT ... FOR UPDATE` on the token row | `AuthService.refresh` |
| CSRF on cookie-authenticated endpoints | SameSite=Strict + required `X-Requested-With` header (forces CORS preflight) | `require_csrf_header` |
| Disabled/deleted accounts keeping access | User re-loaded on every request; refresh revokes family for inactive users | `get_current_user` |
| Brute force / credential stuffing | Sliding-window limits per IP and per target account (atomic Lua in Redis) | `app/infra/rate_limit.py` |
| Duplicate accounts by case ("A@x" vs "a@x") | `citext` unique constraint | `users.email` |
| Tokens cached by proxies/browsers | `Cache-Control: no-store` on token responses | `auth/router.py` |

Accepted trade-offs (revisit later):

* **Registration reveals whether an email exists** (`409 email_taken`). Removing this requires
  email verification flows; mitigated by the register rate limit.
* **Rate limiter fails open** when Redis is down (availability over strictness), logged at ERROR.
* **Expired refresh tokens are not yet purged**; a periodic cleanup job arrives with Celery (Phase 2).

## Implemented (Phase 2: ingestion)

| Threat | Control | Where |
|---|---|---|
| SSRF via submitted URL | URL parsed to `(owner, name)` and validated against GitHub naming rules; credentials/ports/other hosts rejected; all outbound URLs built server-side | `parse_github_url` |
| SSRF via redirects | httpx request hook allows only `https` to `api.github.com` and `codeload.github.com`, checked on every hop; max 3 redirects | `GitHubClient._enforce_allowed_host` |
| Token leakage | Authorization header dropped by httpx on cross-origin redirects (tested); token optional, from env only | `GitHubClient` |
| Path traversal / symlink attacks | Archive is **never extracted to disk**; members read in memory; absolute paths, `..`, `.`, empty segments, links, devices, FIFOs skipped; file paths are DB keys only | `archive.py` |
| Tar / gzip bombs | Caps on compressed download (while streaming), total uncompressed bytes (from headers, before reading), entry count, per-file kept bytes, path length | `archive.py`, `github.py`, settings |
| Truncated/corrupt archives | gzip CRC + length trailer verified (tarfile's own stream mode does not) | `iter_archive` |
| Oversized repositories | GitHub-reported size checked at connect and again before download; per-user repository quota | `RepositoryService`, pipeline |
| Repository code execution | None: no hooks, builds, installs or interpreters are run on repository content | by design |
| Unlimited growth through repeated syncs | One active job per repository; old versions are garbage collected (Phase 8). Versions pinned by conversations stay: their number is not limited yet | `ingestion/gc.py` |
| Cross-tenant access | All repository/job/file queries scoped by `owner_id`; other users' resources return 404 | `RepositoryService` |
| Malformed content in DB | NUL-containing files classified binary; non-UTF-8 not stored as text | `filters.py` |

## Implemented (Phase 3: parsing)

| Threat | Control | Where |
|---|---|---|
| Parser CPU exhaustion (pathological input) | Per-file wall-clock budget enforced inside tree-sitter (progress callback) and during the tree walk; timed-out files are stored as `failed` | `TreeSitterAdapter.parse` |
| Stack exhaustion (deeply nested code) | Iterative tree walk (explicit stack), never recursive; tested with 3000 nesting levels | `base.py` |
| Row explosion (generated or hostile files) | Caps on symbols and references per file (`partial` when hit); strings (names, signatures, docstrings, targets) length-capped | `Collector`, settings |
| One bad file failing the whole repository | Adapter exceptions are caught per file and recorded as `failed` with the parser version, so the same blob is not retried forever | `stage.parse_file` |
| Repository code execution | Still none: tree-sitter only builds a syntax tree; imports are recorded as text, never resolved against the filesystem or executed | by design |
| SQL wildcard injection in search | `%`, `_`, `\` in user input escaped before `ILIKE` (bound parameter, never string-built SQL) | `escape_like` |
| Cross-tenant access | Symbol endpoints go through `RepositoryService.get_owned` + version resolution; tested 404 for other users | `SymbolService` |

## Implemented (Phase 4: chunking and embeddings)

| Threat | Control | Where |
|---|---|---|
| API key leakage | Keys only from env (`SecretStr`, redacted in logs/repr); sent only to the configured provider base URL; provider error bodies are never logged or returned (some echo inputs/headers) | `providers.py`, `config.py` |
| SSRF via provider URL | Base URLs are deployment configuration, never user input; redirects not followed | `_HttpEmbeddings` |
| Cost exhaustion | Per-job estimated-token budget; dedupe means repeated content is free; per-file chunk cap; request size caps (inputs and tokens) | settings, `pipeline._embed` |
| Worker blocked by rate limits | In-client retries capped at 20 s waits; longer `Retry-After` is handed to the job's backoff instead of sleeping | `_HttpEmbeddings._post` |
| Data sent to third parties | Only public repositories are indexed in the MVP; with a real provider, chunk text (and file paths in headers) goes to that provider. The `fake` provider sends nothing. Private repositories need explicit consent (Phase 11). | by design |
| Runtime DDL | Only integers from our own table are formatted into the HNSW `CREATE INDEX`; serialised by an advisory lock | `registry.py` |
| Chunker crash on hostile input | Per-file isolation (file gets no chunks, marked done); giant lines split by binary search; chunk count capped | `chunking/stage.py`, `chunker.py` |

## Implemented (Phase 5: search)

| Threat | Control | Where |
|---|---|---|
| Cross-tenant retrieval | Every retriever query is scoped by an ownership-checked `version_id` (`RepositoryService.get_owned` + `resolve_version`); other users get 404 (tested) | `RetrievalService`, `retrievers.py` |
| SQL injection | Hand-written SQL uses bind parameters for every user value (query text, identifiers, filters); `path_prefix` LIKE wildcards escaped. The only formatted values are the embedding model id and dimensions (integers from our own table, `int()`-coerced), required as literals by the partial HNSW index | `retrievers.py` |
| Cost / abuse | Search rate-limited per user (each request may call the embedding API); query <= 500 characters, `limit` <= 50, at most 5 identifiers per query, candidate depth capped (`search_candidates`) | `router.py`, `schemas.py`, `query.py` |
| Provider outage as DoS | Embedding failure degrades hybrid search to full-text + symbols instead of failing | `searcher.py` |
| Query text to third parties | With a real provider, search queries are sent to it for embedding (same provider as indexing) | by design |

## Implemented (Phase 6: questions and answers)

| Threat | Control | Where |
|---|---|---|
| Prompt injection from repository text | Repository text appears only inside `<source>` elements it cannot close (our own tags are neutralised, tested with hostile content); the system prompt declares it data. **Neither is a guarantee.** The damage is limited by design: the model has no tools, no secrets and only the asking user's repository in its context, so a successful injection can produce a misleading answer, nothing more | `prompts.py` |
| Invented sources | Unknown citation ids are removed on the server before the text is sent (ADR-012) | `citations.py` |
| Cost exhaustion | Questions per minute and tokens per 24 hours per user; usage survives deleting conversations; one answer at a time per conversation; limits on context, output and time; the model is stopped when the client leaves | `service.py`, `answer.py` |
| Cross-tenant access | Conversations are looked up by `user_id` (others get 404); the search uses the version pinned after an ownership check | `ConversationService` |
| Provider error details leaking | Clients get a stable code; provider messages are neither returned nor logged (they can echo the prompt) | `llm.py` |
| Data sent to third parties | With `anthropic`, the question, recent turns and retrieved code of public repositories go to Anthropic. The default `fake` provider sends nothing; `ollama` sends them only to the configured address, except that Ollama's `cloud` models run on ollama.com and count as a third party. Private repositories need explicit consent (Phase 11) | by design |
| Unsafe Markdown in answers | Answers are untrusted text. The API returns them unchanged; the web app renders them under the rules of Phase 7 below | `components/answer.tsx` |

## Implemented (Phase 7: web app)

| Threat | Control | Where |
|---|---|---|
| Script injection through answers or repository code | Answers are parsed to React elements; raw HTML is shown as text; code is highlighted to a tree of elements, never to an HTML string; lint forbids `dangerouslySetInnerHTML` | `components/answer.tsx`, `lib/highlight.ts` |
| An injected answer sends data out | Pictures are not rendered (they would load without a click); links only `http(s)`, opened without referrer. A link that the user clicks can still carry data | `components/answer.tsx` |
| Anything that gets past these rules | Content-Security-Policy: scripts, styles, pictures, fonts and connections only from the app's own origin; no framing | `frontend/nginx.conf` |
| Token theft by a script | Access token only in memory, refresh token only in the HttpOnly cookie; nothing in `localStorage`. A script running in the page could still act as the user while it is open | `api/client.ts` |
| A previous user's data after sign-out | Cached data and running answers are dropped; other tabs are signed out too | `app.tsx` |
| Faked client address against the per-IP limits | nginx overwrites `X-Forwarded-For`; Compose publishes the API port on this machine only | `nginx.conf`, `docker-compose.yml` |

## Implemented (Phase 9: code graph)

| Threat | Control | Where |
|---|---|---|
| Memory or table exhaustion by a hostile repository | Edges per version capped (`REPOLENS_GRAPH_MAX_EDGES`, marked `truncated`); references per file were capped before | `Resolver`, settings |
| Endless resolution (import cycles, cyclic class hierarchies, deeply nested annotations) | Limits on re-export hops, visited classes, includes and annotation length; tested with cycles and 5,000 nested brackets | `resolver.py`, `python.py` |
| Expensive impact queries | Depth at most 5, rows deduplicated per depth, 500 results, database statement timeout | `graph/service.py` |
| Access to another user's code through symbol ids (they are sequential) | Every id is looked up inside a version of a repository the user owns; tested 404 for other users | `GraphService` |
| Wildcards in the folder path | `startswith(..., autoescape=True)` | `GraphService.modules` |

## Implemented (Phase 10: local models, evaluation)

| Threat | Control | Where |
|---|---|---|
| Private code sent to a third party | Local embeddings and reranking keep it on the server; only the model files are downloaded, from Hugging Face | `core/local_models.py` |
| A reranker used to exhaust the CPU | Off by default; at most 100 candidates, one query at a time, search rate limit per user | `rerank.py`, settings |
| Graph context reaching another tenant's code | Links are read for the conversation's own version only | `rag/neighbors.py` |
| Cost and code leaving through the answer evaluation | Workflow starts by hand only; needs its own secret; the corpus is a public repository | `answers.yml` |
| An answer that manipulates the judge | It is passed as data in an element it cannot close; the verdict has a fixed JSON schema. Not a guarantee | `eval/answers.py` |
| Load test run on real data | Refuses `env=production` | `eval/load.py` |

Model files are not pinned to a revision: whoever controls the model repository could replace them. Pin or
mirror them before using local models in production.

## Implemented (Phase 11: private repositories, row-level security, deployment)

| Threat | Control | Where |
|---|---|---|
| Theft of stored GitHub tokens | None are stored. The user's token is used once and revoked; installation tokens are made on demand and kept in memory. The App's private key is the one secret to protect | `github/app_client.py` |
| Over-powerful token | Read-only, one repository, at most one hour | `open_repository` |
| Reading a repository through somebody else's installation | The App having access is not enough: GitHub is asked for the permission of the linked user | `GitHubClient.user_can_read` |
| Linking a foreign or recycled GitHub account | OAuth with PKCE; `state` is signed and names the user who started; accounts are compared by numeric id, not by login | `github/service.py` |
| Finding out that a private repository exists | Same `404` for "private" and "missing"; attempts are rate limited | `RepositoryService._find_on_github` |
| Keeping code after losing access | Checked before each sync and every 6 hours; then no content can be read. The rows stay until the user removes the repository. An outage of GitHub does not lock | `ingestion/access.py`, `ensure_access` |
| Private code sent to an AI provider by accident | The app does not start with both configured unless an explicit setting allows it | `Settings._check_github_app` |
| A query that forgets its owner check | Row-level security: Postgres returns no rows of other users | migration `0010`, `bind_tenant` |
| Exposed services | Only Caddy publishes ports; HTTPS with HSTS; secrets in `deploy/.env` | `deploy/compose.yml` |

Limits:

* Row-level security protects against our own mistakes, not against SQL injection: injected SQL could switch the role
  back. The content tables are not covered themselves (ADR-046).
* Up to six hours can pass between losing access and the lock.
* Dumps and the database volume are not encrypted by us. Use an encrypted disk.
* Registration is open to anybody who can reach the server.

## Planned

| Threat | Mitigation | Phase |
|---|---|---|
| Code execution | Not performed. If ever added: isolated, resource-limited containers without network | n/a |

## Reporting

This is a portfolio project; report issues via GitHub issues (no sensitive details) or privately
to the maintainer.
