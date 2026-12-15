# API

Interactive OpenAPI docs: `http://localhost:8000/docs` (disabled in production).
Versioned endpoints live under `/api/v1`. Infrastructure endpoints (`/health/*`) are unversioned.

## Conventions

* **Errors:** RFC 9457 `application/problem+json`:
  ```json
  {"type": "about:blank", "title": "Resource not found", "status": 404,
   "code": "not_found", "detail": "...", "request_id": "3f9c..."}
  ```
  Clients should switch on `code`, not on `title` or `detail`. Validation errors (422) include an
  `errors` list of `{loc, msg, type}` and never echo submitted values.
* **Request id:** every response carries `X-Request-ID`. A client-supplied id is kept if it matches
  `[A-Za-z0-9._-]{1,64}`; otherwise a new one is generated.
* **Ownership:** another user's resource returns 404, not 403, so its existence is not revealed.
* **Pagination:** cursor (keyset) based: `?cursor=&limit=`. (from Phase 1)
* **Async work:** job-creating endpoints return `202` with a `job_id` and accept an
  `Idempotency-Key` header. (from Phase 2)

## Implemented endpoints

| Method | Path | Response |
|---|---|---|
| GET | `/health/live` | `200 {"status":"ok"}`. Never touches dependencies. |
| GET | `/health/ready` | `200` or `503` with `{"status", "checks": {"postgres","redis"}}` |
| POST | `/api/v1/auth/register` | `201 UserOut`; `409 email_taken`; `422`; `429` |
| POST | `/api/v1/auth/login` | `200 TokenResponse` + refresh cookie; `401 invalid_credentials` / `account_disabled`; `429` |
| POST | `/api/v1/auth/refresh` | `200 TokenResponse` + rotated cookie; `401 missing_refresh_token` / `invalid_refresh_token` / `refresh_token_expired` / `refresh_token_reused`; `403 csrf_header_missing` |
| POST | `/api/v1/auth/logout` | `204`, cookie cleared, session (token family) revoked; `403 csrf_header_missing` |
| GET | `/api/v1/me` | `200 UserOut`; `401 missing_token` / `invalid_token` / `token_expired` |

### Auth model

```
POST /auth/login  {email, password}
  -> 200 {"access_token": "<JWT>", "token_type": "bearer", "expires_in": 900}
     Set-Cookie: repolens_refresh=<opaque>; HttpOnly; SameSite=Strict; Path=/api/v1/auth
```

* Send the access token as `Authorization: Bearer <JWT>` on every protected call. It expires in
  15 minutes (configurable).
* The refresh token lives only in an `HttpOnly` cookie scoped to `/api/v1/auth`. JavaScript never
  sees it.
* `/auth/refresh` and `/auth/logout` require the header `X-Requested-With` (any value) as a CSRF
  defence in addition to `SameSite=Strict`.
* Every refresh **rotates** the token. Presenting an already-used refresh token revokes the whole
  session (`refresh_token_reused`); the client must log in again.
* Clients should serialize refreshes (one in flight at a time), otherwise two tabs refreshing
  simultaneously will trip reuse detection.

### Rate limits (sliding window, per key)

| Endpoint | Key | Default |
|---|---|---|
| register | client IP | 5 / hour |
| login | client IP | 20 / minute |
| login | target email (case-insensitive) | 5 / 15 minutes |
| refresh | client IP | 60 / minute |
| add a repository | user | 20 / minute |

Exceeded limits return `429 rate_limited` with a `Retry-After` header (seconds).

### GitHub account (Phase 11)

Needed for private repositories only. All require `Authorization: Bearer`.

| Method | Path | Response |
|---|---|---|
| GET | `/api/v1/github/account` | `{enabled, login, install_url}`; `enabled` is false without a GitHub App |
| POST | `/api/v1/github/authorization` | `{url}`: send the browser there; `404 github_app_not_configured` |
| POST | `/api/v1/github/authorization/complete` `{code, state}` | Account; `400 github_state_invalid` / `github_authorization_failed`; `503 github_*` |
| DELETE | `/api/v1/github/account` | `204`; locks the user's private repositories |

