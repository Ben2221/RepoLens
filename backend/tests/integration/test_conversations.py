"""Questions and answers against real Postgres: streaming, persistence,
concurrency, budgets and tenant isolation. The language model is scripted."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.chunking.models import CodeChunk
from app.modules.conversations.models import LLMUsage, Message, MessageCitation
from app.modules.embeddings.providers import FakeEmbeddings
from app.modules.ingestion.pipeline import IngestionDeps
from app.modules.parsing.registry import AdapterRegistry
from app.modules.rag.llm import FakeLLM, LLMUnavailable, StreamEnd
from app.modules.rag.prompts import CURRENT, NO_SOURCES_ANSWER
from app.shared.clock import utcnow
from tests.fakes import FakeGitHub, RecordingQueue, ScriptedLLM
from tests.helpers import make_tarball
from tests.integration.conftest import auth_headers
from tests.integration.test_search import SHA1, indexed_repo

pytestmark = pytest.mark.integration

API = "/api/v1"
END = StreamEnd("end_turn", "test-model", 1000, 50)
Events = list[tuple[str, dict[str, Any]]]


@pytest.fixture
def embedder() -> FakeEmbeddings:
    return FakeEmbeddings(dimensions=64)


@pytest.fixture
async def ctx(
    db_app: FastAPI,
    db_client: httpx.AsyncClient,
    fake_github: FakeGitHub,
    queue: RecordingQueue,
    ingestion_deps: IngestionDeps,
    embedder: FakeEmbeddings,
) -> dict[str, Any]:
    db_app.state.query_embedder = embedder
    db_app.state.llm = ScriptedLLM(["It uses sha256 [C1]. Made up [C99].", END])
    deps = dataclasses.replace(
        ingestion_deps, parsers=AdapterRegistry(), embeddings_factory=lambda: embedder
    )
    headers = await auth_headers(db_client)
    repo_id = await indexed_repo(db_client, headers, fake_github, queue, deps)
    r = await db_client.post(
        f"{API}/conversations", json={"repository_id": repo_id}, headers=headers
    )
    assert r.status_code == 201, r.text
    return {
        "app": db_app,
        "headers": headers,
        "repo_id": repo_id,
        "conversation": r.json(),
        "url": f"{API}/conversations/{r.json()['id']}",
    }


def parse_sse(body: str) -> Events:
    events: Events = []
    for block in body.split("\n\n"):
        if block.startswith("event: "):
            name, data = block.split("\n")
            events.append((name.removeprefix("event: "), json.loads(data.removeprefix("data: "))))
    return events


async def ask(client: httpx.AsyncClient, ctx: dict[str, Any], question: str) -> Events:
    r = await client.post(
        f"{ctx['url']}/messages", json={"content": question}, headers=ctx["headers"]
    )
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("text/event-stream")
    assert r.headers["cache-control"] == "no-store"
    return parse_sse(r.text)


async def messages(client: httpx.AsyncClient, ctx: dict[str, Any]) -> list[dict[str, Any]]:
    r = await client.get(f"{ctx['url']}/messages", headers=ctx["headers"])
    assert r.status_code == 200, r.text
    items: list[dict[str, Any]] = r.json()["items"]
    return items


async def test_answer_is_streamed_and_saved_with_citations(
    db_client: httpx.AsyncClient,
    ctx: dict[str, Any],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    events = await ask(db_client, ctx, "How does hash_password work?")
    assert [name for name, _ in events] == ["start", "delta", "done"]
    start, done = events[0][1], events[-1][1]
    first = start["sources"][0]
    assert first["label"] == "C1"
    assert first["path"] == "app/auth.py"
    assert first["symbol"] == "hash_password (function)"
    assert done["citations"] == ["C1"]
    assert done["invalid_citations"] == 1

    answer, question = await messages(db_client, ctx)  # newest first
    assert question["role"] == "user"
    assert question["content"] == "How does hash_password work?"
    assert answer["id"] == start["message_id"]
    assert answer["status"] == "complete"
    assert answer["content"] == "It uses sha256 [C1]. Made up."
    assert answer["citations"] == [first]
    assert answer["prompt_version"] == CURRENT
    assert answer["model"] == "test-model"

    # The cited range is really in the file of the pinned version.
    r = await db_client.get(
        f"{API}/repositories/{ctx['repo_id']}/files",
        params={"path": first["path"], "version": ctx["conversation"]["version_id"]},
        headers=ctx["headers"],
    )
    lines = r.json()["content"].splitlines()
    assert "def hash_password" in lines[first["start_line"] - 1]

    # The model saw the code as a labelled source, and the question once.
    prompt = ctx["app"].state.llm.requests[0].messages[-1].content
    assert '<source id="C1" path="app/auth.py"' in prompt
    assert prompt.count("How does hash_password work?") == 1

    r = await db_client.get(ctx["url"], headers=ctx["headers"])
    assert r.json()["title"] == "How does hash_password work?"
    async with session_factory() as s:
        usage = (await s.scalars(select(LLMUsage))).one()
        assert (usage.input_tokens, usage.output_tokens) == (1000, 50)
        stored = await s.get(Message, uuid.UUID(answer["id"]))
        assert stored is not None
        assert stored.retrieval is not None
        assert stored.retrieval["identifiers"] == ["hash_password"]


async def test_default_fake_model_works_end_to_end(
    db_client: httpx.AsyncClient, ctx: dict[str, Any]
) -> None:
    ctx["app"].state.llm = FakeLLM()
    events = await ask(db_client, ctx, "How does hash_password work?")
    assert events[-1][0] == "done"
    assert events[-1][1]["citations"][0] == "C1"
    assert (await messages(db_client, ctx))[0]["status"] == "complete"


async def test_named_split_function_is_given_whole(
    db_client: httpx.AsyncClient, ctx: dict[str, Any]
) -> None:
    ctx["app"].state.settings = ctx["app"].state.settings.model_copy(
        update={"answer_context_tokens": 50_000}
    )
    events = await ask(db_client, ctx, "What does process_order compute?")
    windows = [s for s in events[0][1]["sources"] if s["symbol"] == "process_order (function)"]
    # Search alone returns one window (collapse_groups); the model gets all 122 lines.
    assert len(windows) >= 3
    covered = {n for w in windows for n in range(w["start_line"], w["end_line"] + 1)}
    assert covered >= set(range(1, 123))


async def test_follow_up_gets_history_and_previous_topic(
    db_client: httpx.AsyncClient, ctx: dict[str, Any]
) -> None:
    await ask(db_client, ctx, "How does hash_password work?")
    events = await ask(db_client, ctx, "and who calls it?")
    sent = ctx["app"].state.llm.requests[1].messages
    assert [m.role for m in sent] == ["user", "assistant", "user"]
    assert sent[0].content == "How does hash_password work?"
    assert sent[1].content == "It uses sha256. Made up."  # old markers removed
    # Found through the previous question: this one names nothing.
    assert events[0][1]["sources"][0]["path"] == "app/auth.py"


async def test_nothing_found_does_not_call_the_model(
    db_client: httpx.AsyncClient,
    ctx: dict[str, Any],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as s:
        await s.execute(delete(CodeChunk))
        await s.commit()
    events = await ask(db_client, ctx, "How does hash_password work?")
    assert events[0][1]["sources"] == []
    assert events[1] == ("delta", {"text": NO_SOURCES_ANSWER})
    assert events[-1][1]["citations"] == []
    assert ctx["app"].state.llm.requests == []
    async with session_factory() as s:
        assert await s.scalar(select(func.count()).select_from(LLMUsage)) == 0


async def test_model_failure_is_saved_and_the_next_question_works(
    db_client: httpx.AsyncClient, ctx: dict[str, Any]
) -> None:
    good = ctx["app"].state.llm
    ctx["app"].state.llm = ScriptedLLM(["Partial ", LLMUnavailable()])
    events = await ask(db_client, ctx, "How does hash_password work?")
    assert events[-1] == ("error", {"code": "llm_unavailable", "discard_text": False})
    answer = (await messages(db_client, ctx))[0]
    assert (answer["status"], answer["error_code"]) == ("failed", "llm_unavailable")

    ctx["app"].state.llm = good
    assert (await ask(db_client, ctx, "How does hash_password work?"))[-1][0] == "done"
    assert len(good.requests[0].messages) == 1  # failed answers are not history


async def test_one_answer_at_a_time_per_conversation(
    db_client: httpx.AsyncClient, ctx: dict[str, Any]
) -> None:
    ctx["app"].state.llm = ScriptedLLM([0.5, "ok", END])
    url, body = f"{ctx['url']}/messages", {"content": "How does hash_password work?"}
    responses = await asyncio.gather(
        *(db_client.post(url, json=body, headers=ctx["headers"]) for _ in range(4))
    )
    assert sorted(r.status_code for r in responses) == [200, 409, 409, 409]
    rejected = next(r for r in responses if r.status_code == 409)
    assert rejected.json()["code"] == "answer_in_progress"
    assert len(await messages(db_client, ctx)) == 2  # rejected questions leave nothing


async def test_orphaned_answer_does_not_block_the_conversation(
    db_client: httpx.AsyncClient,
    ctx: dict[str, Any],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    conversation_id = uuid.UUID(ctx["conversation"]["id"])
    async with session_factory() as s:
        orphan = Message(conversation_id=conversation_id, role="assistant", status="streaming")
        s.add(orphan)
        await s.commit()
    r = await db_client.post(
        f"{ctx['url']}/messages", json={"content": "hash_password?"}, headers=ctx["headers"]
    )
    assert r.status_code == 409  # recent: may still be running in another process
    async with session_factory() as s:
        await s.execute(update(Message).values(created_at=utcnow() - timedelta(hours=1)))
        await s.commit()
    assert (await ask(db_client, ctx, "hash_password?"))[-1][0] == "done"
    async with session_factory() as s:
        row = await s.get(Message, orphan.id)
        assert row is not None
        assert (row.status, row.error_code) == ("failed", "interrupted")


async def test_deleting_the_conversation_while_answering(
    db_client: httpx.AsyncClient,
    ctx: dict[str, Any],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    ctx["app"].state.llm = ScriptedLLM([0.5, "late [C1]", END])
    pending = asyncio.create_task(ask(db_client, ctx, "How does hash_password work?"))
    for _ in range(100):
        if ctx["app"].state.llm.requests:
            break
        await asyncio.sleep(0.02)
    r = await db_client.delete(ctx["url"], headers=ctx["headers"])
    assert r.status_code == 204
    await pending
    async with session_factory() as s:
        assert await s.scalar(select(func.count()).select_from(Message)) == 0
        assert await s.scalar(select(func.count()).select_from(LLMUsage)) == 1  # still counted


async def test_citations_survive_rechunking(
    db_client: httpx.AsyncClient,
    ctx: dict[str, Any],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await ask(db_client, ctx, "How does hash_password work?")
    async with session_factory() as s:
        await s.execute(delete(CodeChunk))
        await s.commit()
        citation = (await s.scalars(select(MessageCitation))).one()
        assert citation.chunk_id is None
    shown = (await messages(db_client, ctx))[0]["citations"][0]
    assert shown["path"] == "app/auth.py"
    assert shown["start_line"] >= 1


async def test_daily_token_budget_survives_deletion(
    db_client: httpx.AsyncClient, ctx: dict[str, Any]
) -> None:
    ctx["app"].state.settings = ctx["app"].state.settings.model_copy(
        update={"llm_daily_tokens_per_user": 1000}
    )
    await ask(db_client, ctx, "How does hash_password work?")
    await db_client.delete(ctx["url"], headers=ctx["headers"])
    r = await db_client.post(
        f"{API}/conversations", json={"repository_id": ctx["repo_id"]}, headers=ctx["headers"]
    )
    r = await db_client.post(
        f"{API}/conversations/{r.json()['id']}/messages",
        json={"content": "hash_password?"},
        headers=ctx["headers"],
    )
    assert r.status_code == 429
    assert r.json()["code"] == "token_budget_exceeded"


async def test_questions_are_rate_limited(
    db_client: httpx.AsyncClient, ctx: dict[str, Any]
) -> None:
    ctx["app"].state.settings = ctx["app"].state.settings.model_copy(update={"rl_ask_per_user": 1})
    await ask(db_client, ctx, "hash_password?")
    r = await db_client.post(
        f"{ctx['url']}/messages", json={"content": "again?"}, headers=ctx["headers"]
    )
    assert r.status_code == 429
    assert "Retry-After" in r.headers


async def test_conversations_are_private(db_client: httpx.AsyncClient, ctx: dict[str, Any]) -> None:
    bob = await auth_headers(db_client, "bob@example.com")
    for method, url, body in (
        ("GET", ctx["url"], None),
        ("DELETE", ctx["url"], None),
        ("GET", f"{ctx['url']}/messages", None),
        ("POST", f"{ctx['url']}/messages", {"content": "hi"}),
        ("POST", f"{API}/conversations", {"repository_id": ctx["repo_id"]}),
    ):
        r = await db_client.request(method, url, json=body, headers=bob)
        assert r.status_code == 404, (method, url)
    r = await db_client.get(f"{API}/conversations", headers=bob)
    assert r.json()["items"] == []
    assert ctx["app"].state.llm.requests == []
    assert (await db_client.get(ctx["url"])).status_code == 401


async def test_listing_and_pagination(db_client: httpx.AsyncClient, ctx: dict[str, Any]) -> None:
    r = await db_client.post(
        f"{API}/conversations",
        json={"repository_id": ctx["repo_id"], "title": "Second"},
        headers=ctx["headers"],
    )
    second = r.json()
    assert second["title"] == "Second"
    page = (
        await db_client.get(f"{API}/conversations", params={"limit": 1}, headers=ctx["headers"])
    ).json()
    assert [c["id"] for c in page["items"]] == [second["id"]]
    page = (
        await db_client.get(
            f"{API}/conversations",
            params={"limit": 1, "cursor": page["next_cursor"]},
            headers=ctx["headers"],
        )
    ).json()
    assert [c["id"] for c in page["items"]] == [ctx["conversation"]["id"]]
    assert page["next_cursor"] is None
    r = await db_client.get(
        f"{API}/conversations",
        params={"repository_id": str(uuid.uuid4())},
        headers=ctx["headers"],
    )
    assert r.json()["items"] == []


async def test_validation_and_readiness(
    db_client: httpx.AsyncClient, ctx: dict[str, Any], fake_github: FakeGitHub
) -> None:
    for content in ("", "   ", "x" * 2001, "a\x00b"):
        r = await db_client.post(
            f"{ctx['url']}/messages", json={"content": content}, headers=ctx["headers"]
        )
        assert r.status_code == 422, repr(content)
    fake_github.add("octo/fresh", head=SHA1, tarball=make_tarball({"a.py": b"x = 1\n"}), repo_id=77)
    r = await db_client.post(
        f"{API}/repositories", json={"url": "octo/fresh"}, headers=ctx["headers"]
    )
    r = await db_client.post(
        f"{API}/conversations",
        json={"repository_id": r.json()["repository"]["id"]},
        headers=ctx["headers"],
    )
    assert r.status_code == 409
    assert r.json()["code"] == "repository_not_ready"
