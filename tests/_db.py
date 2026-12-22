"""Real PostgreSQL 18 for tests: database ``llm_gateway_test`` on 127.0.0.1:5434.

Nothing here is faked. Once per process the test database is wiped and migrated as
``gw_owner``; the gateway under test connects as ``gw_app``, as in production.
Role passwords come from ``.env`` through ``config.env()``. The key pepper for tests is
a fresh random value per run, held only in this process's environment.

If the database is unreachable the tests fail (they are never skipped): see the
README section "PostgreSQL 18".
"""

from __future__ import annotations

import asyncio
import os
import secrets
import threading
import uuid
from collections.abc import Callable, Coroutine
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from typing import Any

import asyncpg
import httpx

from llm_gateway import billing
from llm_gateway.api import wire
from llm_gateway.config import AuthSettings, DatabaseSettings, Settings
from llm_gateway.store import admin
from llm_gateway.store.migrate import migrate
from llm_gateway.store.postgres import connect

TEST_DB = "llm_gateway_test"
PEPPER_ENV = "LLM_GATEWAY_TEST_KEY_PEPPER"

_lock = threading.Lock()
_ready = False
_default: Team | None = None


def db_settings(**overrides: Any) -> DatabaseSettings:
    return DatabaseSettings(**{"name": TEST_DB, **overrides})


def auth_settings(**overrides: Any) -> AuthSettings:
    # Every test makes a fresh key and they all come from 127.0.0.1, so the per-IP lookup
    # throttle (unit-tested on its own) is opened up here to keep the suite deterministic.
    return AuthSettings(**{"pepper_env": PEPPER_ENV, "lookups_per_minute": 60_000,
                           "lookup_burst": 1_000, **overrides})


def run[T](fn: Callable[[], Coroutine[Any, Any, T]]) -> T:
    """Run one coroutine on a private loop (tests are synchronous)."""
    return asyncio.run(fn())


async def owner() -> asyncpg.Connection:
    return await connect(db_settings())


async def fetch(sql: str, *args: Any) -> list[asyncpg.Record]:
    conn = await owner()
    try:
        return await conn.fetch(sql, *args)
    finally:
        await conn.close()


def q(sql: str, *args: Any) -> list[asyncpg.Record]:
    return run(lambda: fetch(sql, *args))


def q1(sql: str, *args: Any) -> Any:
    rows = q(sql, *args)
    return rows[0][0] if rows else None


async def invariant_problems() -> list[dict[str, object]]:
    conn = await owner()
    try:
        return await admin.check_invariants(conn)
    finally:
        await conn.close()


@dataclass
class Team:
    name: str
    team_id: uuid.UUID
    key: str = field(repr=False)
    key_id: str
    api_key_id: uuid.UUID

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.key}"}


async def _make_team(prefix: str, budget_micro: int | None, period: str) -> Team:
    conn = await owner()
    try:
        name = f"{prefix}-{uuid.uuid4().hex[:10]}"
        team_id = await admin.create_team(conn, name)
        key = await admin.create_key(conn, name, env="test",
                                     pepper=os.environ[PEPPER_ENV].encode(), pepper_version=1)
        if budget_micro is not None:
            await admin.set_budget(conn, name, period=period, limit_micro=budget_micro)
        return Team(name, team_id, key.raw, key.key_id, key.api_key_id)
    finally:
        await conn.close()


def make_team(prefix: str = "t", *, budget_micro: int | None = 10**12,
              period: str = "month") -> Team:
    ensure_ready()
    return run(lambda: _make_team(prefix, budget_micro, period))


async def _reset() -> None:
    try:
        conn = await owner()
    except (OSError, TimeoutError, asyncpg.PostgresError) as exc:
        raise RuntimeError(
            f"PostgreSQL 18 test database {TEST_DB} on 127.0.0.1:5434 is unreachable "
            f"({type(exc).__name__}). Install and bootstrap it first: README, 'PostgreSQL 18'."
        ) from None
    try:
        await conn.execute("DROP SCHEMA IF EXISTS public CASCADE; CREATE SCHEMA public;")
        await migrate(conn)
    finally:
        await conn.close()


def ensure_ready() -> None:
    """Wipe and migrate the test database once per process; create the default team."""
    global _ready, _default
    with _lock:
        if _ready:
            return
        os.environ.setdefault(PEPPER_ENV, secrets.token_urlsafe(32))
        run(_reset)
        _ready = True
        _default = run(lambda: _make_team("default", 10**12, "month"))


def default_team() -> Team:
    ensure_ready()
    assert _default is not None
    return _default


def auth() -> dict[str, str]:
    """Authorization header of the default test team (large budget)."""
    return default_team().headers


class _Authed:
    """httpx calls carrying the default team's key (merged under any given headers)."""

    @staticmethod
    def _kw(kw: dict[str, Any]) -> dict[str, Any]:
        return {**kw, "headers": {**auth(), **(kw.get("headers") or {})}}

    def post(self, url: str, **kw: Any) -> httpx.Response:
        return httpx.post(url, **self._kw(kw))

    def get(self, url: str, **kw: Any) -> httpx.Response:
        return httpx.get(url, **self._kw(kw))

    def stream(self, method: str, url: str, **kw: Any) -> AbstractContextManager[httpx.Response]:
        return httpx.stream(method, url, **self._kw(kw))


authed = _Authed()


def hold_for(settings: Settings, body: dict[str, Any]) -> int:
    """The worst-case hold the gateway will take for this body, in micro-USD."""
    model = settings.model(body["model"])
    assert model is not None
    target = model.targets[0]
    prepared = wire.prepare(body, model, target.model)
    price = billing.Price(target.input_micro_per_mtok, target.output_micro_per_mtok)
    return billing.worst_case(body, prepared.upstream_body, price)[1]


def request_row(request_id: str) -> asyncpg.Record | None:
    rows = q("SELECT * FROM gateway_requests WHERE id = $1", uuid.UUID(request_id))
    return rows[0] if rows else None


def team_period(team: Team) -> tuple[int, int]:
    """(reserved_micro, settled_micro) summed over the team's active budget periods."""
    row = q("""SELECT COALESCE(sum(bp.reserved_micro), 0) AS r, COALESCE(sum(bp.settled_micro), 0) AS s
                 FROM budget_periods bp JOIN budgets b ON b.id = bp.budget_id
                WHERE b.team_id = $1 AND b.active""", team.team_id)[0]
    return int(row["r"]), int(row["s"])


def ledger_sum(team: Team) -> int:
    return int(q1("SELECT COALESCE(sum(cost_micro), 0) FROM gateway_requests WHERE team_id = $1",
                  team.team_id))
