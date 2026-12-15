import { useMemo, useState } from "react";
import { Link } from "react-router";
import type { Schemas } from "../api/client";
import { buildTree, fileUrl, parentFolders, type TreeNode } from "../lib/code";

const MAX_MATCHES = 100;

export function FileTree(props: {
  repositoryId: string;
  version?: string | undefined; // only when it is not the active one
  entries: Schemas["TreeEntry"][];
  selected: string | null;
}) {
  const { entries, selected } = props;
  const [filter, setFilter] = useState("");
  // Folders the user opened or closed; the others follow the selected file.
  const [toggled, setToggled] = useState<ReadonlyMap<string, boolean>>(new Map());
  const tree = useMemo(() => buildTree(entries), [entries]);
  const open = useMemo(() => new Set(selected ? parentFolders(selected) : []), [selected]);

  const link = (path: string) =>
    fileUrl(props.repositoryId, path, props.version ? { version: props.version } : {});
  const fileLink = (path: string, name: string, skipped: boolean) => (
    <Link
      to={link(path)}
      aria-current={path === selected ? "page" : undefined}
      className={`hover:bg-raised block rounded px-2 py-1 wrap-anywhere ${
        path === selected ? "bg-raised font-medium" : skipped ? "text-muted" : ""
      }`}
    >
      {name}
    </Link>
  );

  const renderNodes = (nodes: TreeNode[]) => (
    <ul className="[&_ul]:border-line [&_ul]:ml-2.5 [&_ul]:border-l [&_ul]:pl-1.5">
      {nodes.map((node) => {
        if (node.entry) {
          const skipped = node.entry.skip_reason !== null;
          return <li key={node.path}>{fileLink(node.path, node.name, skipped)}</li>;
        }
        const isOpen = toggled.get(node.path) ?? open.has(node.path);
        return (
          <li key={node.path}>
            <button
              type="button"
              aria-expanded={isOpen}
              className="hover:bg-raised w-full rounded px-2 py-1 text-left wrap-anywhere"
              onClick={() => setToggled(new Map(toggled).set(node.path, !isOpen))}
            >
              <span aria-hidden className="text-muted inline-block w-4">
                {isOpen ? "▾" : "▸"}
              </span>
              {node.name}
            </button>
            {isOpen && renderNodes(node.children)}
          </li>
        );
      })}
    </ul>
  );

  const needle = filter.trim().toLowerCase();
  const matches = needle ? entries.filter((e) => e.path.toLowerCase().includes(needle)) : [];

  return (
    <nav aria-label="Files" className="text-sm">
      <input
        className="field mb-2"
        type="search"
        aria-label="Filter files"
        placeholder="Filter files"
        value={filter}
        onChange={(e) => setFilter(e.target.value)}
      />
      {needle ? (
        <>
          <ul>
            {matches.slice(0, MAX_MATCHES).map((e) => (
              <li key={e.path}>{fileLink(e.path, e.path, e.skip_reason !== null)}</li>
            ))}
          </ul>
          <p className="text-muted px-2 py-1">
            {matches.length === 0
              ? "No file matches."
              : matches.length > MAX_MATCHES &&
                `${matches.length - MAX_MATCHES} more. Type more to narrow it down.`}
          </p>
        </>
      ) : (
        renderNodes(tree)
      )}
    </nav>
  );
}
