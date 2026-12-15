/**
 * A small in-memory stand-in for the API, for browser tests and for working on the
 * frontend without Docker:
 *
 *   node e2e/mock-api.ts          (then, in another terminal)
 *   npm run dev                   sign in with demo@example.com / correct horse battery
 *
 * Response types come from the generated schema, so a changed API breaks the type check
 * here too. The question decides the answer: "slow", "fail", "refuse" or "attack" in it.
 */
import { randomUUID } from "node:crypto";
import { createServer, type IncomingMessage, type ServerResponse } from "node:http";
import type { components } from "../src/api/schema";

type S = components["schemas"];

const PORT = Number(process.env.PORT ?? 8000);
const PASSWORD = "correct horse battery";
const NOW = "2026-12-15T09:00:00Z";
const SHA = "3f9c2d1e".repeat(5);

const FILES: Record<string, string> = {
  "README.md": "# Shop\n\nA small demo shop.\n",
  "app/auth.py": `import hashlib
import hmac


def hash_password(password: str, salt: bytes) -> str:
    """Derive a slow hash, so that a stolen table is hard to crack."""
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
    return digest.hex()


def verify_password(password: str, salt: bytes, stored: str) -> bool:
    return hmac.compare_digest(hash_password(password, salt), stored)
`,
  "app/orders.py":
    Array.from({ length: 400 }, (_, i) => `TOTAL_${i + 1} = ${i + 1}`).join("\n") + "\n",
  "web/client.ts": "export const getUser = (id: string) => fetch(`/users/${id}`);\n",
};
const languageOf = (path: string) =>
  path.endsWith(".py") ? "python" : path.endsWith(".ts") ? "typescript" : "markdown";
const lineCount = (text: string) => text.split("\n").length - 1;

const SOURCES: S["CitationOut"][] = [
  {
    label: "C1",
    chunk_id: 1,
    path: "app/auth.py",
    start_line: 5,
    end_line: 8,
    symbol: "hash_password (function)",
  },
  {
    label: "C2",
    chunk_id: 2,
    path: "app/auth.py",
    start_line: 11,
    end_line: 12,
    symbol: "verify_password (function)",
  },
  { label: "C3", chunk_id: 3, path: "app/orders.py", start_line: 300, end_line: 310, symbol: null },
];
const ANSWER = `Passwords are never stored as text. \`hash_password\` derives a key with **scrypt**, a deliberately slow function [C1].

When someone signs in, \`verify_password\` hashes the given password again and compares the results in constant time, so the timing gives nothing away [C2]:

\`\`\`python
hmac.compare_digest(hash_password(password, salt), stored)
\`\`\`
`;

// --- state -------------------------------------------------------------------------------

const refreshTokens = new Map<string, string>(); // token -> email
const accessTokens = new Map<string, string>();
const accounts = new Map([["demo@example.com", PASSWORD]]);
const jobPolls = new Map<string, number>();
let repositories: S["RepositoryOut"][] = [];
let conversations: S["ConversationOut"][] = [];
let githubLogin: string | null = null;
const messages = new Map<string, S["MessageOut"][]>(); // oldest first

const version = (): S["VersionOut"] => ({
  id: randomUUID(),
  commit_sha: SHA,
  status: "ready",
  file_count: 4,
  indexed_file_count: 4,
  total_bytes: 9000,
  created_at: NOW,
  indexed_at: NOW,
  stats: { languages: { python: {}, typescript: {}, markdown: {} } },
});
const repository = (full_name: string, description: string): S["RepositoryOut"] => ({
  id: randomUUID(),
  provider: "github",
  full_name,
  default_branch: "main",
  description,
  size_kb: 12,
  private: false,
  access_lost_at: null,
  created_at: NOW,
  html_url: `https://github.com/${full_name}`,
  active_version: version(),
  latest_job: null,
});
const job = (repository_id: string): S["JobOut"] => ({
  id: randomUUID(),
  repository_id,
  version_id: null,
  kind: "full",
  status: "running",
  stage: "parsing",
  attempts: 1,
  files_processed: 3,
  bytes_downloaded: 9000,
  error_code: null,
  error_detail: null,
  created_at: NOW,
  started_at: NOW,
  finished_at: null,
  changes: null,
});

function reset() {
  githubLogin = null;
  repositories = [repository("acme/shop", "A small demo shop")];
  conversations = [];
  messages.clear();
  refreshTokens.clear();
  accessTokens.clear();
  jobPolls.clear();
}
reset();

