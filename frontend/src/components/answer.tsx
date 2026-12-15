/**
 * Renders a model's answer. The text is untrusted: a repository can contain
 * instructions that steer the model.
 *
 * - Raw HTML is not rendered (react-markdown shows it as text) and unsafe link
 *   schemes are dropped.
 * - Images are not loaded: an image URL could carry data to another server without
 *   a click.
 * - A [C1] marker becomes a citation only if the server confirmed that label.
 */
import { memo, useMemo } from "react";
import Markdown, { type Components } from "react-markdown";
import remarkGfm from "remark-gfm";
import type { Citation } from "../api/answers";
import { highlightLines } from "../lib/highlight";
import { Tokens } from "./code-view";

interface MdNode {
  type: string;
  value?: string;
  url?: string;
  label?: string | null;
  children?: MdNode[];
}

const CITE = "#cite-";
const MARKER = /\[(C\d{1,3})\]/g;

const citationNode = (label: string): MdNode => ({
  type: "link",
  url: CITE + label,
  children: [{ type: "text", value: label }],
});

/** Markdown plugin: turn known [C1] markers into links that the renderer recognises. */
export function remarkCitations(labels: ReadonlySet<string>) {
  const splitText = (value: string): MdNode[] => {
    const parts: MdNode[] = [];
    let last = 0;
    for (const match of value.matchAll(MARKER)) {
      const label = match[1];
      if (label === undefined || !labels.has(label)) continue;
      if (match.index > last) parts.push({ type: "text", value: value.slice(last, match.index) });
      parts.push(citationNode(label));
      last = match.index + match[0].length;
    }
    if (last < value.length) parts.push({ type: "text", value: value.slice(last) });
    return parts;
  };
  const visit = (node: MdNode): void => {
    if (!node.children) return;
    node.children = node.children.flatMap((child) => {
      // "[C1]: https://..." in the answer would otherwise turn the marker into that link.
      if (child.type === "linkReference" && labels.has(child.label ?? "")) {
        return [citationNode(child.label ?? "")];
      }
      if (child.type === "text") return splitText(child.value ?? "");
      if (child.type !== "link") visit(child);
      return [child];
    });
  };
  return () => (tree: MdNode) => visit(tree);
}

export const Answer = memo(function Answer(props: {
  text: string;
  citations: Citation[];
  onCite: (citation: Citation) => void;
}) {
  const { text, citations, onCite } = props;

  const plugins = useMemo(
    () => [remarkGfm, remarkCitations(new Set(citations.map((c) => c.label)))],
    [citations],
  );
  const components = useMemo<Components>(
    () => ({
      a({ href, children }) {
        if (href?.startsWith(CITE)) {
          const citation = citations.find((c) => c.label === href.slice(CITE.length));
          if (!citation) return <>{children}</>;
          const place = `${citation.path}, lines ${citation.start_line} to ${citation.end_line}`;
          return (
            <button
              type="button"
              className="cite bg-evidence text-ink mx-0.5 rounded px-1.5 align-baseline text-[0.8em] leading-5 font-medium hover:underline"
              title={place}
              aria-label={`Source ${citation.label}: ${place}`}
              onClick={() => onCite(citation)}
            >
              {citation.label}
            </button>
          );
        }
        if (!href || !/^https?:/i.test(href)) return <>{children}</>;
        return (
          <a href={href} target="_blank" rel="noopener noreferrer nofollow">
            {children}
          </a>
        );
      },
      img: ({ alt }) => <>[image: {alt || "no description"}]</>,
      code({ className, children }) {
        const language = /language-(\S+)/.exec(className ?? "")?.[1];
        if (!language || typeof children !== "string") return <code>{children}</code>;
        return (
          <code>
            {highlightLines(children, language).map((tokens, i) => (
              <span key={i}>
                <Tokens tokens={tokens} />
                {"\n"}
              </span>
            ))}
          </code>
        );
      },
    }),
    [citations, onCite],
  );

  return (
    <div className="prose-answer">
      <Markdown remarkPlugins={plugins} components={components}>
        {text}
      </Markdown>
    </div>
  );
});
