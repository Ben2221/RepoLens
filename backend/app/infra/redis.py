"""Redis client factory (async, used by the API for rate limiting and caching)."""

from __future__ import annotations

from redis.asyncio import Redis

from app.core.config import Settings


def create_redis(settings: Settings) -> Redis:
    return Redis.from_url(
        settings.redis_url,
        decode_responses=True,
        socket_connect_timeout=settings.readiness_timeout_s,
        socket_timeout=settings.readiness_timeout_s,
    )
