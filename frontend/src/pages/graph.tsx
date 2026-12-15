import { useState, type FormEvent } from "react";
import { Link, useSearchParams } from "react-router";
import type { Schemas } from "../api/client";
import { useImpact, useModules, useNeighborhood, useSymbolSearch } from "../api/queries";
import { ModuleDiagram } from "../components/module-diagram";
import { ErrorNotice, Loading } from "../components/ui";
import { fileUrl, formText, graphUrl, parentFolders, plural, type LineRange } from "../lib/code";
import { baseName } from "../lib/graph";
import { useRepositoryContext } from "./repository";

type GraphLink = Schemas["GraphLink"];
type GraphNode = Schemas["GraphNode"];

/** Three views in one URL: ?symbol= one symbol, ?q= symbols by name, ?in= a folder. */
export default function GraphPage() {
  const [params, setParams] = useSearchParams();
  const query = params.get("q") ?? "";
  const symbol = /^\d{1,18}$/.exec(params.get("symbol") ?? "")?.[0];

  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setParams({ q: formText(new FormData(event.currentTarget), "q").trim() });
  };

  return (
    <div className="mx-auto max-w-6xl px-4 py-6">
      <form key={query} onSubmit={submit} role="search" className="mb-6 flex flex-wrap gap-2">
        <input
          className="field min-w-0 flex-1 basis-60"
          type="search"
          name="q"
          aria-label="Find a function or class"
          placeholder="A function or class name"
          defaultValue={query}
          minLength={2}
          maxLength={100}
          required
        />
        <button className="button button-primary">Find</button>
      </form>
      {symbol ? (
        <SymbolView key={symbol} id={symbol} />
      ) : query.length >= 2 ? (
        <SymbolResults query={query} />
      ) : (
        <FolderView path={params.get("in") ?? ""} />
      )}
    </div>
  );
}

// --- folders ----------------------------------------------------------------------------

function FolderView({ path }: { path: string }) {
  const { repository, version } = useRepositoryContext();
  const graph = useModules(repository.id, version, path);
  return (
    <section>
      <h2 className="mb-2 font-medium wrap-anywhere">
        <FolderLink path="" label={repository.full_name} isCurrent={!path} />
        {path &&
          [...parentFolders(path), path].map((folder) => (
            <span key={folder}>
              {" / "}
              <FolderLink path={folder} label={baseName(folder)} isCurrent={folder === path} />
            </span>
          ))}
      </h2>
      {graph.isPending && <Loading />}
      <ErrorNotice error={graph.error} />
      {graph.data && (
        <>
          <ModuleDiagram
            graph={graph.data}
            href={(node) =>
              node.kind === "folder"
                ? graphUrl(repository.id, { in: node.path })
                : fileUrl(repository.id, node.path)
            }
          />
          {graph.data.truncated && (
            <p className="text-muted mt-3 text-sm">
              Only the {graph.data.nodes.length} most connected entries are shown.
            </p>
          )}
        </>
      )}
    </section>
  );
}

function FolderLink(props: { path: string; label: string; isCurrent: boolean }) {
  const { repository } = useRepositoryContext();
  if (props.isCurrent) return <span aria-current="page">{props.label}</span>;
  return (
    <Link
      className="underline underline-offset-2"
      to={graphUrl(repository.id, props.path ? { in: props.path } : {})}
    >
      {props.label}
    </Link>
  );
}

// --- symbols by name ----------------------------------------------------------------------

function SymbolResults({ query }: { query: string }) {
  const { repository, version } = useRepositoryContext();
  const result = useSymbolSearch(repository.id, version, query);
  if (result.isPending) return <Loading label="Searching" />;
  if (result.error) return <ErrorNotice error={result.error} />;
  if (result.data.items.length === 0)
    return <p className="text-muted">No function or class has this in its name.</p>;
  return (
    <ul aria-label="Symbols" className="border-line divide-line divide-y rounded-md border">
      {result.data.items.map((s) => (
        <li key={s.id} className="flex flex-wrap items-baseline gap-x-3 px-3 py-2">
          <SymbolName node={s} />
          <span className="text-muted text-sm">{kindLabel(s.kind)}</span>
          <Location path={s.path} lines={{ start: s.start_line, end: s.end_line }} />
        </li>
      ))}
    </ul>
  );
}

// --- one symbol -----------------------------------------------------------------------------

const INCOMING: Record<GraphLink["kind"], string> = {
  call: "calls it",
  use: "mentions it",
  inherit: "extends it",
  import: "imports it",
};
const OUTGOING: Record<GraphLink["kind"], string> = {
  call: "called",
  use: "mentioned",
  inherit: "extended",
  import: "imported",
};

function SymbolView({ id }: { id: string }) {
  const { repository, version } = useRepositoryContext();
  const { data, error } = useNeighborhood(repository.id, version, id);
  if (error) return <ErrorNotice error={error} />;
  if (!data) return <Loading />;
  const { symbol } = data;
  const folder = parentFolders(symbol.path).at(-1);
  const hasLikely = [...data.incoming, ...data.outgoing].some((l) => l.resolution === "likely");
  return (
    <article className="grid grid-cols-1 gap-6">
      <header>
        <h2 className="font-mono text-lg font-medium wrap-anywhere">{symbol.qualified_name}</h2>
        <p className="flex flex-wrap items-baseline gap-x-3">
          <span className="text-muted text-sm">{kindLabel(symbol.kind)}</span>
          <Location path={symbol.path} lines={{ start: symbol.start_line, end: symbol.end_line }} />
          <Link
            className="text-sm underline underline-offset-2"
            to={graphUrl(repository.id, folder ? { in: folder } : {})}
          >
            Show its folder
          </Link>
        </p>
      </header>

      <div className="grid grid-cols-1 gap-6 md:grid-cols-2">
        <Links
          title="Used by"
          links={data.incoming}
          total={data.incoming_total}
          verbs={INCOMING}
          empty="No use found in this repository. A framework can still call it, or code that decides at run time what to call."
        />
        <Links
          title="Uses"
          links={data.outgoing}
          total={data.outgoing_total}
          verbs={OUTGOING}
          empty="It refers to nothing else that is defined in this repository."
        />
      </div>
      {hasLikely && (
        <p className="text-muted text-sm">
          <Likely /> The code does not say what type the variable has. This is the only method with
          that name among the classes the file knows.
        </p>
      )}
      <Impact id={id} />
    </article>
  );
}

