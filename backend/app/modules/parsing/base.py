"""Shared tree-sitter machinery for all language adapters.

Design
------
Every adapter is a subclass of :class:`TreeSitterAdapter` that implements one
hook, :meth:`visit`, called once per syntax node in document order. ``visit``
may record symbols and references through the :class:`Collector` and returns
the *scope* (enclosing symbol index) that the node's children inherit.

Why a hand-written walk instead of tree-sitter queries? Queries are great for
"find all X", but symbols need context: a ``function_definition`` is a
*method* only when its nearest enclosing symbol is a class, and qualified
names (``Outer.Inner.method``) need the whole ancestor chain. A single walk
carrying a scope gives that for free, in one O(n) pass over the tree.

Robustness
----------
* The walk is iterative (explicit stack): deeply nested code (or a hostile
  file) cannot hit Python's recursion limit.
* Parsing has a wall-clock budget (tree-sitter's progress callback) and the
  number of symbols/references per file is capped, so one pathological file
  cannot stall a worker or explode the database.
* tree-sitter is error-tolerant: a file with syntax errors still produces a
  tree with ERROR nodes. We keep what was recognised and mark the file
  ``partial`` instead of discarding it.
"""

from __future__ import annotations

import re
import time
from abc import ABC, abstractmethod
from typing import Any

import tree_sitter as ts

from app.modules.parsing.types import (
    TYPE_KINDS,
    ParsedReference,
    ParsedSymbol,
    ParseResult,
    ParseStatus,
    ReferenceKind,
    SymbolKind,
)

Scope = int | None

MAX_NAME_LEN = 255
MAX_TARGET_LEN = 500
MAX_SIGNATURE_LEN = 500
MAX_DOCSTRING_LEN = 2000

_WS = re.compile(r"\s+")
_READ_CHUNK = 64 * 1024


class _LimitReached(Exception):  # noqa: N818 - internal control flow
    pass


class ParseTimeout(Exception):  # noqa: N818 - internal control flow
    pass


def node_text(node: ts.Node | None) -> str:
    if node is None or node.text is None:
        return ""
    return node.text.decode("utf-8", errors="replace")


def collapse(text: str, limit: int) -> str:
    """Single-line, whitespace-normalised, length-capped text."""
    text = _WS.sub(" ", text).strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


