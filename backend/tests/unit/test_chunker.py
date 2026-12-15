"""Structural chunker: real parser output in, chunks out."""

from __future__ import annotations

import itertools

import pytest

from app.modules.chunking.chunker import ChunkDraft, ChunkLimits, SymbolInfo, chunk_file
from app.modules.chunking.tokens import estimate_tokens
from app.modules.parsing.registry import get_registry


def symbols_for(language: str, source: str, path: str = "f") -> list[SymbolInfo]:
    adapter = get_registry().for_file(language, path)
    assert adapter is not None
    result = adapter.parse(source.encode())
    return [
        SymbolInfo(
            id=i,
            parent_id=s.parent,
            kind=s.kind.value,
            name=s.name,
            qualified_name=s.qualified_name,
            start_line=s.start_line,
            end_line=s.end_line,
            signature=s.signature,
            declaration=bool(s.metadata.get("declaration")),
        )
        for i, s in enumerate(result.symbols)
    ]


def chunk(
    language: str | None, source: str, path: str = "pkg/mod.py", **limits: int
) -> list[ChunkDraft]:
    syms = symbols_for(language, source, path) if language in ("python", "cpp", "java") else []
    return chunk_file(path, language, source, syms, ChunkLimits(**limits)).chunks


def lines_of(source: str, c: ChunkDraft) -> str:
    return "\n".join(source.split("\n")[c.start_line - 1 : c.end_line])


def summary(chunks: list[ChunkDraft]) -> list[tuple[str, int, int]]:
    return [(c.kind, c.start_line, c.end_line) for c in chunks]


SMALL = '''\
"""Module doc."""
import os

TIMEOUT = 30


# Reads the config file.
def load(path):
    return open(path).read()


class Store:
    """Keeps things."""

    def get(self, key):
        return self.data[key]


if __name__ == "__main__":
    load(os.environ["CFG"])
'''


def test_small_symbols_become_whole_chunks_and_gaps_become_module_chunks() -> None:
    chunks = chunk("python", SMALL)
    assert summary(chunks) == [
        ("module", 1, 4),  # docstring, import, constant
        ("function", 7, 9),  # includes the comment directly above
        ("class", 12, 16),  # small class: one chunk with its method
        ("module", 19, 20),
    ]
    for c in chunks:
        assert c.content == lines_of(SMALL, c)  # content is exactly the source range


def test_headers_carry_file_language_and_symbol_context() -> None:
    chunks = chunk("python", SMALL)
    assert chunks[0].header == "File: pkg/mod.py\nLanguage: python"
    assert chunks[1].header == "File: pkg/mod.py\nLanguage: python\nSymbol: load (function)"
    assert chunks[1].symbol_id is not None
    assert chunks[1].embedding_input == chunks[1].header + "\n\n" + chunks[1].content


def big_class(methods: int = 12, body_lines: int = 6) -> str:
    out = ["class Service(Base):", '    """Does work."""', "", "    retries = 3", ""]
    for m in range(methods):
        out.append(f"    def method_{m}(self, value_{m}):")
        out += [f"        result_{i} = compute_{m}(value_{m}, {i})" for i in range(body_lines)]
        out.append(f"        return result_{body_lines - 1}")
        out.append("")
    return "\n".join(out) + "\n"


def test_large_class_gets_a_folded_summary_plus_method_chunks() -> None:
    source = big_class()
    chunks = chunk("python", source, max_tokens=256)
    kinds = [c.kind for c in chunks]
    assert kinds[0] == "class_summary"
    assert kinds.count("function") == 12  # every method is its own chunk
    s = chunks[0]
    assert "retries = 3" in s.content  # class-level code is kept
    assert "def method_0(self, value_0) ..." in s.content  # bodies folded to signatures
    assert "compute_0" not in s.content
    method = next(c for c in chunks if c.kind == "function")
    assert "In: class Service(Base)" in method.header  # enclosing class context


def test_large_function_is_split_into_balanced_overlapping_windows() -> None:
    body = "\n".join(f"    value_{i} = transform(value_{i - 1}, {i})" for i in range(1, 120))
    source = f"def pipeline(value_0):\n{body}\n    return value_119\n"
    chunks = chunk("python", source, max_tokens=300, overlap_lines=2)
    assert len(chunks) >= 2
    assert all(c.kind == "function" for c in chunks)
    assert [c.extra["part"] for c in chunks] == list(range(1, len(chunks) + 1))
    assert all(c.token_count <= 300 for c in chunks)
    for prev, nxt in itertools.pairwise(chunks):
        assert nxt.start_line == prev.end_line - 1  # 2 lines of overlap
    assert chunks[0].start_line == 1 and chunks[-1].end_line == 121  # full coverage
    sizes = [c.token_count for c in chunks]
    assert min(sizes) > max(sizes) / 3  # balanced, no tiny tail


