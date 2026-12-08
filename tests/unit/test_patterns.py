"""Tests for the reusable primitives. These are the bits most likely to be
reused elsewhere, so they get the most adversarial tests."""

from __future__ import annotations

import random

import pytest

from orderflow.patterns.circuit_breaker import BreakerConfig, CircuitBreaker, CircuitOpen, State
from orderflow.patterns.rate_limit import FixedWindowCounter, TokenBucketLimiter
from orderflow.patterns.resilience import RetryExhausted, RetryPolicy, call_with_retry, paginate
from orderflow.patterns.structures import HashRing, LRUCache


class FakeClock:
    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


class TestLRUCache:
    def test_evicts_least_recently_used(self) -> None:
        cache: LRUCache[str, int] = LRUCache(2)
        cache.put("a", 1)
        cache.put("b", 2)
        cache.get("a")  # a is now most recently used
        cache.put("c", 3)
        assert "b" not in cache
        assert cache.get("a") == 1
        assert cache.get("c") == 3

    def test_hit_ratio(self) -> None:
        cache: LRUCache[str, int] = LRUCache(2)
        cache.put("a", 1)
        cache.get("a")
        cache.get("missing")
        assert cache.hit_ratio == pytest.approx(0.5)

    def test_get_or_compute_calls_factory_once(self) -> None:
        calls = []
        cache: LRUCache[str, str] = LRUCache(4)

        def factory(key: str) -> str:
            calls.append(key)
            return key.upper()

        assert cache.get_or_compute("x", factory) == "X"
        assert cache.get_or_compute("x", factory) == "X"
        assert calls == ["x"]

    def test_capacity_must_be_positive(self) -> None:
        with pytest.raises(ValueError):
            LRUCache(0)


class TestHashRing:
    def test_same_key_maps_to_same_node(self) -> None:
        ring: HashRing[str] = HashRing(["node-a", "node-b", "node-c"])
        first = ring.get("order-123")
        for _ in range(50):
            assert ring.get("order-123") == first

    def test_distribution_is_reasonably_even(self) -> None:
        nodes = ["a", "b", "c", "d"]
        ring: HashRing[str] = HashRing(nodes)
        counts = ring.distribution([f"key-{i}" for i in range(4000)])
        assert set(counts) == set(nodes)
        for count in counts.values():
            # ±40% of the even split is a loose but meaningful bound with 150 vnodes.
            assert 700 < count < 1300

    def test_adding_a_node_moves_only_a_fraction_of_keys(self) -> None:
        keys = [f"key-{i}" for i in range(2000)]
        ring: HashRing[str] = HashRing(["a", "b", "c"])
        before = {key: ring.get(key) for key in keys}
        ring.add_node("d")
        moved = sum(1 for key in keys if ring.get(key) != before[key])
        assert moved < len(keys) * 0.40

    def test_removing_a_node_only_remaps_its_keys(self) -> None:
        keys = [f"key-{i}" for i in range(1000)]
        ring: HashRing[str] = HashRing(["a", "b", "c"])
        before = {key: ring.get(key) for key in keys}
        ring.remove_node("b")
        moved = [key for key in keys if ring.get(key) != before[key]]
        assert all(before[key] == "b" for key in moved)

    def test_empty_ring_returns_none(self) -> None:
        assert HashRing[str]().get("anything") is None


class TestCircuitBreaker:
    def test_opens_after_threshold(self) -> None:
        breaker = CircuitBreaker("test", BreakerConfig(failure_threshold=2, recovery_timeout=10))

        def boom() -> None:
            raise ConnectionError("down")

        for _ in range(2):
            with pytest.raises(ConnectionError):
                breaker.call(boom)
        assert breaker.state is State.OPEN
        with pytest.raises(CircuitOpen):
            breaker.call(lambda: "ok")

    def test_half_open_after_recovery_window(self) -> None:
        clock = FakeClock()
        breaker = CircuitBreaker(
            "test", BreakerConfig(failure_threshold=1, recovery_timeout=5), clock=clock
        )
        with pytest.raises(ConnectionError):
            breaker.call(lambda: (_ for _ in ()).throw(ConnectionError()))
        assert breaker.state is State.OPEN
        clock.advance(6)
        assert breaker.state is State.HALF_OPEN
        assert breaker.call(lambda: "recovered") == "recovered"
        assert breaker.state is State.CLOSED

    def test_failure_in_half_open_reopens(self) -> None:
        clock = FakeClock()
        breaker = CircuitBreaker(
            "test", BreakerConfig(failure_threshold=1, recovery_timeout=5), clock=clock
        )
        with pytest.raises(ConnectionError):
            breaker.call(lambda: (_ for _ in ()).throw(ConnectionError()))
        clock.advance(6)
        with pytest.raises(ConnectionError):
            breaker.call(lambda: (_ for _ in ()).throw(ConnectionError()))
        assert breaker.state is State.OPEN

    def test_success_resets_failure_count(self) -> None:
        breaker = CircuitBreaker("test", BreakerConfig(failure_threshold=3))
        for _ in range(2):
            with pytest.raises(ValueError):
                breaker.call(lambda: (_ for _ in ()).throw(ValueError()))
        breaker.call(lambda: "fine")
        for _ in range(2):
            with pytest.raises(ValueError):
                breaker.call(lambda: (_ for _ in ()).throw(ValueError()))
        assert breaker.state is State.CLOSED


