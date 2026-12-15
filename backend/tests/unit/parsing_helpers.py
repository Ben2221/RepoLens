from __future__ import annotations

from app.modules.parsing.registry import get_registry
from app.modules.parsing.types import ParsedReference, ParsedSymbol, ParseResult


def parse(language: str, source: str, path: str = "file") -> ParseResult:
    adapter = get_registry().for_file(language, path)
    assert adapter is not None
    return adapter.parse(source.encode())


def symbols(result: ParseResult) -> dict[str, ParsedSymbol]:
    return {s.qualified_name: s for s in result.symbols}


def kinds(result: ParseResult) -> dict[str, str]:
    return {s.qualified_name: s.kind.value for s in result.symbols}


def refs(result: ParseResult, kind: str) -> list[ParsedReference]:
    return [r for r in result.references if r.kind.value == kind]


def source_of(result: ParseResult, ref: ParsedReference) -> str | None:
    return result.symbols[ref.source].qualified_name if ref.source is not None else None
