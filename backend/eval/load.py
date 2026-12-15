"""Speed under load and at scale, against a real database and a real API process.

    cd backend
    uv run alembic upgrade head          # a throw-away database (see --help)
    uv run python -m eval.load --source ../fastapi-src \\
        --dataset eval/datasets/fastapi-0.140.0.json --tenants 0,50 --out-dir load-results

Three measurements:

1. **Indexing:** the first index of the repository, then a sync after a one-file change.
2. **Search by itself:** latency of each retriever, one query at a time, and how many of
   the true nearest vectors the approximate index returns. First alone in the database,
   then next to N copies of the repository that belong to another user.
3. **API under load:** C clients, each sending its next request as soon as the last one
   is answered (closed loop), for a fixed time.

Copies are the hard case on purpose: each copy of a matching chunk matches just as well,
so an index that only filters by tenant *afterwards* reads mostly other people's rows.

Client, API and database share one machine here. The numbers are good for comparing one
change or one size with another on the same machine, not for capacity planning.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import itertools
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import Engine, Table, text
from sqlalchemy import select as sa_select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings, get_settings
from app.core.logging import configure_logging
from app.core.security import hash_password
from app.infra.db import create_api_engine, create_session_factory, create_sync_engine
from app.modules.auth.models import User
from app.modules.chunking.models import CodeChunk
from app.modules.embeddings.models import ChunkEmbedding, EmbeddingModel
from app.modules.embeddings.providers import EmbeddingProvider, create_provider
from app.modules.embeddings.registry import hnsw_index_name
from app.modules.graph.models import ResolvedEdge
from app.modules.parsing.models import CodeSymbol
from app.modules.repositories.models import File, RepositoryVersion
from app.modules.retrieval.retrievers import (
    FULLTEXT_SQL,
    ModelRef,
    SearchFilters,
    vector_search,
)
from app.modules.retrieval.searcher import HybridSearcher, SearchMode
from eval.dataset import Dataset, load_dataset
from eval.metrics import mean, percentile
from eval.run import ingest
from eval.source import LocalSource

# example.com: the login endpoint rejects reserved domains such as .invalid.
EMAIL = "load@example.com"
OTHER_EMAIL = "load-others@example.com"
PASSWORD = "correct horse battery"  # noqa: S105 - throw-away database
REPO_ID = 990_000_002
MODES = (SearchMode.FULLTEXT, SearchMode.SYMBOL, SearchMode.VECTOR, SearchMode.HYBRID)
VECTOR_K = 10


@dataclass
class Latency:
    count: int
    p50: float
    p95: float
    p99: float

    @classmethod
    def of(cls, values: list[float]) -> Latency:
        return cls(len(values), *(round(percentile(values, p), 1) for p in (50, 95, 99)))


@dataclass
class Scale:
    """One database size."""

    copies: int
    chunks: int
    search: dict[str, Latency] = field(default_factory=dict)
    vector_recall: float = 0.0
    hnsw_used: bool = False
    slowest_plan: str = ""  # EXPLAIN ANALYZE of the slowest full-text query
    # scenario -> concurrency -> result
    api: dict[str, dict[int, LoadResult]] = field(default_factory=dict)


@dataclass
class LoadResult:
    requests_per_s: float
    latency: Latency
    errors: dict[str, int]


# --- 1. Indexing ---------------------------------------------------------------------------


def measure_indexing(
    settings: Settings, sf: sessionmaker[Session], source: Path, include: list[str]
) -> tuple[uuid.UUID, dict[str, float]]:
    def index(root: Path) -> tuple[uuid.UUID, float]:
        local = LocalSource(root, include, full_name="load/fastapi", repo_id=REPO_ID)
        started = time.perf_counter()
        version = ingest(settings, sf, local, email=EMAIL)
        return version, round(time.perf_counter() - started, 2)

    with sf() as s:
        if s.scalar(sa_select(User.id).where(User.email == EMAIL)) is None:
            hashed = asyncio.run(hash_password(PASSWORD))
            s.add(User(email=EMAIL, password_hash=hashed))
            s.commit()
    _, first = index(source)
    with tempfile.TemporaryDirectory() as tmp:
        for prefix in include:
            shutil.copytree(source / prefix, Path(tmp) / prefix)
        changed = next(
            p for p in sorted((Path(tmp) / include[0]).rglob("*.py")) if p.stat().st_size
        )
        changed.write_bytes(changed.read_bytes() + b"\n\ndef added_by_the_load_test():\n    pass\n")
        version, second = index(Path(tmp))
    return version, {"first_s": first, "one_file_changed_s": second}


# --- 2. Scale ------------------------------------------------------------------------------


def _copy_rows(table: Table, offsets: dict[str, str], source: str, *, with_id: bool) -> str:
    """``INSERT ... SELECT`` of every stored column, some of them replaced."""
    columns = [c for c in table.columns if c.computed is None and (with_id or c.name != "id")]
    names = ", ".join(c.name for c in columns)
    values = ", ".join(offsets.get(c.name, f"t.{c.name}") for c in columns)
    return f"INSERT INTO {table.name} ({names}) SELECT {values} FROM {table.name} t {source}"  # noqa: S608 - names from our own metadata


def add_copies(engine: Engine, version_id: uuid.UUID, copies: int) -> None:
    """Copy one indexed version into ``copies`` repositories of another user."""
    files, symbols = File.__table__, CodeSymbol.__table__
    chunks, vectors, edges = CodeChunk.__table__, ChunkEmbedding.__table__, ResolvedEdge.__table__
    version_table = RepositoryVersion.__table__
    for t in (files, symbols, chunks, vectors, edges, version_table):
        assert isinstance(t, Table)  # noqa: S101 - for the type checker
    of_version = "JOIN version_files vf ON vf.file_id = t.file_id WHERE vf.version_id = :v"
    with engine.begin() as conn:
        conn.execute(text("SET LOCAL statement_timeout = 0"))
        owner = conn.scalar(
            text(
                "INSERT INTO users (id, email, password_hash) VALUES (:id, :email, '!') "
                "ON CONFLICT (email) DO UPDATE SET email = EXCLUDED.email RETURNING id"
            ),
            {"id": uuid.uuid4(), "email": OTHER_EMAIL},
        )
        step = 1 + int(
            conn.scalar(
                text(
                    "SELECT greatest((SELECT max(id) FROM files), (SELECT max(id) FROM "
                    "code_symbols), (SELECT max(id) FROM code_chunks))"
                )
            )
            or 0
        )
        start = int(
            conn.scalar(text("SELECT count(*) FROM repositories WHERE owner_id = :o"), {"o": owner})
            or 0
        )
        for n in range(1, copies + 1):
            repo, version, by = uuid.uuid4(), uuid.uuid4(), n * step
            params = {"v": version_id, "repo": repo, "new": version, "by": by}
            conn.execute(
                text(
                    "INSERT INTO repositories (id, owner_id, provider, external_id, full_name, "
                    "default_branch, size_kb) VALUES (:repo, :o, 'github', :ext, :name, 'main', 0)"
                ),
                {"repo": repo, "o": owner, "ext": start + n, "name": f"others/copy-{start + n}"},
            )
            shifted = {c: f"t.{c} + :by" for c in ("id", "file_id", "symbol_id", "parent_id")}
            statements = [
                _copy_rows(
                    version_table,  # type: ignore[arg-type]
                    {"id": ":new", "repository_id": ":repo"},
                    "WHERE t.id = :v",
                    with_id=True,
                ),
                _copy_rows(
                    files,  # type: ignore[arg-type]
                    {"id": "t.id + :by", "repository_id": ":repo"},
                    "JOIN version_files vf ON vf.file_id = t.id WHERE vf.version_id = :v",
                    with_id=True,
                ),
                "INSERT INTO version_files (version_id, file_id) "
                "SELECT :new, file_id + :by FROM version_files WHERE version_id = :v",
                _copy_rows(symbols, shifted, of_version, with_id=True),  # type: ignore[arg-type]
                _copy_rows(chunks, shifted, of_version, with_id=True),  # type: ignore[arg-type]
                _copy_rows(
                    vectors,  # type: ignore[arg-type]
                    {"chunk_id": "t.chunk_id + :by"},
                    "JOIN code_chunks c ON c.id = t.chunk_id "
                    "JOIN version_files vf ON vf.file_id = c.file_id WHERE vf.version_id = :v",
                    with_id=True,
                ),
                _copy_rows(
                    edges,  # type: ignore[arg-type]
                    {"version_id": ":new"}
                    | {
                        c: f"t.{c} + :by"
                        for c in (
                            "source_file_id",
                            "source_symbol_id",
                            "target_file_id",
                            "target_symbol_id",
                        )
                    },
                    "WHERE t.version_id = :v",
                    with_id=False,
                ),
            ]
            for sql in statements:
                bound = {k: v for k, v in params.items() if f":{k}" in sql}
                conn.execute(text(sql.replace(":by", "CAST(:by AS bigint)")), bound)
        for name in ("files", "code_symbols", "code_chunks"):
            conn.execute(
                text(
                    f"SELECT setval(pg_get_serial_sequence('{name}', 'id'), "  # noqa: S608
                    f"(SELECT max(id) FROM {name}))"
                )
            )
    vacuum(engine)


def vacuum(engine: Engine) -> None:
    """What autovacuum would do a minute later: statistics, and the GIN pending list."""
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.execute(text("SET statement_timeout = 0"))
        conn.execute(text("VACUUM ANALYZE"))


async def measure_search(
    settings: Settings, embedder: EmbeddingProvider, version_id: uuid.UUID, dataset: Dataset
) -> tuple[dict[str, Latency], float, bool, str]:
    engine = create_api_engine(settings)
    factory = create_session_factory(engine)
    try:
        latencies: dict[str, Latency] = {}
        slowest = (0.0, "")
        for mode in MODES:
            times: list[float] = []
            for round_no in range(4):  # the first one warms caches and is not counted
                for q in dataset.queries:
                    async with factory() as session:
                        outcome = await HybridSearcher(session, embedder, settings).search(
                            version_id, q.query, mode=mode, limit=10
                        )
                    if round_no:
                        times.append(outcome.took_ms)
                        if mode is SearchMode.FULLTEXT:
                            slowest = max(slowest, (outcome.took_ms, q.query))
            latencies[mode.value] = Latency.of(times)

        async with factory() as session:
            spec = embedder.spec
            model_id = await session.scalar(
                sa_select(EmbeddingModel.id).where(
                    EmbeddingModel.provider == spec.provider,
                    EmbeddingModel.name == spec.name,
                    EmbeddingModel.dimensions == spec.dimensions,
                )
            )
            if model_id is None:
                raise RuntimeError("the repository has no embeddings")
            model = ModelRef(model_id, spec.dimensions)
            before = await _index_scans(session, hnsw_index_name(model_id))
            recalls = []
            for q in dataset.queries:
                vector = embedder.embed([q.query], "query")[0]
                found = {
                    exact: await _nearest(session, settings, version_id, model, vector, exact)
                    for exact in (True, False)
                }
                recalls.append(len(found[True] & found[False]) / max(1, len(found[True])))
            after = await _index_scans(session, hnsw_index_name(model_id))
            plan = await explain_fulltext(session, version_id, slowest[1], settings)
        return latencies, mean(recalls), after > before, plan
    finally:
        await engine.dispose()


async def explain_fulltext(
    session: AsyncSession, version_id: uuid.UUID, query: str, settings: Settings
) -> str:
    """Where the time of one query goes. Kept in the report because the development
    machine has no Postgres to ask."""
    sql = FULLTEXT_SQL.format(filters="")
    rows = await session.execute(
        text(f"EXPLAIN (ANALYZE, BUFFERS) {sql}"),
        {"q": query, "version_id": version_id, "limit": settings.search_candidates},
    )
    return f"{query}\n\n" + "\n".join(rows.scalars())


async def _nearest(
    session: AsyncSession,
    settings: Settings,
    version_id: uuid.UUID,
    model: ModelRef,
    vector: list[float],
    exact: bool,
) -> set[int]:
    # A cached generic plan would ignore the setting below.
    await session.execute(text("SET LOCAL plan_cache_mode = force_custom_plan"))
    if exact:  # without index scans Postgres has to compare every vector
        await session.execute(text("SET LOCAL enable_indexscan = off"))
    hits = await vector_search(
        session,
        version_id=version_id,
        model=model,
        vector=vector,
        filters=SearchFilters(),
        limit=settings.search_candidates,
        ef_search=settings.search_hnsw_ef_search,
    )
    await session.commit()  # ends SET LOCAL
    return {h.chunk_id for h in hits[:VECTOR_K]}


async def _index_scans(session: AsyncSession, index: str) -> int:
    await session.execute(text("SELECT pg_stat_force_next_flush()"))
    await session.commit()
    scans = await session.scalar(
        text("SELECT idx_scan FROM pg_stat_user_indexes WHERE indexrelname = :i"), {"i": index}
    )
    await session.commit()
    return int(scans or 0)


# --- 3. API under load ------------------------------------------------------------------------


@contextlib.contextmanager
def api_server(port: int) -> Iterator[str]:
    """The real app in its own process, without the per-user rate limits."""
    env = os.environ | {"REPOLENS_RATE_LIMIT_ENABLED": "false", "REPOLENS_LOG_LEVEL": "WARNING"}
    command = [sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(port)]
    process = subprocess.Popen([*command, "--log-level", "warning"], env=env)  # noqa: S603
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(120):
            if process.poll() is not None:
                raise RuntimeError("the API process stopped during start-up")
            with contextlib.suppress(httpx.TransportError):
                if httpx.get(f"{base}/health/live", timeout=2).status_code == 200:
                    break
            time.sleep(0.5)
        else:
            raise RuntimeError("the API process did not become ready")
        yield base
    finally:
        process.terminate()
        process.wait(timeout=15)


async def measure_api(
    base: str,
    version_id: uuid.UUID,
    repository_id: uuid.UUID,
    symbol_ids: list[int],
    dataset: Dataset,
    concurrencies: list[int],
    duration_s: float,
) -> dict[str, dict[int, LoadResult]]:
    root = f"/api/v1/repositories/{repository_id}"
    scenarios: dict[str, list[tuple[str, str, dict[str, Any] | None]]] = {
        "search": [("POST", f"{root}/search", {"query": q.query}) for q in dataset.queries],
        "impact": [("GET", f"{root}/graph/impact/{s}", None) for s in symbol_ids],
        "symbols": [
            ("GET", f"{root}/symbols?q={w}", None)
            for w in ("request", "depend", "route", "param", "schema", "security")
        ],
    }
    results: dict[str, dict[int, LoadResult]] = {}
    limits = httpx.Limits(max_connections=max(concurrencies), max_keepalive_connections=None)
    async with httpx.AsyncClient(base_url=base, timeout=60, limits=limits) as client:
        r = await client.post("/api/v1/auth/login", json={"email": EMAIL, "password": PASSWORD})
        r.raise_for_status()
        client.headers["Authorization"] = f"Bearer {r.json()['access_token']}"
        for name, requests in scenarios.items():
            # Warm up, and stop early if the scenario itself is broken.
            for method, url, body in requests:
                (await client.request(method, url, json=body)).raise_for_status()
            results[name] = {
                c: await closed_loop(client, requests, c, duration_s) for c in concurrencies
            }
    return results


async def closed_loop(
    client: httpx.AsyncClient,
    requests: list[tuple[str, str, dict[str, Any] | None]],
    concurrency: int,
    duration_s: float,
) -> LoadResult:
    times: list[float] = []
    errors: Counter[str] = Counter()
    upcoming = itertools.cycle(requests)
    started = time.perf_counter()

    async def one_client() -> None:
        while time.perf_counter() - started < duration_s:
            method, url, body = next(upcoming)
            t0 = time.perf_counter()
            try:
                status = (await client.request(method, url, json=body)).status_code
            except httpx.HTTPError as exc:
                errors[type(exc).__name__] += 1
                continue
            if status == 200:
                times.append((time.perf_counter() - t0) * 1000)
            else:
                errors[str(status)] += 1

    await asyncio.gather(*(one_client() for _ in range(concurrency)))
    elapsed = time.perf_counter() - started
    return LoadResult(round(len(times) / elapsed, 1), Latency.of(times), dict(errors))


# --- Report ------------------------------------------------------------------------------------


def render(settings: Settings, model: str, indexing: dict[str, float], scales: list[Scale]) -> str:
    lines = [
        "# Load and scale",
        "",
        f"* Machine: {platform.system()} {platform.machine()}, {os.cpu_count()} CPUs, shared by "
        "client, one API process and Postgres",
        f"* Embedding model: `{model}`, reranker: `{settings.search_reranker}`",
        f"* First index: {indexing['first_s']} s; sync after a one-file change: "
        f"{indexing['one_file_changed_s']} s (without download from GitHub)",
        "",
        "## Search, one query at a time",
        "",
        "| copies by others | chunks in the database | "
        + " | ".join(f"{m.value} p50 / p95 ms" for m in MODES)
        + f" | vector recall@{VECTOR_K} | HNSW used |",
        "|---|---|" + "---|" * (len(MODES) + 2),
    ]
    for s in scales:
        cells = [f"{s.search[m.value].p50} / {s.search[m.value].p95}" for m in MODES]
        lines.append(
            f"| {s.copies} | {s.chunks} | {' | '.join(cells)} | {s.vector_recall:.3f} | "
            f"{'yes' if s.hnsw_used else 'no'} |"
        )
    lines += [
        "",
        "## API, closed loop",
        "",
        "| copies by others | request | clients | requests/s | p50 ms | p95 ms | p99 ms | errors |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for s in scales:
        for name, by_clients in s.api.items():
            for clients, r in by_clients.items():
                lat = r.latency
                errors = ", ".join(f"{k}: {v}" for k, v in r.errors.items()) or "0"
                lines.append(
                    f"| {s.copies} | {name} | {clients} | {r.requests_per_s} | {lat.p50} | "
                    f"{lat.p95} | {lat.p99} | {errors} |"
                )
    for s in scales:
        lines += ["", f"## Slowest full-text query, {s.copies} copies", ""]
        lines += ["```text", s.slowest_plan, "```"]
    return "\n".join(lines) + "\n"


def run_load(
    settings: Settings,
    source: Path,
    dataset: Dataset,
    *,
    tenants: list[int],
    concurrencies: list[int],
    duration_s: float,
    port: int | None,
) -> tuple[str, dict[str, Any]]:
    """``port=None`` skips the API part (used by the test)."""
    engine = create_sync_engine(settings, application_name="repolens-load")
    sf = sessionmaker(engine, expire_on_commit=False)
    embedder = create_provider(settings)
    try:
        version_id, indexing = measure_indexing(settings, sf, source, dataset.repository.include)
        with sf() as s:
            version = s.get_one(RepositoryVersion, version_id)
            repository_id = version.repository_id
            symbol_ids = list(
                s.scalars(
                    sa_select(ResolvedEdge.target_symbol_id)
                    .where(
                        ResolvedEdge.version_id == version_id,
                        ResolvedEdge.target_symbol_id.is_not(None),
                    )
                    .distinct()
                    .order_by(ResolvedEdge.target_symbol_id)
                    .limit(50)
                )
            )
        vacuum(engine)
        scales: list[Scale] = []
        existing = 0
        for copies in sorted(tenants):
            if copies > existing:
                add_copies(engine, version_id, copies - existing)
                existing = copies
            with engine.connect() as conn:
                total = int(conn.scalar(text("SELECT count(*) FROM code_chunks")) or 0)
            scale = Scale(copies, total)
            scale.search, scale.vector_recall, scale.hnsw_used, scale.slowest_plan = asyncio.run(
                measure_search(settings, embedder, version_id, dataset)
            )
            if port is not None:
                with api_server(port) as base:
                    scale.api = asyncio.run(
                        measure_api(
                            base,
                            version_id,
                            repository_id,
                            [i for i in symbol_ids if i is not None],
                            dataset,
                            concurrencies,
                            duration_s,
                        )
                    )
            scales.append(scale)
        report = render(settings, embedder.spec.label, indexing, scales)
        data = {"indexing": indexing, "scales": [_plain(s) for s in scales]}
        return report, data
    finally:
        embedder.close()
        engine.dispose()


def _plain(scale: Scale) -> dict[str, Any]:
    return {
        "copies": scale.copies,
        "chunks": scale.chunks,
        "search_ms": {k: vars(v) for k, v in scale.search.items()},
        "vector_recall": scale.vector_recall,
        "hnsw_used": scale.hnsw_used,
        "slowest_plan": scale.slowest_plan,
        "api": {
            name: {
                c: {"rps": r.requests_per_s, "ms": vars(r.latency), "errors": r.errors}
                for c, r in by_clients.items()
            }
            for name, by_clients in scale.api.items()
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="RepoLens load and scale test. Writes many rows: use an empty database."
    )
    parser.add_argument("--source", type=Path, required=True, help="checked-out repository")
    parser.add_argument("--dataset", type=Path, required=True, help="its queries are the load")
    parser.add_argument("--tenants", default="0,50", help="copies owned by another user")
    parser.add_argument("--concurrency", default="1,4,16")
    parser.add_argument("--duration", type=float, default=10.0, help="seconds per step")
    parser.add_argument("--port", type=int, default=8055)
    parser.add_argument("--out-dir", type=Path, default=Path("load-results"))
    args = parser.parse_args(argv)

    settings = get_settings()
    if settings.env == "production":
        print("Refusing to run against a production database", file=sys.stderr)
        return 2
    configure_logging("WARNING", settings.log_json)
    report, data = run_load(
        settings,
        args.source,
        load_dataset(args.dataset),
        tenants=[int(n) for n in args.tenants.split(",")],
        concurrencies=[int(n) for n in args.concurrency.split(",")],
        duration_s=args.duration,
        port=args.port,
    )
    args.out_dir.mkdir(parents=True, exist_ok=True)
    (args.out_dir / "load.md").write_text(report, encoding="utf-8")
    (args.out_dir / "load.json").write_text(json.dumps(data, indent=2), encoding="utf-8")
    print(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
