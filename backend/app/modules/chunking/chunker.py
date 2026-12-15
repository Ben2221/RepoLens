"""Structural chunker: turns one file (+ its parsed symbols) into retrieval units.

Pure functions, no database: unit-testable with a string and a symbol list.

Strategy
--------
Code files with symbols (Phase 3):

* A function/method/class that fits the token budget becomes **one chunk**,
  so a retrieved chunk is a complete, citable unit of meaning.
* A class that is too big becomes a **class summary**: the class with each
  member's body folded to its signature (like an IDE's "collapse all"), so
  "what does this class do" questions still see the whole API. Its members are
  then chunked individually.
* A function that is too big is split into **line windows**, cut at blank
  lines where possible, with a small overlap.
* Namespaces are containers only (their members are chunked).
* Code outside any chunked symbol (imports, constants, top-level statements)
  is grouped into **module** chunks.

Markdown is split by headings (**section** chunks, heading path in the
header). Everything else -- unsupported languages, files whose parse failed --
gets token-bounded **text** windows.

Every chunk carries a short *header* (file, language, symbol, enclosing class)
that is embedded together with the code: a method body alone often does not
say which class or file it belongs to, and that context measurably matters for
code retrieval. The header is stored separately so citations quote only code.
"""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from app.modules.chunking.tokens import estimate_tokens

#: Bump when chunking output changes: files are re-chunked (and re-embedded).
CHUNKER_VERSION = 1

FUNCTION_KINDS = frozenset({"function", "method", "constructor"})
TYPE_KINDS = frozenset({"class", "interface", "struct", "enum"})
CONTAINER_KINDS = frozenset({"namespace"})
CHUNK_ROOT_KINDS = FUNCTION_KINDS | TYPE_KINDS | CONTAINER_KINDS

_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_FENCE = re.compile(r"^\s*(```|~~~)")
_HAS_CODE = re.compile(r"\w")
_HASH_COMMENT_LANGUAGES = frozenset({"python", "shell", "ruby", "yaml", "toml"})
_C_STYLE_COMMENT = ("//", "/*", "*")


@dataclass(frozen=True, slots=True)
class SymbolInfo:
    """The subset of a code_symbols row the chunker needs."""

    id: int
    parent_id: int | None
    kind: str
    name: str
    qualified_name: str
    start_line: int
    end_line: int
    signature: str | None
    declaration: bool = False  # prototype without a body (C/C++, abstract, interface)


@dataclass(frozen=True, slots=True)
class ChunkLimits:
    max_tokens: int = 512
    overlap_lines: int = 2
    max_chunks: int = 300


@dataclass(slots=True)
class ChunkDraft:
    kind: str  # function | class | class_summary | module | section | text
    start_line: int
    end_line: int
    content: str
    header: str
    symbol_id: int | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def embedding_input(self) -> str:
        return f"{self.header}\n\n{self.content}"

    @property
    def token_count(self) -> int:
        return estimate_tokens(self.embedding_input)

    @property
    def content_hash(self) -> bytes:
        # Hash of exactly what is embedded: identical inputs share a vector.
        return hashlib.sha256(self.embedding_input.encode("utf-8")).digest()


@dataclass(slots=True)
class ChunkResult:
    chunks: list[ChunkDraft]
    truncated: bool = False


class _TooManyChunks(Exception):  # noqa: N818 - internal control flow
    pass


def chunk_file(
    path: str,
    language: str | None,
    content: str,
    symbols: list[SymbolInfo],
    limits: ChunkLimits | None = None,
) -> ChunkResult:
    chunker = _FileChunker(path, language, content, symbols, limits or ChunkLimits())
    try:
        chunker.run()
    except _TooManyChunks:
        return ChunkResult(chunker.chunks, truncated=True)
    return ChunkResult(chunker.chunks)


