"""Cache and distributed rate-limit tests.

The Redis client is replaced by a fake that can be told to fail; what matters is
the degradation behaviour, not the wire protocol.
"""

from __future__ import annotations

import pytest

from orderflow.patterns.circuit_breaker import BreakerConfig, CircuitBreaker
from orderflow.storage.redis_cache import CachedOrderReader, RedisCache, RedisRateLimiter

BREAKER = BreakerConfig(failure_threshold=2, recovery_timeout=0.01)


class FakeRedis:
    def __init__(self) -> None:
        self.data: dict[str, str] = {}
        self.ttls: dict[str, int] = {}
        self.fail = False
        self.calls: list[str] = []

    def _guard(self) -> None:
        if self.fail:
            raise ConnectionError("redis is down")

    def get(self, key: str) -> str | None:
        self.calls.append("get")
        self._guard()
        return self.data.get(key)

    def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.calls.append("set")
        self._guard()
        self.data[key] = value
        if ex is not None:
            self.ttls[key] = ex

    def delete(self, *keys: str) -> int:
        self.calls.append("delete")
        self._guard()
        removed = 0
        for key in keys:
            if self.data.pop(key, None) is not None:
                removed += 1
        return removed

    def pipeline(self) -> FakePipeline:
        self.calls.append("pipeline")
        self._guard()
        return FakePipeline(self)

    def register_script(self, _script: str) -> FakeScript:
        return FakeScript(self)


class FakePipeline:
    def __init__(self, redis: FakeRedis) -> None:
        self._redis = redis
        self._ops: list[tuple[str, str]] = []

    def incr(self, key: str) -> FakePipeline:
        self._ops.append(("incr", key))
        return self

    def expire(self, key: str, ttl: int) -> FakePipeline:
        self._redis.ttls[key] = ttl
        return self

    def execute(self) -> list[int]:
        results = []
        for op, key in self._ops:
            if op == "incr":
                current = int(self._redis.data.get(key, "0")) + 1
                self._redis.data[key] = str(current)
                results.append(current)
        return results


class FakeScript:
    def __init__(self, redis: FakeRedis) -> None:
        self._redis = redis
        self._tokens: dict[str, float] = {}

    def __call__(self, *, keys: list[str], args: list[float]) -> list[int]:
        self._redis._guard()
        rate, burst, cost = float(args[0]), int(args[1]), int(args[2])
        key = keys[0]
        tokens = self._tokens.get(key, float(burst))
        if tokens >= cost:
            self._tokens[key] = tokens - cost
            return [1, int(tokens - cost), 0]
        return [0, int(tokens), int((cost - tokens) / rate * 1000)]


class TestRedisCache:
    def test_set_then_get(self) -> None:
        cache = RedisCache(FakeRedis())
        cache.set("k", "v", 30)
        assert cache.get("k") == "v"

    def test_get_miss_returns_none(self) -> None:
        assert RedisCache(FakeRedis()).get("absent") is None

    def test_l1_serves_without_touching_redis(self) -> None:
        client = FakeRedis()
        cache = RedisCache(client)
        cache.set("k", "v", 30)
        client.calls.clear()

        assert cache.get("k") == "v"
        assert client.calls == []

    def test_ttl_is_forwarded(self) -> None:
        client = FakeRedis()
        RedisCache(client).set("k", "v", 45)
        assert client.ttls["k"] == 45

    def test_degrades_to_l1_when_redis_dies(self) -> None:
        client = FakeRedis()
        cache = RedisCache(client, breaker=CircuitBreaker("redis", BREAKER))
        cache.set("warm", "v", 30)

        client.fail = True
        assert cache.get("warm") == "v"
        assert cache.get("cold") is None
        assert cache.degraded is True

    def test_set_survives_redis_failure(self) -> None:
        client = FakeRedis()
        client.fail = True
        cache = RedisCache(client, breaker=CircuitBreaker("redis", BREAKER))

        cache.set("k", "v", 30)

        assert cache.get("k") == "v"
        assert cache.degraded is True

    def test_delete_clears_l1_and_redis(self) -> None:
        client = FakeRedis()
        cache = RedisCache(client)
        cache.set("k", "v", 30)
        assert cache.delete("k") == 1
        assert cache.get("k") is None

    def test_delete_of_empty_list_is_a_noop(self) -> None:
        client = FakeRedis()
        assert RedisCache(client).delete() == 0
        assert client.calls == []

    def test_incr_uses_pipeline(self) -> None:
        client = FakeRedis()
        cache = RedisCache(client)
        assert cache.incr("counter", 60) == 1
        assert cache.incr("counter", 60) == 2
        assert client.ttls["counter"] == 60

    def test_incr_raises_when_degraded(self) -> None:
        # incr is used for quotas: silently returning 1 would let traffic through.
        client = FakeRedis()
        client.fail = True
        cache = RedisCache(client, breaker=CircuitBreaker("redis", BREAKER))
        with pytest.raises((ConnectionError, OSError)):
            cache.incr("counter", 60)

    def test_bytes_values_are_decoded(self) -> None:
        client = FakeRedis()
        client.data["k"] = b"bytes-value"  # type: ignore[assignment]
        cache = RedisCache(client)
        assert cache.get("k") == "bytes-value"


class TestCachedOrderReader:
    def test_cache_aside_avoids_second_load(self) -> None:
        loads = []

        def load(order_id: str) -> str:
            loads.append(order_id)
            return f"order-{order_id}"

        reader = CachedOrderReader(RedisCache(FakeRedis()), load, ttl_seconds=60)
        assert reader.get("abc") == "order-abc"
        assert reader.get("abc") == "order-abc"
        assert loads == ["abc"]

    def test_invalidate_forces_reload(self) -> None:
        loads = []

        def load(order_id: str) -> str:
            loads.append(order_id)
            return f"order-{order_id}"

        reader = CachedOrderReader(RedisCache(FakeRedis()), load, ttl_seconds=60)
        reader.get("abc")
        reader.invalidate("abc")
        reader.get("abc")
        assert loads == ["abc", "abc"]

    def test_cache_key_is_versioned(self) -> None:
        assert CachedOrderReader.key("abc") == "order:v1:abc"


class TestRedisRateLimiter:
    def make(self, client: FakeRedis | None = None) -> RedisRateLimiter:
        return RedisRateLimiter(
            client or FakeRedis(),
            rate_per_second=1.0,
            burst=2,
            breaker=CircuitBreaker("rl", BREAKER),
        )

    def test_allows_up_to_burst(self) -> None:
        limiter = self.make()
        assert limiter.allow("k").allowed is True
        assert limiter.allow("k").allowed is True
        assert limiter.allow("k").allowed is False

    def test_reports_retry_after(self) -> None:
        limiter = self.make()
        limiter.allow("k")
        limiter.allow("k")
        decision = limiter.allow("k")
        assert decision.retry_after_ms > 0

    def test_keys_are_independent(self) -> None:
        limiter = self.make()
        assert limiter.allow("a").allowed is True
        assert limiter.allow("b").allowed is True

    def test_falls_back_to_local_bucket_when_redis_down(self) -> None:
        client = FakeRedis()
        limiter = self.make(client)
        client.fail = True

        results = [limiter.allow("k").allowed for _ in range(3)]

        assert results[0] is True
        assert results[1] is True
        assert results[2] is False
