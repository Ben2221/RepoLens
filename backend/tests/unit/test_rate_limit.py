import asyncio
from typing import Any

import fakeredis
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from app.core.errors import RateLimitedError
from app.infra.rate_limit import RateLimiter


@pytest.fixture
def limiter(fake_redis: fakeredis.FakeAsyncRedis) -> RateLimiter:
    return RateLimiter(fake_redis)


async def test_allows_up_to_limit_then_blocks(limiter: RateLimiter) -> None:
    results = [await limiter.hit("k", limit=3, window_s=60) for _ in range(4)]
    assert [r.allowed for r in results] == [True, True, True, False]
    assert [r.remaining for r in results[:3]] == [2, 1, 0]
    assert 1 <= results[3].retry_after_s <= 60


async def test_keys_are_independent(limiter: RateLimiter) -> None:
    assert (await limiter.hit("a", limit=1, window_s=60)).allowed
    assert not (await limiter.hit("a", limit=1, window_s=60)).allowed
    assert (await limiter.hit("b", limit=1, window_s=60)).allowed


async def test_window_slides(limiter: RateLimiter) -> None:
    assert (await limiter.hit("w", limit=1, window_s=0.2)).allowed
    assert not (await limiter.hit("w", limit=1, window_s=0.2)).allowed
    await asyncio.sleep(0.3)
    assert (await limiter.hit("w", limit=1, window_s=0.2)).allowed


async def test_concurrent_hits_never_exceed_limit(limiter: RateLimiter) -> None:
    results = await asyncio.gather(*(limiter.hit("c", limit=5, window_s=60) for _ in range(50)))
    assert sum(r.allowed for r in results) == 5


async def test_enforce_raises_with_retry_after(limiter: RateLimiter) -> None:
    await limiter.enforce("e", limit=1, window_s=30)
    with pytest.raises(RateLimitedError) as info:
        await limiter.enforce("e", limit=1, window_s=30)
    assert info.value.headers is not None
    assert 1 <= int(info.value.headers["Retry-After"]) <= 30


async def test_disabled_limiter_always_allows(fake_redis: fakeredis.FakeAsyncRedis) -> None:
    limiter = RateLimiter(fake_redis, enabled=False)
    assert all([(await limiter.hit("d", limit=1, window_s=60)).allowed for _ in range(5)])


async def test_fails_open_when_redis_down(
    limiter: RateLimiter, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*_a: Any, **_k: Any) -> None:
        raise RedisConnectionError("down")

    monkeypatch.setattr(limiter, "_script", broken)
    assert (await limiter.hit("x", limit=1, window_s=60)).allowed
