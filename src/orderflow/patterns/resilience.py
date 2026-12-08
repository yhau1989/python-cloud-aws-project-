"""Retry with exponential backoff, full jitter and a retry budget.

Full jitter (random between 0 and the capped delay) is used because it spreads a
thundering herd better than equal jitter when many clients fail at once.
"""

from __future__ import annotations

import logging
import random
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TypeVar

T = TypeVar("T")
logger = logging.getLogger(__name__)


class RetryExhausted(RuntimeError):
    def __init__(self, attempts: int, last: BaseException) -> None:
        super().__init__(f"giving up after {attempts} attempts: {last}")
        self.attempts = attempts
        self.last = last


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    attempts: int = 3
    base_delay: float = 0.05
    max_delay: float = 2.0
    retry_on: tuple[type[BaseException], ...] = (ConnectionError, TimeoutError)

    def __post_init__(self) -> None:
        if self.attempts < 1:
            raise ValueError("attempts must be >= 1")
        if self.base_delay < 0:
            raise ValueError("base_delay must be >= 0")

    def delay_for(self, attempt: int, rng: random.Random | None = None) -> float:
        """attempt is 1-based."""
        r = rng or random
        cap = min(self.max_delay, self.base_delay * (2 ** (attempt - 1)))
        return r.uniform(0, cap)


def call_with_retry(
    fn: Callable[[], T],
    policy: RetryPolicy | None = None,
    *,
    sleep: Callable[[float], None] = time.sleep,
    rng: random.Random | None = None,
    on_retry: Callable[[int, BaseException], None] | None = None,
) -> T:
    policy = policy or RetryPolicy()
    last: BaseException | None = None
    for attempt in range(1, policy.attempts + 1):
        try:
            return fn()
        except policy.retry_on as exc:
            last = exc
            if attempt == policy.attempts:
                break
            if on_retry is not None:
                on_retry(attempt, exc)
            sleep(policy.delay_for(attempt, rng))
    assert last is not None
    raise RetryExhausted(policy.attempts, last) from last


def paginate(
    fetch: Callable[[str | None, int], tuple[Sequence[T], str | None]],
    *,
    page_size: int = 100,
    max_pages: int = 1000,
) -> list[T]:
    """Drain a cursor-based API without relying on total counts."""
    out: list[T] = []
    cursor: str | None = None
    for _ in range(max_pages):
        items, cursor = fetch(cursor, page_size)
        out.extend(items)
        if not cursor:
            return out
    logger.warning("pagination stopped at max_pages=%d", max_pages)
    return out
