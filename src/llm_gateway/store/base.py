"""Storage interfaces the proxy depends on. PostgreSQL implements them (``postgres.py``).

The proxy imports only these names, so the store can be swapped or wrapped without
touching request handling, the same way ``limits.RateLimiter`` is.
"""

from __future__ import annotations

import abc
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID


class StoreUnavailable(Exception):
    """The store could not answer in time. Paid calls fail closed with 503."""


@dataclass(frozen=True, slots=True)
class KeyRecord:
    """What auth needs about one key. Never holds the raw key."""

    api_key_id: UUID
    team_id: UUID
    key_env: str
    secret_mac: bytes = field(repr=False)
    pepper_version: int
    expires_at: datetime | None
    active: bool  # not revoked and team active, as of the lookup


@dataclass(frozen=True, slots=True)
class OpenResult:
    ok: bool
    reason: str | None  # key_inactive, budget_exceeded, no_budget
    blocked_by: UUID | None = None


@dataclass(frozen=True, slots=True)
class Attempt:
    attempt_no: int
    provider: str
    upstream_model: str
    input_price_micro: int
    output_price_micro: int
    outcome: str
    http_status: int | None
    input_tokens: int | None
    output_tokens: int | None
    usage_source: str
    cost_micro: int
    duration_ms: int

    def as_json(self) -> dict[str, Any]:
        return asdict(self)


class KeyStore(abc.ABC):
    @abc.abstractmethod
    async def lookup(self, key_id: str) -> KeyRecord | None:
        """Return the key with this public id, or None. Raises StoreUnavailable."""

    @abc.abstractmethod
    async def pepper_check(self, version: int) -> bytes | None:
        """Return the stored check MAC for a pepper version, if any."""


class Ledger(abc.ABC):
    @abc.abstractmethod
    async def open(self, request_id: UUID, team_id: UUID, api_key_id: UUID, route: str,
                   streaming: bool, ttl_s: int, hold_micro: int) -> OpenResult:
        """Insert the ledger row and hold the budget, atomically. Raises StoreUnavailable."""

    @abc.abstractmethod
    async def settle(self, request_id: UUID, state: str, cost_micro: int, usage_source: str,
                     error_code: str | None, attempts: list[Attempt]) -> bool:
        """Settle once. False if already settled. Raises StoreUnavailable."""


class Store(KeyStore, Ledger):
    @abc.abstractmethod
    async def aclose(self) -> None: ...
