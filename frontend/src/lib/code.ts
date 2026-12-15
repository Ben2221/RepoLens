/** Pure helpers: file tree, line ranges, links, numbers. */
import type { Schemas } from "../api/client";

// --- file tree ---------------------------------------------------------------------------

type Entry = Schemas["TreeEntry"];

export interface TreeNode {
  name: string;
  path: string;
  entry: Entry | null; // null: folder
  children: TreeNode[];
}

export function buildTree(entries: Entry[]): TreeNode[] {
  const root: TreeNode = { name: "", path: "", entry: null, children: [] };
  const folders = new Map<string, TreeNode>([["", root]]);

  const folder = (path: string): TreeNode => {
    const existing = folders.get(path);
    if (existing) return existing;
    const cut = path.lastIndexOf("/");
    const node: TreeNode = { name: path.slice(cut + 1), path, entry: null, children: [] };
    folders.set(path, node);
    folder(cut === -1 ? "" : path.slice(0, cut)).children.push(node);
    return node;
  };
  for (const entry of entries) {
    const cut = entry.path.lastIndexOf("/");
    const node = { name: entry.path.slice(cut + 1), path: entry.path, entry, children: [] };
    folder(cut === -1 ? "" : entry.path.slice(0, cut)).children.push(node);
  }
  for (const { children } of folders.values()) {
    children.sort(
      (a, b) =>
        Number(a.entry !== null) - Number(b.entry !== null) || a.name.localeCompare(b.name, "en"),
    );
  }
  return root.children;
}

/** "a/b/c.py" -> ["a", "a/b"] */
export const parentFolders = (path: string): string[] =>
  path
    .split("/")
    .slice(0, -1)
    .map((_, i, parts) => parts.slice(0, i + 1).join("/"));

// --- line ranges -----------------------------------------------------------------------------

export interface LineRange {
  start: number;
  end: number;
}

/** "12" or "12-20"; anything else is null (it comes from the URL). */
export function parseLines(value: string | null): LineRange | null {
  const match = /^(\d{1,7})(?:-(\d{1,7}))?$/.exec(value ?? "");
  if (!match) return null;
  const start = Number(match[1]);
  const end = match[2] === undefined ? start : Number(match[2]);
  return start >= 1 && end >= start ? { start, end } : null;
}

export const formatLines = ({ start, end }: LineRange): string =>
  start === end ? String(start) : `${start}-${end}`;

export function fileUrl(
  repositoryId: string,
  path: string,
  options: { lines?: LineRange; version?: string } = {},
): string {
  const query = new URLSearchParams({ path });
  if (options.version) query.set("version", options.version);
  if (options.lines) query.set("lines", formatLines(options.lines));
  return `/repositories/${repositoryId}/files?${query}`;
}

export function graphUrl(
  repositoryId: string,
  view: { symbol: string } | { in: string } | Record<string, never>,
): string {
  const query = new URLSearchParams(view).toString();
  return `/repositories/${repositoryId}/graph${query && `?${query}`}`;
}

/** The innermost symbol around a line. Symbols come in document order. */
export const symbolAt = <T extends LineRange>(symbols: T[], line: number): T | undefined =>
  symbols.findLast((s) => s.start <= line && line <= s.end);

const numbers = new Intl.NumberFormat("en");
export const formatNumber = (value: number): string => numbers.format(value);
export const plural = (n: number, word: string): string =>
  `${formatNumber(n)} ${word}${n === 1 ? "" : "s"}`;

export function formText(form: FormData, name: string): string {
  const value = form.get(name);
  return typeof value === "string" ? value : "";
}

/** One sentence about what the last update changed. */
export function describeChanges(c: {
  added: number;
  modified: number;
  removed: number;
  base_commit: string;
}): string {
  const parts = [
    c.modified > 0 && `${c.modified} changed`,
    c.added > 0 && `${c.added} added`,
    c.removed > 0 && `${c.removed} removed`,
  ].filter(Boolean);
  return parts.length > 0
    ? `Last update: ${parts.join(", ")} since ${c.base_commit.slice(0, 7)}.`
    : "Last update: no files had changed.";
}
