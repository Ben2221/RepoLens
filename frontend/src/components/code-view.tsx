import { useEffect, useMemo, useRef } from "react";
import type { LineRange } from "../lib/code";
import { highlightLines, type Token } from "../lib/highlight";

const BLOCK = 200;

export const Tokens = ({ tokens }: { tokens: Token[] }) =>
  tokens.map((t, i) =>
    t.className ? (
      <span key={i} className={t.className}>
        {t.text}
      </span>
    ) : (
      t.text
    ),
  );

/**
 * Source code with line numbers and one marked range.
 *
 * Lines are grouped into blocks with `content-visibility: auto`, so the browser skips
 * layout and paint of off-screen blocks; find-in-page still works, which it would not
 * with a virtual list.
 */
export function CodeView(props: {
  code: string;
  language: string | null;
  firstLine?: number;
  marked?: LineRange | null;
  onSelectLine?: (line: number, extend: boolean) => void;
}) {
  const { code, language, firstLine = 1, marked, onSelectLine } = props;
  const lines = useMemo(() => highlightLines(code, language), [code, language]);
  const markedRow = useRef<HTMLDivElement>(null);
  const start = marked?.start;

  useEffect(() => {
    // Not in the dependency list: the end of the range, or extending a selection would jump.
    if (start !== undefined) markedRow.current?.scrollIntoView({ block: "center" });
  }, [start, code]);

  const blocks: Token[][][] = [];
  for (let i = 0; i < lines.length; i += BLOCK) blocks.push(lines.slice(i, i + BLOCK));
  const gutter = `${String(firstLine + lines.length).length + 2}ch`;

  return (
    <div className="overflow-x-auto font-mono text-[13px] leading-5" data-testid="code">
      <div className="w-max min-w-full py-2">
        {blocks.map((block, b) => (
          <div
            key={b}
            style={{
              contentVisibility: "auto",
              containIntrinsicSize: `auto ${block.length * 20}px`,
            }}
          >
            {block.map((tokens, i) => {
              const line = firstLine + b * BLOCK + i;
              const isMarked = marked != null && line >= marked.start && line <= marked.end;
              return (
                <div
                  key={line}
                  ref={line === start ? markedRow : undefined}
                  data-marked={isMarked || undefined}
                  className={`flex ${isMarked ? "bg-evidence-line" : ""}`}
                >
                  {onSelectLine ? (
                    <button
                      type="button"
                      aria-label={`Line ${line}`}
                      className="text-muted shrink-0 pr-[1ch] text-right select-none hover:underline"
                      style={{ width: gutter }}
                      onClick={(e) => onSelectLine(line, e.shiftKey)}
                    >
                      {line}
                    </button>
                  ) : (
                    <span
                      className="text-muted shrink-0 pr-[1ch] text-right select-none"
                      style={{ width: gutter }}
                    >
                      {line}
                    </span>
                  )}
                  <code className="pr-4 pl-2 whitespace-pre">
                    {tokens.length ? <Tokens tokens={tokens} /> : " "}
                  </code>
                </div>
              );
            })}
          </div>
        ))}
      </div>
    </div>
  );
}
