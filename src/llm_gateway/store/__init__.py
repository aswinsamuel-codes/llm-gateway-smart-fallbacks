"""Keys and ledger storage. The proxy imports only the interfaces and :func:`build_store`."""

from __future__ import annotations

from llm_gateway.config import DatabaseSettings
from llm_gateway.store.base import (
    Attempt,
    KeyRecord,
    KeyStore,
    Ledger,
    OpenResult,
    Store,
    StoreUnavailable,
)

__all__ = [
    "Attempt",
    "KeyRecord",
    "KeyStore",
    "Ledger",
    "OpenResult",
    "Store",
    "StoreUnavailable",
    "build_store",
]


async def build_store(settings: DatabaseSettings) -> Store:
    from llm_gateway.store.postgres import PostgresStore

    return await PostgresStore.create(settings)
