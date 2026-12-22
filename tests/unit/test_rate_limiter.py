from __future__ import annotations

import asyncio
import math

import pytest

from llm_gateway.config import LimitSettings
from llm_gateway.limits import InMemoryTokenBucket, RateLimiter, build_limiter


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_build_limiter_returns_the_interface():
    limiter = build_limiter(LimitSettings(backend="memory", default_rpm=60, burst=5))
    assert isinstance(limiter, RateLimiter)


def test_burst_then_refuse_with_retry_after():
    clock = FakeClock()
    rl = InMemoryTokenBucket(rate_per_minute=60, burst=3, clock=clock)  # 1 token/s
    assert [rl.acquire_sync("t").allowed for _ in range(3)] == [True] * 3
    refused = rl.acquire_sync("t")
    assert not refused.allowed and refused.remaining == 0
    assert refused.retry_after_s == pytest.approx(1.0)
    assert refused.reset_s == pytest.approx(3.0)


def test_refill_follows_the_injected_clock():
    clock = FakeClock()
    rl = InMemoryTokenBucket(rate_per_minute=60, burst=2, clock=clock)
    rl.acquire_sync("t")
    rl.acquire_sync("t")
    assert not rl.acquire_sync("t").allowed
    clock.now += 0.5
    assert not rl.acquire_sync("t").allowed
    clock.now += 0.5
    assert rl.acquire_sync("t").allowed
    clock.now += 3600  # never refills above the burst
    assert rl.acquire_sync("t").remaining == 1


def test_refused_calls_take_nothing():
    clock = FakeClock()
    rl = InMemoryTokenBucket(rate_per_minute=60, burst=1, clock=clock)
    rl.acquire_sync("t")
    for _ in range(10):
        rl.acquire_sync("t")
    clock.now += 1.0
    assert rl.acquire_sync("t").allowed


def test_keys_are_independent():
    rl = InMemoryTokenBucket(rate_per_minute=60, burst=1, clock=FakeClock())
    assert rl.acquire_sync("a").allowed
    assert rl.acquire_sync("b").allowed
    assert not rl.acquire_sync("a").allowed


def test_cost_above_burst_can_never_pass():
    rl = InMemoryTokenBucket(rate_per_minute=60, burst=2, clock=FakeClock())
    d = rl.acquire_sync("t", cost=3)
    assert not d.allowed and math.isinf(d.retry_after_s)


def test_only_full_buckets_are_evicted():
    clock = FakeClock()
    rl = InMemoryTokenBucket(rate_per_minute=60, burst=1, max_keys=2, clock=clock)
    rl.acquire_sync("busy")
    rl.acquire_sync("other")
    clock.now += 10  # both full again
    rl.acquire_sync("busy")  # busy is now empty
    rl.acquire_sync("new")  # evicts "other" (full), keeps "busy"
    assert not rl.acquire_sync("busy").allowed


def test_concurrent_acquires_admit_exactly_the_burst():
    rl = InMemoryTokenBucket(rate_per_minute=1, burst=10, clock=FakeClock())

    async def run() -> list[bool]:
        results = await asyncio.gather(*(rl.acquire("team") for _ in range(100)))
        return [r.allowed for r in results]

    assert sum(asyncio.run(run())) == 10
