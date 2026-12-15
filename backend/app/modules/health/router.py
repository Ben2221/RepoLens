"""Liveness and readiness probes.

* ``/health/live``  -- "is the process up?" Never touches dependencies. If it
  fails, an orchestrator should restart the container.
* ``/health/ready`` -- "can this instance serve traffic?" Checks Postgres and
  Redis with a timeout. If it fails, a load balancer should stop routing here,
  but restarting would not help (the dependency is what is down).

Conflating the two is a classic mistake: a DB outage would make every API
container restart in a loop.

These live outside ``/api/v1`` on purpose: they are infrastructure endpoints,
not part of the versioned public API.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request, Response, status
from pydantic import BaseModel
from sqlalchemy import text

from app.core.logging import get_logger

router = APIRouter(prefix="/health", tags=["health"])
log = get_logger(__name__)

Probe = Callable[[], Awaitable[None]]


class LiveResponse(BaseModel):
    status: Literal["ok"] = "ok"


class ReadyResponse(BaseModel):
    status: Literal["ok", "unavailable"]
    checks: dict[str, Literal["ok", "fail"]]


def get_readiness_probes(request: Request) -> dict[str, Probe]:
    """Dependency so tests can substitute fake probes."""
    engine = request.app.state.engine
    redis = request.app.state.redis

    async def check_postgres() -> None:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))

    async def check_redis() -> None:
        await redis.ping()

    return {"postgres": check_postgres, "redis": check_redis}


@router.get("/live", response_model=LiveResponse)
async def live() -> LiveResponse:
    return LiveResponse()


@router.get(
    "/ready",
    response_model=ReadyResponse,
    responses={503: {"model": ReadyResponse}},
)
async def ready(
    request: Request,
    response: Response,
    probes: Annotated[dict[str, Probe], Depends(get_readiness_probes)],
) -> ReadyResponse:
    timeout = request.app.state.settings.readiness_timeout_s

    async def run(name: str, probe: Probe) -> tuple[str, bool]:
        try:
            await asyncio.wait_for(probe(), timeout=timeout)
            return name, True
        except Exception as exc:  # any failure means "not ready"
            log.warning("readiness_probe_failed", probe=name, error=type(exc).__name__)
            return name, False

    # Run probes concurrently: total latency = slowest probe, not the sum.
    results = await asyncio.gather(*(run(n, p) for n, p in probes.items()))
    checks: dict[str, Literal["ok", "fail"]] = {n: "ok" if ok else "fail" for n, ok in results}
    all_ok = all(ok for _, ok in results)
    if not all_ok:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return ReadyResponse(status="ok" if all_ok else "unavailable", checks=checks)
