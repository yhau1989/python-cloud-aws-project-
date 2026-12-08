"""LRU cache on OrderedDict, plus a consistent hash ring.

The LRU is used as an in-process L1 in front of Redis; the hash ring is used to
pick a Redis shard (and, in the batch job, a reducer) for a given key.
"""

from __future__ import annotations

import bisect
import hashlib
from collections import OrderedDict
from collections.abc import Callable, Hashable, Iterator
from typing import Generic, TypeVar

K = TypeVar("K", bound=Hashable)
V = TypeVar("V")
N = TypeVar("N", bound=Hashable)


class LRUCache(Generic[K, V]):
    def __init__(self, capacity: int) -> None:
        if capacity < 1:
            raise ValueError("capacity must be >= 1")
        self.capacity = capacity
        self._data: OrderedDict[K, V] = OrderedDict()
        self.hits = 0
        self.misses = 0

    def get(self, key: K) -> V | None:
        if key not in self._data:
            self.misses += 1
            return None
        self._data.move_to_end(key)
        self.hits += 1
        return self._data[key]

    def put(self, key: K, value: V) -> None:
        if key in self._data:
            self._data.move_to_end(key)
        self._data[key] = value
        if len(self._data) > self.capacity:
            self._data.popitem(last=False)

    def get_or_compute(self, key: K, factory: Callable[[K], V]) -> V:
        existing = self.get(key)
        if existing is not None:
            return existing
        value = factory(key)
        self.put(key, value)
        return value

    def invalidate(self, key: K) -> bool:
        return self._data.pop(key, None) is not None

    def clear(self) -> None:
        self._data.clear()

    def __len__(self) -> int:
        return len(self._data)

    def __contains__(self, key: object) -> bool:
        return key in self._data

    def __iter__(self) -> Iterator[K]:
        return iter(self._data)

    @property
    def hit_ratio(self) -> float:
        total = self.hits + self.misses
        return self.hits / total if total else 0.0


class HashRing(Generic[N]):
    """Consistent hashing with virtual nodes.

    With ``vnodes`` replicas per node, key churn when a node joins/leaves is
    bounded to roughly 1/n of the keyspace.
    """

    def __init__(self, nodes: list[N] | None = None, vnodes: int = 150) -> None:
        if vnodes < 1:
            raise ValueError("vnodes must be >= 1")
        self.vnodes = vnodes
        self._ring: dict[int, N] = {}
        self._hashes: list[int] = []
        for node in nodes or []:
            self.add_node(node)

    @staticmethod
    def _hash(key: str) -> int:
        return int.from_bytes(hashlib.blake2b(key.encode(), digest_size=8).digest(), "big")

    def add_node(self, node: N) -> None:
        for i in range(self.vnodes):
            point = self._hash(f"{node!s}:{i}")
            self._ring[point] = node
            bisect.insort(self._hashes, point)

    def remove_node(self, node: N) -> None:
        for i in range(self.vnodes):
            point = self._hash(f"{node!s}:{i}")
            if self._ring.pop(point, None) is not None:
                self._hashes.pop(bisect.bisect_left(self._hashes, point))

    def get(self, key: str) -> N | None:
        if not self._hashes:
            return None
        point = self._hash(key)
        idx = bisect.bisect_left(self._hashes, point)
        if idx == len(self._hashes):
            idx = 0
        return self._ring[self._hashes[idx]]

    @property
    def nodes(self) -> set[N]:
        return set(self._ring.values())

    def distribution(self, keys: list[str]) -> dict[N, int]:
        counts: dict[N, int] = {}
        for key in keys:
            node = self.get(key)
            if node is not None:
                counts[node] = counts.get(node, 0) + 1
        return counts