/** Indexing "finishes" after the job was looked at a few times. */
function poll(r: S["RepositoryOut"]): S["RepositoryOut"] {
  if (r.latest_job?.status !== "running") return r;
  const seen = (jobPolls.get(r.id) ?? 0) + 1;
  jobPolls.set(r.id, seen);
  if (seen > 2) {
    const changes: S["JobOut"]["changes"] = r.active_version
      ? {
          base_commit: r.active_version.commit_sha,
          added: 1,
          modified: 2,
          removed: 0,
          unchanged: 1,
        }
      : null;
    r.active_version = version();
    r.latest_job = {
      ...r.latest_job,
      status: "succeeded",
      stage: "done",
      finished_at: NOW,
      changes,
    };
    jobPolls.delete(r.id);
  }
  return r;
}

// --- answers ---------------------------------------------------------------------------------

const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

async function answer(res: ServerResponse, conversation: S["ConversationOut"], question: string) {
  const list = messages.get(conversation.id) ?? [];
  messages.set(conversation.id, list);
  const base = {
    error_code: null,
    truncated: false,
    model: null,
    prompt_version: null,
    citations: [],
    created_at: NOW,
    completed_at: NOW,
  };
  const asked: S["MessageOut"] = {
    ...base,
    id: randomUUID(),
    role: "user",
    content: question,
    status: "complete",
  };
  const reply: S["MessageOut"] = {
    ...base,
    id: randomUUID(),
    role: "assistant",
    content: "",
    status: "streaming",
  };
  list.push(asked, reply);
  conversation.title ??= question;

  res.writeHead(200, { "Content-Type": "text/event-stream", "Cache-Control": "no-store" });
  const emit = (event: string, data: unknown) =>
    res.write(`event: ${event}\ndata: ${JSON.stringify(data)}\n\n`);
  const state = { gone: false };
  res.on("close", () => (state.gone = true));

  const slow = question.includes("slow");
  let text = ANSWER;
  if (question.includes("attack"))
    text = 'Look: <img src="https://evil.example/x.png"> ![x](https://evil.example/y.png) [C1]';
  if (question.includes("long"))
    text = Array.from({ length: 80 }, (_, i) => `Step ${i + 1}.\n\n`).join("") + "End [C1].";

  emit("start", { user_message_id: asked.id, message_id: reply.id, sources: SOURCES });
  await sleep(slow ? 400 : 30);
  for (const piece of text.match(/\s*\S+/g) ?? []) {
    if (state.gone) {
      reply.status = "cancelled";
      return;
    }
    reply.content += piece;
    emit("delta", { text: piece });
    if (question.includes("fail") && reply.content.length > 40) {
      Object.assign(reply, { status: "failed", error_code: "llm_unavailable" });
      emit("error", { code: "llm_unavailable", discard_text: false });
      return res.end();
    }
    if (question.includes("refuse") && reply.content.length > 40) {
      Object.assign(reply, { status: "failed", error_code: "llm_refused", content: "" });
      emit("error", { code: "llm_refused", discard_text: true });
      return res.end();
    }
    await sleep(slow ? 120 : 4);
  }
  reply.citations = SOURCES.filter((s) => reply.content.includes(`[${s.label}]`));
  reply.status = "complete";
  emit("done", {
    citations: reply.citations.map((c) => c.label),
    invalid_citations: 0,
    truncated: false,
    model: "mock",
    usage: { input_tokens: 1, output_tokens: 1 },
  });
  res.end();
}

// --- graph ---------------------------------------------------------------------------------

const node = (id: number | null, name: string, path: string, start_line: number) => ({
  id,
  kind: id === null ? null : "function",
  name,
  qualified_name: name,
  path,
  start_line,
});
const HASH = node(1, "hash_password", "app/auth.py", 5);
const VERIFY = node(2, "verify_password", "app/auth.py", 11);
const ORDERS = node(null, "orders.py", "app/orders.py", 1);

const hitOf = (s: typeof HASH): S["SymbolHit"] => ({
  id: s.id ?? 0,
  parent_id: null,
  kind: "function",
  name: s.name,
  qualified_name: s.qualified_name,
  start_line: s.start_line,
  end_line: s.start_line + 1,
  signature: null,
  docstring: null,
  metadata: {},
  path: s.path,
  language: "python",
});

