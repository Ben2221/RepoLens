"""Run RepoLens's indexing core on a local folder -- no Postgres, Redis or GitHub.

Same code the worker runs (filter -> parse -> chunk -> embed), with results
kept in memory instead of the database, followed by a vector search.

    uv run python scripts/demo_local.py <folder> "<question>" [--show-file <relative path>]

Uses the fake (offline) embedding provider unless REPOLENS_EMBEDDING_PROVIDER
is set: the fake is *lexical* (shared words), not semantic, so phrase queries
with identifiers that appear in the code. A real provider (Phase 4 settings)
makes natural-language questions work.
"""

from __future__ import annotations

import argparse
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import Settings
from app.modules.chunking.chunker import ChunkDraft, ChunkLimits, SymbolInfo, chunk_file
from app.modules.embeddings.providers import create_provider
from app.modules.embeddings.stage import request_groups
from app.modules.ingestion.filters import FileFilter
from app.modules.ingestion.languages import detect_language
from app.modules.parsing.registry import get_registry


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("folder")
    ap.add_argument("query")
    ap.add_argument("--top", type=int, default=5)
    ap.add_argument("--show-file", help="print symbols and chunks of one file (relative path)")
    ap.add_argument("--max-files", type=int, default=None, help="cap files read (default: all)")
    args = ap.parse_args()

    root = Path(args.folder).resolve()
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    ff, registry = FileFilter(), get_registry()
    limits = ChunkLimits(settings.chunk_max_tokens, settings.chunk_overlap_lines)

    t0 = time.monotonic()
    langs: Counter[str] = Counter()
    skipped: Counter[str] = Counter()
    statuses: Counter[str] = Counter()
    n_symbols = 0
    chunks: list[tuple[str, ChunkDraft]] = []
    details: dict[str, tuple[list[SymbolInfo], list[ChunkDraft]]] = {}

    files = sorted(p for p in root.rglob("*") if p.is_file())
    for path in files[: args.max_files]:
        rel = path.relative_to(root).as_posix()
        if ff.is_excluded_dir(rel) or rel.startswith(".git/"):
            continue
        data = path.read_bytes()
        cls = ff.classify(rel, data)
        if cls.skip_reason is not None or cls.text is None:
            skipped[cls.skip_reason.value if cls.skip_reason else "unreadable"] += 1
            continue
        language = detect_language(rel, data[:128])
        langs[language or "unknown"] += 1

        symbols: list[SymbolInfo] = []
        adapter = registry.for_file(language, rel)
        if adapter is not None:
            result = adapter.parse(cls.text.encode())
            statuses[result.status.value] += 1
            symbols = [
                SymbolInfo(i, s.parent, s.kind.value, s.name, s.qualified_name,
                           s.start_line, s.end_line, s.signature,
                           bool(s.metadata.get("declaration")))
                for i, s in enumerate(result.symbols)
            ]  # fmt: skip
            n_symbols += len(symbols)
        file_chunks = chunk_file(rel, language, cls.text, symbols, limits).chunks
        chunks += [(rel, c) for c in file_chunks]
        details[rel] = (symbols, file_chunks)
    t_index = time.monotonic() - t0

    # Embed with dedupe by content hash, exactly like the worker.
    provider = create_provider(settings)
    unique = {c.content_hash: (c.content_hash, c.embedding_input, c.token_count) for _, c in chunks}
    vectors: dict[bytes, list[float]] = {}
    t1 = time.monotonic()
    for group in request_groups(list(unique.values()), max_inputs=64, max_tokens=50_000):
        out = provider.embed([g[1] for g in group], "document")
        vectors.update(zip((g[0] for g in group), out, strict=True))
    t_embed = time.monotonic() - t1

    print(f"\n== Indexed {root.name}  ({t_index:.1f}s parse+chunk, {t_embed:.1f}s embed)")
    print(f"files by language : {dict(langs.most_common(8))}")
    print(f"skipped           : {dict(skipped)}")
    print(f"parse status      : {dict(statuses)}   symbols: {n_symbols}")
    kinds = Counter(c.kind for _, c in chunks)
    print(f"chunks            : {len(chunks)} {dict(kinds)}")
    print(f"embeddings        : {len(unique)} unique texts ({len(chunks) - len(unique)} deduped), "
          f"model {provider.spec.label}")  # fmt: skip

    if args.show_file:
        syms, fchunks = details.get(args.show_file, ([], []))
        print(f"\n== {args.show_file}: {len(syms)} symbols, {len(fchunks)} chunks")
        for s in syms:
            depth = 0
            p = s.parent_id
            while p is not None:
                depth, p = depth + 1, syms[p].parent_id
            lines = f"lines {s.start_line}-{s.end_line}"
            print(f"  {'  ' * depth}{s.kind:<11} {s.qualified_name}  ({lines})")
        for c in fchunks:
            part = f" part {c.extra['part']}/{c.extra['parts']}" if "part" in c.extra else ""
            span = f"lines {c.start_line}-{c.end_line}"
            print(f"  chunk {c.kind:<13} {span}  ~{c.token_count} tokens{part}")

    query_vec = provider.embed([args.query], "query")[0]
    scored = sorted(
        ((sum(a * b for a, b in zip(query_vec, vectors[c.content_hash], strict=True)), rel, c)
         for rel, c in chunks),
        key=lambda t: t[0], reverse=True,
    )[: args.top]  # fmt: skip
    print(f'\n== Top {args.top} chunks for: "{args.query}"')
    for score, rel, c in scored:
        symbol = next((ln[8:] for ln in c.header.splitlines() if ln.startswith("Symbol: ")), "")
        print(f"\n[{score:.3f}] {rel}:{c.start_line}-{c.end_line}  {c.kind}  {symbol}")
        preview = c.content.strip().splitlines()[:6]
        print("    " + "\n    ".join(line[:110] for line in preview))
    provider.close()


if __name__ == "__main__":
    main()
