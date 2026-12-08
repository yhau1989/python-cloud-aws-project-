"""ElastiCache/Redis adapters.

Two things live here:

* ``RedisCache``      — a tiny cache client interface used by ``CachedOrderReader``.
* ``RedisRateLimiter``— distributed token bucket, implemented as a Lua script so
  the read-modify-write is atomic across API instances.

Both degrade to local implementations when Redis is down: an order API that keeps
serving stale reads for a minute beats an order API that returns 500s.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any

from orderflow.patterns.circuit_breaker import CircuitBreaker, CircuitOpen
from orderflow.patterns.rate_limit import RateLimitDecision, TokenBucketLimiter
from orderflow.patterns.structures import LRUCache

logger = logging.getLogger(__name__)

TOKEN_BUCKET_LUA = """
local key      = KEYS[1]
local rate     = tonumber(ARGV[1])
local burst    = tonumber(ARGV[2])
local cost     = tonumber(ARGV[3])
local now_ms   = tonumber(ARGV[4])

local data = redis.call('HMGET', key, 'tokens', 'ts')
local tokens = tonumber(data[1])
local ts     = tonumber(data[2])

if tokens == nil then
  tokens = burst
  ts = now_ms
end

local elapsed = math.max(0, now_ms - ts) / 1000.0
tokens = math.min(burst, tokens + elapsed * rate)

local allowed = 0
local retry_ms = 0
if tokens >= cost then
  tokens = tokens - cost
  allowed = 1
else
  retry_ms = math.ceil((cost - tokens) / rate * 1000)
end

redis.call('HSET', key, 'tokens', tokens, 'ts', now_ms)
redis.call('PEXPIRE', key, math.ceil(burst / rate * 1000) + 1000)
return {allowed, math.floor(tokens), retry_ms}
"""


class RedisCache:
    """L2 cache with an in-process L1 in front of it."""

    def __init__(
        self,
        client: Any,
        *,
        local_capacity: int = 2048,
        breaker: CircuitBreaker | None = None,
    ) -> None:
        self._client = client
        self._l1: LRUCache[str, str] = LRUCache(local_capacity)
        self._breaker = breaker or CircuitBreaker("redis")
        self.degraded = False

    def get(self, key: str) -> str | None:
        local = self._l1.get(key)
        if local is not None:
            return local
        try:
            value = self._breaker.call(lambda: self._client.get(key))
        except (CircuitOpen, ConnectionError, TimeoutError, OSError) as exc:
            self._mark_degraded(exc)
            return None
        if value is None:
            return None
        if isinstance(value, bytes):
            value = value.decode()
        self._l1.put(key, value)
        return value

    def set(self, key: str, value: str, ttl_seconds: int) -> None:
        self._l1.put(key, value)
        try:
            self._breaker.call(lambda: self._client.set(key, value, ex=max(1, ttl_seconds)))
        except (CircuitOpen, ConnectionError, TimeoutError, OSError) as exc:
            self._mark_degraded(exc)

    def delete(self, *keys: str) -> int:
        for key in keys:
            self._l1.invalidate(key)
        if not keys:
            return 0
        try:
            return int(self._breaker.call(lambda: self._client.delete(*keys)))
        except (CircuitOpen, ConnectionError, TimeoutError, OSError) as exc:
            self._mark_degraded(exc)
            return 0

    def incr(self, key: str, ttl_seconds: int) -> int:
        def _do() -> int:
            pipe = self._client.pipeline()
            pipe.incr(key)
            pipe.expire(key, ttl_seconds)
            return int(pipe.execute()[0])

        try:
            return int(self._breaker.call(_do))
        except (CircuitOpen, ConnectionError, TimeoutError, OSError) as exc:
            self._mark_degraded(exc)
            raise

    def _mark_degraded(self, exc: BaseException) -> None:
        if not self.degraded:
            logger.warning("redis degraded, serving from L1 only: %s", exc)
        self.degraded = True

    @property
    def local_hit_ratio(self) -> float:
        return self._l1.hit_ratio


class RedisRateLimiter:
    def __init__(
        self,
        client: Any,
        rate_per_second: float,
        burst: int,
        *,
        breaker: CircuitBreaker | None = None,
        fallback: TokenBucketLimiter | None = None,
    ) -> None:
        self._client = client
        self._rate = float(rate_per_second)
        self._burst = int(burst)
        self._script = client.register_script(TOKEN_BUCKET_LUA)
        self._breaker = breaker or CircuitBreaker("redis-limiter")
        self._fallback = fallback or TokenBucketLimiter(rate_per_second, burst)
        self._lock = threading.Lock()

    def allow(self, key: str, cost: int = 1) -> RateLimitDecision:
        now_ms = int(time.time() * 1000)
        try:
            allowed, remaining, retry_ms = self._breaker.call(
                lambda: self._script(
                    keys=[f"rl:{key}"], args=[self._rate, self._burst, cost, now_ms]
                )
            )
        except (CircuitOpen, ConnectionError, TimeoutError, OSError):
            logger.debug("redis limiter unavailable, using in-process bucket")
            return self._fallback.allow(key, cost)
        return RateLimitDecision(bool(allowed), int(remaining), int(retry_ms))


class CachedOrderReader:
    """Cache-aside reader around the DynamoDB repository."""

    def __init__(
        self,
        cache: RedisCache,
        load: Callable[[str], str],
        *,
        ttl_seconds: int = 60,
    ) -> None:
        self._cache = cache
        self._load = load
        self._ttl = ttl_seconds

    @staticmethod
    def key(order_id: str) -> str:
        return f"order:v1:{order_id}"

    def get(self, order_id: str) -> str | None:
        key = self.key(order_id)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        value = self._load(order_id)
        self._cache.set(key, value, self._ttl)
        return value

    def invalidate(self, order_id: str) -> None:
        self._cache.delete(self.key(order_id))