A private repository is `404 repository_not_found` unless the App is installed there **and** the user may read it.
After access is lost, everything that shows its content is `403 repository_access_lost`; listing and deleting still work.

### Repositories and jobs (Phase 2)

All require `Authorization: Bearer`. Another user's repository or job is a `404`.

| Method | Path | Response |
|---|---|---|
| POST | `/api/v1/repositories` `{url}` | `202 {repository, job}`; `404 repository_not_found`; `409 repository_already_connected`; `403 repository_quota_exceeded`; `422 invalid_repository_url` / `private_repository_unsupported` / `repository_too_large`; `503 github_*` (+ `Retry-After`) |
| GET | `/api/v1/repositories?cursor=&limit=` | `Page[RepositoryOut]`, newest first |
| GET | `/api/v1/repositories/{id}` | `RepositoryOut` with `active_version` and `latest_job` |
| DELETE | `/api/v1/repositories/{id}` | `204` (cascades to versions, files, jobs) |
| POST | `/api/v1/repositories/{id}/sync` | `202 JobOut`; `409 job_already_active` |
| GET | `/api/v1/repositories/{id}/jobs?cursor=&limit=` | `Page[JobOut]` |
| GET | `/api/v1/jobs/{id}` | `JobOut`: `status`, `stage` (`queued`, `resolving`, `downloading`, `processing`, `parsing`, `chunking`, `embedding`, `finalizing`, `done`), `attempts`, `files_processed`, `bytes_downloaded`, `error_code` |
| GET | `/api/v1/repositories/{id}/tree?version=` | Flat sorted list of `{path, language, size_bytes, line_count, skip_reason}`; `409 repository_not_ready` |
| GET | `/api/v1/repositories/{id}/files?path=&version=` | File metadata + `content` (null when skipped); `404 file_not_found` |
| GET | `/api/v1/repositories/{id}/languages?version=` | Per-language files/bytes/lines + skip counters |

`version` defaults to the repository's active (latest successfully indexed) version. Older versions are
deleted after a while unless a conversation uses them (ADR-038); then they are `404 version_not_found`.

A succeeded job has `changes: {base_commit, added, modified, removed, unchanged}`: the files of the new
version compared with the one that was active before. It is `null` for the first indexing. All zeros
except `unchanged` means that there was nothing new. A renamed file counts as removed and added.

Job lifecycle: `queued -> running -> succeeded | failed`. Transient failures (GitHub 5xx,
rate limits, network) return to `queued` with backoff; `error_code` shows the last error.
Clients poll `GET /jobs/{id}`, or the repository, whose `latest_job` is the same (ADR-036).

`skip_reason` values: `binary`, `too_large`, `generated`, `non_utf8`, `excluded`, `file_limit`.

### Symbols (Phase 3)

| Method | Path | Response |
|---|---|---|
| GET | `/api/v1/repositories/{id}/symbols/outline?path=&version=` | `{path, language, parse_status, commit_sha, symbols[]}` in document order; each symbol has `id`, `parent_id` (build the tree client-side), `kind`, `name`, `qualified_name`, `start_line`, `end_line`, `signature`, `docstring`, `metadata`. `404 file_not_found` |
| GET | `/api/v1/repositories/{id}/symbols?q=&kind=&limit=&version=` | `{version_id, items[]}`: symbols whose name contains `q` (case-insensitive, 2-100 chars, `%`/`_` literal), ranked exact > prefix > shorter name; each item adds `path`, `language`. `kind` is one of the symbol kinds below; `limit` 1-100 (default 20) |

`kind` values: `class`, `interface`, `struct`, `enum`, `type_alias`, `function`, `method`,
`constructor`, `namespace`, `macro`. `parse_status`: `parsed`, `partial` (syntax errors or a
per-file cap hit: results are what tree-sitter recognised), `failed` (timeout or adapter error:
no symbols), or `null` (language not parsed). `GET /files` also returns `parse_status`.

Search is intentionally simple (substring + ranking) and not paginated: it is a "go to symbol"
lookup. Fuzzy and semantic search is `POST /repositories/{id}/search` (Phase 5).

### Chunks and index stats (Phase 4)

