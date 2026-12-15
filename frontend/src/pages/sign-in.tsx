import { useState, type FormEvent } from "react";
import { Link, Navigate, useLocation } from "react-router";
import { register, signIn } from "../api/client";
import { useSession } from "../auth";
import { ErrorNotice } from "../components/ui";
import { formText } from "../lib/code";

/** Where to go after signing in. Only a path of this site, never another origin. */
export function returnPath(state: unknown): string {
  const from = (state as { from?: unknown } | null)?.from;
  return typeof from === "string" && /^\/(?![/\\])/.test(from) ? from : "/";
}

export function SignInPage({ mode }: { mode: "sign-in" | "register" }) {
  const session = useSession();
  const location = useLocation();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const isNew = mode === "register";

  if (session === "signed-in") return <Navigate to={returnPath(location.state)} replace />;

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const email = formText(form, "email");
    const password = formText(form, "password");
    setBusy(true);
    setError(null);
    try {
      await (isNew ? register({ email, password }) : signIn(email, password));
    } catch (e) {
      setError(e);
      setBusy(false);
    }
  };

  return (
    <main className="mx-auto flex min-h-full max-w-sm flex-col justify-center px-5 py-10">
      <p className="flex items-center gap-2 text-lg font-semibold">
        <img src="/favicon.svg" alt="" width="28" height="28" />
        RepoLens
      </p>
      <h1 className="mt-6 text-2xl font-semibold">{isNew ? "Create an account" : "Sign in"}</h1>
      <p className="text-muted mt-1">
        Ask questions about a code repository and check every answer against the source.
      </p>
      <form className="mt-6 grid gap-4" onSubmit={submit}>
        <label className="grid gap-1 text-sm font-medium">
          Email
          <input className="field" name="email" type="email" autoComplete="email" required />
        </label>
        <label className="grid gap-1 text-sm font-medium">
          Password
          <input
            className="field"
            name="password"
            type="password"
            autoComplete={isNew ? "new-password" : "current-password"}
            minLength={isNew ? 12 : 1}
            maxLength={128}
            required
          />
          {isNew && <span className="text-muted font-normal">At least 12 characters</span>}
        </label>
        <ErrorNotice error={error} />
        <button className="button button-primary" disabled={busy}>
          {isNew ? "Create account" : "Sign in"}
        </button>
      </form>
      <p className="mt-5 text-sm">
        {isNew ? "Already have an account? " : "New here? "}
        <Link
          className="underline underline-offset-2"
          to={isNew ? "/sign-in" : "/register"}
          state={location.state as unknown}
        >
          {isNew ? "Sign in" : "Create an account"}
        </Link>
      </p>
    </main>
  );
}