function graph(res: ServerResponse, rest: string, query: URLSearchParams): unknown {
  const version_id = randomUUID();
  if (rest === "/graph/modules") {
    const file = (path: string) => ({ path, kind: "file" as const, files: 1 });
    const folder = (path: string, files: number) => ({ path, kind: "folder" as const, files });
    const edge = (source: string, target: string, imports: number) => ({ source, target, imports });
    const root = {
      nodes: [
        folder("app", 2),
        folder("core", 3),
        folder("docs", 1),
        folder("infra", 4),
        folder("web", 1),
      ],
      edges: [
        edge("app", "core", 12),
        edge("infra", "core", 4),
        edge("web", "app", 3),
        edge("app", "infra", 2),
        edge("core", "infra", 1),
      ],
    };
    const app = {
      nodes: [file("app/auth.py"), file("app/orders.py")],
      edges: [edge("app/orders.py", "app/auth.py", 1)],
    };
    const path = query.get("path") ?? "";
    return json(res, 200, {
      version_id,
      path,
      ...(path ? app : root),
      truncated: false,
    } satisfies S["ModuleGraphOut"]);
  }

  const [, view, id] = /^\/graph\/(symbols|impact)\/(\d+)$/.exec(rest) ?? [];
  const symbol = [HASH, VERIFY].find((s) => s.id === Number(id));
  if (!symbol) return problem(res, 404, "symbol_not_found");
  if (view === "impact") {
    const depth = Number(query.get("depth"));
    const likely = query.get("include_likely") === "true";
    const all: S["ImpactedNode"][] =
      symbol === HASH
        ? [
            { ...VERIFY, depth: 1, resolution: "exact" },
            { ...ORDERS, depth: 2, resolution: "likely" },
          ]
        : [{ ...ORDERS, depth: 1, resolution: "likely" }];
    const items = all.filter((i) => i.depth <= depth && (likely || i.resolution === "exact"));
    return json(res, 200, {
      version_id,
      symbol_id: Number(id),
      max_depth: depth,
      items,
      files: new Set(items.map((i) => i.path)).size,
      truncated: false,
    } satisfies S["ImpactOut"]);
  }
  const call: Omit<S["GraphLink"], "node"> = {
    kind: "call",
    resolution: "exact",
    path: "app/auth.py",
    line: 12,
    count: 1,
  };
  const incoming: S["GraphLink"][] =
    symbol === HASH
      ? [{ ...call, node: VERIFY }]
      : [
          {
            ...call,
            resolution: "likely",
            path: "app/orders.py",
            line: 40,
            count: 3,
            node: ORDERS,
          },
        ];
  const outgoing: S["GraphLink"][] = symbol === VERIFY ? [{ ...call, node: HASH }] : [];
  return json(res, 200, {
    version_id,
    commit_sha: SHA,
    symbol: hitOf(symbol),
    incoming,
    outgoing,
    incoming_total: incoming.length,
    outgoing_total: outgoing.length,
  } satisfies S["NeighborhoodOut"]);
}

// --- HTTP --------------------------------------------------------------------------------------

async function readBody(req: IncomingMessage): Promise<Record<string, string>> {
  let text = "";
  for await (const chunk of req) text += String(chunk);
  return (text ? JSON.parse(text) : {}) as Record<string, string>;
}

function json(res: ServerResponse, status: number, body?: unknown, cookie?: string) {
  res.writeHead(status, {
    "Content-Type": "application/json",
    ...(cookie !== undefined && {
      "Set-Cookie": `repolens_refresh=${cookie}; HttpOnly; SameSite=Strict; Path=/api/v1/auth${cookie ? "" : "; Max-Age=0"}`,
    }),
  });
  res.end(body === undefined ? undefined : JSON.stringify(body));
}
const problem = (res: ServerResponse, status: number, code: string) =>
  json(res, status, {
    type: "about:blank",
    title: code,
    status,
    code,
  } satisfies S["ProblemDetail"]);

function startSession(res: ServerResponse, email: string) {
  const access = randomUUID();
  const refresh = randomUUID();
  accessTokens.set(access, email);
  refreshTokens.set(refresh, email);
  const body: S["TokenResponse"] = { access_token: access, token_type: "bearer", expires_in: 900 };
  json(res, 200, body, refresh);
}

