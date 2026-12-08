"""Token bucket rate limiter with the usual lazy refill.

O(1) memory per key, no background sweeper. ``allow`` is monotonic-clock based so
it is immune to wall clock jumps.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field


@dataclass(slots=True)
class _Bucket:
    tokens: float
    updated_at: float


@dataclass(frozen=True, slots=True)
class RateLimitDecision:
    allowed: bool
    remaining: int
    retry_after_ms: int


class TokenBucketLimiter:
    def __init__(
        self,
        rate_per_second: float,
        burst: int,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if rate_per_second <= 0:
            raise ValueError("rate_per_second must be > 0")
        if burst < 1:
            raise ValueError("burst must be >= 1")
        self.rate = float(rate_per_second)
        self.burst = int(burst)
        self._clock = clock
        self._buckets: dict[str, _Bucket] = {}
        self._lock = threading.Lock()

    def allow(self, key: str, cost: int = 1) -> RateLimitDecision:
        if cost < 1:
            raise ValueError("cost must be >= 1")
        now = self._clock()
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                bucket = _Bucket(tokens=float(self.burst), updated_at=now)
                self._buckets[key] = bucket
            else:
                elapsed = max(0.0, now - bucket.updated_at)
                bucket.tokens = min(self.burst, bucket.tokens + elapsed * self.rate)
                bucket.updated_at = now

            if bucket.tokens >= cost:
                bucket.tokens -= cost
                return RateLimitDecision(True, int(bucket.tokens), 0)

            deficit = cost - bucket.tokens
            retry_ms = int((deficit / self.rate) * 1000) + 1
            return RateLimitDecision(False, 0, retry_ms)

    def sweep(self, idle_seconds: float = 300.0) -> int:
        """Drop buckets that have been idle long enough to be full again."""
        now = self._clock()
        with self._lock:
            stale = [
                key
                for key, bucket in self._buckets.items()
                if now - bucket.updated_at >= idle_seconds
            ]
            for key in stale:
                del self._buckets[key]
            return len(stale)


@dataclass(slots=True)
class FixedWindowCounter:
    """Fallback counter for cases where Redis is unreachable."""

    limit: int
    window_seconds: float
    _windows: dict[str, tuple[int, float]] = field(default_factory=dict)
    _clock: Callable[[], float] = field(default=time.monotonic)

    def hit(self, key: str) -> bool:
        now = self._clock()
        start, count = self._windows.get(key, (int(now // self.window_seconds), 0))
        current = int(now // self.window_seconds)
        if current != start:
            start, count = current, 0
        count += 1
        self._windows[key] = (start, count)
        return count <= self.limit
