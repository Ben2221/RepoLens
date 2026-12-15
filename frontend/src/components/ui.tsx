import { useState, type ReactNode } from "react";
import { Link } from "react-router";
import { describeError, signOut } from "../api/client";

export function Loading({ label = "Loading" }: { label?: string }) {
  return (
    <p role="status" className="text-muted p-6 text-sm">
      {label}…
    </p>
  );
}

export function Notice({ kind, children }: { kind: "error" | "info"; children: ReactNode }) {
  return (
    <div
      role={kind === "error" ? "alert" : "status"}
      className={`border-line bg-raised rounded-md border px-3 py-2 text-sm ${
        kind === "error" ? "text-danger" : ""
      }`}
    >
      {children}
    </div>
  );
}

export const ErrorNotice = ({ error }: { error: unknown }) =>
  error ? <Notice kind="error">{describeError(error)}</Notice> : null;

/** A destructive button that asks once more in place. */
export function ConfirmButton(props: {
  label: string;
  question: string;
  confirm: string;
  disabled?: boolean;
  onConfirm: () => void;
}) {
  const [asking, setAsking] = useState(false);
  if (!asking) {
    return (
      <button
        type="button"
        className="button button-small"
        disabled={props.disabled}
        onClick={() => setAsking(true)}
      >
        {props.label}
      </button>
    );
  }
  return (
    <span className="flex flex-wrap items-center gap-2 text-sm" role="group">
      {props.question}
      <button
        type="button"
        autoFocus
        className="button button-small text-danger"
        disabled={props.disabled}
        onClick={() => {
          setAsking(false);
          props.onConfirm();
        }}
      >
        {props.confirm}
      </button>
      <button type="button" className="button button-small" onClick={() => setAsking(false)}>
        Cancel
      </button>
    </span>
  );
}

export function Header({ children }: { children?: ReactNode }) {
  const [error, setError] = useState<unknown>(null);
  return (
    <header className="border-line border-b">
      <div className="flex min-h-13 flex-wrap items-center gap-x-5 gap-y-1 px-4 py-2">
        <Link to="/" className="flex items-center gap-2 font-semibold">
          <img src="/favicon.svg" alt="" width="22" height="22" />
          RepoLens
        </Link>
        {children}
        <button
          type="button"
          className="button button-small ml-auto"
          onClick={() => signOut().catch(setError)}
        >
          Sign out
        </button>
      </div>
      {error ? (
        <div className="px-4 pb-2">
          <ErrorNotice error={error} />
        </div>
      ) : null}
    </header>
  );
}
