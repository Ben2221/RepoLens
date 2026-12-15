import { NavLink, Outlet, useOutletContext, useParams } from "react-router";
import { messageFor } from "../api/client";
import { useRepository, type Repository } from "../api/queries";
import { JobStatus } from "../components/job-status";
import { ErrorNotice, Header, Loading, Notice } from "../components/ui";

export interface RepositoryContext {
  repository: Repository;
  version: string; // the active version
}

export const useRepositoryContext = () => useOutletContext<RepositoryContext>();

const TABS = [
  ["ask", "Ask"],
  ["search", "Search"],
  ["files", "Files"],
  ["graph", "Graph"],
] as const;

export default function RepositoryLayout() {
  const { repositoryId = "" } = useParams();
  const { data: repository, error } = useRepository(repositoryId);
  const version = repository?.active_version?.id;

  return (
    <div className="flex h-full flex-col">
      <Header>
        {repository && (
          <>
            <h1 className="min-w-0 truncate font-medium">{repository.full_name}</h1>
            {version && (
              <nav aria-label="Repository" className="flex gap-1">
                {TABS.map(([path, label]) => (
                  <NavLink
                    key={path}
                    to={path}
                    className={({ isActive }) =>
                      `hover:bg-raised rounded-md px-3 py-1.5 ${isActive ? "bg-raised font-medium" : "text-muted"}`
                    }
                  >
                    {label}
                  </NavLink>
                ))}
              </nav>
            )}
          </>
        )}
      </Header>
      <div className="min-h-0 flex-1 overflow-auto">
        {error ? (
          <div className="p-6">
            <ErrorNotice error={error} />
          </div>
        ) : !repository ? (
          <Loading />
        ) : repository.access_lost_at ? (
          <div className="p-6">
            <Notice kind="error">{messageFor("repository_access_lost")}</Notice>
          </div>
        ) : version ? (
          <Outlet context={{ repository, version } satisfies RepositoryContext} />
        ) : (
          <div className="mx-auto max-w-md p-6">
            <p className="mb-4">You can ask and search as soon as indexing is done.</p>
            {repository.latest_job && <JobStatus job={repository.latest_job} />}
          </div>
        )}
      </div>
    </div>
  );
}
