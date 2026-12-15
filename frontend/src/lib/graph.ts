/**
 * Layout of the folder diagram: rows from top to bottom, so that arrows point down.
 *
 * The usual steps for layered graphs (Sugiyama):
 * 1. Turn around the edges that close a cycle, for the layout only.
 * 2. Put every node one row below the last one that imports it.
 * 3. Give edges that skip rows a lane in each row between, so that they go around boxes
 *    instead of behind them. Edges to the same target share a lane: without that, a folder
 *    that everybody imports would fill the diagram with parallel lines.
 * 4. Order each row by the average position of its neighbours, so that fewer lines cross,
 *    and then move everything as close to its neighbours as the order allows.
 *
 * The API sends at most 40 nodes, so simple code is fast enough.
 */
import type { Schemas } from "../api/client";

type Node = Schemas["ModuleNode"];
type Edge = Schemas["ModuleEdge"];

export const BOX = { width: 168, height: 36 };
const LANE_WIDTH = 10;
const GAP_X = 26;
const GAP_Y = 52;

export interface PlacedNode extends Node {
  x: number;
  y: number;
  imports: string[];
  importedBy: string[];
}
export interface PlacedEdge extends Edge {
  closesCycle: boolean;
  d: string; // SVG path
}
export interface Layout {
  width: number;
  height: number;
  nodes: PlacedNode[];
  edges: PlacedEdge[];
  unconnected: Node[];
}

/** A box or a lane. */
interface Item {
  row: number;
  width: number;
  center: number;
  above: Set<Item>;
  below: Set<Item>;
}

export const baseName = (path: string): string => path.slice(path.lastIndexOf("/") + 1);

export function layoutModules(nodes: Node[], edges: Edge[]): Layout {
  const connected = new Set(edges.flatMap((e) => [e.source, e.target]));
  const unconnected = nodes.filter((n) => !connected.has(n.path));
  const drawn = nodes.filter((n) => connected.has(n.path));
  if (drawn.length === 0) return { width: 0, height: 0, nodes: [], edges: [], unconnected };

  const turned = cycleEdges(edges);
  const downward = edges.map((edge) => ({
    edge,
    isTurned: turned.has(edge),
    from: turned.has(edge) ? edge.target : edge.source,
    to: turned.has(edge) ? edge.source : edge.target,
  }));

  // Rows by the longest path from the top. Without cycles this ends.
  const rowOf = new Map(drawn.map((n) => [n.path, 0]));
  for (let changed = true; changed;) {
    changed = false;
    for (const { from, to } of downward) {
      const next = (rowOf.get(from) ?? 0) + 1;
      if (next > (rowOf.get(to) ?? 0)) {
        rowOf.set(to, next);
        changed = true;
      }
    }
  }

  const rows: Item[][] = [];
  const items = new Map<string, Item>();
  const item = (key: string, row: number, width: number): Item => {
    const known = items.get(key);
    if (known) return known;
    const created = { row, width, center: 0, above: new Set<Item>(), below: new Set<Item>() };
    items.set(key, created);
    (rows[row] ??= []).push(created);
    return created;
  };
  const box = (path: string) => item(path, rowOf.get(path) ?? 0, BOX.width);
  for (const n of drawn) box(n.path);
  const chains = downward.map(({ from, to, isTurned }) => {
    const chain = [box(from)];
    const lane = isTurned ? `${from}\n${to}` : to;
    for (let row = box(from).row + 1; row < box(to).row; row++)
      chain.push(item(`${lane}\n${row}`, row, LANE_WIDTH));
    chain.push(box(to));
    chain.forEach((lower, i) => {
      const upper = chain[i - 1];
      upper?.below.add(lower);
      if (upper) lower.above.add(upper);
    });
    return chain;
  });

  for (const row of rows) place(row, false);
  for (let sweep = 0; sweep < 24; sweep++) {
    // First find the order, then keep it and only straighten.
    for (const row of sweep % 2 ? rows.toReversed() : rows) place(row, sweep < 16);
  }

  const all = [...items.values()];
  const left = Math.min(...all.map((i) => i.center - i.width / 2));
  const right = Math.max(...all.map((i) => i.center + i.width / 2));
  for (const i of all) i.center -= left;
  const top = (i: Item) => i.row * (BOX.height + GAP_Y);

  return {
    width: right - left,
    height: rows.length * (BOX.height + GAP_Y) - GAP_Y,
    nodes: drawn.map((n) => ({
      ...n,
      x: box(n.path).center - BOX.width / 2,
      y: top(box(n.path)),
      imports: edges.filter((e) => e.source === n.path).map((e) => e.target),
      importedBy: edges.filter((e) => e.target === n.path).map((e) => e.source),
    })),
    edges: downward.map(({ edge, isTurned }, i) => ({
      ...edge,
      closesCycle: isTurned,
      d: line(chains[i] ?? [], top, isTurned),
    })),
    unconnected,
  };
}

