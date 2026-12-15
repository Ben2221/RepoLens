"""Streams one answer: LLM events in, client events out, result persisted.

Knows nothing about HTTP or SQL: the caller passes ``save``. That keeps the
failure handling (the hard part) testable without a database.

Guarantees, whatever happens to the model, the client or this code:

* ``save`` is called once with a final status: ``complete``, ``failed`` or
  ``cancelled`` (client went away; tokens were still spent, so usage is kept).
* ``done`` is sent only after the answer is stored.
* The HTTP status is long gone when a failure happens mid-stream, so failures
  are reported as an ``error`` event.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

import anyio

from app.core.logging import get_logger
from app.modules.chunking.tokens import estimate_tokens
from app.modules.rag.citations import CitationFilter
from app.modules.rag.context import Source
from app.modules.rag.llm import (
    LLMError,
    LLMEvent,
    LLMProvider,
    LLMRequest,
    LLMUnavailable,
    TextDelta,
    estimate_request_tokens,
)
from app.modules.rag.prompts import NO_SOURCES_ANSWER

log = get_logger(__name__)

# Stop reasons that mean the answer was cut off.
TRUNCATED = ("max_tokens", "model_context_window_exceeded")


@dataclass(slots=True)
class AnswerResult:
    status: str = "cancelled"  # until proven otherwise
    content: str = ""
    error_code: str | None = None
    stop_reason: str | None = None
    model: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cited: list[str] = field(default_factory=list)
    invalid_citations: int = 0


@dataclass(frozen=True, slots=True)
class ClientEvent:
    name: str  # delta | done | error | ping
    data: dict[str, Any]


Save = Callable[[AnswerResult], Awaitable[None]]


class LLMTimeout(LLMUnavailable):
    code = "llm_timeout"


async def with_heartbeat(
    events: AsyncGenerator[LLMEvent], *, interval_s: float, deadline_s: float
) -> AsyncGenerator[LLMEvent | None]:
    """Yield events, and ``None`` after each quiet ``interval_s``.

    The model can think for a while before its first word. Pings keep proxies
    from closing an idle connection and reveal a client that has gone away.
    ``deadline_s`` bounds the whole answer.

    One task owns the provider stream from start to close, because network
    clients do not support being driven from several tasks. The small queue
    makes a slow reader slow the provider down instead of filling memory.
    """
    queue: asyncio.Queue[LLMEvent | Exception | None] = asyncio.Queue(maxsize=32)

    async def pump() -> None:
        outcome: Exception | None = None
        try:
            async with contextlib.aclosing(events):
                async for event in events:
                    await queue.put(event)
        except Exception as exc:
            outcome = exc
        await queue.put(outcome)  # None: normal end

    end = time.monotonic() + deadline_s
    task = asyncio.create_task(pump())
    try:
        while True:
            remaining = end - time.monotonic()
            if remaining <= 0:
                raise LLMTimeout
            try:
                item = await asyncio.wait_for(queue.get(), min(interval_s, remaining))
            except TimeoutError:
                yield None
                continue
            if item is None:
                return
            if isinstance(item, Exception):
                raise item
            yield item
    finally:
        # Cancelling closes the provider connection: stop paying for tokens
        # nobody reads. Shielded, or a cancelled request would skip the wait.
        task.cancel()
        with anyio.CancelScope(shield=True):
            await asyncio.wait({task})


async def stream_answer(
    request: LLMRequest,
    sources: Sequence[Source],
    llm: LLMProvider,
    save: Save,
    *,
    heartbeat_s: float,
    deadline_s: float,
) -> AsyncGenerator[ClientEvent]:
    result = AnswerResult(model=llm.model if sources else None)
    citations = CitationFilter(s.label for s in sources)
    started = saved = False

    async def finish() -> None:
        nonlocal saved
        saved = True
        result.cited = citations.cited
        result.invalid_citations = citations.invalid
        if started and not result.input_tokens:
            # Stream did not reach its end: no usage report, so estimate.
            # Thinking tokens are invisible here and not counted.
            result.input_tokens = estimate_request_tokens(request)
            result.output_tokens = estimate_tokens(result.content)
        await save(result)

    try:
        if not sources:
            # Nothing to ground an answer in: do not ask the model to invent one.
            result.content, result.status = NO_SOURCES_ANSWER, "complete"
            yield ClientEvent("delta", {"text": NO_SOURCES_ANSWER})
        else:
            started = True
            events = with_heartbeat(
                llm.stream(request), interval_s=heartbeat_s, deadline_s=deadline_s
            )
            async with contextlib.aclosing(events):
                async for event in events:
                    if event is None:
                        yield ClientEvent("ping", {})
                        continue
                    if isinstance(event, TextDelta):
                        text = citations.feed(event.text)
                    else:
                        text = citations.finish()
                        result.stop_reason = event.stop_reason
                        result.model = event.model
                        result.input_tokens = event.input_tokens
                        result.output_tokens = event.output_tokens
                    if text:
                        result.content += text
                        yield ClientEvent("delta", {"text": text})
            if result.stop_reason == "refusal":
                # Text streamed before a refusal must not be used.
                result.content = ""
                citations.cited.clear()
                result.status, result.error_code = "failed", "llm_refused"
            elif result.stop_reason is None or not result.content.strip():
                result.status, result.error_code = "failed", "llm_empty_answer"
            else:
                result.status = "complete"
    except LLMError as exc:
        result.status, result.error_code = "failed", exc.code
    except Exception:
        log.exception("answer_stream_failed")
        result.status, result.error_code = "failed", "internal_error"
    finally:
        # Also reached through cancellation / aclose() when the client leaves.
        # The shield lets the save complete inside a cancelled request.
        if not saved:
            with anyio.CancelScope(shield=True):
                try:
                    await finish()
                except Exception:
                    log.exception("answer_save_failed")
                    result.status, result.error_code = "failed", "internal_error"

    if result.status == "complete":
        yield ClientEvent(
            "done",
            {
                "citations": result.cited,
                "invalid_citations": result.invalid_citations,
                "truncated": result.stop_reason in TRUNCATED,
                "model": result.model,
                "usage": {
                    "input_tokens": result.input_tokens,
                    "output_tokens": result.output_tokens,
                },
            },
        )
    else:
        yield ClientEvent(
            "error",
            {"code": result.error_code, "discard_text": result.error_code == "llm_refused"},
        )
