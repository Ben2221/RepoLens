import { useState, type FormEvent } from "react";
import { Link } from "react-router";
import {
  isActive,
  useConnectRepository,
  useDeleteRepository,
  useRepositories,
  useSyncRepository,
  type Repository,
} from "../api/queries";
import { messageFor } from "../api/client";
import { JobStatus } from "../components/job-status";
import { GitHubAccount } from "../components/github-account";
import { ConfirmButton, ErrorNotice, Header, Loading, Notice } from "../components/ui";
import { describeChanges, plural } from "../lib/code";

export function RepositoriesPage() {
  const repositories = useRepositories();
  const connect = useConnectRepository();
  const [url, setUrl] = useState("");
  const items = repositories.data?.pages.flatMap((p) => p.items) ?? [];

  const submit = (event: FormEvent) => {
    event.preventDefault();
    connect.mutate(url.trim(), { onSuccess: () => setUrl("") });
  };

  return (
    <>
      <Header />
      <main className="mx-auto max-w-3xl px-4 py-8">
        <h1 className="text-2xl font-semibold">Repositories</h1>
        <form onSubmit={submit} className="mt-5">
          <label htmlFor="repository-url" className="text-sm font-medium">
            Add a GitHub repository
          </label>
          <div className="mt-1 flex flex-wrap gap-2">
            <input
              id="repository-url"
              className="field min-w-0 flex-1 basis-60"
              value={url}
              onChange={(e) => setUrl(e.target.value)}
              placeholder="owner/name or a GitHub link"
              autoComplete="off"
              spellCheck={false}
              minLength={3}
              maxLength={500}
              required
            />
            <button className="button button-primary" disabled={connect.isPending}>
              Add
            </button>
          </div>
        </form>
        <div className="mt-3">
          <ErrorNotice error={connect.error} />
        </div>
        <div className="mt-4 empty:hidden">
          <GitHubAccount />
        </div>

        <div className="mt-8">
          {repositories.isPending && <Loading />}
          <ErrorNotice error={repositories.error} />
          {repositories.isSuccess && items.length === 0 && (
            <p className="text-muted">
              No repositories yet. Add one above: indexing a small project takes a minute or so,
              then you can ask about its code.
            </p>
          )}
          <ul className="divide-line border-line divide-y border-y empty:hidden">
            {items.map((r) => (
              <RepositoryRow key={r.id} repository={r} />
            ))}
          </ul>
          {repositories.hasNextPage && (
            <button
              type="button"
              className="button mt-4"
              disabled={repositories.isFetchingNextPage}
              onClick={() => repositories.fetchNextPage()}
            >
              Show more
            </button>
          )}
        </div>
      </main>
    </>
  );
}

function RepositoryRow({ repository }: { repository: Repository }) {
  const sync = useSyncRepository();
  const remove = useDeleteRepository();
  const version = repository.active_version;
  const job = repository.latest_job;
  const busy = isActive(job);
  const locked = repository.access_lost_at !== null;

  return (
    <li className="py-5" aria-label={repository.full_name}>
      <div className="flex flex-wrap items-start gap-x-4 gap-y-3">
        <div className="min-w-0 flex-1 basis-64">
          <h2 className="text-lg font-semibold wrap-anywhere">
            {version && !locked ? (
              <Link
                className="underline-offset-4 hover:underline"
                to={`/repositories/${repository.id}`}
              >
                {repository.full_name}
              </Link>
            ) : (
              repository.full_name
            )}
            {repository.private && (
              <span className="text-muted ml-2 text-sm font-normal">Private</span>
            )}
          </h2>
          {repository.description && (
            <p className="text-muted wrap-anywhere">{repository.description}</p>
          )}
          {version && (
            <p className="text-muted mt-1 text-sm">
              {plural(version.indexed_file_count, "file")} indexed at{" "}
              <code className="font-mono">{version.commit_sha.slice(0, 7)}</code>.
              {job?.status === "succeeded" && job.changes && ` ${describeChanges(job.changes)}`}
            </p>
          )}
        </div>
        <div className="flex flex-wrap gap-2">
          <button
            type="button"
            className="button button-small"
            disabled={busy || sync.isPending}
            onClick={() => sync.mutate(repository.id)}
          >
            Update
          </button>
          <ConfirmButton
            label="Remove"
            question="Remove it and its conversations?"
            confirm="Remove"
            disabled={remove.isPending}
            onConfirm={() => remove.mutate(repository.id)}
          />
        </div>
      </div>
      <div className="mt-3 grid gap-2 empty:hidden">
        {locked && !busy && <Notice kind="error">{messageFor("repository_access_lost")}</Notice>}
        {job && !(locked && job.error_code === "repository_access_lost") && <JobStatus job={job} />}
        <ErrorNotice error={sync.error ?? remove.error} />
      </div>
    </li>
  );
}
