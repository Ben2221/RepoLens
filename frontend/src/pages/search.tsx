import type { FormEvent } from "react";
import { Link, useSearchParams } from "react-router";
import type { Schemas } from "../api/client";
import { useSearch } from "../api/queries";
import { CodeView } from "../components/code-view";
import { ErrorNotice, Loading, Notice } from "../components/ui";
import { fileUrl, formText } from "../lib/code";
import { useRepositoryContext } from "./repository";

const PREVIEW_LINES = 12;

/** The search lives in the URL, so it can be shared and the back button works. */
export default function SearchPage() {
  const { repository, version } = useRepositoryContext();
  const [params, setParams] = useSearchParams();
  const query = params.get("q") ?? "";
  const language = params.get("language") ?? "";
  const prefix = params.get("in") ?? "";
  const result = useSearch(repository.id, version, { query, language, prefix });

  const stats = repository.active_version?.stats as { languages?: object } | undefined;
  const languages = Object.keys(stats?.languages ?? {}).sort();

  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const next = new URLSearchParams();
    for (const key of ["q", "language", "in"]) {
      const value = formText(form, key).trim();
      if (value) next.set(key, value);
    }
    setParams(next);
  };

  return (
    <div className="mx-auto max-w-4xl px-4 py-6">
      {/* key: the back button changes the URL, and the fields must follow it */}
      <form
        key={params.toString()}
        onSubmit={submit}
        role="search"
        className="flex flex-wrap gap-2"
      >
        <input
          className="field min-w-0 flex-1 basis-72"
          type="search"
          name="q"
          aria-label="Search code"
          placeholder="A function name, or what the code does"
          defaultValue={query}
          maxLength={500}
          autoFocus={!query}
          required
        />
        <select
          className="field w-auto"
          name="language"
          aria-label="Language"
          defaultValue={language}
        >
          <option value="">All languages</option>
          {languages.map((name) => (
            <option key={name}>{name}</option>
          ))}
        </select>
        <input
          className="field w-40"
          name="in"
          aria-label="Folder"
          placeholder="Folder, like src/"
          defaultValue={prefix}
          maxLength={1024}
        />
        <button className="button button-primary">Search</button>
      </form>

      <div className="mt-6 grid gap-5" aria-live="polite">
        {query && result.isPending && <Loading label="Searching" />}
        <ErrorNotice error={result.error} />
        {result.data && (
          <>
            {result.data.retrievers.vector?.status !== "ok" && (
              <Notice kind="info">
                {result.data.retrievers.vector?.status === "skipped"
                  ? "Search by meaning is not set up on this server."
                  : "Search by meaning is unavailable right now."}{" "}
                These results match words and names only.
              </Notice>
            )}
            {result.data.items.length === 0 && (
              <p className="text-muted">No code matches. Try other words or fewer filters.</p>
            )}
            <ol className="grid gap-5">
              {result.data.items.map((hit) => (
                <Hit key={hit.chunk_id} repositoryId={repository.id} hit={hit} />
              ))}
            </ol>
          </>
        )}
      </div>
    </div>
  );
}

function Hit({ repositoryId, hit }: { repositoryId: string; hit: Schemas["SearchHit"] }) {
  const lines = hit.content.split("\n");
  // A class summary folds method bodies away: its lines are not the file's lines.
  const isSource = hit.kind !== "class_summary";
  const symbol = /^Symbol: (.+)$/m.exec(hit.header)?.[1];
  return (
    <li className="border-line min-w-0 overflow-hidden rounded-md border">
      <div className="bg-raised flex flex-wrap items-baseline gap-x-3 px-3 py-2">
        <Link
          className="font-mono text-sm wrap-anywhere underline-offset-2 hover:underline"
          to={fileUrl(repositoryId, hit.path, {
            lines: { start: hit.start_line, end: hit.end_line },
          })}
        >
          {hit.path}:{hit.start_line}
        </Link>
        {symbol && <span className="text-muted text-sm wrap-anywhere">{symbol}</span>}
      </div>
      <CodeView
        code={lines.slice(0, PREVIEW_LINES).join("\n")}
        language={hit.language}
        {...(isSource && { firstLine: hit.start_line })}
      />
      {lines.length > PREVIEW_LINES && (
        <p className="text-muted px-3 pb-2 text-sm">{lines.length - PREVIEW_LINES} more lines</p>
      )}
    </li>
  );
}
