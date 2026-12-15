/**
 * HTTP client and session.
 *
 * - The access token lives only in memory: a script injected through XSS finds
 *   nothing in localStorage. After a reload the HttpOnly refresh cookie (which
 *   scripts cannot read) gets a new one.
 * - The server rotates the refresh token and treats a reused one as stolen, so
 *   refreshes must never overlap: one promise per tab, one Web Lock across tabs.
 */
import type { components } from "./schema";

export type Schemas = components["schemas"];

const BASE = "/api/v1";

export class ApiError extends Error {
  constructor(
    readonly status: number, // 0: no response from the server
    readonly code: string,
    readonly detail: string | null = null,
    readonly retryAfterS: number | null = null,
  ) {
    super(detail ?? code);
    this.name = "ApiError";
  }
}

// --- session -------------------------------------------------------------------------

export type Session = "unknown" | "signed-in" | "signed-out";

let accessToken: string | null = null;
let session: Session = "unknown";
const listeners = new Set<() => void>();

/** Tells other tabs about a sign-out; their own tokens would live on for minutes. */
const channel =
  typeof BroadcastChannel === "undefined" ? null : new BroadcastChannel("repolens-session");
channel?.addEventListener("message", (e) => {
  if (e.data === "signed-out") setSession(null);
});

function setSession(token: string | null): void {
  accessToken = token;
  const next: Session = token === null ? "signed-out" : "signed-in";
  if (next === session) return;
  session = next;
  listeners.forEach((notify) => notify());
}

export function subscribeSession(notify: () => void): () => void {
  listeners.add(notify);
  return () => listeners.delete(notify);
}

export const getSession = (): Session => session;

let refreshing: Promise<void> | null = null;

/** Get a new access token. Resolves with the session up to date; rejects only if the
 *  server could not be reached or is failing (the user may still be signed in). */
export function refreshSession(): Promise<void> {
  refreshing ??= withTabLock(async () => {
    const response = await rawFetch("/auth/refresh", {
      method: "POST",
      headers: { "X-Requested-With": "repolens" },
    });
    if (response.ok) {
      setSession(((await response.json()) as Schemas["TokenResponse"]).access_token);
    } else if (response.status === 401) {
      setSession(null);
    } else {
      throw await toError(response);
    }
  }).finally(() => {
    refreshing = null;
  });
  return refreshing;
}

function withTabLock(work: () => Promise<void>): Promise<void> {
  // Absent on plain http (except localhost): then only this tab is serialised.
  if (typeof navigator === "undefined" || !("locks" in navigator)) return work();
  return navigator.locks.request("repolens-refresh", work).then(() => undefined);
}

export async function signIn(email: string, password: string): Promise<void> {
  const body: Schemas["LoginRequest"] = { email, password };
  const token = await request<Schemas["TokenResponse"]>("/auth/login", { body, anonymous: true });
  setSession(token.access_token);
}

export async function register(body: Schemas["RegisterRequest"]): Promise<void> {
  await request<Schemas["UserOut"]>("/auth/register", { body, anonymous: true });
  await signIn(body.email, body.password);
}

export async function signOut(): Promise<void> {
  const response = await rawFetch("/auth/logout", {
    method: "POST",
    headers: { "X-Requested-With": "repolens" },
  });
  // Claiming success while the cookie still works would be a lie.
  if (!response.ok) throw await toError(response);
  setSession(null);
  channel?.postMessage("signed-out");
}

// --- requests ---------------------------------------------------------------------------

export interface RequestOptions {
  method?: string; // default: POST with a body, GET without
  body?: unknown;
  query?: Record<string, string | number | null | undefined>;
  signal?: AbortSignal;
  anonymous?: boolean;
}

