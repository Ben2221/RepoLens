"""Cross-cutting parser behaviour: limits, robustness, registry, helpers."""

from __future__ import annotations

import pytest

from app.modules.parsing.base import collapse, last_segment
from app.modules.parsing.registry import AdapterRegistry, get_registry
from app.modules.parsing.service import escape_like
from app.modules.parsing.stage import ParseLimits, PendingFile, parse_file
from app.modules.parsing.types import ParseResult, ParseStatus
from tests.unit.parsing_helpers import kinds, parse


def python_adapter():  # type: ignore[no-untyped-def]
    adapter = get_registry().for_file("python", "x.py")
    assert adapter is not None
    return adapter


def test_timeout_marks_file_failed() -> None:
    # A large input with a budget far too small to parse it.
    source = b"x = (" * 200_000
    result = python_adapter().parse(source, timeout_s=0.001)
    assert result.status == ParseStatus.FAILED
    assert result.symbols == [] and result.references == []
    assert result.detail is not None and "timeout" in result.detail


def test_symbol_cap_truncates_and_marks_partial() -> None:
    source = "".join(f"def f{i}():\n    pass\n" for i in range(50)).encode()
    result = python_adapter().parse(source, max_symbols=10)
    assert result.status == ParseStatus.PARTIAL
    assert result.truncated is True
    assert len(result.symbols) == 10


def test_reference_cap_truncates() -> None:
    source = ("def f():\n" + "    g()\n" * 100).encode()
    result = python_adapter().parse(source, max_references=5)
    assert result.truncated is True
    assert len(result.references) == 5


def test_deep_nesting_does_not_hit_recursion_limit() -> None:
    # ~3000 nested lists: a recursive walk would blow Python's default stack.
    depth = 3000
    source = ("x = " + "[" * depth + "]" * depth + "\ndef after():\n    pass\n").encode()
    result = python_adapter().parse(source)
    assert result.status in (ParseStatus.PARSED, ParseStatus.PARTIAL)
    assert "after" in kinds(result)


def test_non_ascii_source_keeps_byte_offsets_consistent() -> None:
    source = 's = "héllo wörld ✓"\ndef größe():\n    """Größe."""\n'
    result = parse("python", source)
    sym = result.symbols[0]
    assert sym.name == "größe"
    assert sym.docstring == "Größe."
    encoded = source.encode()
    assert encoded[sym.start_byte : sym.end_byte].decode().startswith("def größe()")


def test_empty_file() -> None:
    result = parse("python", "")
    assert result.status == ParseStatus.PARSED
    assert result.symbols == [] and result.references == []


def test_doc_comment_must_be_adjacent() -> None:
    attached = parse("java", "class A {\n  /** Doc. */\n  void m() {}\n}\n")
    detached = parse("java", "class A {\n  /** Doc. */\n\n  void m() {}\n}\n")
    plain = parse("java", "class A {\n  // not a doc comment\n  void m() {}\n}\n")
    assert attached.symbols[1].docstring == "Doc."
    assert detached.symbols[1].docstring is None
    assert plain.symbols[1].docstring is None


def test_registry_maps_languages_and_paths() -> None:
    registry = get_registry()
    assert registry.languages == {"python", "javascript", "typescript", "java", "cpp", "c"}
    assert registry.for_file("go", "main.go") is None
    assert registry.for_file(None, "README") is None
    ts_adapter = registry.for_file("typescript", "a.ts")
    tsx_adapter = registry.for_file("typescript", "A.TSX")
    assert ts_adapter is not None and tsx_adapter is not None and ts_adapter is not tsx_adapter
    assert set(registry.versions()) == registry.languages
    assert all(v >= 1 for v in registry.versions().values())


def test_parse_file_isolates_adapter_crashes(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = AdapterRegistry()
    adapter = registry.for_file("python", "a.py")
    assert adapter is not None

    def boom(*_args: object, **_kwargs: object) -> ParseResult:
        raise RuntimeError("adapter bug")

    monkeypatch.setattr(adapter, "parse", boom)
    out = parse_file(registry, PendingFile(7, "a.py", "python", "x = 1\n"), ParseLimits())
    assert out.file_id == 7
    assert out.result.status == ParseStatus.FAILED
    assert out.result.detail == "adapter error: RuntimeError"
    # The version is still recorded, so the same blob is not retried forever.
    assert out.parser_version == adapter.version


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        ("self.repo.save", "save"),
        ("std::sort", "sort"),
        ("p->next", "next"),
        ("<vector>", "vector"),
        ("./utils/index", "index"),
        ("foo", "foo"),
    ],
)
def test_last_segment(target: str, expected: str) -> None:
    assert last_segment(target) == expected


def test_collapse() -> None:
    assert collapse("def  f(\n    a,\n    b)", 100) == "def f( a, b)"
    assert collapse("x" * 20, 10) == "x" * 9 + "…"


def test_escape_like() -> None:
    assert escape_like("get_user%") == "get\\_user\\%"
    assert escape_like("a\\b") == "a\\\\b"
