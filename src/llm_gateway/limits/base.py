"""The rate-limiter interface the proxy depends on.

The request path calls only :meth:`RateLimiter.acquire`. Any backend that implements
this class can be swapped in through :func:`llm_gateway.limits.build_limiter` without
touching the proxy:

* ``memory`` (Milestone 1): :class:`~llm_gateway.limits.memory.InMemoryTokenBucket`.
* ``valkey`` (v1): token buckets as Lua scripts in Valkey/Redis, shared by all workers.

What a rate limiter is NOT: a budget. Rate limits only protect throughput. Money
(spend, budgets, reservations) is owned by the PostgreSQL ledger from Milestone 2 on,
and no limiter backend ever approves spending.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class RateDecision:
    """Outcome of one :meth:`RateLimiter.acquire` call."""

    allowed: bool
    limit: int
    """Bucket size (burst), for the ``x-ratelimit-limit-requests`` header."""
    remaining: int
    """Whole tokens left after this call."""
    retry_after_s: float
    """Seconds until ``cost`` tokens are available; 0 when allowed."""
    reset_s: float
    """Seconds until the bucket is full again."""


class RateLimiter(ABC):
    """Admits or refuses work for a caller key.

    Implementations must be safe to call concurrently from many requests, and
    ``acquire`` must be atomic per key: check and take happen as one step.
    """

    @abstractmethod
    async def acquire(self, key: str, cost: int = 1) -> RateDecision:
        """Take ``cost`` tokens from ``key``'s bucket, or refuse without taking any."""

    async def aclose(self) -> None:  # noqa: B027 - optional hook, default does nothing
        """Release connections or other resources. The in-memory backend has none."""
