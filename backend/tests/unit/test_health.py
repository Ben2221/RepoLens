import asyncio

import httpx
from fastapi import FastAPI

from app.modules.health.router import Probe, get_readiness_probes


async def _ok() -> None:
    return None


async def _fail() -> None:
    raise ConnectionError("down")


async def _hang() -> None:
    await asyncio.sleep(10)


def _use_probes(app: FastAPI, probes: dict[str, Probe]) -> None:
    app.dependency_overrides[get_readiness_probes] = lambda: probes


async def test_live_never_touches_dependencies(client: httpx.AsyncClient) -> None:
    resp = await client.get("/health/live")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


async def test_ready_ok_when_all_probes_pass(app: FastAPI, client: httpx.AsyncClient) -> None:
    _use_probes(app, {"postgres": _ok, "redis": _ok})
    resp = await client.get("/health/ready")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "checks": {"postgres": "ok", "redis": "ok"}}


async def test_ready_503_when_a_probe_fails(app: FastAPI, client: httpx.AsyncClient) -> None:
    _use_probes(app, {"postgres": _ok, "redis": _fail})
    resp = await client.get("/health/ready")
    assert resp.status_code == 503
    assert resp.json()["checks"] == {"postgres": "ok", "redis": "fail"}


async def test_ready_times_out_slow_probe(app: FastAPI, client: httpx.AsyncClient) -> None:
    app.state.settings = app.state.settings.model_copy(update={"readiness_timeout_s": 0.05})
    _use_probes(app, {"postgres": _hang})
    resp = await client.get("/health/ready")
    assert resp.status_code == 503
    assert resp.json()["checks"] == {"postgres": "fail"}
