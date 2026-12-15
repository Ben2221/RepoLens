import { Link, useSearchParams } from "react-router";
import type { Schemas } from "../api/client";
import { useFile, useOutline, useTree } from "../api/queries";
import { CodeView } from "../components/code-view";
import { FileTree } from "../components/file-tree";
import { ErrorNotice, Loading, Notice } from "../components/ui";
import { fileUrl, formatLines, graphUrl, parseLines, plural, symbolAt } from "../lib/code";
import { useRepositoryContext } from "./repository";

const SKIPPED: Record<string, string> = {
  binary: "This is a binary file.",
  too_large: "This file is too large to show.",
  generated: "This file is generated, so it was not indexed.",
  non_utf8: "This file is not UTF-8 text.",
  excluded: "This kind of file is not indexed.",
  file_limit: "This repository has too many files; this one was left out.",
};

export default function FilesPage() {
  const { repository, version: activeVersion } = useRepositoryContext();
  const [params, setParams] = useSearchParams();
  const path = params.get("path");
  const marked = parseLines(params.get("lines"));
  // Links from older conversations point at the version they were answered from.
  const version = params.get("version") ?? activeVersion;
  const isOld = version !== activeVersion;

  const tree = useTree(repository.id, version);
  const file = useFile(repository.id, version, path);
  const outline = useOutline(repository.id, version, path);

  // Only in the current version: the graph page always shows that one.
  const symbols = outline.data?.symbols ?? [];
  const symbol =
    marked && !isOld
      ? symbolAt(
          symbols.map((s) => ({ id: s.id, name: s.name, start: s.start_line, end: s.end_line })),
          marked.start,
        )
      : undefined;

  const selectLine = (line: number, extend: boolean) => {
    const range =
      extend && marked
        ? { start: Math.min(marked.start, line), end: Math.max(marked.end, line) }
        : { start: line, end: line };
    const next = new URLSearchParams(params);
    next.set("lines", formatLines(range));
    setParams(next, { replace: true });
  };

  return (
    <div className="flex h-full">
      <aside
        className={`border-line w-full shrink-0 overflow-y-auto p-3 md:block md:w-72 md:border-r ${path ? "hidden" : ""}`}
      >
        {tree.isPending && <Loading />}
        <ErrorNotice error={tree.error} />
        {tree.data && (
          <FileTree
            repositoryId={repository.id}
            version={isOld ? version : undefined}
            entries={tree.data.entries}
            selected={path}
          />
        )}
      </aside>

      <section className={`min-w-0 flex-1 overflow-y-auto ${path ? "" : "hidden md:block"}`}>
        {isOld && (
          <div className="p-3">
            <Notice kind="info">
              You are looking at an older version of this repository.{" "}
              <Link className="underline" to={path ? fileUrl(repository.id, path) : "."}>
                Show the current one
              </Link>
            </Notice>
          </div>
        )}
        {!path && <p className="text-muted p-6">Choose a file to read it.</p>}
        {path && (
          <>
            <div className="border-line bg-ground sticky top-0 z-10 flex flex-wrap items-baseline gap-x-4 border-b px-4 py-2">
              <Link
                className="underline md:hidden"
                to={isOld ? `.?version=${encodeURIComponent(version)}` : "."}
              >
                All files
              </Link>
              <h2 className="font-mono text-sm wrap-anywhere">{path}</h2>
              {file.data?.line_count != null && (
                <span className="text-muted text-sm">{plural(file.data.line_count, "line")}</span>
              )}
              {symbol && (
                <Link
                  className="text-sm underline underline-offset-2"
                  to={graphUrl(repository.id, { symbol: String(symbol.id) })}
                >
                  Where is {symbol.name} used?
                </Link>
              )}
            </div>
            {file.isPending && <Loading />}
            <div className="p-4 empty:hidden">
              <ErrorNotice error={file.error} />
              {file.data?.content === null && (
                <p className="text-muted">
                  {SKIPPED[file.data.skip_reason ?? ""] ?? "This file has no text to show."}
                </p>
              )}
            </div>
            {file.data?.content != null && (
              <CodeView
                code={file.data.content}
                language={file.data.language}
                marked={marked}
                onSelectLine={selectLine}
              />
            )}
          </>
        )}
      </section>

      {outline.data && outline.data.symbols.length > 0 && (
        <aside className="border-line hidden w-64 shrink-0 overflow-y-auto border-l p-3 text-sm xl:block">
          <h2 className="px-2 pb-1 font-medium">In this file</h2>
          <Outline
            symbols={outline.data.symbols}
            href={(s) =>
              fileUrl(repository.id, outline.data.path, {
                lines: { start: s.start_line, end: s.end_line },
                ...(isOld && { version }),
              })
            }
          />
        </aside>
      )}
    </div>
  );
}

type SymbolOut = Schemas["SymbolOut"];

function Outline(props: { symbols: SymbolOut[]; href: (symbol: SymbolOut) => string }) {
  const depth = new Map<number, number>();
  return (
    <ul>
      {props.symbols.map((s) => {
        // Document order: a parent always comes before its children.
        const level = s.parent_id === null ? 0 : (depth.get(s.parent_id) ?? -1) + 1;
        depth.set(s.id, level);
        return (
          <li key={s.id} style={{ paddingLeft: `${Math.min(level, 5) * 12}px` }}>
            <Link
              replace
              to={props.href(s)}
              title={s.signature ?? s.qualified_name}
              className="hover:bg-raised block truncate rounded px-2 py-0.5 font-mono text-[13px]"
            >
              {s.name}
            </Link>
          </li>
        );
      })}
    </ul>
  );
}
