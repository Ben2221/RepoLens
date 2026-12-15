"""Hybrid search against real Postgres: each retriever, fusion, filters,
graceful degradation, tenant isolation, validation and rate limiting."""

from __future__ import annotations

import dataclasses
from collections.abc import Sequence
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import literal_column, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.modules.chunking.models import CodeChunk
from app.modules.embeddings.providers import (
    EmbeddingProviderUnavailable,
    FakeEmbeddings,
    InputType,
)
from app.modules.ingestion.pipeline import IngestionDeps, run_ingestion_job
from app.modules.parsing.registry import AdapterRegistry
from app.modules.repositories.models import File
from tests.fakes import FakeGitHub, RecordingQueue
from tests.helpers import make_tarball
from tests.integration.conftest import auth_headers

pytestmark = pytest.mark.integration

API = "/api/v1"
SHA1 = "1" * 40

FILES = {
    "app/auth.py": b'''\
import hashlib


def hash_password(password):
    """Hash a password for storage."""
    return hashlib.sha256(password.encode()).hexdigest()


def verify_password(password, stored):
    return hash_password(password) == stored
''',
    "app/config.py": b"""\
def load_yaml_config(path):
    return parse_yaml(open(path).read())
""",
    "app/routing.py": b"""\
class APIRouter:
    def __init__(self):
        self.routes = []

    def add_api_route(self, path, endpoint):
        self.routes.append((path, endpoint))


def include_router(app, router):
    app.routes.extend(router.routes)
""",
    "web/client.ts": b"""\
export function getUserById(id: string) {
  return fetch(`/users/${id}`);
}
""",
    "README.md": b"# Demo\n\nA demo project.\n\n## Install\n\nRun pip install demo.\n",
    # Far over the 512-token chunk budget: stored as several windows.
    "app/orders.py": (
        "def process_order(order):\n"
        + "".join(
            f"    subtotal_{i} = order.lines[{i}].unit_price * order.lines[{i}].quantity\n"
            for i in range(120)
        )
        + "    return print_shipping_label(order)\n"
    ).encode(),
}


class SwitchableFake(FakeEmbeddings):
    """Indexing and query embeddings from one fake; can be made to fail."""

    def __init__(self) -> None:
        super().__init__(dimensions=64)
        self.failing = False

    def embed(self, texts: list[str], input_type: InputType = "document") -> list[list[float]]:
        if self.failing:
            raise EmbeddingProviderUnavailable("provider down")
        return super().embed(texts, input_type)


@pytest.fixture
def provider() -> SwitchableFake:
    return SwitchableFake()


@pytest.fixture
def deps(ingestion_deps: IngestionDeps, provider: SwitchableFake) -> IngestionDeps:
    return dataclasses.replace(
        ingestion_deps, parsers=AdapterRegistry(), embeddings_factory=lambda: provider
    )


@pytest.fixture
def app_with_embedder(db_app: FastAPI, provider: SwitchableFake) -> FastAPI:
    db_app.state.query_embedder = provider
    return db_app


async def indexed_repo(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    gh: FakeGitHub,
    queue: RecordingQueue,
    deps: IngestionDeps,
) -> str:
    gh.add("octo/search", head=SHA1, tarball=make_tarball(FILES), repo_id=31)
    resp = await client.post(f"{API}/repositories", json={"url": "octo/search"}, headers=headers)
    assert resp.status_code == 202, resp.text
    assert run_ingestion_job(queue.enqueued[-1], deps).status == "succeeded"
    repo_id: str = resp.json()["repository"]["id"]
    return repo_id


@pytest.fixture
async def ctx(
    app_with_embedder: FastAPI,
    db_client: httpx.AsyncClient,
    fake_github: FakeGitHub,
    queue: RecordingQueue,
    deps: IngestionDeps,
) -> dict[str, Any]:
    headers = await auth_headers(db_client)
    repo_id = await indexed_repo(db_client, headers, fake_github, queue, deps)
    return {"headers": headers, "url": f"{API}/repositories/{repo_id}/search"}


async def search(client: httpx.AsyncClient, ctx: dict[str, Any], **body: Any) -> dict[str, Any]:
    r = await client.post(ctx["url"], json=body, headers=ctx["headers"])
    assert r.status_code == 200, r.text
    data: dict[str, Any] = r.json()
    return data


