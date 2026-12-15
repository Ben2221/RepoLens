"""The Ollama provider against a mocked server."""

from __future__ import annotations

import json
from collections.abc import Callable

import httpx
import pytest

from app.core.config import Settings
from app.modules.rag.llm import (
    LLMError,
    LLMEvent,
    LLMRequest,
    LLMUnavailable,
    OllamaLLM,
    StreamEnd,
    TextDelta,
    create_llm,
    create_ollama_client,
)
from app.modules.rag.prompts import ChatTurn

Handler = Callable[[httpx.Request], httpx.Response]


def lines(*events: dict[str, object]) -> bytes:
    return b"".join(json.dumps(e).encode() + b"\n" for e in events)


def piece(text: str) -> dict[str, object]:
    return {"message": {"role": "assistant", "content": text}, "done": False}


def end(reason: str = "stop") -> dict[str, object]:
    return {
        "message": {"role": "assistant", "content": ""},
        "done": True,
        "done_reason": reason,
        "prompt_eval_count": 50,
        "eval_count": 7,
    }


async def drain(handler: Handler) -> list[LLMEvent]:
    client = httpx.AsyncClient(
        base_url="http://ollama.test", transport=httpx.MockTransport(handler)
    )
    llm = OllamaLLM(client, model="tiny:1b", context_tokens=4096)
    request = LLMRequest("be brief", [ChatTurn("user", "hi")], 1234)
    try:
        return [e async for e in llm.stream(request)]
    finally:
        await llm.close()


async def test_request_and_stream() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        thinking = {"message": {"role": "assistant", "content": "", "thinking": "hmm"}}
        return httpx.Response(200, content=lines(thinking, piece("Hello"), piece(" [C1]"), end()))

    assert await drain(handler) == [
        TextDelta("Hello"),
        TextDelta(" [C1]"),
        StreamEnd("end_turn", "ollama/tiny:1b", 50, 7),
    ]
    assert seen[0].url == "http://ollama.test/api/chat"
    body = json.loads(seen[0].content)
    assert body["model"] == "tiny:1b"
    assert body["messages"] == [
        {"role": "system", "content": "be brief"},
        {"role": "user", "content": "hi"},
    ]
    assert body["options"] == {"num_ctx": 4096, "num_predict": 1234}
    # Never answer from a prompt that was silently cut.
    assert body["truncate"] is False
    assert body["shift"] is False


async def test_answer_cut_off_by_the_limit() -> None:
    events = await drain(lambda _: httpx.Response(200, content=lines(piece("a"), end("length"))))
    assert events[-1] == StreamEnd("max_tokens", "ollama/tiny:1b", 50, 7)


def refused(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("refused", request=request)


@pytest.mark.parametrize(
    ("handler", "error"),
    [
        (refused, LLMUnavailable),
        (lambda _: httpx.Response(503, json={"error": "busy"}), LLMUnavailable),
        (lambda _: httpx.Response(404, json={"error": "model not found"}), LLMError),
        (lambda _: httpx.Response(400, json={"error": "prompt too long"}), LLMError),
        (lambda _: httpx.Response(200, content=lines(piece("a"), {"error": "x"})), LLMUnavailable),
        (lambda _: httpx.Response(200, content=lines(piece("a"))), LLMUnavailable),
        (lambda _: httpx.Response(200, content=b"<html>"), LLMError),
    ],
    ids=["not-running", "busy", "no-model", "too-long", "mid-stream", "ended-early", "not-ollama"],
)
async def test_failures(handler: Handler, error: type[LLMError]) -> None:
    with pytest.raises(LLMError) as caught:
        await drain(handler)
    assert type(caught.value) is error


async def test_selection_and_client() -> None:
    settings = Settings(_env_file=None, llm_provider="ollama")  # type: ignore[call-arg]
    llm = create_llm(settings)
    assert isinstance(llm, OllamaLLM)
    assert llm.model == "ollama/qwen2.5-coder:1.5b"
    await llm.close()
    async with create_ollama_client(settings) as client:
        assert str(client.base_url).startswith("http://localhost:11434")
        assert client.timeout.read is None  # a CPU may read the prompt for minutes
        assert client.timeout.connect == 5.0


def test_address_must_be_http() -> None:
    with pytest.raises(ValueError, match="ollama_url"):
        Settings(_env_file=None, ollama_url="localhost:11434")  # type: ignore[call-arg]
