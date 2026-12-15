"""Parsing stage against real Postgres: storage, parent links, reuse across
commits, re-parse on adapter upgrade, failure isolation, and the symbol API."""

from __future__ import annotations

import dataclasses
import uuid

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.modules.auth.models import User
from app.modules.ingestion.pipeline import IngestionDeps, run_ingestion_job
from app.modules.jobs.models import IngestionJob, JobKind
from app.modules.parsing.models import CodeSymbol, SymbolReference
from app.modules.parsing.registry import AdapterRegistry
from app.modules.parsing.types import ParseResult
from app.modules.repositories.models import File, Repository, RepositoryVersion
from tests.fakes import FakeGitHub, RecordingQueue
from tests.helpers import make_tarball
from tests.integration.conftest import auth_headers

pytestmark = pytest.mark.integration

API = "/api/v1"
SHA1, SHA2 = "1" * 40, "2" * 40

SERVICE_PY = b'''\
import os
from .models import User


class UserService:
    """Manages users."""

    def __init__(self, db):
        self.db = db

    def get_user(self, user_id):
        return self.db.find(User, user_id)


def helper():
    return os.getcwd()
'''
UTIL_JS = b"""\
import { join } from "path";
export function slug(s) { return join(s.trim(), "x"); }
"""
FILES = {
    "app/service.py": SERVICE_PY,
    "web/util.js": UTIL_JS,
    "README.md": b"# Demo\n",
}


@pytest.fixture
def deps(ingestion_deps: IngestionDeps) -> IngestionDeps:
    # A private registry so tests can monkeypatch adapters without leaking.
    return dataclasses.replace(ingestion_deps, parsers=AdapterRegistry())


@pytest.fixture
def repo_id(sync_session_factory: sessionmaker[Session], fake_github: FakeGitHub) -> uuid.UUID:
    fake_github.add("octo/demo", head=SHA1, tarball=make_tarball(FILES), repo_id=77)
    with sync_session_factory() as s:
        user = User(email="dev@example.com", password_hash="x")
        s.add(user)
        s.flush()
        repo = Repository(
            owner_id=user.id, external_id=77, full_name="octo/demo", default_branch="main"
        )
        s.add(repo)
        s.commit()
        return repo.id


def run_job(sf: sessionmaker[Session], deps: IngestionDeps, repo_id: uuid.UUID) -> str:
    with sf() as s:
        job = IngestionJob(repository_id=repo_id, kind=JobKind.SYNC)
        s.add(job)
        s.commit()
        job_id = job.id
    return run_ingestion_job(job_id, deps).status


def file_row(s: Session, path: str) -> File:
    row = s.scalars(select(File).where(File.path == path).order_by(File.id.desc())).first()
    assert row is not None
    return row


def symbol_ids(s: Session, file_id: int) -> set[int]:
    return set(s.scalars(select(CodeSymbol.id).where(CodeSymbol.file_id == file_id)))


def test_ingestion_parses_supported_files(
    repo_id: uuid.UUID, deps: IngestionDeps, sync_session_factory: sessionmaker[Session]
) -> None:
    assert run_job(sync_session_factory, deps, repo_id) == "succeeded"

    with sync_session_factory() as s:
        py = file_row(s, "app/service.py")
        js = file_row(s, "web/util.js")
        readme = file_row(s, "README.md")
        assert (py.parse_status, py.parser_version) == ("parsed", 2)
        assert js.parse_status == "parsed"
        assert (readme.parse_status, readme.parser_version) == (None, None)

        syms = {
            sym.qualified_name: sym
            for sym in s.scalars(select(CodeSymbol).where(CodeSymbol.file_id == py.id))
        }
        assert set(syms) == {
            "UserService",
            "UserService.__init__",
            "UserService.get_user",
            "helper",
        }
        # Parent links are real foreign keys to the class row.
        assert syms["UserService.get_user"].parent_id == syms["UserService"].id
        assert syms["helper"].parent_id is None
        assert syms["UserService"].docstring == "Manages users."
        assert (syms["UserService"].start_line, syms["UserService"].end_line) == (5, 12)

        call = s.scalars(
            select(SymbolReference).where(
                SymbolReference.file_id == py.id, SymbolReference.target == "self.db.find"
            )
        ).one()
        assert (call.kind, call.name, call.line) == ("call", "find", 12)
        assert call.source_symbol_id == syms["UserService.get_user"].id
        imports = s.scalars(
            select(SymbolReference.target).where(
                SymbolReference.file_id == py.id, SymbolReference.kind == "import"
            )
        ).all()
        assert sorted(imports) == [".models.User", "os"]

        version = s.scalars(select(RepositoryVersion)).one()
        assert version.stats["parsing"] == {"files": {"parsed": 2}, "symbols": 5}


