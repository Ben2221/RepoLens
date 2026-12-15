import { Link, Navigate, useSearchParams } from "react-router";
import { useCompleteGitHubLink } from "../api/queries";
import { ErrorNotice, Header, Loading, Notice } from "../components/ui";

/** GitHub sends the user back here, with ?code&state or, after "Cancel", with ?error. */
export function GitHubCallbackPage() {
  const [params] = useSearchParams();
  const code = params.get("code");
  const state = params.get("state");
  const link = useCompleteGitHubLink(code, state);

  if (link.isSuccess) return <Navigate to="/" replace />;
  return (
    <>
      <Header />
      <main className="mx-auto max-w-md px-4 py-8">
        {link.isLoading ? (
          <Loading label="Linking your GitHub account" />
        ) : (
          <>
            {link.error ? (
              <ErrorNotice error={link.error} />
            ) : (
              <Notice kind="info">Your GitHub account was not linked.</Notice>
            )}
            <p className="mt-4">
              <Link to="/" className="underline underline-offset-4">
                Back to your repositories
              </Link>
            </p>
          </>
        )}
      </main>
    </>
  );
}
