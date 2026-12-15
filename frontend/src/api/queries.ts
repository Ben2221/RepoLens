/** Server state: one hook per resource, one place for cache keys. */
import {
  keepPreviousData,
  QueryClient,
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { ApiError, request, type Schemas } from "./client";

export type Repository = Schemas["RepositoryOut"];
export type Job = Schemas["JobOut"];
export type Message = Schemas["MessageOut"];
export type Conversation = Schemas["ConversationOut"];

const JOB_POLL_MS = 2000;

export const createQueryClient = () =>
  new QueryClient({
    defaultOptions: {
      queries: {
        staleTime: 30_000,
        // Retrying a 404 or a rate limit only makes the user wait.
        retry: (failures, error) =>
          failures < 2 && error instanceof ApiError && (error.status === 0 || error.status >= 500),
      },
    },
  });

export const isActive = (job: Job | null | undefined): boolean =>
  job?.status === "queued" || job?.status === "running";

// --- repositories ------------------------------------------------------------------------

export const useMe = () =>
  useQuery({ queryKey: ["me"], queryFn: () => request<Schemas["UserOut"]>("/me") });

export const useRepositories = () =>
  useInfiniteQuery({
    queryKey: ["repositories"],
    initialPageParam: null as string | null,
    queryFn: ({ pageParam, signal }) =>
      request<Schemas["Page_RepositoryOut_"]>("/repositories", {
        query: { cursor: pageParam },
        signal,
      }),
    getNextPageParam: (page) => page.next_cursor ?? undefined,
    refetchInterval: ({ state }) =>
      state.data?.pages.some((p) => p.items.some((r) => isActive(r.latest_job)))
        ? JOB_POLL_MS
        : false,
  });

export const useRepository = (id: string) =>
  useQuery({
    queryKey: ["repository", id],
    queryFn: ({ signal }) => request<Repository>(`/repositories/${id}`, { signal }),
    refetchInterval: ({ state }) => (isActive(state.data?.latest_job) ? JOB_POLL_MS : false),
  });

export function useConnectRepository() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (url: string) =>
      request<Schemas["ConnectRepositoryResponse"]>("/repositories", { body: { url } }),
    onSuccess: () => client.invalidateQueries({ queryKey: ["repositories"] }),
  });
}

export function useSyncRepository() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => request<Job>(`/repositories/${id}/sync`, { method: "POST" }),
    onSettled: async (_job, _error, id) => {
      await client.invalidateQueries({ queryKey: ["repositories"] });
      await client.invalidateQueries({ queryKey: ["repository", id] });
    },
  });
}

export function useDeleteRepository() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => request<undefined>(`/repositories/${id}`, { method: "DELETE" }),
    onSuccess: () => client.invalidateQueries({ queryKey: ["repositories"] }),
  });
}

// --- GitHub account (for private repositories) --------------------------------------------

export const useGitHubAccount = () =>
  useQuery({
    queryKey: ["github-account"],
    queryFn: ({ signal }) => request<Schemas["GitHubAccountOut"]>("/github/account", { signal }),
  });

export const useStartGitHubLink = () =>
  useMutation({
    mutationFn: () =>
      request<Schemas["AuthorizationOut"]>("/github/authorization", { method: "POST" }),
    onSuccess: ({ url }) => window.location.assign(url),
  });

/** A query, although it changes something: GitHub accepts a code only once, and a query
 *  runs once per key even when React mounts the page twice. */
export function useCompleteGitHubLink(code: string | null, state: string | null) {
  const client = useQueryClient();
  return useQuery({
    queryKey: ["github-link", state],
    enabled: code !== null && state !== null,
    retry: false,
    staleTime: Infinity,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
    queryFn: async () => {
      const account = await request<Schemas["GitHubAccountOut"]>("/github/authorization/complete", {
        body: { code, state },
      });
      client.setQueryData(["github-account"], account);
      await client.invalidateQueries({ queryKey: ["repositories"] });
      return account;
    },
  });
}

export function useUnlinkGitHub() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: () => request<undefined>("/github/account", { method: "DELETE" }),
    onSettled: async () => {
      await client.invalidateQueries({ queryKey: ["github-account"] });
      await client.invalidateQueries({ queryKey: ["repositories"] });
      await client.invalidateQueries({ queryKey: ["repository"] });
    },
  });
}

// --- code ----------------------------------------------------------------------------------
// A version never changes after indexing, so its content can stay cached.

export const useTree = (repositoryId: string, version: string | undefined) =>
  useQuery({
    queryKey: ["tree", repositoryId, version],
    enabled: version !== undefined,
    staleTime: Infinity,
    queryFn: ({ signal }) =>
      request<Schemas["TreeOut"]>(`/repositories/${repositoryId}/tree`, {
        query: { version },
        signal,
      }),
  });

export const useFile = (
  repositoryId: string,
  version: string | undefined,
  path: string | null | undefined,
) =>
  useQuery({
    queryKey: ["file", repositoryId, version, path],
    enabled: version !== undefined && Boolean(path),
    staleTime: Infinity,
    queryFn: ({ signal }) =>
      request<Schemas["FileOut"]>(`/repositories/${repositoryId}/files`, {
        query: { path, version },
        signal,
      }),
  });

