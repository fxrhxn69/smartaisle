"""Fixed-window rate limiting and lockouts on Redis."""

from __future__ import annotations

from dataclasses import dataclass

from redis.asyncio import Redis


@dataclass(frozen=True)
class Limit:
    key: str
    limit: int
    window_s: int


class RateLimiter:
    def __init__(self, redis: Redis) -> None:
        self._r = redis

    async def hit(self, limit: Limit) -> tuple[bool, int]:
        """Count one hit. Returns (allowed, retry_after_seconds)."""
        k = f"rl:{limit.key}"
        pipe = self._r.pipeline()
        pipe.incr(k)
        pipe.ttl(k)
        count, ttl = await pipe.execute()
        if ttl is None or int(ttl) < 0:
            await self._r.expire(k, limit.window_s)
            ttl = limit.window_s
        return int(count) <= limit.limit, int(ttl)

    async def check_all(self, limits: list[Limit]) -> tuple[bool, int]:
        worst = 0
        ok = True
        for lim in limits:
            allowed, ttl = await self.hit(lim)
            if not allowed:
                ok = False
                worst = max(worst, ttl)
        return ok, worst

    async def lock(self, key: str, seconds: int) -> None:
        await self._r.set(f"lock:{key}", "1", ex=seconds)

    async def locked_for(self, key: str) -> int:
        ttl = await self._r.ttl(f"lock:{key}")
        return int(ttl) if ttl and int(ttl) > 0 else 0

    async def incr_failures(self, key: str, window_s: int) -> int:
        k = f"fail:{key}"
        n = int(await self._r.incr(k))
        if n == 1:
            await self._r.expire(k, window_s)
        return n

    async def clear_failures(self, key: str) -> None:
        await self._r.delete(f"fail:{key}")