def top(result: dict[str, Any]) -> tuple[str, str]:
    item = result["items"][0]
    return item["path"], item["header"].splitlines()[-1]


async def test_hybrid_identifier_query_fuses_all_retrievers(
    db_client: httpx.AsyncClient, ctx: dict[str, Any]
) -> None:
    result = await search(db_client, ctx, query="hash_password")
    assert result["identifiers"] == ["hash_password"]
    assert result["embedding_model"] == "fake/hash-v1@64"
    assert {k: v["status"] for k, v in result["retrievers"].items()} == {
        "vector": "ok",
        "fulltext": "ok",
        "symbol": "ok",
    }
    first = result["items"][0]
    assert first["path"] == "app/auth.py"
    assert first["header"].endswith("Symbol: hash_password (function)")
    assert set(first["ranks"]) == {"vector", "fulltext", "symbol"}
    assert first["scores"]["symbol"] == pytest.approx(1.0)  # exact name, trigram sim 1
    assert "def hash_password" in first["content"]
    scores = [i["score"] for i in result["items"]]
    assert scores == sorted(scores, reverse=True)


async def test_natural_language_query_skips_symbol_retriever(
    db_client: httpx.AsyncClient, ctx: dict[str, Any]
) -> None:
    result = await search(db_client, ctx, query="how are passwords hashed")
    assert result["identifiers"] == []
    assert result["retrievers"]["symbol"] == {
        "status": "skipped",
        "hits": 0,
        "ms": 0.0,
        "detail": "no identifiers in query",
    }
    assert top(result)[0] == "app/auth.py"


async def test_fulltext_stems_and_splits_identifiers(
    db_client: httpx.AsyncClient, ctx: dict[str, Any]
) -> None:
    # "hashing passwords" -> hash, password (stemmed) matches hash_password.
    stemmed = await search(db_client, ctx, query="hashing passwords", mode="fulltext")
    assert top(stemmed)[0] == "app/auth.py"
    assert stemmed["retrievers"]["vector"]["status"] == "skipped"
    # camelCase in the code is split: getUserById -> get, user, id.
    split = await search(db_client, ctx, query="user id", mode="fulltext")
    assert top(split) == ("web/client.ts", "Symbol: getUserById (function)")
    # Stopwords only -> empty tsquery -> no hits, not an error.
    empty = await search(db_client, ctx, query="the and of", mode="fulltext")
    assert empty["items"] == []


async def test_fulltext_prefers_rare_words(
    db_client: httpx.AsyncClient, ctx: dict[str, Any]
) -> None:
    """Every window of process_order says "order" dozens of times; "yaml" is only in one
    chunk. Counting occurrences alone would put all the windows first."""
    result = await search(db_client, ctx, query="order yaml", mode="fulltext")
    assert top(result)[0] == "app/config.py"
    assert {i["path"] for i in result["items"]} >= {"app/config.py", "app/orders.py"}
    # Statistics follow the filter: only one chunk is left, and it is still found.
    one = await search(
        db_client, ctx, query="yaml", mode="fulltext", filters={"path_prefix": "app/config"}
    )
    assert [i["path"] for i in one["items"]] == ["app/config.py"]


class PrefersConfig:
    """A cross-encoder that likes one file, whatever the question."""

    name = "test/reranker"

    def __init__(self) -> None:
        self.failing = False

    def score(self, query: str, texts: Sequence[str]) -> list[float]:
        if self.failing:
            raise RuntimeError("model crashed")
        return [1.0 if "app/config.py" in t else 0.0 for t in texts]


