"""Forward-only SQL migrations, applied as ``gw_owner``.

Files live in ``migrations/`` as ``NNNN_name.sql``. Each runs in its own transaction
with its checksum recorded; editing a file after it was applied is refused, so a
database can never silently differ from the code that describes it. A session
advisory lock stops two runners from interleaving.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

import asyncpg

MIGRATIONS_DIR = Path(__file__).with_name("migrations")
_NAME = re.compile(r"(\d{4})_[a-z0-9_]+\.sql")
_LOCK_KEY = 0x6C6C6D67  # arbitrary constant: "llmg"


class MigrationError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class Migration:
    version: int
    name: str
    sql: str

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.sql.encode("utf-8")).hexdigest()


def discover(directory: Path = MIGRATIONS_DIR) -> list[Migration]:
    found: list[Migration] = []
    for path in sorted(directory.glob("*.sql")):
        m = _NAME.fullmatch(path.name)
        if not m:
            raise MigrationError(f"badly named migration file: {path.name}")
        # Normalise line endings so a checkout's eol setting cannot change a checksum.
        sql = path.read_text(encoding="utf-8").replace("\r\n", "\n")
        found.append(Migration(int(m.group(1)), path.name, sql))
    versions = [m.version for m in found]
    if versions != list(range(1, len(found) + 1)):
        raise MigrationError(f"migration versions must be 1..n with no gaps, got {versions}")
    return found


async def migrate(conn: asyncpg.Connection, directory: Path = MIGRATIONS_DIR) -> list[str]:
    """Apply pending migrations. Returns the names applied."""
    pending = discover(directory)
    await conn.execute("SELECT pg_advisory_lock($1)", _LOCK_KEY)
    try:
        await conn.execute(
            """CREATE TABLE IF NOT EXISTS schema_migrations (
                 version integer PRIMARY KEY, name text NOT NULL, sha256 text NOT NULL,
                 applied_at timestamptz NOT NULL DEFAULT now())"""
        )
        applied = {r["version"]: r for r in await conn.fetch("SELECT * FROM schema_migrations")}
        unknown = set(applied) - {m.version for m in pending}
        if unknown:
            raise MigrationError(f"database has migrations this code does not know: {sorted(unknown)}")
        done: list[str] = []
        for m in pending:
            row = applied.get(m.version)
            if row is not None:
                if row["sha256"] != m.sha256:
                    raise MigrationError(f"{m.name} was changed after it was applied")
                continue
            async with conn.transaction():
                await conn.execute(m.sql)
                await conn.execute(
                    "INSERT INTO schema_migrations (version, name, sha256) VALUES ($1, $2, $3)",
                    m.version, m.name, m.sha256,
                )
            done.append(m.name)
        return done
    finally:
        await conn.execute("SELECT pg_advisory_unlock($1)", _LOCK_KEY)
