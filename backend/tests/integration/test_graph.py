"""Linking stage and graph API against real Postgres: edges per version, when they are
rebuilt or invalidated, the recursive impact query, and the folder graph."""

from __future__ import annotations

import dataclasses
import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session, sessionmaker

from app.modules.graph.models import ResolvedEdge
from app.modules.graph.resolver import RESOLVER_VERSION
from app.modules.ingestion.pipeline import IngestionDeps, run_ingestion_job
from app.modules.parsing.models import CodeSymbol
from app.modules.parsing.registry import AdapterRegistry
from app.modules.rag.neighbors import graph_neighbors
from app.modules.rag.retrieve import retrieve_context
from app.modules.repositories.models import Repository, RepositoryVersion
from app.modules.retrieval.searcher import HybridSearcher
from tests.fakes import FakeGitHub, RecordingQueue
from tests.helpers import make_tarball
from tests.integration.conftest import auth_headers

pytestmark = pytest.mark.integration

API = "/api/v1"
SHA1, SHA2 = "1" * 40, "2" * 40

FILES = {
    "shop/__init__.py": b"",
    "shop/db/__init__.py": b"",
    "shop/db/repo.py": b"""\
class Repo:
    def save_order(self, order):
        return self.write(order)

    def write(self, order):
        return order


def ping():
    return pong()


def pong():
    return ping()
""",
    "shop/service.py": b"""\
from shop.db.repo import Repo, ping


class Service:
    def __init__(self, repo: Repo):
        self._repo = repo

    def checkout(self, order):
        return self._repo.save_order(order)


def guess(repo):
    repo.save_order(1)


def health():
    return ping()
""",
    "shop/main.py": b"""\
from shop.service import Service, health


def handler(request):
    return Service(None).checkout(request)


health()
""",
    "README.md": b"# Shop\n",
}


@pytest.fixture
def deps(ingestion_deps: IngestionDeps) -> IngestionDeps:
    return dataclasses.replace(ingestion_deps, parsers=AdapterRegistry())