async def test_reranker_reorders_behind_exact_definitions(
    app_with_embedder: FastAPI, db_client: httpx.AsyncClient, ctx: dict[str, Any]
) -> None:
    plain = await search(db_client, ctx, query="password storage path")
    assert plain["reranker"] is None
    assert top(plain)[0] != "app/config.py"

    reranker = PrefersConfig()
    app_with_embedder.state.reranker = reranker
    ranked = await search(db_client, ctx, query="password storage path", limit=2)
    assert ranked["reranker"]["status"] == "ok"
    assert len(ranked["items"]) == 2
    assert top(ranked)[0] == "app/config.py"
    assert ranked["items"][0]["rerank_score"] == 1.0

    named = await search(db_client, ctx, query="hash_password and the config path")
    assert named["items"][0]["exact_symbol"] is True
    assert named["items"][1]["path"] == "app/config.py"

    only_text = await search(db_client, ctx, query="password storage path", mode="fulltext")
    assert only_text["reranker"] is None  # single retrievers stay comparable

    reranker.failing = True
    failed = await search(db_client, ctx, query="password storage path")
    assert failed["reranker"]["status"] == "error"
    assert [i["chunk_id"] for i in failed["items"]] == [i["chunk_id"] for i in plain["items"]]


async def test_symbol_mode_qualified_and_fuzzy(
    db_client: httpx.AsyncClient, ctx: dict[str, Any]
) -> None:
    qualified = await search(db_client, ctx, query="APIRouter.add_api_route", mode="symbol")
    first = qualified["items"][0]
    assert first["path"] == "app/routing.py"
    assert "def add_api_route" in first["content"]
    assert first["scores"]["symbol"] == pytest.approx(2.0)  # qualified match + exact name
    # A typo still finds the symbol through trigram similarity.
    fuzzy = await search(db_client, ctx, query="load_yml_config", mode="symbol")
    assert top(fuzzy) == ("app/config.py", "Symbol: load_yaml_config (function)")


async def test_vector_mode(db_client: httpx.AsyncClient, ctx: dict[str, Any]) -> None:
    result = await search(db_client, ctx, query="verify password", mode="vector")
    assert result["retrievers"]["vector"]["status"] == "ok"
    assert top(result)[0] == "app/auth.py"
    assert set(result["items"][0]["ranks"]) == {"vector"}


async def test_filters(db_client: httpx.AsyncClient, ctx: dict[str, Any]) -> None:
    ts_only = await search(db_client, ctx, query="get user", filters={"languages": ["typescript"]})
    assert {i["path"] for i in ts_only["items"]} == {"web/client.ts"}
    in_app = await search(db_client, ctx, query="password", filters={"path_prefix": "app/"})
    assert in_app["items"] and all(i["path"].startswith("app/") for i in in_app["items"])
    # LIKE wildcards in the prefix are literal.
    wildcard = await search(db_client, ctx, query="password", filters={"path_prefix": "%"})
    assert wildcard["items"] == []


async def test_provider_outage_degrades_hybrid_and_fails_vector_mode(
    db_client: httpx.AsyncClient, ctx: dict[str, Any], provider: SwitchableFake
) -> None:
    provider.failing = True
    result = await search(db_client, ctx, query="hash_password")
    assert result["retrievers"]["vector"]["status"] == "error"
    assert result["retrievers"]["vector"]["detail"] == "embedding_provider_unavailable"
    assert top(result)[0] == "app/auth.py"  # still answered by full-text + symbols
    r = await db_client.post(
        ctx["url"], json={"query": "hash", "mode": "vector"}, headers=ctx["headers"]
    )
    assert r.status_code == 503
    assert r.json()["code"] == "vector_search_unavailable"


async def test_fake_vectors_have_no_vote_by_default(
    app_with_embedder: FastAPI, db_client: httpx.AsyncClient, ctx: dict[str, Any]
) -> None:
    settings = app_with_embedder.state.settings
    app_with_embedder.state.settings = settings.model_copy(update={"search_vector_weight": None})
    result = await search(db_client, ctx, query="hash_password")
    assert result["retrievers"]["vector"]["status"] == "skipped"
    assert top(result)[0] == "app/auth.py"
    alone = await search(db_client, ctx, query="verify password", mode="vector")
    assert alone["retrievers"]["vector"]["status"] == "ok"  # still there to be measured


async def test_model_without_vectors_is_reported_unavailable(
    app_with_embedder: FastAPI, db_client: httpx.AsyncClient, ctx: dict[str, Any]
) -> None:
    # A configured model that never indexed this data (different dimensions).
    app_with_embedder.state.query_embedder = FakeEmbeddings(dimensions=32)
    result = await search(db_client, ctx, query="hash_password")
    assert result["retrievers"]["vector"]["status"] == "unavailable"
    assert result["items"]