class TestTokenBucket:
    def test_burst_then_block(self) -> None:
        clock = FakeClock()
        limiter = TokenBucketLimiter(rate_per_second=1, burst=3, clock=clock)
        for _ in range(3):
            assert limiter.allow("k").allowed
        decision = limiter.allow("k")
        assert not decision.allowed
        assert decision.retry_after_ms >= 1000

    def test_refills_over_time(self) -> None:
        clock = FakeClock()
        limiter = TokenBucketLimiter(rate_per_second=2, burst=2, clock=clock)
        assert limiter.allow("k").allowed
        assert limiter.allow("k").allowed
        assert not limiter.allow("k").allowed
        clock.advance(0.5)
        assert limiter.allow("k").allowed

    def test_buckets_are_independent(self) -> None:
        clock = FakeClock()
        limiter = TokenBucketLimiter(rate_per_second=1, burst=1, clock=clock)
        assert limiter.allow("a").allowed
        assert not limiter.allow("a").allowed
        assert limiter.allow("b").allowed

    def test_sweep_drops_idle_buckets(self) -> None:
        clock = FakeClock()
        limiter = TokenBucketLimiter(rate_per_second=1, burst=1, clock=clock)
        limiter.allow("k")
        clock.advance(400)
        assert limiter.sweep(idle_seconds=300) == 1

    def test_fixed_window_counter(self) -> None:
        clock = FakeClock()
        counter = FixedWindowCounter(limit=2, window_seconds=10, _clock=clock)
        assert counter.hit("k")
        assert counter.hit("k")
        assert not counter.hit("k")
        clock.advance(11)
        assert counter.hit("k")


class TestRetry:
    def test_returns_first_success(self) -> None:
        assert call_with_retry(lambda: 7, RetryPolicy(attempts=3)) == 7

    def test_retries_transient_then_succeeds(self) -> None:
        attempts = {"n": 0}

        def flaky() -> str:
            attempts["n"] += 1
            if attempts["n"] < 3:
                raise ConnectionError("transient")
            return "ok"

        result = call_with_retry(flaky, RetryPolicy(attempts=3, base_delay=0), sleep=lambda _: None)
        assert result == "ok"
        assert attempts["n"] == 3

    def test_exhausts_and_reraises(self) -> None:
        def always_fails() -> None:
            raise TimeoutError("nope")

        with pytest.raises(RetryExhausted) as exc_info:
            call_with_retry(
                always_fails, RetryPolicy(attempts=2, base_delay=0), sleep=lambda _: None
            )
        assert exc_info.value.attempts == 2
        assert isinstance(exc_info.value.last, TimeoutError)

    def test_non_retryable_error_propagates_immediately(self) -> None:
        def bad_request() -> None:
            raise ValueError("do not retry")

        with pytest.raises(ValueError):
            call_with_retry(bad_request, RetryPolicy(attempts=5, base_delay=0))

    def test_backoff_is_capped_and_jittered(self) -> None:
        policy = RetryPolicy(attempts=10, base_delay=0.1, max_delay=1.0)
        rng = random.Random(42)
        delays = [policy.delay_for(attempt, rng) for attempt in range(1, 10)]
        assert all(0 <= delay <= 1.0 for delay in delays)
        assert len(set(delays)) > 1


class TestPaginate:
    def test_drains_cursor_pages(self) -> None:
        pages = {None: (["a", "b"], "c2"), "c2": (["c"], None)}

        def fetch(cursor: str | None, size: int) -> tuple[list[str], str | None]:
            return pages[cursor]

        assert paginate(fetch, page_size=2) == ["a", "b", "c"]

    def test_stops_at_max_pages(self) -> None:
        def fetch(cursor: str | None, size: int) -> tuple[list[str], str | None]:
            return ["x"], "always-more"

        assert len(paginate(fetch, page_size=1, max_pages=3)) == 3
