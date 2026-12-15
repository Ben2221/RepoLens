import { describe, expect, it } from "vitest";
import { returnPath } from "../pages/sign-in";
import { buildTree, describeChanges, fileUrl, parentFolders, parseLines } from "./code";
import { highlightLines } from "./highlight";

const textOf = (code: string, language: string | null) =>
  highlightLines(code, language).map((line) => line.map((t) => t.text).join(""));

describe("highlightLines", () => {
  it("never changes the text, and keeps one entry per source line", () => {
    const code = 'def f():\n    """Two\n    lines <b>&amp;"""\n\n    return 1\n';
    const lines = code.split("\n").slice(0, -1);
    expect(textOf(code, "python")).toEqual(lines);
    expect(textOf(code, null)).toEqual(lines);
    expect(textOf(code, "no-such-language")).toEqual(lines);
    expect(textOf("a\r\nb", "python")).toEqual(["a", "b"]);
    expect(textOf("", "python")).toEqual([""]);
  });

  it("colours every line of a multi-line string", () => {
    const [first, second] = highlightLines('"""a\nb"""', "python");
    expect(first?.[0]?.className).toContain("hljs-string");
    expect(second?.[0]?.className).toContain("hljs-string");
  });
});

it("buildTree puts folders first and sorts by name", () => {
  const entries = ["z.py", "src/b/c.py", "src/a.py", "README.md"].map((path) => ({
    path,
    language: null,
    size_bytes: 1,
    line_count: 1,
    skip_reason: null,
  }));
  const tree = buildTree(entries);
  expect(tree.map((n) => n.name)).toEqual(["src", "README.md", "z.py"]);
  expect(tree[0]?.children.map((n) => n.path)).toEqual(["src/b", "src/a.py"]);
  expect(parentFolders("src/b/c.py")).toEqual(["src", "src/b"]);
  expect(parentFolders("z.py")).toEqual([]);
});

it("parseLines accepts only real ranges", () => {
  expect(parseLines("3-9")).toEqual({ start: 3, end: 9 });
  expect(parseLines("3")).toEqual({ start: 3, end: 3 });
  for (const bad of [null, "", "0", "9-3", "a", "1-2-3", "-4"]) expect(parseLines(bad)).toBeNull();
});

it("fileUrl escapes paths", () => {
  expect(fileUrl("r", "a b&c.py", { lines: { start: 1, end: 2 } })).toBe(
    "/repositories/r/files?path=a+b%26c.py&lines=1-2",
  );
});

it("returnPath never leaves this site", () => {
  expect(returnPath({ from: "/repositories/1?x=2" })).toBe("/repositories/1?x=2");
  for (const from of ["//evil.example", "/\\evil.example", "https://evil.example", 5, undefined]) {
    expect(returnPath({ from })).toBe("/");
  }
  expect(returnPath(null)).toBe("/");
});

it("describeChanges names only what happened", () => {
  const base = { base_commit: "3f9c2d1e".repeat(5), added: 0, modified: 0, removed: 0 };
  expect(describeChanges(base)).toBe("Last update: no files had changed.");
  expect(describeChanges({ ...base, modified: 2, removed: 1 })).toBe(
    "Last update: 2 changed, 1 removed since 3f9c2d1.",
  );
});