const mean = (values: number[]) => values.reduce((a, b) => a + b, 0) / values.length;

/** Move a row towards the average of its neighbours, without overlaps. */
function place(row: Item[], mayReorder: boolean): void {
  const wanted = new Map(
    row.map((i) => {
      const around = [...i.above, ...i.below].map((n) => n.center);
      return [i, around.length > 0 ? mean(around) : i.center];
    }),
  );
  const want = (i: Item) => wanted.get(i) ?? 0;
  if (mayReorder) row.sort((a, b) => want(a) - want(b));
  const distance = (a: Item, b: Item) => (a.width + b.width) / 2 + GAP_X;

  // Pushing only to the right and pushing only to the left are both valid; so is the
  // middle between them, and that one is balanced.
  const rightward: number[] = [];
  row.forEach((i, n) => {
    const previous = row[n - 1];
    const least = previous ? (rightward[n - 1] ?? 0) + distance(previous, i) : -Infinity;
    rightward.push(Math.max(want(i), least));
  });
  const leftward: number[] = [];
  for (let n = row.length - 1; n >= 0; n--) {
    const i = row[n];
    const next = row[n + 1];
    if (!i) continue;
    const most = next ? (leftward[n + 1] ?? 0) - distance(i, next) : Infinity;
    leftward[n] = Math.min(want(i), most);
  }
  row.forEach((i, n) => (i.center = ((rightward[n] ?? 0) + (leftward[n] ?? 0)) / 2));
}

/** Where on the edge of a box a line to or from this neighbour ends. */
function port(box: Item, neighbour: Item, neighbours: Set<Item>): number {
  if (box.width !== BOX.width) return box.center;
  const order = [...neighbours].sort((a, b) => a.center - b.center);
  const step = Math.min(22, (BOX.width * 0.8) / order.length);
  return box.center + (order.indexOf(neighbour) - (order.length - 1) / 2) * step;
}

function line(chain: Item[], top: (i: Item) => number, isTurned: boolean): string {
  // A turned edge is drawn from bottom to top: the arrow head is at the end of the path.
  const points: [number, number][] = [];
  chain.forEach((i, n) => {
    const before = chain[n - 1];
    const after = chain[n + 1];
    const shift = isTurned ? 5 : 0; // next to the line in the other direction, not on it
    if (before) points.push([port(i, before, i.above) + shift, top(i)]);
    if (after) points.push([port(i, after, i.below) + shift, top(i) + BOX.height]);
  });
  if (isTurned) points.reverse();
  return points
    .map(([x, y], n) => {
      const [x0, y0] = points[n - 1] ?? [x, y];
      if (n === 0) return `M${x} ${y}`;
      const middle = (y0 + y) / 2;
      return x0 === x ? `L${x} ${y}` : `C${x0} ${middle} ${x} ${middle} ${x} ${y}`;
    })
    .join(" ");
}

/**
 * A small set of edges whose removal leaves no cycle: add edges from the heaviest to the
 * lightest, and leave out each one that would close a cycle with those before it.
 */
function cycleEdges(edges: Edge[]): Set<Edge> {
  const next = new Map<string, string[]>();
  const reaches = (from: string, to: string): boolean => {
    const queue = [from];
    const seen = new Set(queue);
    for (const path of queue) {
      if (path === to) return true;
      for (const n of next.get(path) ?? []) {
        if (!seen.has(n)) {
          seen.add(n);
          queue.push(n);
        }
      }
    }
    return false;
  };
  const left = new Set<Edge>();
  for (const e of edges.toSorted((a, b) => b.imports - a.imports)) {
    if (reaches(e.target, e.source)) left.add(e);
    else next.set(e.source, [...(next.get(e.source) ?? []), e.target]);
  }
  return left;
}