| Method | Path | Response |
|---|---|---|
| GET | `/api/v1/repositories/{id}/chunks?path=&version=` | `{path, commit_sha, chunker_version, chunks[]}`; each chunk: `id`, `kind`, `start_line`, `end_line`, `symbol_id`, `token_count` (estimated), `header`, `content`, `metadata` (`part`/`parts` for split chunks). `404 file_not_found` |

Chunk `kind`: `function` (function/method/constructor), `class` (whole small type),
`class_summary` (big type with member bodies folded to signatures), `module` (code outside
symbols), `section` (Markdown heading section), `text` (line windows for everything else).

`RepositoryOut.active_version.stats` now includes:

```json
{
  "languages": {...}, "skipped": {...},
  "parsing":   {"files": {"parsed": 120, "partial": 2}, "symbols": 1840},
  "chunking":  {"chunks": 2300, "tokens": 610000},
  "embedding": {"model": "voyage/voyage-code-3@1024", "embedded": 2300, "missing": 0,
                "this_job": {"new": 150, "reused": 2150, "tokens": 41000, "truncated": false}}
}
```

`missing > 0` means the per-job embedding budget stopped early (`truncated`) or the provider was
switched; the next sync of the same commit completes it. The numbers above are illustrative.

### Search (Phase 5)

| Method | Path | Notes |
|---|---|---|
| POST | `/api/v1/repositories/{id}/search` | Hybrid code search over one version. Rate limit: `rl_search_per_user` per minute (default 60), per user. `404` other users' repositories, `409 repository_not_ready`, `503 vector_search_unavailable` (`mode=vector` only) |

Request:

```json
{"query": "where is the bearer token extracted",
 "mode": "hybrid",
 "limit": 10,
 "filters": {"languages": ["python"], "path_prefix": "fastapi/security/"},
 "version_id": null}
```

* `mode`: `hybrid` (default) | `vector` | `fulltext` | `symbol`. Single modes exist for debugging
  and the benchmark.
* `query` 1-500 characters; `limit` 1-50; `path_prefix` is literal (no wildcards).

Response (values illustrative):

```json
{"version_id": "...", "commit_sha": "...", "query": "...", "mode": "hybrid",
 "identifiers": [],
 "embedding_model": "fake/hash-v1@256",
 "retrievers": {"vector":   {"status": "ok", "hits": 50, "ms": 8.1, "detail": null},
                "fulltext": {"status": "ok", "hits": 50, "ms": 3.2, "detail": null},
                "symbol":   {"status": "skipped", "hits": 0, "ms": 0.0,
                             "detail": "no identifiers in query"}},
 "took_ms": 14.0,
 "items": [{"chunk_id": 42, "path": "fastapi/security/http.py", "language": "python",
            "kind": "class", "start_line": 230, "end_line": 290, "symbol_id": 17,
            "header": "...", "content": "...", "metadata": {},
            "score": 0.0325, "ranks": {"vector": 2, "fulltext": 1},
            "scores": {"vector": 0.61, "fulltext": 0.12}, "exact_symbol": false}]}
```

* `score` is the RRF score: comparable within one response only. `ranks`/`scores` show which
  retriever found the chunk and its raw score (cosine similarity, IDF-weighted `ts_rank`, trigram
  similarity + 1 for a qualified-name match).
* `exact_symbol`: the chunk holds an exact definition of an identifier in the query (qualified
  match for dotted identifiers); up to 3 such hits are listed first. A function split into
  several windows appears once (its best-ranked window; `metadata.part`/`parts` say which).
* `reranker` (same shape as a retriever) is `null` unless a reranker is configured and `mode` is `hybrid`.
  Reranked hits have a `rerank_score`; `score` stays the RRF score, so it is no longer sorted.
* Retriever `status`: `ok`, `skipped` (not requested, no identifiers for `symbol`, or no vote for `vector`:
  the fake embeddings),
  `unavailable` (no vectors for the configured model), `error` (provider failure; detail = code).
* POST, not GET: the body carries filters. The request changes nothing.

### Conversations (Phase 6)

