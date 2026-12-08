"""Circuit breaker.

Three states, half-open admits a single probe so recovery is detected without
re-flooding a dependency that is still down.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import TypeVar

T = TypeVar("T")


class State(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitOpen(RuntimeError):
    def __init__(self, name: str) -> None:
        super().__init__(f"circuit '{name}' is open")
        self.name = name


@dataclass(frozen=True, slots=True)
class BreakerConfig:
    failure_threshold: int = 5
    recovery_timeout: float = 30.0
    half_open_max_calls: int = 1

    def __post_init__(self) -> None:
        if self.failure_threshold < 1:
            raise ValueError("failure_threshold must be >= 1")
        if self.recovery_timeout <= 0:
            raise ValueError("recovery_timeout must be > 0")


class CircuitBreaker:
    def __init__(
        self,
        name: str,
        config: BreakerConfig | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.name = name
        self.config = config or BreakerConfig()
        self._clock = clock
        self._lock = threading.Lock()
        self._state = State.CLOSED
        self._failures = 0
        self._opened_at = 0.0
        self._half_open_inflight = 0

    @property
    def state(self) -> State:
        with self._lock:
            self._maybe_half_open()
            return self._state

    def _maybe_half_open(self) -> None:
        if self._state is State.OPEN and (
            self._clock() - self._opened_at >= self.config.recovery_timeout
        ):
            self._state = State.HALF_OPEN
            self._half_open_inflight = 0

    def call(self, fn: Callable[[], T]) -> T:
        with self._lock:
            self._maybe_half_open()
            if self._state is State.OPEN:
                raise CircuitOpen(self.name)
            if self._state is State.HALF_OPEN:
                if self._half_open_inflight >= self.config.half_open_max_calls:
                    raise CircuitOpen(self.name)
                self._half_open_inflight += 1
        try:
            result = fn()
        except Exception:
            self._on_failure()
            raise
        self._on_success()
        return result

    def _on_success(self) -> None:
        with self._lock:
            self._failures = 0
            self._state = State.CLOSED
            self._half_open_inflight = 0

    def _on_failure(self) -> None:
        with self._lock:
            if self._state is State.HALF_OPEN:
                self._trip()
                return
            self._failures += 1
            if self._failures >= self.config.failure_threshold:
                self._trip()

    def _trip(self) -> None:
        self._state = State.OPEN
        self._opened_at = self._clock()
        self._half_open_inflight = 0
