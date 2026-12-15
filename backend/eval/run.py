"""Retrieval benchmark: index a local checkout with the production pipeline,
run every dataset query through each search mode, report ranking metrics.

    cd backend
    uv run alembic upgrade head          # needs REPOLENS_DATABASE_URL
    uv run python -m eval.run --source ../fastapi-src \\
        --dataset eval/datasets/fastapi-0.140.0.json --out-dir eval-results

Outputs ``<out-dir>/<dataset>.md`` (tables) and ``<dataset>.json`` (per query
ranks, for failure analysis). The embedding provider comes from settings
(``fake`` by default; set REPOLENS_EMBEDDING_PROVIDER + key for a real model).

Mode ``hybrid+rerank`` adds the cross-encoder (needs the ``local`` extra). A second
table shows how often the packed context of an *answer* contains the targets, with and
without neighbours from the code graph: what is not in there, no model can use.

Relevance rule: a returned chunk is relevant to a target when it is in the
target's file and either was built for the target symbol (``symbol_id``) or
its lines overlap the symbol's lines. Class summaries only count through
``symbol_id``: they span the whole class but fold method bodies away.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from sqlalchemy import or_, select
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings, get_settings
from app.core.logging import configure_logging
from app.infra.db import create_api_engine, create_session_factory, create_sync_engine
from app.modules.auth.models import User
from app.modules.chunking.models import CodeChunk
from app.modules.chunking.tokens import estimate_tokens
from app.modules.embeddings.providers import EmbeddingProvider, create_provider
from app.modules.ingestion.github import GitHubClient
from app.modules.ingestion.pipeline import IngestionDeps, run_ingestion_job
from app.modules.jobs.models import IngestionJob, JobKind
from app.modules.parsing.models import CodeSymbol
from app.modules.parsing.service import escape_like
from app.modules.rag.retrieve import retrieve_context
from app.modules.repositories.models import File, Repository, RepositoryVersion, VersionFile
from app.modules.retrieval.rerank import LocalReranker, Reranker
from app.modules.retrieval.searcher import HybridSearcher, SearchMode
from eval.dataset import Dataset, load_dataset
from eval.metrics import (
    first_relevant_rank,
    hit_at_k,
    mean,
    mrr_at_k,
    percentile,
    precision_at_k,
    recall_at_k,
)
from eval.source import LocalSource

EVAL_EMAIL = "eval@repolens.invalid"
EVAL_REPO_ID = 990_000_001


RERANK_SUFFIX = "+rerank"
GRAPH_VARIANTS = ("off", "spare", "early")  # values of Settings.answer_graph


class DatasetError(Exception):
    """The dataset does not match the indexed repository (e.g. missing symbol)."""


@dataclass(frozen=True, slots=True)
class ResolvedTarget:
    path: str
    symbol_ids: frozenset[int]
    ranges: tuple[tuple[int, int], ...]  # (start_line, end_line); empty = whole file


@dataclass
class QueryRun:
    matches: list[frozenset[int]]
    latency_ms: float
    top: list[str]  # "path:start-end" of the first results


@dataclass
class ContextRun:
    """The sources an answer would get."""

    covered: frozenset[int]  # targets
    tokens: int
    sources: int


@dataclass
class Report:
    dataset: Dataset
    k: int
    embedding_model: str
    corpus: dict[str, Any]
    runs: dict[str, dict[str, QueryRun]] = field(default_factory=dict)  # mode -> qid -> run
    # graph variant -> qid -> run
    contexts: dict[str, dict[str, ContextRun]] = field(default_factory=dict)


# --- Indexing -------------------------------------------------------------------------


def ingest(
    settings: Settings,
    sf: sessionmaker[Session],
    source: LocalSource,
    *,
    email: str = EVAL_EMAIL,
) -> uuid.UUID:
    """Index ``source`` through the real pipeline; return the active version id."""
    with sf() as s:
        user = s.scalar(select(User).where(User.email == email))
        if user is None:
            user = User(email=email, password_hash="!")  # noqa: S106 - "!" matches no password
            s.add(user)
            s.flush()
        repo = s.scalar(
            select(Repository).where(
                Repository.owner_id == user.id, Repository.external_id == source.repo_id
            )
        )
        if repo is None:
            repo = Repository(
                owner_id=user.id,
                external_id=source.repo_id,
                full_name=source.full_name,
                default_branch="main",
            )
            s.add(repo)
            s.flush()
        job = IngestionJob(repository_id=repo.id, kind=JobKind.SYNC)
        s.add(job)
        s.commit()
        repo_id, job_id = repo.id, job.id

    # LocalSource implements the subset of GitHubClient the pipeline calls.
    github_factory = cast(Callable[[], GitHubClient], lambda: source)
    deps = IngestionDeps(settings=settings, session_factory=sf, github_factory=github_factory)
    outcome = run_ingestion_job(job_id, deps)
    if outcome.status != "succeeded":
        raise RuntimeError(f"Indexing failed: {outcome}")
    with sf() as s:
        repo_row = s.get(Repository, repo_id)
        if repo_row is None or repo_row.active_version_id is None:
            raise RuntimeError("Indexing finished without an active version")
        return repo_row.active_version_id


def resolve_targets(
    sf: sessionmaker[Session], version_id: uuid.UUID, dataset: Dataset
) -> dict[str, list[ResolvedTarget]]:
    resolved: dict[str, list[ResolvedTarget]] = {}
    problems: list[str] = []
    with sf() as s:
        for q in dataset.queries:
            targets: list[ResolvedTarget] = []
            for t in q.targets:
                file_id = s.scalar(
                    select(File.id)
                    .join(VersionFile, VersionFile.file_id == File.id)
                    .where(VersionFile.version_id == version_id, File.path == t.path)
                )
                if file_id is None:
                    problems.append(f"{q.id}: file {t.path} is not indexed")
                    continue
                if t.symbol is None:
                    targets.append(ResolvedTarget(t.path, frozenset(), ()))
                    continue
                symbols = s.execute(
                    select(CodeSymbol.id, CodeSymbol.start_line, CodeSymbol.end_line).where(
                        CodeSymbol.file_id == file_id,
                        or_(
                            CodeSymbol.qualified_name == t.symbol,
                            CodeSymbol.qualified_name.like(
                                "%." + escape_like(t.symbol), escape="\\"
                            ),
                        ),
                    )
                ).all()
                if not symbols:
                    problems.append(f"{q.id}: symbol {t.symbol} not found in {t.path}")
                    continue
                targets.append(
                    ResolvedTarget(
                        t.path,
                        frozenset(sym.id for sym in symbols),
                        tuple((sym.start_line, sym.end_line) for sym in symbols),
                    )
                )
            resolved[q.id] = targets
    if problems:
        raise DatasetError("Dataset does not match the repository:\n  " + "\n  ".join(problems))
    return resolved


def corpus_stats(sf: sessionmaker[Session], version_id: uuid.UUID) -> dict[str, Any]:
    with sf() as s:
        version = s.get(RepositoryVersion, version_id)
        if version is None:
            return {}
        stats = version.stats or {}
        return {
            "commit": version.commit_sha,
            "files_indexed": version.indexed_file_count,
            "symbols": stats.get("parsing", {}).get("symbols"),
            "chunks": stats.get("chunking", {}).get("chunks"),
            "embedded": stats.get("embedding", {}).get("embedded"),
            "embedding_missing": stats.get("embedding", {}).get("missing"),
        }


# --- Searching ----------------------------------------------------------------------------


def relevant_to(path: str, chunk: CodeChunk, targets: list[ResolvedTarget]) -> frozenset[int]:
    hit: set[int] = set()
    for index, t in enumerate(targets):
        if path != t.path:
            continue
        overlaps = any(
            chunk.start_line <= end and start <= chunk.end_line for start, end in t.ranges
        )
        if (
            not t.symbol_ids
            or chunk.symbol_id in t.symbol_ids
            or (chunk.kind != "class_summary" and overlaps)
        ):
            hit.add(index)
    return frozenset(hit)


async def run_searches(
    settings: Settings,
    embedder: EmbeddingProvider,
    version_id: uuid.UUID,
    dataset: Dataset,
    targets: dict[str, list[ResolvedTarget]],
    modes: list[str],
    k: int,
    reranker: Reranker | None,
) -> dict[str, dict[str, QueryRun]]:
    engine = create_api_engine(settings)
    factory = create_session_factory(engine)
    runs: dict[str, dict[str, QueryRun]] = {}
    try:
        for name in modes:
            mode = SearchMode(name.removesuffix(RERANK_SUFFIX))
            second_stage = reranker if name.endswith(RERANK_SUFFIX) else None
            # One untimed warm-up per mode: connection setup, plan caches.
            async with factory() as session:
                await HybridSearcher(session, embedder, settings, second_stage).search(
                    version_id, dataset.queries[0].query, mode=mode, limit=k
                )
            runs[name] = {}
            for q in dataset.queries:
                async with factory() as session:
                    started = time.perf_counter()
                    outcome = await HybridSearcher(
                        session, embedder, settings, second_stage
                    ).search(version_id, q.query, mode=mode, limit=k)
                    latency = (time.perf_counter() - started) * 1000
                runs[name][q.id] = QueryRun(
                    matches=[relevant_to(i.path, i.chunk, targets[q.id]) for i in outcome.items],
                    latency_ms=latency,
                    top=[
                        f"{i.path}:{i.chunk.start_line}-{i.chunk.end_line}" for i in outcome.items
                    ],
                )
    finally:
        await engine.dispose()
    return runs


async def run_contexts(
    settings: Settings,
    embedder: EmbeddingProvider,
    version_id: uuid.UUID,
    dataset: Dataset,
    targets: dict[str, list[ResolvedTarget]],
) -> dict[str, dict[str, ContextRun]]:
    engine = create_api_engine(settings)
    factory = create_session_factory(engine)
    runs: dict[str, dict[str, ContextRun]] = {}
    try:
        for variant in GRAPH_VARIANTS:
            chosen = settings.model_copy(update={"answer_graph": variant})
            runs[variant] = {}
            for q in dataset.queries:
                async with factory() as session:
                    context = await retrieve_context(
                        session, embedder, chosen, version_id=version_id, query=q.query
                    )
                    ids = [s.chunk_id for s in context.sources]
                    chunks = await session.scalars(select(CodeChunk).where(CodeChunk.id.in_(ids)))
                    by_id = {c.id: c for c in chunks}
                covered: set[int] = set()
                for s in context.sources:
                    covered |= relevant_to(s.path, by_id[s.chunk_id], targets[q.id])
                tokens = sum(
                    estimate_tokens(s.header) + estimate_tokens(s.content) for s in context.sources
                )
                runs[variant][q.id] = ContextRun(frozenset(covered), tokens, len(ids))
    finally:
        await engine.dispose()
    return runs


# --- Reporting ----------------------------------------------------------------------------


def summarize(report: Report, mode: str, category: str | None = None) -> dict[str, float]:
    k = report.k
    queries = [q for q in report.dataset.queries if category is None or q.category == category]
    runs = [report.runs[mode][q.id] for q in queries]
    n_targets = {q.id: len(q.targets) for q in queries}
    return {
        "queries": len(queries),
        "hit@1": mean([hit_at_k(r.matches, 1) for r in runs]),
        "hit@5": mean([hit_at_k(r.matches, 5) for r in runs]),
        f"hit@{k}": mean([hit_at_k(r.matches, k) for r in runs]),
        f"recall@{k}": mean(
            [recall_at_k(r.matches, k, n_targets[q.id]) for q, r in zip(queries, runs, strict=True)]
        ),
        "p@5": mean([precision_at_k(r.matches, 5) for r in runs]),
        f"mrr@{k}": mean([mrr_at_k(r.matches, k) for r in runs]),
        "p50_ms": percentile([r.latency_ms for r in runs], 50),
        "p95_ms": percentile([r.latency_ms for r in runs], 95),
    }


def summarize_context(
    report: Report, variant: str, category: str | None = None
) -> dict[str, float]:
    queries = [q for q in report.dataset.queries if category is None or q.category == category]
    runs = [report.contexts[variant][q.id] for q in queries]
    shares = [len(r.covered) / len(q.targets) for q, r in zip(queries, runs, strict=True)]
    return {
        "coverage": mean(shares),
        "complete": mean([float(s == 1.0) for s in shares]),
        "tokens": mean([float(r.tokens) for r in runs]),
        "sources": mean([float(r.sources) for r in runs]),
    }


def render_contexts(report: Report) -> list[str]:
    if not report.contexts:
        return []
    lines = [
        "",
        "## Answer context",
        "",
        "Share of the targets that the packed sources of an answer contain, by "
        "`REPOLENS_ANSWER_GRAPH`.",
        "",
        "| graph | targets covered | questions with all targets | mean tokens | mean sources |",
        "|---|---|---|---|---|",
    ]
    for variant in report.contexts:
        m = summarize_context(report, variant)
        lines.append(
            f"| {variant} | {m['coverage']:.3f} | {m['complete']:.2f} | "
            f"{m['tokens']:.0f} | {m['sources']:.1f} |"
        )
    return lines


def render_markdown(report: Report) -> str:
    k = report.k
    ds = report.dataset
    modes = list(report.runs)
    lines = [
        f"# Retrieval benchmark: {ds.name}",
        "",
        f"* Repository: {ds.repository.url} @ `{ds.repository.ref}` "
        f"(indexed: {', '.join(ds.repository.include) or 'everything'})",
        f"* Corpus: {report.corpus.get('files_indexed')} files, "
        f"{report.corpus.get('symbols')} symbols, {report.corpus.get('chunks')} chunks "
        f"({report.corpus.get('embedding_missing')} without embedding)",
        f"* Embedding model: `{report.embedding_model}`",
        f"* Queries: {len(ds.queries)} "
        + ", ".join(
            f"{c}: {sum(1 for q in ds.queries if q.category == c)}"
            for c in ("identifier", "natural", "mixed")
        ),
        "* Latency: wall time of one search call (incl. query embedding), measured on the "
        "machine that ran this report; not a load test.",
        "",
        "## Overall",
        "",
        f"| mode | hit@1 | hit@5 | hit@{k} | recall@{k} | P@5 | MRR@{k} | p50 ms | p95 ms |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for mode in modes:
        m = summarize(report, mode)
        lines.append(
            f"| {mode} | {m['hit@1']:.2f} | {m['hit@5']:.2f} | {m[f'hit@{k}']:.2f} | "
            f"{m[f'recall@{k}']:.2f} | {m['p@5']:.2f} | {m[f'mrr@{k}']:.3f} | "
            f"{m['p50_ms']:.1f} | {m['p95_ms']:.1f} |"
        )
    lines += ["", f"## MRR@{k} by query category", ""]
    lines.append("| mode | " + " | ".join(("identifier", "natural", "mixed")) + " |")
    lines.append("|---|---|---|---|")
    for mode in modes:
        cells = [
            f"{summarize(report, mode, c)[f'mrr@{k}']:.3f}"
            for c in ("identifier", "natural", "mixed")
        ]
        lines.append(f"| {mode} | " + " | ".join(cells) + " |")

    lines += render_contexts(report)
    lines += ["", f"## First relevant rank per query (`-` = not in top {k})", ""]
    lines.append("| id | query | " + " | ".join(modes) + " |")
    lines.append("|---|---|" + "---|" * len(modes))
    for q in ds.queries:
        cells = []
        for mode in modes:
            rank = first_relevant_rank(report.runs[mode][q.id].matches)
            cells.append(str(rank) if rank is not None else "-")
        lines.append(f"| {q.id} | {q.query} | " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"


def to_json(report: Report) -> dict[str, Any]:
    return {
        "dataset": report.dataset.name,
        "ref": report.dataset.repository.ref,
        "embedding_model": report.embedding_model,
        "k": report.k,
        "corpus": report.corpus,
        "summary": {mode: summarize(report, mode) for mode in report.runs},
        "contexts": {
            variant: summarize_context(report, variant)
            | {"covered": {qid: sorted(run.covered) for qid, run in per_query.items()}}
            for variant, per_query in report.contexts.items()
        },
        "queries": {
            mode: {
                qid: {
                    "first_relevant_rank": first_relevant_rank(run.matches),
                    "latency_ms": round(run.latency_ms, 2),
                    "top": run.top[:5],
                }
                for qid, run in per_query.items()
            }
            for mode, per_query in report.runs.items()
        },
    }


# --- Entry point ----------------------------------------------------------------------------


def run_benchmark(
    settings: Settings,
    source_dir: Path,
    dataset: Dataset,
    *,
    modes: Sequence[str],
    k: int = 10,
    embedder: EmbeddingProvider | None = None,
    reranker: Reranker | None = None,
) -> Report:
    sync_engine = create_sync_engine(settings, application_name="repolens-eval")
    sf = sessionmaker(sync_engine, expire_on_commit=False)
    embedder = embedder or create_provider(settings)
    if reranker is None and any(m.endswith(RERANK_SUFFIX) for m in modes):
        reranker = LocalReranker(settings.search_reranker_model, settings.local_models_dir)
    try:
        source = LocalSource(
            source_dir,
            dataset.repository.include,
            full_name=f"eval/{dataset.name}",
            repo_id=EVAL_REPO_ID,
        )
        started = time.perf_counter()
        version_id = ingest(settings, sf, source)
        index_s = time.perf_counter() - started
        targets = resolve_targets(sf, version_id, dataset)
        corpus = corpus_stats(sf, version_id) | {"index_seconds": round(index_s, 1)}
        runs = asyncio.run(
            run_searches(settings, embedder, version_id, dataset, targets, list(modes), k, reranker)
        )
        contexts = asyncio.run(run_contexts(settings, embedder, version_id, dataset, targets))
        return Report(dataset, k, embedder.spec.label, corpus, runs, contexts)
    finally:
        sync_engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="RepoLens retrieval benchmark")
    parser.add_argument("--source", type=Path, required=True, help="checked-out repository")
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument("--out-dir", type=Path, default=Path("eval-results"))
    parser.add_argument("--modes", default="hybrid,vector,fulltext,symbol")
    parser.add_argument("--label", default="", help="added to the names of the report files")
    parser.add_argument("-k", type=int, default=10)
    args = parser.parse_args(argv)

    dataset = load_dataset(args.dataset)
    modes = [m.strip() for m in args.modes.split(",") if m.strip()]
    for mode in modes:
        if mode.endswith(RERANK_SUFFIX) and mode != f"{SearchMode.HYBRID.value}{RERANK_SUFFIX}":
            parser.error("only hybrid can be reranked")
        SearchMode(mode.removesuffix(RERANK_SUFFIX))  # ValueError: unknown mode
    settings = get_settings()
    configure_logging("WARNING", settings.log_json)  # stdout is the report
    try:
        report = run_benchmark(settings, args.source, dataset, modes=modes, k=args.k)
    except DatasetError as exc:
        print(exc, file=sys.stderr)
        return 2
    args.out_dir.mkdir(parents=True, exist_ok=True)
    markdown = render_markdown(report)
    name = f"{dataset.name}{'-' + args.label if args.label else ''}"
    (args.out_dir / f"{name}.md").write_text(markdown, encoding="utf-8")
    (args.out_dir / f"{name}.json").write_text(
        json.dumps(to_json(report), indent=2), encoding="utf-8"
    )
    print(markdown)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