| Method | Path | Notes |
|---|---|---|
| POST | `/api/v1/conversations` | Body `{repository_id, version_id?, title?}`; `201`. Pinned to one indexed version (default: the active one). `409 repository_not_ready` |
| GET | `/api/v1/conversations?repository_id=&cursor=&limit=` | Own conversations, newest first |
| GET / DELETE | `/api/v1/conversations/{id}` | `404` for other users' conversations |
| GET | `/api/v1/conversations/{id}/messages?cursor=&limit=` | Messages with citations, newest first |
| POST | `/api/v1/conversations/{id}/messages` | Ask: body `{content}` (1-2000 characters); the answer is a `text/event-stream` |

Errors before the stream starts are ordinary problem+json: `409 answer_in_progress` (one answer at a
time per conversation), `429 rate_limited` (`rl_ask_per_user`, default 20 per minute),
`429 token_budget_exceeded` (`llm_daily_tokens_per_user`, rolling 24 hours). Nothing is saved then.

Events (values illustrative):

```
event: start
data: {"user_message_id": "...", "message_id": "...", "sources": [{"label": "C1", "chunk_id": 42, "path": "fastapi/security/http.py", "start_line": 230, "end_line": 290, "symbol": "HTTPBearer (class)"}]}

: ping

event: delta
data: {"text": "The token is read by `HTTPBearer` [C1]."}

event: done
data: {"citations": ["C1"], "invalid_citations": 0, "truncated": false, "model": "claude-opus-5-5", "usage": {"input_tokens": 5200, "output_tokens": 310}}
```

* `start.sources` is everything the model was shown; `done.citations` is what it cited. Link a
  `[C<n>]` marker only if its label is in `citations`.
* `truncated`: the model hit its output limit.
* Instead of `done`, a failed answer ends with `event: error` and
  `{"code": ..., "discard_text": bool}`. Codes: `llm_unavailable` (try again), `llm_timeout`,
  `llm_refused` (`discard_text` is true: remove the text shown so far), `llm_empty_answer`,
  `llm_error`, `internal_error`. The HTTP status is already 200 at that point.
* A stream that ends without `done` or `error` was cut off: reload the messages.
* Closing the connection stops the model. The partial answer is kept with status `cancelled`.
* Browsers: use `fetch` with a stream reader; `EventSource` cannot POST or send the bearer token.

Message `status`: `streaming`, `complete`, `failed` (see `error_code`), `cancelled`. Only `complete`
answers are used as context for later questions.

### Code graph (Phase 9)

All take an optional `version`. Symbol ids come from the symbol endpoints and belong to one version.

| Method | Path | Response |
|---|---|---|
| GET | `/api/v1/repositories/{id}/graph/symbols/{symbol_id}` | `{symbol, incoming[], outgoing[], incoming_total, outgoing_total}`. A link has `kind` (`call`, `use`, `inherit`), `resolution`, `path` + `line` of the first occurrence, `count`, and `node` (the other end). At most 200 links per direction |
| GET | `/api/v1/repositories/{id}/graph/impact/{symbol_id}?depth=&include_likely=` | `{items[], files, max_depth, truncated}`: everything that refers to the symbol directly (`depth` 1) or through others, nearest first. For a class, its members count too. `depth` 1-5 (default 3); at most 500 items |
| GET | `/api/v1/repositories/{id}/graph/modules?path=` | `{nodes[], edges[], truncated}`: the folders and files directly inside `path` and the imports between them. `imports` counts pairs of files. At most 40 nodes, the best connected ones |

* `resolution`: `exact` follows the language's naming rules; `likely` means the variable's type is unknown
  and only one visible class has such a method (ADR-039). An item of the impact list is `exact` if some path
  to it uses only exact links.
* A node with `id: null` is code at the top level of the file.
* **What is missing is not shown as missing:** calls through dynamic dispatch, reflection or a framework have
  no link. `stats.graph.references` of a version counts `exact`, `likely`, `external` (defined outside the
  repository) and `unresolved` references.
* Errors: `404 symbol_not_found`, `404 path_not_found`, `409 graph_not_ready` (the version was indexed
  before the graph existed, or a newer parser has replaced its symbols: sync the repository).