class _FileChunker:
    def __init__(
        self,
        path: str,
        language: str | None,
        content: str,
        symbols: list[SymbolInfo],
        limits: ChunkLimits,
    ) -> None:
        self.path = path
        self.language = language
        self.limits = limits
        self.lines = content.split("\n")
        if len(self.lines) > 1 and self.lines[-1] == "":
            self.lines.pop()  # trailing newline is not an extra line
        # prefix[i] = estimated tokens of lines 1..i (1-based), so any line
        # range costs O(1) to measure: prefix[b] - prefix[a-1].
        self.prefix = [0]
        for line in self.lines:
            self.prefix.append(self.prefix[-1] + estimate_tokens(line) + 1)
        self.symbols = {s.id: s for s in symbols}
        self.children: dict[int | None, list[SymbolInfo]] = defaultdict(list)
        for s in sorted(symbols, key=lambda s: (s.start_line, -s.end_line)):
            if s.kind in CHUNK_ROOT_KINDS and not s.declaration:
                parent = s.parent_id if s.parent_id in self.symbols else None
                self.children[parent].append(s)
        # In C/C++ a leading "#" is a preprocessor directive, not a comment.
        self.comment = ("#",) if language in _HASH_COMMENT_LANGUAGES else _C_STYLE_COMMENT
        self.chunks: list[ChunkDraft] = []
        self._seen: set[tuple[str, int, int, str]] = set()

    # --- driver -------------------------------------------------------------------

    def run(self) -> None:
        if not self.lines or not any(_HAS_CODE.search(line) for line in self.lines):
            return
        if self.children:
            self._container(1, len(self.lines), self._roots(None), module_gaps=True)
        elif self.language == "markdown":
            self._markdown()
        else:
            self._windows(1, len(self.lines), "text", self._header())

    def _roots(self, parent_id: int | None) -> list[SymbolInfo]:
        """Chunkable descendants: direct children, skipping non-root kinds."""
        return self.children.get(parent_id, [])

    # --- code -------------------------------------------------------------------------

    def _container(
        self, start: int, end: int, roots: list[SymbolInfo], *, module_gaps: bool
    ) -> None:
        covered_until = start - 1
        gap_start = start
        for sym in roots:
            s, e = self._clamp(sym.start_line, sym.end_line)
            if s <= covered_until:  # overlapping/duplicate symbol: already covered
                continue
            # Comments directly above a definition belong to it, not to the gap.
            while s - 1 >= gap_start and self.lines[s - 2].lstrip().startswith(self.comment):
                s -= 1
            if module_gaps:
                self._gap(gap_start, s - 1)
            self._symbol(sym, s, e)
            covered_until = e
            gap_start = e + 1
        if module_gaps:
            self._gap(gap_start, end)

    def _symbol(self, sym: SymbolInfo, start: int, end: int) -> None:
        if sym.kind in CONTAINER_KINDS:
            self._container(start, end, self._roots(sym.id), module_gaps=True)
            return
        header = self._header(sym)
        kind = "function" if sym.kind in FUNCTION_KINDS else "class"
        if self._tokens(start, end) + estimate_tokens(header) <= self.limits.max_tokens:
            self._emit(kind, start, end, self._text(start, end), header, sym.id)
        elif sym.kind in TYPE_KINDS:
            members = self._roots(sym.id)
            self._class_summary(sym, start, end, members, header)
            self._container(start, end, members, module_gaps=False)
        else:
            self._windows(start, end, "function", header, sym.id)

    def _class_summary(
        self, sym: SymbolInfo, start: int, end: int, members: list[SymbolInfo], header: str
    ) -> None:
        """The class with member bodies folded to `signature ...`."""
        out: list[str] = []
        line = start
        for member in members:
            s, e = self._clamp(member.start_line, member.end_line)
            if s < line:
                continue
            out.extend(self.lines[line - 1 : s - 1])
            indent = re.match(r"\s*", self.lines[s - 1])
            sig = member.signature or self.lines[s - 1].strip()
            out.append(f"{indent.group(0) if indent else ''}{sig} ...")
            line = e + 1
        out.extend(self.lines[line - 1 : end])
        summary = "\n".join(out)
        budget = self.limits.max_tokens - estimate_tokens(header)
        if estimate_tokens(summary) <= budget:
            self._emit("class_summary", start, end, summary, header, sym.id)
            return
        # A class with hundreds of members: window the folded view itself.
        pieces = _split_lines_by_budget(out, budget)
        for i, piece in enumerate(pieces):
            self._emit(
                "class_summary",
                start,
                end,
                "\n".join(piece),
                header,
                sym.id,
                {"part": i + 1, "parts": len(pieces)},
            )

    def _gap(self, start: int, end: int) -> None:
        """Module-level code between chunked symbols."""
        while start <= end and not _HAS_CODE.search(self.lines[start - 1]):
            start += 1
        while end >= start and not _HAS_CODE.search(self.lines[end - 1]):
            end -= 1
        if start <= end:
            self._windows(start, end, "module", self._header())

    # --- markdown ------------------------------------------------------------------

    def _markdown(self) -> None:
        sections: list[tuple[int, int, list[str]]] = []  # (start, end, heading path)
        path: list[tuple[int, str]] = []  # (level, title)
        current_start, current_path = 1, list[str]()
        in_fence = False
        for i, line in enumerate(self.lines, start=1):
            if _FENCE.match(line):
                in_fence = not in_fence
                continue
            match = None if in_fence else _HEADING.match(line)
            if match is None:
                continue
            if i > current_start:
                sections.append((current_start, i - 1, current_path))
            level = len(match.group(1))
            path = [p for p in path if p[0] < level] + [(level, match.group(2))]
            current_start, current_path = i, [title for _, title in path]
        sections.append((current_start, len(self.lines), current_path))

        for start, end, heading_path in sections:
            body = [ln for ln in self.lines[start - 1 : end] if not _HEADING.match(ln)]
            if not any(_HAS_CODE.search(ln) for ln in body):
                continue  # heading only: its title lives on in children's headers
            header = self._header(section=" > ".join(heading_path) or None)
            self._windows(start, end, "section", header)

    # --- primitives ---------------------------------------------------------------

    def _windows(
        self, start: int, end: int, kind: str, header: str, symbol_id: int | None = None
    ) -> None:
        budget = max(self.limits.max_tokens - estimate_tokens(header), 32)
        if self._tokens(start, end) <= budget:
            self._emit(kind, start, end, self._text(start, end), header, symbol_id)
            return
        # Balanced windows: 520 tokens -> 2 x ~260 instead of 512 + 8.
        total = self._tokens(start, end)
        parts = -(-total // budget)  # ceil division
        target = min(budget, int(-(-total // parts) * 1.15))
        ranges = self._window_ranges(start, end, target)
        if len(ranges) > 1:
            (ps, _, _), (ls, le, _) = ranges[-2], ranges[-1]
            small_tail = self._tokens(ls, le) < budget // 4
            if small_tail and ls != le and self._tokens(ps, le) <= budget:
                ranges[-2:] = [(ps, le, self._text(ps, le))]
        for i, (s, e, text) in enumerate(ranges):
            self._emit(kind, s, e, text, header, symbol_id, {"part": i + 1, "parts": len(ranges)})

    def _window_ranges(self, start: int, end: int, budget: int) -> list[tuple[int, int, str]]:
        out: list[tuple[int, int, str]] = []
        s = start
        while s <= end:
            if self._tokens(s, s) > budget:  # a single giant line: split by characters
                out.extend((s, s, piece) for piece in _split_text(self.lines[s - 1], budget))
                s += 1
                continue
            e = s
            while e + 1 <= end and self._tokens(s, e + 1) <= budget:
                e += 1
            if e < end:
                # Prefer to cut after a blank line in the last 40% of the window.
                floor = s + int((e - s) * 0.6)
                for cut in range(e, floor, -1):
                    if not self.lines[cut - 1].strip():
                        e = cut
                        break
            out.append((s, e, self._text(s, e)))
            if e >= end:
                break
            # Overlap: restart a few lines back, but always make progress.
            s = max(e + 1 - self.limits.overlap_lines, s + 1)
        return out

    def _emit(
        self,
        kind: str,
        start: int,
        end: int,
        content: str,
        header: str,
        symbol_id: int | None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        key = (kind, start, end, content)
        if key in self._seen or not content.strip():
            return
        if len(self.chunks) >= self.limits.max_chunks:
            raise _TooManyChunks
        self._seen.add(key)
        self.chunks.append(
            ChunkDraft(kind, start, end, content, header, symbol_id, dict(extra or {}))
        )

    def _header(self, sym: SymbolInfo | None = None, section: str | None = None) -> str:
        parts = [f"File: {self.path}"]
        if self.language:
            parts.append(f"Language: {self.language}")
        if sym is not None:
            parts.append(f"Symbol: {sym.qualified_name} ({sym.kind})")
            parent = self.symbols.get(sym.parent_id) if sym.parent_id is not None else None
            if parent is not None and parent.kind in TYPE_KINDS and parent.signature:
                parts.append(f"In: {parent.signature}")
        if section:
            parts.append(f"Section: {section}")
        return "\n".join(parts)

    def _clamp(self, start: int, end: int) -> tuple[int, int]:
        n = len(self.lines)
        start = min(max(start, 1), n)
        return start, min(max(end, start), n)

    def _tokens(self, start: int, end: int) -> int:
        return self.prefix[end] - self.prefix[start - 1]

    def _text(self, start: int, end: int) -> str:
        return "\n".join(self.lines[start - 1 : end])


def _split_lines_by_budget(lines: list[str], budget: int) -> list[list[str]]:
    pieces: list[list[str]] = [[]]
    used = 0
    for line in lines:
        cost = estimate_tokens(line) + 1
        if pieces[-1] and used + cost > budget:
            pieces.append([])
            used = 0
        pieces[-1].append(line)
        used += cost
    return pieces


def _split_text(text: str, budget: int) -> list[str]:
    """Split one over-long line into pieces that each fit the budget.

    Binary search for the longest prefix within budget: O(log n) estimates
    per piece instead of growing the prefix one character at a time."""
    pieces: list[str] = []
    rest = text
    while rest:
        lo, hi = 1, len(rest)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if estimate_tokens(rest[:mid]) <= budget:
                lo = mid
            else:
                hi = mid - 1
        pieces.append(rest[:lo])
        rest = rest[lo:]
    return pieces
