"""Distributed rate limiting on Redis (sliding-window log).

Algorithm choice
----------------
* Fixed window (INCR + EXPIRE): cheapest, but allows 2x the limit in a burst
  straddling a window boundary (limit at 0:59 and again at 1:00).
* Token bucket / GCRA: smooth, O(1) memory, ideal for high-volume API limits.
* **Sliding-window log** (chosen): a sorted set of request timestamps per key.
  Exact -- never more than ``limit`` requests in any ``window`` -- at the cost of
  O(limit) memory per key. Our limits protect auth endpoints and are small
  (5-60), so exactness is worth more than the memory.

Atomicity
---------
"Count, then add" from the application would race: two API instances could
both read count=4 and both admit request #5 and #6. The whole check runs as a
Lua script, which Redis executes atomically. The script reads Redis's own
clock (``TIME``) so API hosts with skewed clocks still agree.

Failure policy
--------------
If Redis is unreachable the limiter **fails open** (allows the request and
logs an error). Rationale: Redis is not on the critical path for correctness,
and failing closed would turn a cache outage into a full login outage. This is
a deliberate availability-over-strictness trade-off, revisited if abuse occurs.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from fastapi import Request
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.errors import RateLimitedError
from app.core.logging import get_logger

log = get_logger(__name__)

_SLIDING_WINDOW_LUA = """
local key = KEYS[1]
local window_ms = tonumber(ARGV[1])
local limit = tonumber(ARGV[2])
local member = ARGV[3]
local t = redis.call('TIME')
local now_ms = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)

redis.call('ZREMRANGEBYSCORE', key, '-inf', now_ms - window_ms)
local count = redis.call('ZCARD', key)
if count < limit then
  redis.call('ZADD', key, now_ms, member)
  redis.call('PEXPIRE', key, window_ms)
  return {1, limit - count - 1, 0}
end
local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
local retry_ms = tonumber(oldest[2]) + window_ms - now_ms
return {0, 0, retry_ms}
"""


@dataclass(frozen=True, slots=True)
class RateLimitResult:
    allowed: bool
    remaining: int
    retry_after_s: int


class RateLimiter:
    def __init__(self, redis: Redis, *, prefix: str = "rl", enabled: bool = True) -> None:
        self._redis = redis
        self._prefix = prefix
        self._enabled = enabled
        self._script = redis.register_script(_SLIDING_WINDOW_LUA)

    async def hit(self, key: str, *, limit: int, window_s: float) -> RateLimitResult:
        if not self._enabled:
            return RateLimitResult(True, limit, 0)
        window_ms = int(window_s * 1000)
        try:
            raw: Any = await self._script(
                keys=[f"{self._prefix}:{key}"],
                args=[window_ms, limit, uuid.uuid4().hex],
            )
        except RedisError as exc:
            log.error("rate_limiter_unavailable", error=type(exc).__name__, key=key)
            return RateLimitResult(True, limit, 0)
        allowed, remaining, retry_ms = (int(x) for x in raw)
        retry_after_s = max(1, -(-retry_ms // 1000)) if not allowed else 0  # ceil division
        return RateLimitResult(bool(allowed), remaining, retry_after_s)

    async def enforce(self, key: str, *, limit: int, window_s: float) -> None:
        result = await self.hit(key, limit=limit, window_s=window_s)
        if not result.allowed:
            raise RateLimitedError(
                "Too many requests, retry later",
                headers={"Retry-After": str(result.retry_after_s)},
            )


def client_ip(request: Request) -> str:
    # Behind a reverse proxy, uvicorn's --proxy-headers (with a restricted
    # --forwarded-allow-ips) rewrites request.client from X-Forwarded-For.
    # We never parse X-Forwarded-For ourselves: it is client-controlled.
    return request.client.host if request.client else "unknown"


def get_rate_limiter(request: Request) -> RateLimiter:
    limiter: RateLimiter = request.app.state.rate_limiter
    return limiter


def limit_by_ip(
    scope: str, *, limit: Callable[[Request], int], window_s: float
) -> Callable[[Request], Awaitable[None]]:
    """Build a FastAPI dependency that limits an endpoint per client IP."""

    async def dependency(request: Request) -> None:
        limiter = get_rate_limiter(request)
        await limiter.enforce(
            f"{scope}:ip:{client_ip(request)}", limit=limit(request), window_s=window_s
        )

    return dependency
