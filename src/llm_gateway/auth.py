"""Caller authentication from headers only, before the body is read (research/03 §1, §5).

* Fail closed: anything but a well-formed, known, active key with a matching MAC is
  401 ``invalid_api_key``, with the same message whatever the reason.
* Malformed keys and bad checksums are refused without touching the store.
* Lookups are cached for ``cache_ttl_s`` (hits and misses, bounded). A cache hit still
  runs the MAC compare, so the cache holds MACs, never raw keys.
* Store lookups for uncached key ids are throttled per client IP, so random key ids
  cannot be turned into a flood of database queries.
* Revocation reaches cached auth within ``cache_ttl_s``; paid calls see it at once,
  because ``gw_open`` rechecks the key in the same statement that holds the budget.
"""

from __future__ import annotations

import logging
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from llm_gateway import keys
from llm_gateway.api.errors import GatewayError
from llm_gateway.config import AuthSettings, env
from llm_gateway.limits.memory import InMemoryTokenBucket
from llm_gateway.store.base import KeyRecord, KeyStore, StoreUnavailable

log = logging.getLogger("llm_gateway.auth")


@dataclass(frozen=True, slots=True)
class Caller:
    team_id: UUID
    api_key_id: UUID
    key_id: str  # public part, safe to log


def _invalid() -> GatewayError:
    return GatewayError(401, "invalid_api_key", "invalid or missing API key")


def load_pepper(settings: AuthSettings) -> bytes:
    """Read the pepper from ``.env``. Raises (without the value) if missing or short."""
    try:
        return keys.check_pepper(env(settings.pepper_env))
    except ValueError:
        raise RuntimeError(
            f"{settings.pepper_env} is missing or shorter than {keys.MIN_PEPPER_CHARS} characters"
        ) from None


class Authenticator:
    def __init__(self, settings: AuthSettings, store: KeyStore, pepper: bytes,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._settings = settings
        self._store = store
        self._pepper = pepper
        self._clock = clock
        self._cache: OrderedDict[str, tuple[float, KeyRecord | None]] = OrderedDict()
        self._lookups = InMemoryTokenBucket(
            rate_per_minute=settings.lookups_per_minute,
            burst=settings.lookup_burst,
            max_keys=settings.cache_max,
            clock=clock,
        )

    async def self_check(self) -> None:
        """Refuse to serve with a pepper that differs from the one keys were made with (F15)."""
        stored = await self._store.pepper_check(self._settings.pepper_version)
        if stored is not None and stored != keys.pepper_check_mac(self._pepper):
            raise RuntimeError(
                f"{self._settings.pepper_env} does not match pepper version "
                f"{self._settings.pepper_version} on record; refusing to start"
            )

    async def _record(self, key_id: str, client_ip: str) -> KeyRecord | None:
        now = self._clock()
        hit = self._cache.get(key_id)
        if hit is not None and hit[0] > now:
            return hit[1]
        decision = await self._lookups.acquire(client_ip)
        if not decision.allowed:
            raise GatewayError(429, "auth_throttled", "too many API key lookups from this client",
                               type_="rate_limit_error", retryable=True,
                               retry_after_s=max(1, int(decision.retry_after_s) + 1))
        try:
            record = await self._store.lookup(key_id)
        except StoreUnavailable:
            # Never extend a cached decision while the store is down: fail closed.
            raise GatewayError(503, "auth_store_unavailable", "the key store is unavailable",
                               type_="server_error", retryable=True, retry_after_s=1) from None
        self._cache[key_id] = (now + self._settings.cache_ttl_s, record)
        self._cache.move_to_end(key_id)
        while len(self._cache) > self._settings.cache_max:
            self._cache.popitem(last=False)
        return record

    async def authenticate(self, authorization: str | None, client_ip: str) -> Caller:
        if not authorization or not authorization.startswith("Bearer "):
            raise _invalid()
        try:
            presented = keys.parse(authorization[len("Bearer "):].strip())
        except keys.KeyFormatError:
            raise _invalid() from None
        record = await self._record(presented.key_id, client_ip)
        # Always one constant-time compare, even for an unknown key id.
        good = keys.verify(self._pepper, presented, record.secret_mac if record else None)
        if not good or record is None:
            raise _invalid()
        if (record.key_env != presented.env or record.key_env != self._settings.key_env
                or record.pepper_version != self._settings.pepper_version):
            raise _invalid()
        if not record.active or (record.expires_at is not None
                                 and record.expires_at <= datetime.now(UTC)):
            raise _invalid()
        return Caller(record.team_id, record.api_key_id, presented.key_id)