class Project:
    """A connected repository with helpers that speak in names instead of ids."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        headers: dict[str, str],
        queue: RecordingQueue,
        deps: IngestionDeps,
        sessions: sessionmaker[Session],
    ) -> None:
        self.client, self.headers, self.queue, self.deps = client, headers, queue, deps
        self.sessions = sessions
        self.id = ""

    async def connect(self) -> None:
        r = await self.client.post(
            f"{API}/repositories", json={"url": "octo/shop"}, headers=self.headers
        )
        assert r.status_code == 202, r.text
        self.id = r.json()["repository"]["id"]
        assert run_ingestion_job(self.queue.enqueued[-1], self.deps).status == "succeeded"

    async def sync(self) -> None:
        r = await self.client.post(f"{API}/repositories/{self.id}/sync", headers=self.headers)
        assert r.status_code == 202, r.text
        assert run_ingestion_job(self.queue.enqueued[-1], self.deps).status == "succeeded"

    async def get(self, path: str, status: int = 200, /, **params: Any) -> dict[str, Any]:
        r = await self.client.get(
            f"{API}/repositories/{self.id}/graph/{path}", params=params, headers=self.headers
        )
        assert r.status_code == status, r.text
        return dict(r.json())

    async def symbol(self, qualified_name: str) -> int:
        r = await self.client.get(
            f"{API}/repositories/{self.id}/symbols",
            params={"q": qualified_name.rsplit(".", 1)[-1], "limit": 50},
            headers=self.headers,
        )
        (found,) = [s["id"] for s in r.json()["items"] if s["qualified_name"] == qualified_name]
        return int(found)

    def versions(self) -> list[RepositoryVersion]:
        with self.sessions() as s:
            return list(s.scalars(select(RepositoryVersion).order_by(RepositoryVersion.id)))


@pytest.fixture
async def project(
    db_client: httpx.AsyncClient,
    fake_github: FakeGitHub,
    queue: RecordingQueue,
    deps: IngestionDeps,
    sync_session_factory: sessionmaker[Session],
) -> Project:
    fake_github.add("octo/shop", head=SHA1, tarball=make_tarball(FILES), repo_id=9)
    headers = await auth_headers(db_client)
    project = Project(db_client, headers, queue, deps, sync_session_factory)
    await project.connect()
    return project


def names(links: list[dict[str, Any]]) -> set[tuple[str, str, str]]:
    return {(x["kind"], x["node"]["qualified_name"], x["resolution"]) for x in links}


# --- Stage ------------------------------------------------------------------------------


async def test_indexing_builds_the_graph(project: Project) -> None:
    (version,) = project.versions()
    assert version.graph_version == RESOLVER_VERSION
    stats = version.stats["graph"]
    assert stats["truncated"] is False
    assert stats["references"]["likely"] == 2
    with project.sessions() as s:
        assert stats["edges"] == s.scalar(select(func.count()).select_from(ResolvedEdge))


async def test_a_commit_elsewhere_changes_what_an_unchanged_file_calls(
    project: Project, fake_github: FakeGitHub
) -> None:
    """The reason why edges belong to a version and not to a file."""
    changed = dict(FILES)
    changed["shop/db/repo.py"] = FILES["shop/db/repo.py"] + b"\n\ndef ping():\n    return 2\n"
    fake_github.push("octo/shop", SHA2, make_tarball(changed))
    old_version = project.versions()[0].id
    await project.sync()

    health = await project.symbol("health")  # defined in a file that did not change
    new = await project.get(f"symbols/{health}")
    old = await project.get(f"symbols/{health}", version=str(old_version))
    assert [x["node"]["start_line"] for x in new["outgoing"]] == [17]
    assert [x["node"]["start_line"] for x in old["outgoing"]] == [9]


async def test_the_graph_is_kept_until_a_file_is_parsed_again(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    def edge_ids() -> set[int]:
        with project.sessions() as s:
            return set(s.scalars(select(ResolvedEdge.id)))

    before = edge_ids()
    await project.sync()  # same commit, nothing to do
    assert edge_ids() == before
    assert project.versions()[0].stats["graph"]["edges"] == len(before)

    python = project.deps.parsers.for_file("python", "x.py")
    assert python is not None
    monkeypatch.setattr(python, "version", 99)
    await project.sync()
    after = edge_ids()
    assert len(after) == len(before) and after.isdisjoint(before)
    with project.sessions() as s:
        # No edge points to a symbol that the new parse replaced.
        dangling = s.scalar(
            select(func.count())
            .select_from(ResolvedEdge)
            .outerjoin(CodeSymbol, CodeSymbol.id == ResolvedEdge.target_symbol_id)
            .where(ResolvedEdge.target_symbol_id.is_not(None), CodeSymbol.id.is_(None))
        )
        assert dangling == 0


async def test_parsing_a_shared_file_again_invalidates_older_versions(
    project: Project, fake_github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    old_version = project.versions()[0].id
    fake_github.push("octo/shop", SHA2, make_tarball({**FILES, "README.md": b"# New\n"}))
    python = project.deps.parsers.for_file("python", "x.py")
    assert python is not None
    monkeypatch.setattr(python, "version", 99)
    await project.sync()

    assert [v.graph_version for v in project.versions()] == [None, RESOLVER_VERSION]
    r = await project.get("modules", 409, version=str(old_version))
    assert r["code"] == "graph_not_ready"


async def test_edge_limit(
    db_client: httpx.AsyncClient,
    fake_github: FakeGitHub,
    queue: RecordingQueue,
    deps: IngestionDeps,
    sync_session_factory: sessionmaker[Session],
) -> None:
    fake_github.add("octo/shop", head=SHA1, tarball=make_tarball(FILES), repo_id=9)
    settings = deps.settings.model_copy(update={"graph_max_edges": 3})
    limited = dataclasses.replace(deps, settings=settings)
    headers = await auth_headers(db_client)
    project = Project(db_client, headers, queue, limited, sync_session_factory)
    await project.connect()
    stats = project.versions()[0].stats["graph"]
    assert (stats["edges"], stats["truncated"]) == (3, True)


async def test_edges_leave_with_the_repository(project: Project) -> None:
    r = await project.client.delete(f"{API}/repositories/{project.id}", headers=project.headers)
    assert r.status_code == 204
    with project.sessions() as s:
        assert s.scalar(select(func.count()).select_from(ResolvedEdge)) == 0


# --- API ----------------------------------------------------------------------------------


async def test_callers_and_callees(project: Project) -> None:
    save = await project.get(f"symbols/{await project.symbol('Repo.save_order')}")
    assert save["symbol"]["path"] == "shop/db/repo.py"
    assert names(save["incoming"]) == {
        ("call", "Service.checkout", "exact"),
        ("call", "guess", "likely"),
    }
    assert names(save["outgoing"]) == {("call", "Repo.write", "exact")}
    assert (save["incoming_total"], save["outgoing_total"]) == (2, 1)
    checkout = next(x for x in save["incoming"] if x["resolution"] == "exact")
    assert (checkout["path"], checkout["line"], checkout["count"]) == ("shop/service.py", 9, 1)

    # Code at the top level of a file has no symbol: the file stands for it.
    health = await project.get(f"symbols/{await project.symbol('health')}")
    (caller,) = health["incoming"]
    assert (caller["node"]["id"], caller["node"]["name"]) == (None, "main.py")
    assert caller["line"] == 8


async def test_impact_follows_callers_of_callers(project: Project) -> None:
    async def impact(name: str, **params: Any) -> dict[str, tuple[int, str]]:
        body = await project.get(f"impact/{await project.symbol(name)}", **params)
        assert body["truncated"] is False
        assert body["files"] == len({i["path"] for i in body["items"]})
        return {i["qualified_name"]: (i["depth"], i["resolution"]) for i in body["items"]}

    assert await impact("Repo.write") == {
        "Repo.save_order": (1, "exact"),
        "Service.checkout": (2, "exact"),
        "guess": (2, "likely"),
        # Service(None).checkout(...): called on an expression, not on a variable.
        "handler": (3, "likely"),
    }
    direct = await impact("Repo.write", depth=1)
    assert direct == {"Repo.save_order": (1, "exact")}
    certain = await impact("Repo.write", include_likely=False)
    assert set(certain) == {"Repo.save_order", "Service.checkout"}

    # A class: whoever uses any of its methods, but not the class itself.
    whole = await impact("Repo", depth=1)
    assert {"Service.checkout", "guess", "Service.__init__"} <= set(whole)
    assert not {"Repo", "Repo.write", "Repo.save_order"} & set(whole)


async def test_impact_ends_in_a_cycle(project: Project) -> None:
    body = await project.get(f"impact/{await project.symbol('ping')}", depth=5)
    found = [(i["qualified_name"], i["depth"]) for i in body["items"]]
    assert found == [("pong", 1), ("health", 1), ("main.py", 2)]


async def test_folder_graph(project: Project) -> None:
    root = await project.get("modules")
    assert [(n["path"], n["kind"], n["files"]) for n in root["nodes"]] == [("shop", "folder", 5)]
    assert root["edges"] == []

    shop = await project.get("modules", path="shop/")
    assert {(n["path"], n["kind"]) for n in shop["nodes"]} == {
        ("shop/__init__.py", "file"),
        ("shop/db", "folder"),
        ("shop/main.py", "file"),
        ("shop/service.py", "file"),
    }
    assert {(e["source"], e["target"], e["imports"]) for e in shop["edges"]} == {
        ("shop/main.py", "shop/service.py", 1),
        ("shop/service.py", "shop/db", 1),
    }
    assert (await project.get("modules", 404, path="sho"))["code"] == "path_not_found"
    assert (await project.get("modules", 404, path="%"))["code"] == "path_not_found"


async def test_errors_and_tenant_isolation(project: Project) -> None:
    save = await project.symbol("Repo.save_order")
    assert (await project.get("symbols/999999999", 404))["code"] == "symbol_not_found"
    assert (await project.get("impact/999999999", 404))["code"] == "symbol_not_found"
    await project.get(f"impact/{save}", 422, depth=6)
    await project.get(f"symbols/{2**63}", 422)
    unknown = await project.get(f"symbols/{save}", 404, version=str(uuid.uuid4()))
    assert unknown["code"] == "version_not_found"

    bob = await auth_headers(project.client, "bob@example.com")
    for path in (f"symbols/{save}", f"impact/{save}", "modules"):
        r = await project.client.get(f"{API}/repositories/{project.id}/graph/{path}", headers=bob)
        assert r.status_code == 404


async def test_a_version_from_before_the_graph_says_so(project: Project) -> None:
    with project.sessions() as s:
        s.execute(update(RepositoryVersion).values(graph_version=None))
        s.commit()
        assert s.scalar(select(Repository.active_version_id)) is not None
    assert (await project.get("modules", 409))["code"] == "graph_not_ready"
    await project.sync()  # the advice in the error message works
    assert (await project.get("modules"))["nodes"]


# --- Context of answers ---------------------------------------------------------------------


async def test_answers_get_callers_and_callees_as_sources(
    project: Project, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    async def sources(**settings: Any) -> list[tuple[str, int, str]]:
        # One search result only: everything else has to come from the graph.
        chosen = project.deps.settings.model_copy(update={"answer_search_limit": 1, **settings})
        async with session_factory() as session:
            context = await retrieve_context(
                session, None, chosen, version_id=version_id, query="who calls health()"
            )
        return [(s["path"], s["start_line"], s["via"]) for s in context.trace["sources"]]

    version_id = project.versions()[0].id
    without = await sources(answer_graph="off")
    assert len(without) == 1 and without[0][2] == "search"
    for mode in ("spare", "early"):
        found = await sources(answer_graph=mode)
        assert found[0] == without[0]
        assert any(via == "graph" for _, _, via in found)
    assert len(await sources(answer_graph="spare", answer_graph_neighbors=1)) == 2

    with project.sessions() as s:
        s.execute(update(RepositoryVersion).values(graph_version=None))
        s.commit()
    assert await sources(answer_graph="spare") == without  # no graph, no error


async def test_neighbors_of_a_definition(
    project: Project, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    version_id = project.versions()[0].id
    async with session_factory() as session:
        outcome = await HybridSearcher(session, None, project.deps.settings).search(
            version_id, "ping()", limit=1
        )
        assert outcome.items[0].exact_symbol
        rows = await graph_neighbors(session, version_id, outcome.items, limit=10)
        texts = [chunk.content for chunk, _ in rows]
        none = await graph_neighbors(session, version_id, outcome.items, limit=0)
    assert any("def health" in t for t in texts)  # caller in another file
    assert outcome.items[0].chunk.id not in {chunk.id for chunk, _ in rows}
    assert none == []
