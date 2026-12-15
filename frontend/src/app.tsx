import { useQueryClient } from "@tanstack/react-query";
import { Component, lazy, Suspense, useEffect, useState, type ReactNode } from "react";
import { Navigate, Outlet, Route, Routes, useLocation } from "react-router";
import { forgetAnswers } from "./api/answers";
import { describeError, refreshSession } from "./api/client";
import { useSession } from "./auth";
import { Loading, Notice } from "./components/ui";
import { GitHubCallbackPage } from "./pages/github-callback";
import { SignInPage } from "./pages/sign-in";
import { RepositoriesPage } from "./pages/repositories";

// The syntax highlighter and the Markdown renderer are large and only needed here.
const RepositoryLayout = lazy(() => import("./pages/repository"));
const FilesPage = lazy(() => import("./pages/files"));
const SearchPage = lazy(() => import("./pages/search"));
const GraphPage = lazy(() => import("./pages/graph"));
const ChatPage = lazy(() => import("./pages/chat"));

export function App() {
  const session = useSession();
  const client = useQueryClient();
  const [startError, setStartError] = useState<unknown>(null);

  useEffect(() => {
    if (session === "unknown") refreshSession().catch(setStartError);
    if (session === "signed-out") {
      // The next user of this browser must not see anything of the previous one.
      forgetAnswers();
      client.clear();
    }
  }, [session, client]);

  if (session === "unknown") {
    if (startError === null) return <Loading label="Signing in" />;
    return (
      <div className="mx-auto max-w-md p-6">
        <Notice kind="error">{describeError(startError)}</Notice>
        <button className="button mt-4" onClick={() => window.location.reload()}>
          Try again
        </button>
      </div>
    );
  }
  return (
    <ErrorBoundary>
      <Suspense fallback={<Loading />}>
        <Routes>
          <Route path="/sign-in" element={<SignInPage mode="sign-in" />} />
          <Route path="/register" element={<SignInPage mode="register" />} />
          <Route element={<Protected />}>
            <Route index element={<RepositoriesPage />} />
            <Route path="/github/callback" element={<GitHubCallbackPage />} />
            <Route path="/repositories/:repositoryId" element={<RepositoryLayout />}>
              <Route index element={<Navigate to="ask" replace />} />
              <Route path="files" element={<FilesPage />} />
              <Route path="search" element={<SearchPage />} />
              <Route path="graph" element={<GraphPage />} />
              <Route path="ask/:conversationId?" element={<ChatPage />} />
            </Route>
          </Route>
          <Route path="*" element={<Navigate to="/" replace />} />
        </Routes>
      </Suspense>
    </ErrorBoundary>
  );
}

function Protected() {
  const session = useSession();
  const location = useLocation();
  if (session === "signed-in") return <Outlet />;
  return <Navigate to="/sign-in" replace state={{ from: location.pathname + location.search }} />;
}

class ErrorBoundary extends Component<{ children: ReactNode }, { failed: boolean }> {
  override state = { failed: false };

  static getDerivedStateFromError() {
    return { failed: true };
  }

  override render() {
    if (!this.state.failed) return this.props.children;
    return (
      <div className="mx-auto max-w-md p-6">
        <Notice kind="error">This page stopped working.</Notice>
        <button className="button mt-4" onClick={() => window.location.reload()}>
          Reload
        </button>
      </div>
    );
  }
}