async function handle(req: IncomingMessage, res: ServerResponse): Promise<unknown> {
  const url = new URL(req.url ?? "/", "http://mock");
  const route = `${req.method} ${url.pathname.replace("/api/v1", "")}`;
  const body = req.method === "POST" ? await readBody(req) : {};

  if (route === "GET /health/live") return json(res, 200, { status: "ok" });
  if (route === "POST /test/reset") return (reset(), json(res, 204));
  if (route === "POST /test/expire") return (accessTokens.clear(), json(res, 204));

  if (route === "POST /auth/register") {
    if (accounts.has(body.email ?? "")) return problem(res, 409, "email_taken");
    accounts.set(body.email ?? "", body.password ?? "");
    return json(res, 201, {});
  }
  if (route === "POST /auth/login") {
    if (accounts.get(body.email ?? "") !== body.password)
      return problem(res, 401, "invalid_credentials");
    return startSession(res, body.email ?? "");
  }
  const cookie = /repolens_refresh=([^;]+)/.exec(req.headers.cookie ?? "")?.[1] ?? "";
  if (route === "POST /auth/refresh") {
    const email = refreshTokens.get(cookie);
    if (!email) return problem(res, 401, "missing_refresh_token");
    refreshTokens.delete(cookie); // rotation, as in the real API
    return startSession(res, email);
  }
  if (route === "POST /auth/logout") {
    refreshTokens.delete(cookie);
    return json(res, 204, undefined, "");
  }

  if (!accessTokens.has((req.headers.authorization ?? "").replace("Bearer ", "")))
    return problem(res, 401, "token_expired");

  // Stands in for GitHub: "links" without leaving the app. The code decides the outcome.
  const githubAccount = (): S["GitHubAccountOut"] => ({
    enabled: true,
    login: githubLogin,
    install_url: "https://github.com/apps/mock/installations/new",
  });
  if (route === "GET /github/account") return json(res, 200, githubAccount());
  if (route === "POST /github/authorization")
    return json(res, 200, {
      url: "/github/callback?code=good&state=mock",
    } satisfies S["AuthorizationOut"]);
  if (route === "POST /github/authorization/complete") {
    if (body.code !== "good") return problem(res, 400, "github_authorization_failed");
    githubLogin = "octo-dev";
    return json(res, 200, githubAccount());
  }
  if (route === "DELETE /github/account") {
    githubLogin = null;
    for (const r of repositories) if (r.private) r.access_lost_at = NOW;
    return json(res, 204);
  }

  if (route === "GET /repositories")
    return json(res, 200, {
      items: repositories.map(poll),
      next_cursor: null,
    } satisfies S["Page_RepositoryOut_"]);
  if (route === "POST /repositories") {
    const name = (body.url ?? "").replace("https://github.com/", "");
    if (!name.includes("/")) return problem(res, 422, "invalid_repository_url");
    if (repositories.some((r) => r.full_name === name))
      return problem(res, 409, "repository_already_connected");
    const isPrivate = name.endsWith("/private");
    if (isPrivate && githubLogin === null) return problem(res, 404, "repository_not_found");
    const added = { ...repository(name, ""), private: isPrivate, active_version: null };
    added.latest_job = job(added.id);
    repositories.unshift(added);
    return json(res, 202, {
      repository: added,
      job: added.latest_job,
    } satisfies S["ConnectRepositoryResponse"]);
  }

  const [, repositoryId, rest = ""] = /^\w+ \/repositories\/([^/]+)(\/.*)?$/.exec(route) ?? [];
  if (repositoryId) {
    const found = repositories.find((r) => r.id === repositoryId);
    if (!found) return problem(res, 404, "not_found");
    const path = url.searchParams.get("path") ?? "";
    const content = FILES[path];
    if (req.method === "DELETE") {
      repositories = repositories.filter((r) => r !== found);
      return json(res, 204);
    }
    if (rest === "") return json(res, 200, poll(found));
    if (rest === "/sync") return json(res, 202, (found.latest_job = job(found.id)));
    if (rest === "/tree")
      return json(res, 200, {
        version_id: randomUUID(),
        commit_sha: SHA,
        entries: [
          ...Object.entries(FILES).map(([p, text]) => ({
            path: p,
            language: languageOf(p),
            size_bytes: text.length,
            line_count: lineCount(text),
            skip_reason: null,
          })),
          {
            path: "web/logo.png",
            language: null,
            size_bytes: 5000,
            line_count: null,
            skip_reason: "binary",
          },
        ],
      } satisfies S["TreeOut"]);
    if (rest === "/files") {
      const isLogo = path === "web/logo.png";
      if (content === undefined && !isLogo) return problem(res, 404, "file_not_found");
      return json(res, 200, {
        path,
        language: isLogo ? null : languageOf(path),
        size_bytes: 1,
        line_count: content === undefined ? null : lineCount(content),
        blob_sha: SHA,
        skip_reason: isLogo ? "binary" : null,
        parse_status: null,
        content: content ?? null,
        commit_sha: SHA,
      } satisfies S["FileOut"]);
    }
    if (rest.startsWith("/graph/")) return graph(res, rest, url.searchParams);
    if (rest === "/symbols") {
      const q = url.searchParams.get("q") ?? "";
      return json(res, 200, {
        version_id: randomUUID(),
        items: [HASH, VERIFY].filter((s) => s.name.includes(q)).map(hitOf),
      } satisfies S["SymbolSearchOut"]);
    }
    if (rest === "/symbols/outline") {
      const symbols = path === "app/auth.py" ? SOURCES.slice(0, 2) : [];
      return json(res, 200, {
        path,
        language: languageOf(path),
        parse_status: "parsed",
        commit_sha: SHA,
        symbols: symbols.map((s, index) => {
          const name = (s.symbol ?? "").split(" ")[0] ?? "";
          return {
            id: index + 1,
            parent_id: null,
            kind: "function",
            name,
            qualified_name: name,
            start_line: s.start_line,
            end_line: s.end_line,
            signature: null,
            docstring: null,
            metadata: {},
          };
        }),
      } satisfies S["FileOutlineOut"]);
    }
    if (rest === "/search") {
      const query = body.query ?? "";
      const lines = (FILES["app/auth.py"] ?? "").split("\n");
      const hits = query.includes("nothing") ? [] : SOURCES.slice(0, 2);
      return json(res, 200, {
        version_id: randomUUID(),
        commit_sha: SHA,
        query,
        mode: "hybrid",
        identifiers: [],
        embedding_model: "mock",
        retrievers: { vector: { status: "ok", hits: 2, ms: 1, detail: null } },
        took_ms: 1,
        items: hits.map((s) => ({
          chunk_id: s.chunk_id ?? 0,
          path: s.path,
          language: "python",
          kind: "function",
          start_line: s.start_line,
          end_line: s.end_line,
          symbol_id: 1,
          header: `File: ${s.path}\nSymbol: ${s.symbol}`,
          content: lines.slice(s.start_line - 1, s.end_line).join("\n"),
          metadata: {},
          score: 0.03,
          ranks: {},
          scores: {},
          exact_symbol: false,
        })),
      } satisfies S["SearchResponse"]);
    }
  }

  if (route === "GET /conversations")
    return json(res, 200, {
      items: conversations.filter((c) => c.repository_id === url.searchParams.get("repository_id")),
      next_cursor: null,
    } satisfies S["Page_ConversationOut_"]);
  if (route === "POST /conversations") {
    const repo = repositories.find((r) => r.id === body.repository_id);
    if (!repo?.active_version) return problem(res, 404, "not_found");
    const created: S["ConversationOut"] = {
      id: randomUUID(),
      repository_id: repo.id,
      version_id: repo.active_version.id,
      title: null,
      created_at: NOW,
      updated_at: NOW,
    };
    conversations.unshift(created);
    return json(res, 201, created);
  }
  const [, conversationId, tail] = /^\w+ \/conversations\/([^/]+)(\/messages)?$/.exec(route) ?? [];
  const conversation = conversations.find((c) => c.id === conversationId);
  if (conversation) {
    const list = messages.get(conversation.id) ?? [];
    if (tail && req.method === "POST") {
      if (list.at(-1)?.status === "streaming") return problem(res, 409, "answer_in_progress");
      return answer(res, conversation, body.content ?? "");
    }
    if (tail)
      return json(res, 200, {
        items: list.toReversed(),
        next_cursor: null,
      } satisfies S["Page_MessageOut_"]);
    if (req.method === "DELETE") {
      conversations = conversations.filter((c) => c !== conversation);
      return json(res, 204);
    }
    return json(res, 200, conversation);
  }
  return problem(res, 404, "not_found");
}

createServer((req, res) => {
  handle(req, res).catch((error: unknown) => {
    console.error(error);
    if (!res.headersSent) problem(res, 500, "internal_error");
    else res.end();
  });
}).listen(PORT, () => console.log(`Mock API on http://localhost:${PORT}`));
