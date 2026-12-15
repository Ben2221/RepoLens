"""Language-neutral parse results.

Adapters turn a syntax tree into these plain dataclasses; nothing here knows
about tree-sitter or the database. That separation is what lets the adapters
be unit-tested with a string of source code and nothing else.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
from typing import Any


class SymbolKind(enum.StrEnum):
    CLASS = "class"
    INTERFACE = "interface"
    STRUCT = "struct"
    ENUM = "enum"
    TYPE_ALIAS = "type_alias"
    FUNCTION = "function"
    METHOD = "method"
    CONSTRUCTOR = "constructor"
    NAMESPACE = "namespace"
    MACRO = "macro"


# Kinds that can contain methods (used to decide function vs method).
TYPE_KINDS = frozenset({SymbolKind.CLASS, SymbolKind.INTERFACE, SymbolKind.STRUCT, SymbolKind.ENUM})


class ReferenceKind(enum.StrEnum):
    IMPORT = "import"  # import / #include / require()
    CALL = "call"  # function or method call, constructor call (``new``)
    INHERIT = "inherit"  # extends / implements / base class
    # Mentioned without being called: callbacks, decorators, type annotations.
    # Python and JS/TS only, and only names the file defines or imports.
    USE = "use"


FUNCTION_KINDS = frozenset({SymbolKind.FUNCTION, SymbolKind.METHOD, SymbolKind.CONSTRUCTOR})


class ParseStatus(enum.StrEnum):
    PARSED = "parsed"
    PARTIAL = "partial"  # syntax errors in the file, or a per-file cap was hit
    FAILED = "failed"  # timeout or adapter crash; no symbols stored


@dataclass(slots=True)
class ParsedSymbol:
    kind: SymbolKind
    name: str
    qualified_name: str
    parent: int | None  # index into ParseResult.symbols
    start_line: int  # 1-based, inclusive
    end_line: int  # 1-based, inclusive
    start_byte: int
    end_byte: int
    signature: str | None = None
    docstring: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ParsedReference:
    kind: ReferenceKind
    # Last identifier of the target ("save" for ``self.repo.save``); what
    # resolution (Phase 9) matches against symbol names first.
    name: str
    # Full target text as written ("self.repo.save", "os.path", "<vector>").
    target: str
    source: int | None  # enclosing symbol index; None = file (module) level
    line: int  # 1-based
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ParseResult:
    status: ParseStatus
    symbols: list[ParsedSymbol] = field(default_factory=list)
    references: list[ParsedReference] = field(default_factory=list)
    error_nodes: int = 0  # number of ERROR/MISSING nodes (syntax errors)
    truncated: bool = False
    detail: str | None = None  # why parsing failed, for logs/debugging
