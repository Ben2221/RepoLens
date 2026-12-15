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
from dataclasses import dataclass, replace
from typing import Any

import tree_sitter as ts

from app.modules.parsing.types import (
    FUNCTION_KINDS,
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
MAX_TYPE_LEN = 500  # longer annotations are not interpreted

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


@dataclass(frozen=True, slots=True)
class VariableType:
    """What the source says about a variable's type."""

    text: str  # a type, or the function whose result is assigned
    declared: bool = False  # an annotation, not deduced from the assigned value
    alias: bool = False  # ``text`` is another variable: self.repo = repo
    scope: int | None = None  # where that variable is visible, if not where this one is


class Collector:
    """Accumulates symbols and references for one file, enforcing caps."""

    def __init__(
        self, source: bytes, separator: str, max_symbols: int, max_references: int
    ) -> None:
        self.source = source
        self.separator = separator
        self.prefix = ""  # e.g. a Java package, prepended to top-level names
        self.bare_fields = False  # Java, C++: ``repo`` can mean ``this.repo``
        self.symbols: list[ParsedSymbol] = []
        self.references: list[ParsedReference] = []
        self._max_symbols = max_symbols
        self._max_references = max_references
        self._bound: set[str] = set()  # names bound by imports
        self._locals: dict[int, set[str]] = {}  # function symbol -> parameters, variables
        self._uses: dict[tuple[str, Scope], ts.Node] = {}
        self._types: dict[Scope, dict[str, VariableType | None]] = {}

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

    # --- names --------------------------------------------------------------------

    def bind(self, name: str) -> None:
        """An import made ``name`` available in this file."""
        self._bound.add(name)

    def add_local(self, name: str, scope: Scope) -> None:
        """``name`` is a parameter or variable of the enclosing function."""
        if scope is not None and self.symbols[scope].kind in FUNCTION_KINDS:
            self._locals.setdefault(scope, set()).add(name)

    def add_type(self, name: str, scope: Scope, found: VariableType | None) -> None:
        """Record the type of a variable; ``None`` when the source does not tell.

        Names assigned directly in a class body are its fields, like ``self.name``.
        A declared type wins; two different deduced types mean "unknown".
        """
        if self.in_type(scope):
            name = f"self.{name}"
        types = self._types.setdefault(scope, {})
        if name not in types:
            types[name] = found
            return
        known = types[name]
        if known is not None and known.declared:
            return
        if (found is not None and found.declared) or known == found:
            types[name] = found
        else:
            types[name] = None

    def add_field_type(self, name: str, scope: Scope, found: VariableType | None) -> None:
        """The same for ``self.name = ...`` inside a method."""
        if found is not None and found.alias:
            found = replace(found, scope=scope)
        while scope is not None and not self.in_type(scope):
            scope = self.symbols[scope].parent
        if scope is not None:
            self.add_type(name, scope, found)

    def _type_of(self, name: str, scope: Scope, hops: int = 0) -> VariableType | None:
        """``name``: a variable, or ``self.field``."""
        is_field = name.startswith("self.")
        while True:
            types = self._types.get(scope, {})
            key = name
            if not is_field and self.in_type(scope):
                key = f"self.{name}" if self.bare_fields else ""
            if key in types:
                found = types[key]
                if found is not None and found.alias:
                    origin = found.scope if found.scope is not None else scope
                    return self._type_of(found.text, origin, hops + 1) if hops < 3 else None
                return found
            if scope is None or (not is_field and name in self._locals.get(scope, ())):
                return None
            if is_field and self.in_type(scope):
                return None  # not a field of an outer class
            scope = self.symbols[scope].parent

    def _receiver(self, target: str, scope: Scope) -> str | None:
        """The type of ``repo`` in ``repo.save`` or of ``self.repo`` in ``self.repo.save``."""
        match = _RECEIVER.match(target)
        if match is None:
            return None
        found = self._type_of(f"self.{match[2]}" if match[1] else match[2], scope)
        if found is None or self._is_local(root_name(found.text), scope):
            return None
        return found.text

    def add_use(self, target: str, node: ts.Node, scope: Scope) -> None:
        """Remember a mention; :meth:`finish` decides whether it is worth storing."""
        self._uses.setdefault((target, scope), node)

    def finish(self) -> None:
        """Needs the whole file: a name can be used above its definition.

        * Calls through a parameter or variable are marked ``local``: they must not be
          linked to a function of the same name elsewhere.
        * Method calls on a variable whose type is written down (``repo: Repo``,
          ``repo = Repo()``) get that type as ``receiver``.
        * Mentions are kept (once per enclosing symbol) when the file defines or imports
          the name. Everything else is variables, and would be most of the table.
        """
        for ref in self.references:
            if ref.kind is ReferenceKind.CALL and self._is_local(root_name(ref.target), ref.source):
                ref.metadata["local"] = True
            if ref.kind is ReferenceKind.CALL:
                receiver = self._receiver(ref.target, ref.source)
                if receiver:
                    ref.metadata["receiver"] = receiver
        known = self._bound | {
            s.name
            for s in self.symbols
            if s.parent is None or self.symbols[s.parent].kind not in TYPE_KINDS
        }
        for (target, scope), node in self._uses.items():
            root = root_name(target)
            if root in known and not self._is_local(root, scope):
                if len(self.references) >= self._max_references:
                    return
                self.add_reference(ReferenceKind.USE, target, node, scope)

    def _is_local(self, name: str, scope: Scope) -> bool:
        while scope is not None:
            if name in self._locals.get(scope, ()):
                return True
            scope = self.symbols[scope].parent
        return False


def root_name(target: str) -> str:
    """``repo.save`` -> ``repo``"""
    return re.split(r"\W", target, maxsplit=1)[0]


_RECEIVER = re.compile(r"^(?:(self|this)(?:\.|->))?(\w+)(?:\.|->|\?\.)[\w~]+$")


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
    bare_fields: bool = False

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
        out.bare_fields = self.bare_fields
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
        out.finish()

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
