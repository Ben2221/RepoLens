/** Syntax highlighting, split by line. Large: imported only by pages that show code. */
import type { RootContent } from "hast";
import { common, createLowlight } from "lowlight";

const lowlight = createLowlight(common);

// Highlighting is synchronous; above this size it would visibly block the page.
const MAX_HIGHLIGHT_CHARS = 300_000;

// Our language names that highlight.js knows under another one.
const ALIASES: Record<string, string> = {
  html: "xml",
  shell: "bash",
  make: "makefile",
  toml: "ini",
  vue: "xml",
  svelte: "xml",
};

export interface Token {
  text: string;
  className: string;
}

/** Split code into lines of tokens. Tokens are text plus a class name, rendered by React
 *  as text nodes: file content is never treated as HTML. */
export function highlightLines(code: string, language: string | null | undefined): Token[][] {
  const name = language ? (ALIASES[language] ?? language) : "";
  const known = name !== "" && lowlight.registered(name) && code.length <= MAX_HIGHLIGHT_CHARS;
  const lines: Token[][] = [[]];

  const add = (text: string, className: string) => {
    text.split("\n").forEach((part, i) => {
      if (i > 0) lines.push([]);
      if (part) lines[lines.length - 1]?.push({ text: part, className });
    });
  };
  const walk = (nodes: RootContent[], className: string) => {
    for (const node of nodes) {
      if (node.type === "text") add(node.value, className);
      else if (node.type === "element") {
        const own = node.properties.className;
        walk(node.children, Array.isArray(own) ? own.join(" ") : className);
      }
    }
  };

  const text = code.replaceAll("\r\n", "\n");
  if (known) walk(lowlight.highlight(name, text).children, "");
  else add(text, "");
  // A final newline ends the last line; it does not start another one.
  if (lines.length > 1 && lines[lines.length - 1]?.length === 0) lines.pop();
  return lines;
}
