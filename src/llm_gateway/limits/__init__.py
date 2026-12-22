"""Rate limiting. The proxy imports only :class:`RateLimiter` and :func:`build_limiter`."""

from llm_gateway.config import LimitSettings
from llm_gateway.limits.base import RateDecision, RateLimiter
from llm_gateway.limits.memory import InMemoryTokenBucket

__all__ = ["InMemoryTokenBucket", "RateDecision", "RateLimiter", "build_limiter"]


def build_limiter(settings: LimitSettings) -> RateLimiter:
    """Pick the backend named by ``limits.backend``. ``valkey`` is added in v1."""
    if settings.backend == "memory":
        return InMemoryTokenBucket(
            settings.default_rpm, settings.burst, max_keys=settings.max_keys
        )
    raise ValueError(f"unknown limits.backend {settings.backend!r}")