class Collector:
    """Accumulates symbols and references for one file, enforcing caps."""

    def __init__(
        self, source: bytes, separator: str, max_symbols: int, max_references: int
    ) -> None:
        self.source = source
        self.separator = separator
        self.prefix = ""  # e.g. a Java package, prepended to top-level names
        self.symbols: list[ParsedSymbol] = []
        self.references: list[ParsedReference] = []
        self._max_symbols = max_symbols
        self._max_references = max_references

    # --- symbols -------------------------------------------------------------

    def add_symbol(
        self,
        kind: SymbolKind,
        name: str,
        node: ts.Node,
        scope: Scope,
        *,
        range_node: ts.Node | None = None,
        body: ts.Node | None = None,
        docstring: str | None = None,
        qualified_name: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> int:
        if len(self.symbols) >= self._max_symbols:
            raise _LimitReached
        span = range_node or node
        name = collapse(name, MAX_NAME_LEN)
        if qualified_name is None:
            parent_q = self.symbols[scope].qualified_name if scope is not None else self.prefix
            qualified_name = f"{parent_q}{self.separator}{name}" if parent_q else name
        self.symbols.append(
            ParsedSymbol(
                kind=kind,
                name=name,
                qualified_name=collapse(qualified_name, 1000),
                parent=scope,
                start_line=span.start_point.row + 1,
                end_line=_end_line(span),
                start_byte=span.start_byte,
                end_byte=span.end_byte,
                signature=self.signature(span, body),
                docstring=collapse(docstring, MAX_DOCSTRING_LEN) if docstring else None,
                metadata=metadata or {},
            )
        )
        return len(self.symbols) - 1

    def signature(self, node: ts.Node, body: ts.Node | None) -> str | None:
        """Source text from the start of the definition up to its body."""
        end = body.start_byte if body is not None else node.end_byte
        raw = self.source[node.start_byte : end].decode("utf-8", errors="replace")
        sig = collapse(raw, MAX_SIGNATURE_LEN).rstrip(" {:")
        return sig or None

    def kind_of(self, scope: Scope) -> SymbolKind | None:
        return self.symbols[scope].kind if scope is not None else None

    def in_type(self, scope: Scope) -> bool:
        return self.kind_of(scope) in TYPE_KINDS

    # --- references ------------------------------------------------------------

    def add_reference(
        self,
        kind: ReferenceKind,
        target: str,
        node: ts.Node,
        scope: Scope,
        *,
        name: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        target = collapse(target, MAX_TARGET_LEN)
        if not target:
            return
        if len(self.references) >= self._max_references:
            raise _LimitReached
        self.references.append(
            ParsedReference(
                kind=kind,
                name=collapse(name or last_segment(target), MAX_NAME_LEN),
                target=target,
                source=scope,
                line=node.start_point.row + 1,
                metadata=metadata or {},
            )
        )


def _end_line(node: ts.Node) -> int:
    # A node ending at column 0 really ended on the previous line's newline.
    row, col = node.end_point
    if col == 0 and row > node.start_point.row:
        row -= 1
    return row + 1


_SEGMENT_SPLIT = re.compile(r"::|->|\.|/")


def last_segment(target: str) -> str:
    """``self.repo.save`` -> ``save``; ``std::sort`` -> ``sort``; ``<a/b.h>`` -> ``b.h``."""
    stripped = target.strip("<>\"' ")
    parts = [p for p in _SEGMENT_SPLIT.split(stripped) if p]
    return parts[-1] if parts else stripped


def leading_comment(node: ts.Node, prefixes: tuple[str, ...] = ("/**", "///")) -> str | None:
    """Doc comment immediately above a definition (Javadoc, JSDoc, Doxygen)."""
    prev = node.prev_sibling
    if prev is None or "comment" not in prev.type:
        return None
    if node.start_point.row - prev.end_point.row > 1:
        return None  # separated by a blank line: not attached to this node
    text = node_text(prev)
    if not text.startswith(prefixes):
        return None
    text = re.sub(r"^/\*\*|\*/$", "", text.strip())
    lines = [re.sub(r"^\s*(\*|///)\s?", "", line) for line in text.splitlines()]
    cleaned = "\n".join(lines).strip()
    return cleaned or None


class TreeSitterAdapter(ABC):
    """Base class: parse with limits, walk once, delegate per-node logic."""

    #: Value stored in files.language for files this adapter handles.
    languages: frozenset[str]
    #: Bump when extraction logic changes: files parsed with an older version
    #: are re-parsed on the next sync (content addressing alone would reuse
    #: stale results forever).
    version: int = 1
    separator: str = "."

    def __init__(self, language: ts.Language) -> None:
        self._language = language

    def parse(
        self,
        source: bytes,
        *,
        timeout_s: float = 5.0,
        max_symbols: int = 5_000,
        max_references: int = 20_000,
    ) -> ParseResult:
        # Parser objects are cheap and not thread-safe: one per call.
        parser = ts.Parser(self._language)
        deadline = time.monotonic() + timeout_s
        # tree-sitter only honours progress_callback (our timeout) when the
        # source is supplied through a read callback, not as one bytestring.
        try:
            tree = parser.parse(
                lambda offset, _point: source[offset : offset + _READ_CHUNK],
                progress_callback=lambda *_: time.monotonic() > deadline,
            )
        except ValueError:  # raised when the progress callback halts parsing
            tree = None
        if tree is None:
            return ParseResult(ParseStatus.FAILED, detail="parse timeout")

        out = Collector(source, self.separator, max_symbols, max_references)
        error_nodes = 0
        truncated = False
        stack: list[tuple[ts.Node, Scope]] = [(tree.root_node, None)]
        try:
            while stack:
                if time.monotonic() > deadline:
                    raise ParseTimeout
                node, scope = stack.pop()
                if node.is_error or node.is_missing:
                    error_nodes += 1
                child_scope = self.visit(node, scope, out)
                # Reversed so children are visited in document order.
                stack.extend((child, child_scope) for child in reversed(node.children))
        except _LimitReached:
            truncated = True
        except ParseTimeout:
            return ParseResult(ParseStatus.FAILED, detail="walk timeout")

        status = ParseStatus.PARTIAL if (error_nodes or truncated) else ParseStatus.PARSED
        return ParseResult(
            status=status,
            symbols=out.symbols,
            references=out.references,
            error_nodes=error_nodes,
            truncated=truncated,
        )

    @abstractmethod
    def visit(self, node: ts.Node, scope: Scope, out: Collector) -> Scope:
        """Handle one node; return the scope its children should use."""