@pytest.mark.parametrize("max_tokens", [64, 128, 512])
def test_no_chunk_exceeds_the_budget(max_tokens: int) -> None:
    source = big_class(methods=20, body_lines=15)
    for c in chunk("python", source, max_tokens=max_tokens):
        assert c.token_count <= max_tokens, (c.kind, c.start_line, c.token_count)


def test_giant_single_line_is_split_by_characters() -> None:
    source = "DATA = [" + ", ".join(str(i) for i in range(5000)) + "]\n"
    chunks = chunk("python", source, max_tokens=128)
    assert len(chunks) > 1
    assert all(c.start_line == c.end_line == 1 for c in chunks)
    assert all(c.token_count <= 128 for c in chunks)
    assert "".join(c.content for c in chunks) == source.rstrip("\n")


def test_cpp_preprocessor_lines_are_not_treated_as_leading_comments() -> None:
    source = (
        "#include <vector>\n"
        "#define LIMIT 10\n"
        "// Adds two numbers.\n"
        "int add(int a, int b) {\n"
        "    return a + b;\n"
        "}\n"
    )
    chunks = chunk("cpp", source, path="math.cpp")
    assert summary(chunks) == [("module", 1, 2), ("function", 3, 6)]


def test_namespaces_are_containers_and_declarations_are_not_chunk_roots() -> None:
    source = (
        "namespace geo {\n"
        "int area(int w, int h);\n"
        "int area(int w, int h) {\n"
        "    return w * h;\n"
        "}\n"
        "}\n"
    )
    chunks = chunk("cpp", source, path="geo.cpp")
    assert ("function", 3, 5) in summary(chunks)
    assert all(c.kind != "class" for c in chunks)
    assert any(c.kind == "module" and "area(int w, int h);" in c.content for c in chunks)


MARKDOWN = """\
# Project

Intro text.

## Install

```bash
# not a heading inside a code fence
pip install project
```

## Usage

### CLI

Run `project --help`.

## Empty
"""


def test_markdown_is_split_by_heading_with_heading_path() -> None:
    chunks = chunk("markdown", MARKDOWN, path="README.md")
    assert [c.kind for c in chunks] == ["section", "section", "section"]
    sections = [c.header.split("Section: ")[1] for c in chunks]
    assert sections == ["Project", "Project > Install", "Project > Usage > CLI"]
    assert "pip install project" in chunks[1].content  # fence kept, not split
    # "## Usage" and "## Empty" have no body of their own: no chunk.


def test_other_files_get_text_windows() -> None:
    source = "\n".join(f"key_{i}: value_{i}" for i in range(400)) + "\n"
    chunks = chunk("yaml", source, path="conf.yaml", max_tokens=128)
    assert {c.kind for c in chunks} == {"text"}
    assert chunks[0].start_line == 1 and chunks[-1].end_line == 400
    assert all(c.token_count <= 128 for c in chunks)


def test_file_without_symbols_in_a_code_language_falls_back_to_text() -> None:
    chunks = chunk("python", "x = 1\ny = 2\n")
    assert summary(chunks) == [("text", 1, 2)]  # parser found no definitions
    assert summary(chunk(None, "x = 1\n", path="LICENSE")) == [("text", 1, 1)]


def test_empty_and_blank_files_produce_no_chunks() -> None:
    assert chunk("python", "") == []
    assert chunk(None, "\n\n   \n", path="blank.txt") == []


def test_chunk_cap_truncates() -> None:
    source = "".join(f"def f{i}():\n    return {i}\n\n" for i in range(50))
    syms = symbols_for("python", source)
    result = chunk_file("m.py", "python", source, syms, ChunkLimits(max_chunks=10))
    assert result.truncated is True
    assert len(result.chunks) == 10


def test_content_hash_is_deterministic_and_covers_the_header() -> None:
    a = chunk("python", SMALL)[1]
    b = chunk("python", SMALL)[1]
    other_path = chunk("python", SMALL, path="other.py")[1]
    assert a.content_hash == b.content_hash and len(a.content_hash) == 32
    assert a.content == other_path.content
    assert a.content_hash != other_path.content_hash  # different header -> different input


def test_token_estimator_basics() -> None:
    assert estimate_tokens("") == 0
    assert estimate_tokens("x") == 1
    assert estimate_tokens("getUserById") == 2  # ceil(11 / 6)
    assert estimate_tokens("a + b") == 3
    assert estimate_tokens("日本語") >= 3  # non-ASCII is never free
    assert estimate_tokens("\n    return") == 2  # indentation run + word
