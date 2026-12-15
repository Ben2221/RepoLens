import { beforeEach, describe, expect, it, vi } from "vitest";

type Client = typeof import("./client");
let client: Client;

const json = (status: number, body: unknown, headers: Record<string, string> = {}) =>
  new Response(JSON.stringify(body), { status, headers });
const expired = () => json(401, { title: "", status: 401, code: "token_expired" });

beforeEach(async () => {
  vi.resetModules(); // the session is module state
  client = await import("./client");
});

/** fetch that answers by path; unknown paths fail the test. */
function stubFetch(routes: Record<string, (init: RequestInit) => Response | Promise<Response>>) {
  const mock = vi.fn((url: string, init: RequestInit) => {
    const route = routes[url.replace("/api/v1", "")];
    if (!route) throw new Error(`unexpected request: ${url}`);
    return Promise.resolve(route(init));
  });
  vi.stubGlobal("fetch", mock);
  return mock;
}
const auth = (init: RequestInit) => (init.headers as Record<string, string>).Authorization;
const calls = (mock: ReturnType<typeof stubFetch>, path: string) =>
  mock.mock.calls.filter(([url]) => url === "/api/v1" + path).length;

describe("session", () => {
  it("renews an expired token once for parallel requests and repeats them", async () => {
    let refreshes = 0;
    const mock = stubFetch({
      "/auth/login": () => json(200, { access_token: "old" }),
      "/auth/refresh": () => json(200, { access_token: `new-${++refreshes}` }),
      "/me": (init) => (auth(init) === "Bearer new-1" ? json(200, { id: "u" }) : expired()),
    });
    await client.signIn("a@example.com", "pw");
    const results = await Promise.all([1, 2, 3].map(() => client.request("/me")));
    expect(results).toEqual([{ id: "u" }, { id: "u" }, { id: "u" }]);
    expect(calls(mock, "/auth/refresh")).toBe(1); // a second one would look like token theft
  });

  it("signs out when the refresh token is rejected", async () => {
    const mock = stubFetch({
      "/auth/login": () => json(200, { access_token: "old" }),
      "/auth/refresh": () => json(401, { code: "refresh_token_expired" }),
      "/me": expired,
    });
    await client.signIn("a@example.com", "pw");
    await expect(client.request("/me")).rejects.toMatchObject({ status: 401 });
    expect(client.getSession()).toBe("signed-out");
    expect(calls(mock, "/me")).toBe(1); // not repeated without a token
  });

  it("stays signed in when the server is only unreachable", async () => {
    stubFetch({
      "/auth/login": () => json(200, { access_token: "old" }),
      "/auth/refresh": () => json(503, { code: "service_unavailable" }),
      "/me": expired,
    });
    await client.signIn("a@example.com", "pw");
    await expect(client.request("/me")).rejects.toMatchObject({ status: 503 });
    expect(client.getSession()).toBe("signed-in");
  });

  it("does not claim a sign-out that failed", async () => {
    stubFetch({
      "/auth/login": () => json(200, { access_token: "t" }),
      "/auth/logout": () => Promise.reject(new TypeError("offline")),
    });
    await client.signIn("a@example.com", "pw");
    await expect(client.signOut()).rejects.toMatchObject({ code: "network_error" });
    expect(client.getSession()).toBe("signed-in");
  });

  it("keeps the token out of browser storage", async () => {
    stubFetch({ "/auth/login": () => json(200, { access_token: "secret" }) });
    await client.signIn("a@example.com", "pw");
    expect(localStorage.length + sessionStorage.length).toBe(0);
    expect(document.cookie).toBe("");
  });
});

describe("errors", () => {
  it("uses the problem's code, and survives a proxy's HTML page", async () => {
    stubFetch({
      "/a": () => json(404, { code: "file_not_found", detail: "x" }),
      "/b": () => new Response("<html>502</html>", { status: 502 }),
    });
    await expect(client.request("/a")).rejects.toMatchObject({ code: "file_not_found" });
    await expect(client.request("/b")).rejects.toMatchObject({ code: "bad_response" });
  });

  it("tells how long to wait after a rate limit", () => {
    const { ApiError, describeError } = client;
    expect(describeError(new ApiError(429, "rate_limited", null, 30))).toContain("30 seconds");
    expect(describeError(new ApiError(429, "rate_limited", null, 600))).toContain("10 minutes");
    expect(describeError(new Error("internal detail"))).not.toContain("internal detail");
  });
});
