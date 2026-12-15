import re

import httpx
import pytest

HEX32 = re.compile(r"^[0-9a-f]{32}$")


async def test_generates_request_id_when_absent(client: httpx.AsyncClient) -> None:
    resp = await client.get("/health/live")
    assert HEX32.match(resp.headers["x-request-id"])


async def test_propagates_safe_client_request_id(client: httpx.AsyncClient) -> None:
    resp = await client.get("/health/live", headers={"X-Request-ID": "abc-123_def.4"})
    assert resp.headers["x-request-id"] == "abc-123_def.4"


@pytest.mark.parametrize(
    "unsafe",
    ["has space", "x" * 65, "semi;colon", "<script>"],
)
async def test_replaces_unsafe_request_id(client: httpx.AsyncClient, unsafe: str) -> None:
    resp = await client.get("/health/live", headers={"X-Request-ID": unsafe})
    assert resp.headers["x-request-id"] != unsafe
    assert HEX32.match(resp.headers["x-request-id"])


async def test_each_request_gets_distinct_id(client: httpx.AsyncClient) -> None:
    ids = {(await client.get("/health/live")).headers["x-request-id"] for _ in range(5)}
    assert len(ids) == 5


async def test_cors_preflight_allows_configured_origin(client: httpx.AsyncClient) -> None:
    resp = await client.options(
        "/health/live",
        headers={"Origin": "http://localhost:5173", "Access-Control-Request-Method": "GET"},
    )
    assert resp.status_code == 200
    assert resp.headers["access-control-allow-origin"] == "http://localhost:5173"


async def test_cors_rejects_unknown_origin(client: httpx.AsyncClient) -> None:
    resp = await client.options(
        "/health/live",
        headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "GET"},
    )
    assert "access-control-allow-origin" not in resp.headers
