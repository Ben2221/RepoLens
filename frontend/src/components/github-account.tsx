import { useGitHubAccount, useStartGitHubLink, useUnlinkGitHub } from "../api/queries";
import { ConfirmButton, ErrorNotice } from "./ui";

/** Shown only if this installation has a GitHub App, which private repositories need. */
export function GitHubAccount() {
  const account = useGitHubAccount();
  const start = useStartGitHubLink();
  const unlink = useUnlinkGitHub();
  if (!account.data?.enabled) return <ErrorNotice error={account.error} />;

  const { login, install_url } = account.data;
  return (
    <section aria-label="Private repositories" className="text-sm">
      {login ? (
        <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
          <p className="text-muted min-w-0 flex-1 basis-64">
            Linked to <strong className="text-ink font-medium">{login}</strong> on GitHub. You can
            add private repositories that you{" "}
            <a className="underline underline-offset-4" href={install_url ?? undefined}>
              opened for RepoLens
            </a>
            .
          </p>
          <ConfirmButton
            label="Unlink"
            question="Unlink and lock private repositories?"
            confirm="Unlink"
            disabled={unlink.isPending}
            onConfirm={() => unlink.mutate()}
          />
        </div>
      ) : (
        <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
          <p className="text-muted min-w-0 flex-1 basis-64">
            To add private repositories, show that you have access to them on GitHub.
          </p>
          <button
            type="button"
            className="button button-small"
            disabled={start.isPending || start.isSuccess}
            onClick={() => start.mutate()}
          >
            Link GitHub account
          </button>
        </div>
      )}
      <div className="mt-2 empty:hidden">
        <ErrorNotice error={start.error ?? unlink.error} />
      </div>
    </section>
  );
}
