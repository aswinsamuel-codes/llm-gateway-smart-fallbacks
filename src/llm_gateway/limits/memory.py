"""In-process token bucket.

Limits of this backend, by design:

* **Per process.** Each gateway process has its own buckets. Two processes would each
  admit the full rate. Run one worker, or switch to the ``valkey`` backend (v1).
* **Reset on restart.** Buckets live in memory, so a restart refills every bucket.
* **Throughput only.** It never decides about money. Budgets are durable rows in
  PostgreSQL (Milestone 2), and they survive restarts.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from llm_gateway.limits.base import RateDecision, RateLimiter

Clock = Callable[[], float]


@dataclass(slots=True)
class _Bucket:
    tokens: float
    updated: float


class InMemoryTokenBucket(RateLimiter):
    """Classic token bucket: ``burst`` tokens, refilled at ``rate_per_minute / 60`` per second."""

    def __init__(
        self,
        rate_per_minute: int,
        burst: int,
        *,
        max_keys: int = 10_000,
        clock: Clock = time.monotonic,
    ) -> None:
        if rate_per_minute < 1 or burst < 1 or max_keys < 1:
            raise ValueError("rate_per_minute, burst and max_keys must be positive")
        self._rate = rate_per_minute / 60.0
        self._burst = burst
        self._max_keys = max_keys
        self._clock = clock
        self._buckets: dict[str, _Bucket] = {}
        # acquire() never awaits, so one event loop cannot interleave inside it.
        # The lock also makes it safe if the limiter is shared across threads.
        self._lock = threading.Lock()

    def _refill(self, bucket: _Bucket, now: float) -> None:
        elapsed = max(0.0, now - bucket.updated)
        bucket.tokens = min(float(self._burst), bucket.tokens + elapsed * self._rate)
        bucket.updated = now

    def _evict_full(self, now: float) -> None:
        # A full bucket carries no state: dropping it equals starting a new one.
        for key in [k for k, b in self._buckets.items() if self._is_full(b, now)]:
            del self._buckets[key]

    def _is_full(self, bucket: _Bucket, now: float) -> bool:
        return bucket.tokens + max(0.0, now - bucket.updated) * self._rate >= self._burst

    async def acquire(self, key: str, cost: int = 1) -> RateDecision:
        return self.acquire_sync(key, cost)

    def acquire_sync(self, key: str, cost: int = 1) -> RateDecision:
        if cost < 1:
            raise ValueError("cost must be at least 1")
        with self._lock:
            now = self._clock()
            bucket = self._buckets.get(key)
            if bucket is None:
                if len(self._buckets) >= self._max_keys:
                    self._evict_full(now)
                bucket = _Bucket(tokens=float(self._burst), updated=now)
                self._buckets[key] = bucket
            else:
                self._refill(bucket, now)

            if cost > self._burst:
                # Can never pass: callers map this to 400, not 429.
                return RateDecision(False, self._burst, int(bucket.tokens), math.inf, 0.0)

            allowed = bucket.tokens >= cost
            if allowed:
                bucket.tokens -= cost
            retry = 0.0 if allowed else (cost - bucket.tokens) / self._rate
            reset = (self._burst - bucket.tokens) / self._rate
            return RateDecision(allowed, self._burst, int(bucket.tokens), retry, reset)

    def __len__(self) -> int:
        return len(self._buckets)
