import { useMemo, useState } from "react";
import { Link } from "react-router";
import type { Schemas } from "../api/client";
import { plural } from "../lib/code";
import { BOX, baseName, layoutModules, type PlacedNode } from "../lib/graph";

const MARGIN = 8;
const MAX_LABEL = 18;

export function ModuleDiagram(props: {
  graph: Schemas["ModuleGraphOut"];
  href: (node: Schemas["ModuleNode"]) => string;
}) {
  const { nodes, edges } = props.graph;
  const layout = useMemo(() => layoutModules(nodes, edges), [nodes, edges]);
  const [focus, setFocus] = useState<string | null>(null);
  const isNear = (n: PlacedNode) =>
    focus === null || n.path === focus || n.imports.includes(focus) || n.importedBy.includes(focus);
  const hasCycle = layout.edges.some((e) => e.closesCycle);
  const width = layout.width + 2 * MARGIN;
  const height = layout.height + 2 * MARGIN;

  return (
    <div className="grid grid-cols-1 gap-4">
      {layout.nodes.length > 0 ? (
        <>
          <p className="text-muted text-sm">
            Arrows point from a folder or file to what it imports.
            {hasCycle && " A dashed arrow closes a circle of imports."}
          </p>
          <div className="border-line overflow-x-auto rounded-md border p-2">
            <svg
              role="group"
              aria-label="Imports between folders"
              width={width}
              height={height}
              viewBox={`${-MARGIN} ${-MARGIN} ${width} ${height}`}
              className="mx-auto block"
            >
              <defs>
                <marker
                  id="arrow"
                  viewBox="0 0 8 8"
                  refX="7"
                  refY="4"
                  markerWidth="7"
                  markerHeight="7"
                  markerUnits="userSpaceOnUse"
                  orient="auto"
                >
                  <path d="M0 0 8 4 0 8z" fill="context-stroke" />
                </marker>
              </defs>
              {layout.edges.map((e) => {
                const isActive = e.source === focus || e.target === focus;
                return (
                  <path
                    key={`${e.source} ${e.target}`}
                    d={e.d}
                    fill="none"
                    markerEnd="url(#arrow)"
                    strokeWidth={1 + Math.min(2, Math.log10(e.imports))}
                    strokeDasharray={e.closesCycle ? "5 4" : undefined}
                    className={isActive ? "stroke-ink" : "stroke-muted"}
                    opacity={focus === null ? 0.6 : isActive ? 1 : 0.12}
                  >
                    <title>{`${baseName(e.source)} imports ${baseName(e.target)} (${e.imports})`}</title>
                  </path>
                );
              })}
              {layout.nodes.map((n) => (
                <ModuleBox
                  key={n.path}
                  node={n}
                  href={props.href(n)}
                  isFaded={!isNear(n)}
                  onFocus={setFocus}
                />
              ))}
            </svg>
          </div>
        </>
      ) : (
        <p className="text-muted">Nothing in this folder imports anything else in it.</p>
      )}
      {layout.unconnected.length > 0 && (
        <div>
          <h3 className="text-muted mb-2 text-sm">Without imports to or from the others</h3>
          <ul className="flex flex-wrap gap-2">
            {layout.unconnected.map((n) => (
              <li key={n.path}>
                <Link
                  to={props.href(n)}
                  className="border-line hover:bg-raised block rounded-md border px-2.5 py-1 font-mono text-[13px] wrap-anywhere"
                >
                  {labelOf(n)}
                </Link>
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}

const labelOf = (node: Schemas["ModuleNode"]) =>
  baseName(node.path) + (node.kind === "folder" ? "/" : "");

function ModuleBox(props: {
  node: PlacedNode;
  href: string;
  isFaded: boolean;
  onFocus: (path: string | null) => void;
}) {
  const { node } = props;
  const label = labelOf(node);
  const list = (paths: string[]) => paths.map(baseName).join(", ") || "nothing";
  // The whole diagram in words, for those who cannot see the arrows.
  const description = [
    label,
    ...(node.kind === "folder" ? [plural(node.files, "file")] : []),
    `imports ${list(node.imports)}`,
    `imported by ${list(node.importedBy)}`,
  ];
  return (
    <Link
      to={props.href}
      aria-label={description.join(", ")}
      onMouseEnter={() => props.onFocus(node.path)}
      onMouseLeave={() => props.onFocus(null)}
      onFocus={() => props.onFocus(node.path)}
      onBlur={() => props.onFocus(null)}
      className={`group ${props.isFaded ? "opacity-35" : ""}`}
    >
      <title>{description.join("\n")}</title>
      <rect
        x={node.x}
        y={node.y}
        width={BOX.width}
        height={BOX.height}
        rx="6"
        className="fill-ground stroke-line group-hover:fill-raised group-hover:stroke-ink"
      />
      <text
        x={node.x + 12}
        y={node.y + BOX.height / 2}
        dominantBaseline="central"
        className="fill-ink font-mono text-[13px]"
      >
        {label.length > MAX_LABEL ? `${label.slice(0, MAX_LABEL - 1)}…` : label}
      </text>
    </Link>
  );
}