def test_new_commit_only_parses_changed_files(
    repo_id: uuid.UUID,
    deps: IngestionDeps,
    sync_session_factory: sessionmaker[Session],
    fake_github: FakeGitHub,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_job(sync_session_factory, deps, repo_id)
    with sync_session_factory() as s:
        js_before = file_row(s, "web/util.js")
        js_symbols_before = symbol_ids(s, js_before.id)

    parsed_paths: list[str] = []
    python = deps.parsers.for_file("python", "x.py")
    javascript = deps.parsers.for_file("javascript", "x.js")
    assert python is not None and javascript is not None
    for adapter in (python, javascript):
        original = adapter.parse

        def spy(source: bytes, _orig=original, **kw: object) -> ParseResult:  # type: ignore[no-untyped-def]
            parsed_paths.append(source.decode()[:20])
            return _orig(source, **kw)

        monkeypatch.setattr(adapter, "parse", spy)

    changed = dict(FILES)
    changed["app/service.py"] = SERVICE_PY + b"\n\ndef added():\n    pass\n"
    fake_github.push("octo/demo", SHA2, make_tarball(changed))
    assert run_job(sync_session_factory, deps, repo_id) == "succeeded"

    assert parsed_paths == [SERVICE_PY.decode()[:20]]  # util.js was reused, not parsed
    with sync_session_factory() as s:
        js_after = file_row(s, "web/util.js")
        assert js_after.id == js_before.id
        assert symbol_ids(s, js_after.id) == js_symbols_before
        new_py = file_row(s, "app/service.py")
        names = set(s.scalars(select(CodeSymbol.name).where(CodeSymbol.file_id == new_py.id)))
        assert "added" in names


def test_adapter_upgrade_reparses_on_same_commit(
    repo_id: uuid.UUID,
    deps: IngestionDeps,
    sync_session_factory: sessionmaker[Session],
    fake_github: FakeGitHub,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_job(sync_session_factory, deps, repo_id)
    with sync_session_factory() as s:
        py = file_row(s, "app/service.py")
        old_ids = symbol_ids(s, py.id)
        total_before = s.scalar(select(func.count()).select_from(CodeSymbol))

    python = deps.parsers.for_file("python", "x.py")
    assert python is not None
    monkeypatch.setattr(python, "version", 99)
    assert run_job(sync_session_factory, deps, repo_id) == "succeeded"
    assert fake_github.downloads == 1  # same commit: no download

    with sync_session_factory() as s:
        py = file_row(s, "app/service.py")
        assert py.parser_version == 99
        new_ids = symbol_ids(s, py.id)
        assert len(new_ids) == len(old_ids) and new_ids.isdisjoint(old_ids)  # replaced
        assert s.scalar(select(func.count()).select_from(CodeSymbol)) == total_before
        assert file_row(s, "web/util.js").parser_version == 2  # untouched


def test_crashing_adapter_fails_only_that_file(
    repo_id: uuid.UUID,
    deps: IngestionDeps,
    sync_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    javascript = deps.parsers.for_file("javascript", "x.js")
    assert javascript is not None

    def boom(*_a: object, **_k: object) -> ParseResult:
        raise RuntimeError("bug")

    monkeypatch.setattr(javascript, "parse", boom)
    assert run_job(sync_session_factory, deps, repo_id) == "succeeded"
    with sync_session_factory() as s:
        js = file_row(s, "web/util.js")
        assert (js.parse_status, js.parser_version) == ("failed", 2)
        assert symbol_ids(s, js.id) == set()
        assert file_row(s, "app/service.py").parse_status == "parsed"
        version = s.scalars(select(RepositoryVersion)).one()
        assert version.stats["parsing"]["files"] == {"parsed": 1, "failed": 1}


# --- API ---------------------------------------------------------------------------


async def _indexed_repo(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    fake_github: FakeGitHub,
    queue: RecordingQueue,
    deps: IngestionDeps,
) -> str:
    fake_github.add("octo/api", head=SHA1, tarball=make_tarball(FILES), repo_id=88)
    resp = await client.post(f"{API}/repositories", json={"url": "octo/api"}, headers=headers)
    assert resp.status_code == 202, resp.text
    assert run_ingestion_job(queue.enqueued[-1], deps).status == "succeeded"
    return str(resp.json()["repository"]["id"])


async def test_outline_and_search_api(
    db_client: httpx.AsyncClient,
    fake_github: FakeGitHub,
    queue: RecordingQueue,
    deps: IngestionDeps,
) -> None:
    headers = await auth_headers(db_client)
    repo_id = await _indexed_repo(db_client, headers, fake_github, queue, deps)
    base = f"{API}/repositories/{repo_id}/symbols"

    outline = await db_client.get(
        f"{base}/outline", params={"path": "app/service.py"}, headers=headers
    )
    assert outline.status_code == 200
    body = outline.json()
    assert body["parse_status"] == "parsed"
    names = [(s["kind"], s["qualified_name"]) for s in body["symbols"]]
    assert names == [
        ("class", "UserService"),
        ("constructor", "UserService.__init__"),
        ("method", "UserService.get_user"),
        ("function", "helper"),
    ]
    by_name = {s["qualified_name"]: s for s in body["symbols"]}
    assert by_name["UserService.get_user"]["parent_id"] == by_name["UserService"]["id"]
    assert "metadata" in by_name["helper"]

    missing = await db_client.get(f"{base}/outline", params={"path": "nope.py"}, headers=headers)
    assert missing.status_code == 404

    hits = (await db_client.get(base, params={"q": "user"}, headers=headers)).json()["items"]
    # Prefix match ("UserService", case-insensitive) ranks above substring.
    assert [h["name"] for h in hits] == ["UserService", "get_user"]
    assert {h["path"] for h in hits} == {"app/service.py"}

    exact = (await db_client.get(base, params={"q": "slug"}, headers=headers)).json()["items"]
    assert [(h["name"], h["path"], h["language"]) for h in exact] == [
        ("slug", "web/util.js", "javascript")
    ]

    only_classes = (
        await db_client.get(base, params={"q": "user", "kind": "class"}, headers=headers)
    ).json()["items"]
    assert [h["name"] for h in only_classes] == ["UserService"]

    # `_` must be literal, not "any character".
    wildcard = (await db_client.get(base, params={"q": "t_u"}, headers=headers)).json()["items"]
    assert [h["name"] for h in wildcard] == ["get_user"]
    assert (await db_client.get(base, params={"q": "%%"}, headers=headers)).json()["items"] == []

    bad = await db_client.get(base, params={"q": "x"}, headers=headers)
    assert bad.status_code == 422
    bad_kind = await db_client.get(base, params={"q": "user", "kind": "nope"}, headers=headers)
    assert bad_kind.status_code == 422


async def test_symbols_are_tenant_isolated(
    db_client: httpx.AsyncClient,
    fake_github: FakeGitHub,
    queue: RecordingQueue,
    deps: IngestionDeps,
) -> None:
    alice = await auth_headers(db_client, "alice@example.com")
    bob = await auth_headers(db_client, "bob@example.com")
    repo_id = await _indexed_repo(db_client, alice, fake_github, queue, deps)
    for url, params in (
        (f"{API}/repositories/{repo_id}/symbols", {"q": "user"}),
        (f"{API}/repositories/{repo_id}/symbols/outline", {"path": "app/service.py"}),
    ):
        r = await db_client.get(url, params=params, headers=bob)
        assert r.status_code == 404