/** Send a request with the access token, renewing it once if it has expired. */
export async function send(path: string, options: RequestOptions = {}): Promise<Response> {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(options.query ?? {})) {
    if (value !== null && value !== undefined && value !== "") query.set(key, String(value));
  }
  const url = query.size > 0 ? `${path}?${query}` : path;

  const attempt = () => {
    const headers: Record<string, string> = {};
    if (options.body !== undefined) headers["Content-Type"] = "application/json";
    if (!options.anonymous && accessToken) headers.Authorization = `Bearer ${accessToken}`;
    return rawFetch(url, {
      method: options.method ?? (options.body === undefined ? "GET" : "POST"),
      headers,
      ...(options.body !== undefined && { body: JSON.stringify(options.body) }),
      ...(options.signal && { signal: options.signal }),
    });
  };

  const usedToken = accessToken;
  let response = await attempt();
  if (response.status === 401 && !options.anonymous) {
    // Another request may have renewed the token while this one was under way.
    if (accessToken === usedToken) await refreshSession();
    if (session === "signed-in") response = await attempt();
  }
  if (!response.ok) throw await toError(response);
  return response;
}

export async function request<T>(path: string, options?: RequestOptions): Promise<T> {
  const response = await send(path, options);
  return (response.status === 204 ? undefined : await response.json()) as T;
}

async function rawFetch(path: string, init: RequestInit): Promise<Response> {
  try {
    return await fetch(BASE + path, { credentials: "same-origin", ...init });
  } catch (error) {
    if (init.signal?.aborted) throw error;
    throw new ApiError(0, "network_error");
  }
}

async function toError(response: Response): Promise<ApiError> {
  const retryAfter = Number(response.headers.get("Retry-After"));
  const retry = retryAfter > 0 ? retryAfter : null;
  try {
    const problem = (await response.json()) as Schemas["ProblemDetail"];
    return new ApiError(response.status, problem.code ?? "unknown", problem.detail ?? null, retry);
  } catch {
    // Not ours: for example a proxy's HTML error page.
    return new ApiError(response.status, "bad_response", null, retry);
  }
}

// --- messages for people ------------------------------------------------------------------

const MESSAGES: Record<string, string> = {
  network_error: "Can't reach the server. Check your connection and try again.",
  bad_response: "The server is not responding properly. Try again in a moment.",
  internal_error: "Something went wrong on the server. Try again.",
  invalid_credentials: "Email or password is wrong.",
  account_disabled: "This account is disabled.",
  email_taken: "An account with this email already exists. Sign in instead.",
  invalid_repository_url: "That is not a GitHub repository. Use a link or owner/name.",
  repository_not_found: "GitHub has no repository with that name that you can access here.",
  repository_already_connected: "This repository is already in your list.",
  private_repository_unsupported:
    "This repository is private. This server only supports public ones.",
  repository_access_lost:
    "Your GitHub account has no access to this private repository. Once it has, choose Update.",
  github_state_invalid: "This sign-in at GitHub has expired. Link your account again.",
  github_authorization_failed: "GitHub did not accept the sign-in. Link your account again.",
  repository_too_large: "This repository is too large to index.",
  repository_quota_exceeded: "You have reached the maximum number of repositories.",
  repository_not_ready: "This repository has not finished indexing yet.",
  version_not_found: "This older version is no longer stored.",
  job_already_active: "Indexing is already running.",
  graph_not_ready:
    "This version has no graph yet. Choose Update in the repository list to build it.",
  symbol_not_found: "This function or class is not in the current version. Find it by name.",
  path_not_found: "This folder has no code in a language that RepoLens can analyze.",
  file_not_found: "This file is not in the indexed version.",
  answer_in_progress: "Still answering the previous question. Wait or stop it first.",
  token_budget_exceeded: "Daily question budget used up. It frees up over the next 24 hours.",
  llm_unavailable: "The language model is unavailable right now. Try again.",
  llm_timeout: "The answer took too long and was stopped.",
  llm_refused: "The language model declined to answer this question.",
  llm_empty_answer: "The language model returned no answer. Try again.",
  llm_error: "The language model returned an error.",
  interrupted: "The server restarted while answering. Ask again.",
};

export function messageFor(code: string, fallback: string | null = null): string {
  return MESSAGES[code] ?? fallback ?? "Something went wrong. Try again.";
}

export function describeError(error: unknown): string {
  if (!(error instanceof ApiError)) return messageFor("unknown");
  if (error.code === "rate_limited") {
    const wait = error.retryAfterS;
    if (wait === null) return "Too many requests. Wait a moment and try again.";
    return `Too many requests. Try again in ${wait < 90 ? `${wait} seconds` : `${Math.ceil(wait / 60)} minutes`}.`;
  }
  return messageFor(error.code, error.detail);
}
