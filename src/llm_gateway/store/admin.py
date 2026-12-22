"""Operator actions, run as ``gw_owner`` from the CLI (never from the serving process).

Every statement is parameterised. Raw keys are returned to the caller once and are
never stored, logged or put in an exception.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

import asyncpg

from llm_gateway import keys


class AdminError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class CreatedKey:
    api_key_id: UUID
    key_id: str
    raw: str  # shown once

    def __repr__(self) -> str:
        return f"CreatedKey(api_key_id={self.api_key_id}, key_id={self.key_id!r}, raw=<redacted>)"


async def create_team(conn: asyncpg.Connection, name: str) -> UUID:
    try:
        return await conn.fetchval("INSERT INTO teams (name) VALUES ($1) RETURNING id", name)
    except asyncpg.UniqueViolationError:
        raise AdminError(f"team {name!r} already exists") from None
    except asyncpg.CheckViolationError:
        raise AdminError("team names are 1-63 of a-z, 0-9, '_' and '-', starting alphanumeric") from None


async def _team_id(conn: asyncpg.Connection, name: str) -> UUID:
    team = await conn.fetchval("SELECT id FROM teams WHERE name = $1", name)
    if team is None:
        raise AdminError(f"no team named {name!r}")
    return team


async def ensure_pepper_check(conn: asyncpg.Connection, pepper: bytes, version: int) -> None:
    """Record the pepper's check MAC, or refuse if a different pepper is on record."""
    check = keys.pepper_check_mac(pepper)
    stored = await conn.fetchval("SELECT check_mac FROM pepper_checks WHERE version = $1", version)
    if stored is None:
        await conn.execute(
            "INSERT INTO pepper_checks (version, check_mac) VALUES ($1, $2) ON CONFLICT DO NOTHING",
            version, check,
        )
        stored = await conn.fetchval("SELECT check_mac FROM pepper_checks WHERE version = $1", version)
    if bytes(stored) != check:
        raise AdminError(f"the configured pepper does not match pepper version {version} on record")


async def create_key(conn: asyncpg.Connection, team: str, *, env: str, pepper: bytes,
                     pepper_version: int, expires_at: datetime | None = None) -> CreatedKey:
    async with conn.transaction():
        team_id = await _team_id(conn, team)
        await ensure_pepper_check(conn, pepper, pepper_version)
        for _ in range(3):  # a 60-bit key_id collision is astronomically unlikely
            key = keys.generate(env)
            try:
                async with conn.transaction():
                    api_key_id = await conn.fetchval(
                        """INSERT INTO api_keys (team_id, key_id, key_env, secret_mac,
                                                 pepper_version, expires_at)
                           VALUES ($1, $2, $3, $4, $5, $6) RETURNING id""",
                        team_id, key.key_id, key.env, keys.mac(pepper, key), pepper_version,
                        expires_at,
                    )
            except asyncpg.UniqueViolationError:
                continue
            return CreatedKey(api_key_id, key.key_id, keys.format_key(key))
    raise AdminError("could not allocate a unique key id")


async def revoke_key(conn: asyncpg.Connection, key_id: str) -> bool:
    """Revoke by public key id. Returns False if it was unknown or already revoked."""
    status = await conn.execute(
        "UPDATE api_keys SET revoked_at = now() WHERE key_id = $1 AND revoked_at IS NULL", key_id
    )
    return status == "UPDATE 1"


async def set_budget(conn: asyncpg.Connection, team: str, *, period: str, limit_micro: int,
                     enforce: bool = True) -> UUID:
    """Set the team's budget for ``period``.

    An existing active budget keeps its row and only its limit changes, so the spend and
    live holds already counted in this period stay counted. (Replacing the row would
    start the period again from zero.) A new limit applies to new holds only.
    """
    if limit_micro < 0:
        raise AdminError("a budget limit cannot be negative")
    if period not in ("day", "month", "total"):
        raise AdminError("period must be day, month or total")
    async with conn.transaction():
        team_id = await _team_id(conn, team)
        budget_id = await conn.fetchval(
            """UPDATE budgets SET limit_micro = $3, enforce = $4
                WHERE team_id = $1 AND api_key_id IS NULL AND period = $2 AND active
                RETURNING id""",
            team_id, period, limit_micro, enforce,
        )
        if budget_id is None:
            budget_id = await conn.fetchval(
                """INSERT INTO budgets (team_id, period, limit_micro, enforce)
                   VALUES ($1, $2, $3, $4) RETURNING id""",
                team_id, period, limit_micro, enforce,
            )
        return budget_id


INVARIANT_SQL = """
WITH holds AS (
  SELECT budget_id, period_start,
         COALESCE(sum(reserved_micro) FILTER (WHERE charged_micro IS NULL), 0) AS live,
         COALESCE(sum(charged_micro), 0) AS charged
    FROM budget_reservations GROUP BY budget_id, period_start)
SELECT bp.budget_id, bp.period_start, bp.reserved_micro, bp.settled_micro,
       COALESCE(h.live, 0) AS live_holds, COALESCE(h.charged, 0) AS charged
  FROM budget_periods bp
  LEFT JOIN holds h USING (budget_id, period_start)
 WHERE bp.reserved_micro <> COALESCE(h.live, 0) OR bp.settled_micro <> COALESCE(h.charged, 0)
"""


async def check_invariants(conn: asyncpg.Connection) -> list[dict[str, object]]:
    """research/02 §5: reserved = live holds and settled = charges, per period. Empty = sound."""
    return [dict(r) for r in await conn.fetch(INVARIANT_SQL)]