function Links(props: {
  title: string;
  links: GraphLink[];
  total: number;
  verbs: Record<GraphLink["kind"], string>;
  empty: string;
}) {
  return (
    <section aria-label={props.title} className="min-w-0">
      <h3 className="mb-2 font-medium">
        {props.title} <span className="text-muted font-normal">{props.total}</span>
      </h3>
      {props.links.length === 0 ? (
        <p className="text-muted text-sm">{props.empty}</p>
      ) : (
        <ul className="border-line divide-line divide-y rounded-md border">
          {props.links.map((l) => (
            <li key={`${l.kind} ${l.node.id ?? l.node.path}`} className="px-3 py-2">
              <div className="flex flex-wrap items-baseline gap-x-2">
                <SymbolName node={l.node} />
                <span className="text-muted text-sm">{props.verbs[l.kind]}</span>
                {l.resolution === "likely" && <Likely />}
              </div>
              <Location path={l.path} lines={{ start: l.line, end: l.line }} />
              {l.count > 1 && (
                <span className="text-muted text-sm"> and {l.count - 1} more in there</span>
              )}
            </li>
          ))}
        </ul>
      )}
      {props.total > props.links.length && (
        <p className="text-muted mt-2 text-sm">The first {props.links.length} are shown.</p>
      )}
    </section>
  );
}

function Impact({ id }: { id: string }) {
  const { repository, version } = useRepositoryContext();
  const [depth, setDepth] = useState(3);
  const [includeLikely, setIncludeLikely] = useState(true);
  const impact = useImpact(repository.id, version, id, { depth, includeLikely });
  const items = impact.data?.items ?? [];
  const depths = [...new Set(items.map((i) => i.depth))];
  return (
    <section aria-label="Impact" className="min-w-0">
      <h3 className="font-medium">What a change here can affect</h3>
      <div className="my-3 flex flex-wrap items-center gap-x-5 gap-y-2 text-sm">
        <label className="flex items-center gap-2">
          Steps to follow
          <select
            className="field min-h-8 w-auto py-1"
            value={depth}
            onChange={(e) => setDepth(Number(e.target.value))}
          >
            {[1, 2, 3, 4, 5].map((n) => (
              <option key={n}>{n}</option>
            ))}
          </select>
        </label>
        <label className="flex items-center gap-2">
          <input
            type="checkbox"
            checked={includeLikely}
            onChange={(e) => setIncludeLikely(e.target.checked)}
          />
          Include likely links
        </label>
      </div>
      <ErrorNotice error={impact.error} />
      {impact.isPending && <Loading />}
      {impact.data && (
        <div aria-live="polite" className="grid grid-cols-1 gap-4">
          <p>
            {items.length === 0
              ? "Nothing found that depends on it."
              : `${plural(items.length, "place")} in ${plural(impact.data.files, "file")}${
                  impact.data.truncated ? ", and more that are not shown" : ""
                }.`}
          </p>
          {depths.map((d) => (
            <div key={d}>
              <h4 className="text-muted mb-1 text-sm">{d === 1 ? "Directly" : `In ${d} steps`}</h4>
              <ul className="grid grid-cols-1 gap-x-6 sm:grid-cols-2">
                {items
                  .filter((i) => i.depth === d)
                  .map((i) => (
                    <li
                      key={i.id ?? i.path}
                      className="flex min-w-0 flex-wrap items-baseline gap-x-2 py-0.5"
                    >
                      <SymbolName node={i} />
                      <Location path={i.path} lines={{ start: i.start_line, end: i.start_line }} />
                      {i.resolution === "likely" && <Likely />}
                    </li>
                  ))}
              </ul>
            </div>
          ))}
        </div>
      )}
    </section>
  );
}

// --- small parts --------------------------------------------------------------------------------

function SymbolName({ node }: { node: GraphNode }) {
  const { repository } = useRepositoryContext();
  if (node.id === null) return <span className="text-sm">Top level of {node.name}</span>;
  return (
    <Link
      className="font-mono text-sm wrap-anywhere underline-offset-2 hover:underline"
      to={graphUrl(repository.id, { symbol: String(node.id) })}
    >
      {node.qualified_name}
    </Link>
  );
}

function Location({ path, lines }: { path: string; lines: LineRange }) {
  const { repository } = useRepositoryContext();
  return (
    <Link
      className="text-muted hover:text-ink text-sm wrap-anywhere underline underline-offset-2"
      to={fileUrl(repository.id, path, { lines })}
    >
      {path}:{lines.start}
    </Link>
  );
}

const Likely = () => (
  <span className="border-line text-muted rounded border border-dashed px-1.5 text-xs">likely</span>
);

const kindLabel = (kind: string) => kind.replace("_", " ");
