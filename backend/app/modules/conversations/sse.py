"""Server-Sent Events over a POST response.

Browsers' ``EventSource`` only does GET and cannot send an Authorization
header, so clients read this with ``fetch`` and a stream reader. The format is
still standard SSE.
"""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator

import anyio
from starlette.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from app.modules.conversations.service import PendingAnswer
from app.modules.rag.answer import ClientEvent


def encode_event(event: ClientEvent) -> str:
    if event.name == "ping":
        return ": ping\n\n"  # a comment: SSE parsers ignore it
    # json.dumps escapes newlines, so the data always fits one line.
    return f"event: {event.name}\ndata: {json.dumps(event.data, ensure_ascii=False)}\n\n"


async def _encode(events: AsyncGenerator[ClientEvent]) -> AsyncGenerator[str]:
    async for event in events:
        yield encode_event(event)


class AnswerResponse(StreamingResponse):
    """Makes sure an answer is finished in the database however the response ends.

    When a client disconnects, Starlette just stops reading the body. Python
    would close the suspended generators at some later garbage collection;
    here they are closed right away, which stops the model and saves the
    partial answer.
    """

    media_type = "text/event-stream"

    def __init__(self, answer: PendingAnswer) -> None:
        super().__init__(
            _encode(answer.events()),
            headers={
                "Cache-Control": "no-store",
                "X-Accel-Buffering": "no",  # nginx: pass events on immediately
            },
        )
        self._answer = answer

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                await self._answer.close()
