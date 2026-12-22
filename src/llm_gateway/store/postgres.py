"""PostgreSQL 18 implementation of the store (research/02 §5, ADR-003).

* The serving process connects as ``gw_app``, which may only read keys and call
  ``gw_open`` / ``gw_settle``. Migrations and admin commands connect as ``gw_owner``.
* No connection or transaction is held across an upstream call: ``open`` and
  ``settle`` each borrow a connection for one short transaction.
* Connection loss, timeouts and server shutdown become :class:`StoreUnavailable`
  (the proxy fails closed with 503). Any other database error is a bug and propagates.
* Passwords come from ``config.env()`` and are never logged or put in an error.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

import asyncpg

from llm_gateway.config import DatabaseSettings, env
from llm_gateway.store.base import Attempt, KeyRecord, OpenResult, Store, StoreUnavailable

log = logging.getLogger("llm_gateway.store")

APP_ROLE = "gw_app"
OWNER_ROLE = "gw_owner"

# SQLSTATE classes that mean "the database is not answering", not "the query is wrong":
# 08 connection exception, 53 insufficient resources, 57 operator intervention
# (includes 57014 statement timeout and 57P01 admin shutdown).
_UNAVAILABLE_CLASSES = {"08", "53", "57"}


def is_unavailable(exc: BaseException) -> bool:
    if isinstance(exc, (OSError, TimeoutError, asyncpg.InterfaceError)):
        return True
    state = getattr(exc, "sqlstate", None)
    return isinstance(state, str) and state[:2] in _UNAVAILABLE_CLASSES


def _password(settings: DatabaseSettings, role: str) -> str:
    name = settings.app_password_env if role == APP_ROLE else settings.owner_password_env
    value = env(name)
    if not value:
        raise RuntimeError(f"database password for role {role} is not set: put {name} in .env")
    return value


def connect_kwargs(settings: DatabaseSettings, role: str) -> dict[str, Any]:
    return {
        "host": settings.host,
        "port": settings.port,
        "database": settings.name,
        "user": role,
        "password": _password(settings, role),
        "timeout": settings.connect_timeout_ms / 1000,
        "command_timeout": settings.statement_timeout_ms / 1000 + 1,
        "server_settings": {
            "application_name": "llm-gateway",
            "statement_timeout": str(settings.statement_timeout_ms),
            "idle_in_transaction_session_timeout": str(settings.statement_timeout_ms * 2),
            # Required: the budget UPDATE relies on READ COMMITTED re-evaluation.
            "default_transaction_isolation": "read committed",
            "TimeZone": "UTC",
        },
    }


async def connect(settings: DatabaseSettings, role: str = OWNER_ROLE) -> asyncpg.Connection:
    """One connection, for migrations, admin commands and tests."""
    return await asyncpg.connect(**connect_kwargs(settings, role))


class _Refused(Exception):
    def __init__(self, result: OpenResult) -> None:
        self.result = result


class PostgresStore(Store):
    def __init__(self, settings: DatabaseSettings, pool: asyncpg.Pool) -> None:
        self._settings = settings
        self._pool = pool

    @classmethod
    async def create(cls, settings: DatabaseSettings) -> PostgresStore:
        # min_size=0: no connection is opened until first use.
        pool = await asyncpg.create_pool(
            min_size=0, max_size=settings.pool_max, **connect_kwargs(settings, APP_ROLE)
        )
        return cls(settings, pool)

    @asynccontextmanager
    async def _conn(self) -> AsyncIterator[asyncpg.Connection]:
        try:
            async with self._pool.acquire(timeout=self._settings.connect_timeout_ms / 1000) as conn:
                yield conn
        except _Refused:
            raise
        except Exception as exc:
            if is_unavailable(exc):
                log.warning("database unavailable kind=%s", type(exc).__name__)
                raise StoreUnavailable from None
            raise

    async def lookup(self, key_id: str) -> KeyRecord | None:
        async with self._conn() as conn:
            row = await conn.fetchrow(
                """SELECT k.id, k.team_id, k.key_env, k.secret_mac, k.pepper_version,
                          k.expires_at, (k.revoked_at IS NULL AND t.status = 'active') AS active
                     FROM api_keys k JOIN teams t ON t.id = k.team_id
                    WHERE k.key_id = $1""",
                key_id,
            )
        if row is None:
            return None
        return KeyRecord(row["id"], row["team_id"], row["key_env"], bytes(row["secret_mac"]),
                         row["pepper_version"], row["expires_at"], row["active"])

    async def pepper_check(self, version: int) -> bytes | None:
        async with self._conn() as conn:
            value = await conn.fetchval(
                "SELECT check_mac FROM pepper_checks WHERE version = $1", version
            )
        return bytes(value) if value is not None else None

    async def open(self, request_id: UUID, team_id: UUID, api_key_id: UUID, route: str,
                   streaming: bool, ttl_s: int, hold_micro: int) -> OpenResult:
        try:
            async with self._conn() as conn, conn.transaction():
                row = await conn.fetchrow(
                    "SELECT ok, reason, blocked_by FROM gw_open($1, $2, $3, $4, $5, $6, $7)",
                    request_id, team_id, api_key_id, route, streaming, ttl_s, hold_micro,
                )
                result = OpenResult(row["ok"], row["reason"], row["blocked_by"])
                if not result.ok:
                    # Roll back: undoes the ledger row and any hold on earlier budgets.
                    raise _Refused(result)
        except _Refused as refused:
            return refused.result
        return result

    async def settle(self, request_id: UUID, state: str, cost_micro: int, usage_source: str,
                     error_code: str | None, attempts: list[Attempt]) -> bool:
        payload = json.dumps([a.as_json() for a in attempts])
        async with self._conn() as conn, conn.transaction():
            return bool(await conn.fetchval(
                "SELECT gw_settle($1, $2, $3, $4, $5, $6::jsonb)",
                request_id, state, cost_micro, usage_source, error_code, payload,
            ))

    async def aclose(self) -> None:
        try:
            await asyncio.wait_for(self._pool.close(), timeout=5)
        except TimeoutError:
            self._pool.terminate()