export const useOutline = (
  repositoryId: string,
  version: string | undefined,
  path: string | null | undefined,
) =>
  useQuery({
    queryKey: ["outline", repositoryId, version, path],
    enabled: version !== undefined && Boolean(path),
    staleTime: Infinity,
    queryFn: ({ signal }) =>
      request<Schemas["FileOutlineOut"]>(`/repositories/${repositoryId}/symbols/outline`, {
        query: { path, version },
        signal,
      }),
  });

export const useSearch = (
  repositoryId: string,
  version: string | undefined,
  params: { query: string; language: string; prefix: string },
) =>
  useQuery({
    queryKey: ["search", repositoryId, version, params],
    enabled: version !== undefined && params.query !== "",
    queryFn: ({ signal }) =>
      request<Schemas["SearchResponse"]>(`/repositories/${repositoryId}/search`, {
        body: {
          query: params.query,
          mode: "hybrid",
          limit: 20,
          version_id: version ?? null,
          filters: {
            languages: params.language ? [params.language] : [],
            path_prefix: params.prefix || null,
          },
        } satisfies Schemas["SearchRequest"],
        signal,
      }),
  });

// --- graph -----------------------------------------------------------------------------------

export const useSymbolSearch = (repositoryId: string, version: string, q: string) =>
  useQuery({
    queryKey: ["symbols", repositoryId, version, q],
    queryFn: ({ signal }) =>
      request<Schemas["SymbolSearchOut"]>(`/repositories/${repositoryId}/symbols`, {
        query: { q, version, limit: "50" },
        signal,
      }),
  });

export const useNeighborhood = (repositoryId: string, version: string, symbol: string) =>
  useQuery({
    queryKey: ["neighborhood", repositoryId, version, symbol],
    queryFn: ({ signal }) =>
      request<Schemas["NeighborhoodOut"]>(`/repositories/${repositoryId}/graph/symbols/${symbol}`, {
        query: { version },
        signal,
      }),
  });

export const useImpact = (
  repositoryId: string,
  version: string,
  symbol: string,
  options: { depth: number; includeLikely: boolean },
) =>
  useQuery({
    queryKey: ["impact", repositoryId, version, symbol, options],
    placeholderData: keepPreviousData,
    queryFn: ({ signal }) =>
      request<Schemas["ImpactOut"]>(`/repositories/${repositoryId}/graph/impact/${symbol}`, {
        query: {
          version,
          depth: String(options.depth),
          include_likely: String(options.includeLikely),
        },
        signal,
      }),
  });

export const useModules = (repositoryId: string, version: string, path: string) =>
  useQuery({
    queryKey: ["modules", repositoryId, version, path],
    queryFn: ({ signal }) =>
      request<Schemas["ModuleGraphOut"]>(`/repositories/${repositoryId}/graph/modules`, {
        query: { path, version },
        signal,
      }),
  });

// --- conversations ---------------------------------------------------------------------------

export const useConversations = (repositoryId: string) =>
  useInfiniteQuery({
    queryKey: ["conversations", repositoryId],
    initialPageParam: null as string | null,
    queryFn: ({ pageParam, signal }) =>
      request<Schemas["Page_ConversationOut_"]>("/conversations", {
        query: { repository_id: repositoryId, cursor: pageParam },
        signal,
      }),
    getNextPageParam: (page) => page.next_cursor ?? undefined,
  });

export const useConversation = (id: string) =>
  useQuery({
    queryKey: ["conversation", id],
    queryFn: ({ signal }) => request<Conversation>(`/conversations/${id}`, { signal }),
  });

export const useMessages = (conversationId: string) =>
  useInfiniteQuery({
    queryKey: ["messages", conversationId],
    initialPageParam: null as string | null,
    queryFn: ({ pageParam, signal }) =>
      request<Schemas["Page_MessageOut_"]>(`/conversations/${conversationId}/messages`, {
        query: { cursor: pageParam },
        signal,
      }),
    getNextPageParam: (page) => page.next_cursor ?? undefined,
    // After a reload, a stop or a lost connection the answer is finished on the server.
    refetchInterval: ({ state }) =>
      state.data?.pages[0]?.items.some((m) => m.status === "streaming") ? JOB_POLL_MS : false,
  });

export function useCreateConversation(repositoryId: string) {
  const client = useQueryClient();
  return useMutation({
    mutationFn: () =>
      request<Conversation>("/conversations", { body: { repository_id: repositoryId } }),
    onSuccess: (conversation) => {
      client.setQueryData(["conversation", conversation.id], conversation);
      return client.invalidateQueries({ queryKey: ["conversations", repositoryId] });
    },
  });
}

export function useDeleteConversation(repositoryId: string) {
  const client = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => request<undefined>(`/conversations/${id}`, { method: "DELETE" }),
    onSuccess: () => client.invalidateQueries({ queryKey: ["conversations", repositoryId] }),
  });
}
