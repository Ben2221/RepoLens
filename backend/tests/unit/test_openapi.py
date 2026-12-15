"""The schema behind /docs and the frontend's generated types."""

from __future__ import annotations

import httpx


async def test_schema_is_served_and_describes_the_answer_stream(client: httpx.AsyncClient) -> None:
    r = await client.get("/openapi.json")
    assert r.status_code == 200
    ask = r.json()["paths"]["/api/v1/conversations/{conversation_id}/messages"]["post"]
    assert "text/event-stream" in ask["responses"]["200"]["content"]
