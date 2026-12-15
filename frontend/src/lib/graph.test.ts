import { describe, expect, it } from "vitest";
import { symbolAt } from "./code";
import { layoutModules } from "./graph";

const nodes = (...paths: string[]) =>
  paths.map((path) => ({ path, kind: "folder" as const, files: 1 }));
const edge = (source: string, target: string, imports = 1) => ({ source, target, imports });

describe("layoutModules", () => {
  it("puts every folder below all that import it", () => {
    const layout = layoutModules(nodes("core", "db", "api"), [
      edge("api", "core"),
      edge("api", "db"),
      edge("db", "core"),
    ]);
    const order = layout.nodes.toSorted((a, b) => a.y - b.y).map((n) => n.path);
    expect(order).toEqual(["api", "db", "core"]);
    expect(new Set(layout.nodes.map((n) => n.y)).size).toBe(3);
  });

  it("marks the lightest edge of a cycle", () => {
    const layout = layoutModules(nodes("a", "b", "c"), [
      edge("a", "b", 5),
      edge("b", "c", 4),
      edge("c", "a", 1),
    ]);
    expect(layout.edges.filter((e) => e.closesCycle).map((e) => e.source)).toEqual(["c"]);
  });

  it("lists folders without imports separately and never overlaps boxes", () => {
    const layout = layoutModules(nodes("a", "b", "c", "d", "docs"), [
      edge("a", "b"),
      edge("a", "c"),
      edge("a", "d"),
    ]);
    expect(layout.unconnected.map((n) => n.path)).toEqual(["docs"]);
    expect(new Set(layout.nodes.map((n) => `${n.x},${n.y}`)).size).toBe(4);
    expect(Math.min(...layout.nodes.map((n) => n.x))).toBeGreaterThanOrEqual(0);
  });

  it("handles an empty folder", () => {
    expect(layoutModules([], []).nodes).toEqual([]);
  });
});

it("symbolAt finds the innermost symbol around a line", () => {
  const symbols = [
    { name: "Repo", start: 1, end: 20 },
    { name: "save", start: 5, end: 9 },
    { name: "main", start: 22, end: 30 },
  ];
  expect(symbolAt(symbols, 6)?.name).toBe("save");
  expect(symbolAt(symbols, 12)?.name).toBe("Repo");
  expect(symbolAt(symbols, 21)).toBeUndefined();
});