async def test_access_control_readiness_and_validation(
    db_client: httpx.AsyncClient,
    ctx: dict[str, Any],
    fake_github: FakeGitHub,
) -> None:
    bob = await auth_headers(db_client, "bob@example.com")
    r = await db_client.post(ctx["url"], json={"query": "hash"}, headers=bob)
    assert r.status_code == 404  # another user's repository does not exist for bob

    fake_github.add("octo/fresh", head=SHA1, tarball=make_tarball(FILES), repo_id=32)
    resp = await db_client.post(f"{API}/repositories", json={"url": "octo/fresh"}, headers=bob)
    fresh = f"{API}/repositories/{resp.json()['repository']['id']}/search"
    r = await db_client.post(fresh, json={"query": "hash"}, headers=bob)
    assert r.status_code == 409  # not indexed yet

    for body in ({"query": ""}, {"query": "x", "limit": 51}, {"query": "x", "mode": "bm25"}):
        r = await db_client.post(ctx["url"], json=body, headers=ctx["headers"])
        assert r.status_code == 422, body
    r = await db_client.post(ctx["url"], json={"query": "x"})
    assert r.status_code == 401


async def test_search_is_rate_limited_per_user(
    app_with_embedder: FastAPI, db_client: httpx.AsyncClient, ctx: dict[str, Any]
) -> None:
    settings = app_with_embedder.state.settings
    app_with_embedder.state.settings = settings.model_copy(update={"rl_search_per_user": 2})
    for _ in range(2):
        await search(db_client, ctx, query="hash")
    r = await db_client.post(ctx["url"], json={"query": "hash"}, headers=ctx["headers"])
    assert r.status_code == 429
    assert "Retry-After" in r.headers


def test_generated_tsvector_splits_identifiers(
    deps: IngestionDeps,
    sync_session_factory: sessionmaker[Session],
    fake_github: FakeGitHub,
) -> None:
    from tests.integration.test_chunking_embedding import make_repo, run_job

    repo_id = make_repo(sync_session_factory, fake_github, "octo/tsv", 41)
    assert run_job(sync_session_factory, deps, repo_id) == "succeeded"
    with sync_session_factory() as s:
        tsv = s.scalar(
            select(literal_column("code_chunks.tsv::text"))
            .select_from(CodeChunk)
            .join(File, File.id == CodeChunk.file_id)
            .where(File.path == "app/auth.py", CodeChunk.start_line == 4)
        )
        assert tsv is not None
        # Header words (path + symbol) carry weight A, body words weight B;
        # hash_password is split and stemmed; labels like "File:" are dropped.
        assert "'hash':" in tsv and "'password':" in tsv
        assert "A" in tsv.split("'hash':")[1].split(" ")[0]
        assert "'file'" not in tsv and "'symbol'" not in tsv
        assert s.scalar(text("SELECT repolens_code_text('getUserById HTTPServer')")) == (
            "get User By Id HTTP Server"
        )


async def test_windows_of_a_big_function_collapse_into_one_result(
    db_client: httpx.AsyncClient, ctx: dict[str, Any]
) -> None:
    result = await search(db_client, ctx, query="process_order shipping label", limit=20)
    windows = [
        i for i in result["items"] if i["header"].endswith("Symbol: process_order (function)")
    ]
    assert len(windows) == 1  # several windows matched; one result represents them
    assert windows[0]["metadata"]["parts"] >= 3
    assert result["items"][0] is windows[0]
    assert windows[0]["exact_symbol"] is True


async def test_exact_definitions_are_listed_first(
    db_client: httpx.AsyncClient, ctx: dict[str, Any]
) -> None:
    result = await search(db_client, ctx, query="how does APIRouter.add_api_route store routes")
    assert result["identifiers"] == ["APIRouter.add_api_route"]
    first = result["items"][0]
    assert first["exact_symbol"] is True
    assert "def add_api_route" in first["content"]
    assert not any(i["exact_symbol"] for i in result["items"][1:])
    plain = await search(db_client, ctx, query="how are passwords hashed")
    assert not any(i["exact_symbol"] for i in plain["items"])
