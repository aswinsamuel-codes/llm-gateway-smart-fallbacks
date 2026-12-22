"""Request ids: UUIDv7 (RFC 9562), time-ordered, so the ledger's primary key index
stays append-mostly. Python 3.12 has no uuid.uuid7, hence this helper."""

from __future__ import annotations

import secrets
import time
from uuid import UUID


def uuid7() -> UUID:
    ms = time.time_ns() // 1_000_000
    rand = int.from_bytes(secrets.token_bytes(10), "big")  # 80 random bits
    value = (ms & ((1 << 48) - 1)) << 80 | rand
    value = (value & ~(0xF << 76)) | (0x7 << 76)          # version 7
    value = (value & ~(0x3 << 62)) | (0x2 << 62)          # variant 10
    return UUID(int=value)
