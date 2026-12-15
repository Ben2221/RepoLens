"""Streaming one answer: every way it can end, without a database or network."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
from collections.abc import AsyncGenerator
from typing import Any

import anthropic
import httpx2
import pytest
from starlette.requests import ClientDisconnect

from app.core.config import Settings
from app.modules.conversations.service import PendingAnswer
from app.modules.conversations.sse import AnswerResponse, encode_event
from app.modules.rag.answer import AnswerResult, ClientEvent, stream_answer
from app.modules.rag.context import Source
from app.modules.rag.llm import (
    AnthropicLLM,
    FakeLLM,
    LLMError,
    LLMEvent,
    LLMRequest,
    LLMUnavailable,
    StreamEnd,
    TextDelta,
    create_llm,
)
from app.modules.rag.prompts import NO_SOURCES_ANSWER, ChatTurn, build_messages
from tests.fakes import ScriptedLLM

SOURCES = [
    Source("C1", 11, "app/a.py", 1, 5, "File: app/a.py\nSymbol: f (function)", "def f(): ..."),
    Source("C2", 12, "app/b.py", 7, 9, "File: app/b.py", "y = 2"),
]
REQUEST = LLMRequest("system", build_messages("What does f do?", SOURCES, []), 1000)
END = StreamEnd("end_turn", "test-model", 100, 20)


class Saved(list[AnswerResult]):
    async def __call__(self, result: AnswerResult) -> None:
        self.append(result)


def start(
    llm: Any, saved: Any, sources: list[Source] = SOURCES, **kw: float
) -> AsyncGenerator[ClientEvent]:
    return stream_answer(
        REQUEST,
        sources,
        llm,
        saved,
        heartbeat_s=kw.get("heartbeat_s", 5),
        deadline_s=kw.get("deadline_s", 5),
    )


async def collect(llm: Any, **kw: Any) -> tuple[list[ClientEvent], AnswerResult]:
    saved = Saved()
    events = [e async for e in start(llm, saved, **kw)]
    assert len(saved) == 1  # exactly once, however it ended
    return events, saved[0]


def text_of(events: list[ClientEvent]) -> str:
    return "".join(e.data["text"] for e in events if e.name == "delta")


async def test_complete_answer_with_citations() -> None:
    llm = ScriptedLLM(["f does nothing [C", "1]. See [C8].", END])
    events, result = await collect(llm)
    assert text_of(events) == "f does nothing [C1]. See."
    assert events[-1].name == "done"
    assert events[-1].data == {
        "citations": ["C1"],
        "invalid_citations": 1,
        "truncated": False,
        "model": "test-model",
        "usage": {"input_tokens": 100, "output_tokens": 20},
    }
    assert result.status == "complete"
    assert result.content == "f does nothing [C1]. See."
    assert llm.closed


async def test_fake_llm_cites_its_sources() -> None:
    events, result = await collect(FakeLLM())
    assert events[-1].data["citations"] == ["C1", "C2"]
    assert "`app/a.py` [C1]" in result.content


async def test_no_sources_answers_without_the_model() -> None:
    llm = ScriptedLLM([AssertionError("must not be called")])
    events, result = await collect(llm, sources=[])
    assert text_of(events) == NO_SOURCES_ANSWER
    assert [e.name for e in events] == ["delta", "done"]
    assert result.model is None
    assert result.input_tokens == result.output_tokens == 0


async def test_output_limit_is_reported_as_truncated() -> None:
    events, result = await collect(ScriptedLLM(["partial", StreamEnd("max_tokens", "m", 9, 9)]))
    assert events[-1].data["truncated"] is True
    assert result.status == "complete"


async def test_refusal_discards_partial_text() -> None:
    events, result = await collect(ScriptedLLM(["some [C1] text", StreamEnd("refusal", "m", 9, 3)]))
    assert events[-1] == ClientEvent("error", {"code": "llm_refused", "discard_text": True})
    assert (result.status, result.content, result.cited) == ("failed", "", [])
    assert result.output_tokens == 3  # still billed


@pytest.mark.parametrize(
    ("script", "code"),
    [
        (["part", LLMUnavailable()], "llm_unavailable"),
        ([LLMError()], "llm_error"),
        (["part", RuntimeError("secret detail")], "internal_error"),
        ([END], "llm_empty_answer"),
        (["part"], "llm_empty_answer"),  # provider stream ended without a final event
    ],
)
async def test_failures_become_an_error_event(script: list[Any], code: str) -> None:
    events, result = await collect(ScriptedLLM(script))
    assert events[-1] == ClientEvent("error", {"code": code, "discard_text": False})
    assert (result.status, result.error_code) == ("failed", code)


async def test_interrupted_answer_estimates_its_usage() -> None:
    _, result = await collect(ScriptedLLM(["some words here", LLMUnavailable()]))
    assert result.content == "some words here"
    assert result.input_tokens > 0
    assert result.output_tokens > 0


async def test_heartbeats_while_the_model_thinks() -> None:
    events, result = await collect(ScriptedLLM([0.08, "ok", END]), heartbeat_s=0.02)
    names = [e.name for e in events]
    assert names[0] == "ping"
    assert names[-2:] == ["delta", "done"]
    assert result.status == "complete"


async def test_deadline_stops_the_model() -> None:
    llm = ScriptedLLM(["a", 60.0, END])
    events, result = await collect(llm, heartbeat_s=0.02, deadline_s=0.06)
    assert events[-1].data["code"] == "llm_timeout"
    assert result.content == "a"
    assert llm.closed


async def test_client_leaving_keeps_the_partial_answer() -> None:
    llm, saved = ScriptedLLM(["first [C1] ", "x", 60.0, END]), Saved()
    stream = start(llm, saved)
    assert (await anext(stream)).name == "delta"
    await stream.aclose()
    assert saved[0].status == "cancelled"
    assert saved[0].cited == ["C1"]
    assert saved[0].input_tokens > 0
    assert llm.closed


async def test_cancelled_request_still_saves() -> None:
    llm, saved = ScriptedLLM(["first", 60.0, END]), Saved()

    async def read() -> None:
        async for _ in start(llm, saved):
            pass

    task = asyncio.create_task(read())
    await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [r.status for r in saved] == ["cancelled"]
    assert llm.closed


async def test_failed_save_is_not_reported_as_done() -> None:
    async def broken(_: AnswerResult) -> None:
        raise RuntimeError("database down")

    events = [e async for e in start(ScriptedLLM(["ok", END]), broken)]
    assert events[-1] == ClientEvent("error", {"code": "internal_error", "discard_text": False})


# --- HTTP response --------------------------------------------------------------------------


def test_sse_encoding() -> None:
    encoded = encode_event(ClientEvent("delta", {"text": 'a\n\n"é"'}))
    event, data, *rest = encoded.split("\n")
    assert event == "event: delta"
    assert json.loads(data.removeprefix("data: ")) == {"text": 'a\n\n"é"'}
    assert rest == ["", ""]
    assert encode_event(ClientEvent("ping", {})) == ": ping\n\n"


@pytest.mark.parametrize("spec_version", ["2.3", "2.4"])  # Starlette has a code path for each
@pytest.mark.parametrize("fail_on_send", [0, 1, 2])  # headers, "start" event, first delta
async def test_disconnect_finishes_the_answer(spec_version: str, fail_on_send: int) -> None:
    llm, saved = ScriptedLLM(["first", 60.0, END]), Saved()
    answer = PendingAnswer({"message_id": "m"}, start(llm, saved), saved)
    gone = asyncio.Event()
    sent = 0

    async def send(_: Any) -> None:
        nonlocal sent
        if sent == fail_on_send:
            gone.set()
            if spec_version == "2.4":
                raise OSError("client disconnected")
            await asyncio.sleep(60)  # cancelled by the disconnect listener
        sent += 1

    async def receive() -> dict[str, str]:
        await gone.wait()
        return {"type": "http.disconnect"}

    scope = {"type": "http", "asgi": {"spec_version": spec_version}}
    with contextlib.suppress(ClientDisconnect):
        await asyncio.wait_for(AnswerResponse(answer)(scope, receive, send), timeout=5)
    assert [r.status for r in saved] == ["cancelled"]


# --- Claude ----------------------------------------------------------------------------------


def sse(*events: dict[str, Any]) -> bytes:
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


def message_events(stop_reason: str, usage: dict[str, Any]) -> bytes:
    return sse(
        {
            "type": "message_start",
            "message": {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": "claude-opus-5-5",
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 50, "output_tokens": 1},
            },
        },
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": "Hello"},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": " [C1]"},
        },
        {"type": "content_block_stop", "index": 0},
        {
            "type": "message_delta",
            "delta": {"stop_reason": stop_reason, "stop_sequence": None},
            "usage": usage,
        },
        {"type": "message_stop"},
    )


def claude(handler: Any, **kw: Any) -> AnthropicLLM:
    client = anthropic.AsyncAnthropic(
        api_key="test-key",
        max_retries=0,
        http_client=anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler)),
    )
    return AnthropicLLM(client, model=kw.pop("model", "claude-opus-5-5"), effort="medium", **kw)


async def drain(llm: AnthropicLLM) -> list[LLMEvent]:
    request = LLMRequest("be brief", [ChatTurn("user", "hi")], 1234)
    return [e async for e in llm.stream(request)]


async def test_claude_request_and_stream() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=message_events("end_turn", {"output_tokens": 7}),
        )

    events = await drain(claude(handler))
    assert events == [
        TextDelta("Hello"),
        TextDelta(" [C1]"),
        StreamEnd("end_turn", "claude-opus-5-5", 50, 7),
    ]
    body = json.loads(seen[0].content)
    assert body["model"] == "claude-opus-5-5"
    assert body["max_tokens"] == 1234
    assert body["system"] == "be brief"
    assert body["messages"] == [{"role": "user", "content": "hi"}]
    assert body["output_config"] == {"effort": "medium"}
    assert body["fallbacks"] == "default"
    assert "server-side-fallback-2026-07-01" in seen[0].headers["anthropic-beta"]
    # Rejected by current models:
    assert not {"temperature", "top_p", "top_k"} & body.keys()


async def test_claude_fallback_can_be_turned_off() -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        bodies.append(json.loads(request.content))
        return httpx2.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=message_events("end_turn", {"output_tokens": 7}),
        )

    await drain(claude(handler, refusal_fallback=False))
    await drain(claude(handler, model="claude-haiku-5-5"))
    assert all("fallbacks" not in b for b in bodies)


async def test_claude_usage_counts_every_attempt() -> None:
    attempt = {"cache_creation_input_tokens": 0, "cache_read_input_tokens": 5}
    usage = {
        "output_tokens": 7,
        "iterations": [
            {"type": "message", "input_tokens": 50, "output_tokens": 2, **attempt},
            {
                "type": "fallback_message",
                "model": "claude-opus-4-8",
                "input_tokens": 50,
                "output_tokens": 7,
                **attempt,
            },
        ],
    }

    def handler(_: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=message_events("end_turn", usage),
        )

    end = (await drain(claude(handler)))[-1]
    assert isinstance(end, StreamEnd)
    assert (end.input_tokens, end.output_tokens) == (110, 9)


@pytest.mark.parametrize(
    ("status", "error"),
    [(400, LLMError), (401, LLMError), (429, LLMUnavailable), (529, LLMUnavailable)],
)
async def test_claude_http_errors(status: int, error: type[LLMError]) -> None:
    def handler(_: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            status, json={"type": "error", "error": {"type": "x", "message": "detail"}}
        )

    with pytest.raises(LLMError) as caught:
        await drain(claude(handler))
    assert type(caught.value) is error


async def test_claude_network_and_mid_stream_errors() -> None:
    def no_network(_: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("no route")

    with pytest.raises(LLMUnavailable):
        await drain(claude(no_network))

    start_event = message_events("end_turn", {"output_tokens": 1}).split(b"\n\n")[0] + b"\n\n"
    overloaded = sse({"type": "error", "error": {"type": "overloaded_error", "message": "busy"}})

    def mid_stream(_: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200, headers={"content-type": "text/event-stream"}, content=start_event + overloaded
        )

    with pytest.raises(LLMUnavailable):
        await drain(claude(mid_stream))


def test_provider_selection(settings: Settings) -> None:
    assert isinstance(create_llm(settings), FakeLLM)
    with_key = Settings(
        _env_file=None,  # type: ignore[call-arg]
        llm_provider="anthropic",
        anthropic_api_key="sk-test-key",
    )
    llm = create_llm(with_key)
    assert isinstance(llm, AnthropicLLM)
    assert llm.model == "claude-opus-5-5"
    assert "sk-test-key" not in repr(with_key)


def test_missing_claude_credentials_stop_the_app_at_startup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    for name in [n for n in os.environ if n.startswith("ANTHROPIC_")]:
        monkeypatch.delenv(name)
    for name in ("HOME", "USERPROFILE", "APPDATA", "XDG_CONFIG_HOME"):
        monkeypatch.setenv(name, str(tmp_path))
    settings = Settings(_env_file=None, llm_provider="anthropic")  # type: ignore[call-arg]
    with pytest.raises(RuntimeError, match="ant auth login"):
        create_llm(settings)
