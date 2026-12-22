"""Team API keys (research/03 §5).

Format: ``gw_<env>_<key_id>_<secret><checksum>``

* ``env``: ``live`` or ``test``.
* ``key_id``: 12 lowercase base32 characters. Public, indexed, safe to log.
* ``secret``: 43 base62 characters (32 random bytes), then a 6-character base62
  checksum. Base62, never base64url, because ``_`` is the separator.

Only an HMAC-SHA-256 of the secret is stored, keyed by a pepper that lives in ``.env``
and never in the database. A 256-bit random secret needs no slow hash; the pepper
means someone who can write to the table still cannot mint a working key.
The checksum rejects typos without a database query. It is not a security control.
"""

from __future__ import annotations

import base64
import hmac
import re
import secrets
import zlib
from dataclasses import dataclass
from hashlib import sha256

BASE62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
SECRET_CHARS = 43
CHECKSUM_CHARS = 6
KEY_ID_CHARS = 12
KEY_PATTERN = re.compile(r"gw_(live|test)_([a-z2-7]{12})_([0-9A-Za-z]{49})")
MIN_PEPPER_CHARS = 32
_MAC_DOMAIN = b"gw-key-v1"
_PEPPER_CHECK = b"gw-pepper-check-v1"


class KeyFormatError(ValueError):
    """Not a well-formed key. The message never contains the key."""


@dataclass(frozen=True, slots=True)
class ParsedKey:
    env: str
    key_id: str
    secret: str

    def __repr__(self) -> str:  # never let a secret reach a log through repr()
        return f"ParsedKey(env={self.env!r}, key_id={self.key_id!r}, secret=<redacted>)"


def _b62(n: int, width: int) -> str:
    out = []
    for _ in range(width):
        n, r = divmod(n, 62)
        out.append(BASE62[r])
    if n:
        raise ValueError("value does not fit")
    return "".join(reversed(out))


def _checksum(env: str, key_id: str, secret: str) -> str:
    crc = zlib.crc32(f"gw_{env}_{key_id}_{secret}".encode("ascii"))
    return _b62(crc, CHECKSUM_CHARS)  # 62**6 > 2**32


def generate(env: str) -> ParsedKey:
    if env not in ("live", "test"):
        raise ValueError("env must be 'live' or 'test'")
    key_id = base64.b32encode(secrets.token_bytes(10)).decode("ascii").lower()[:KEY_ID_CHARS]
    secret = _b62(int.from_bytes(secrets.token_bytes(32), "big"), SECRET_CHARS)
    return ParsedKey(env, key_id, secret)


def format_key(key: ParsedKey) -> str:
    return f"gw_{key.env}_{key.key_id}_{key.secret}{_checksum(key.env, key.key_id, key.secret)}"


def parse(raw: str) -> ParsedKey:
    """Parse and checksum-check a presented key, without touching any store."""
    m = KEY_PATTERN.fullmatch(raw)
    if not m:
        raise KeyFormatError("malformed API key")
    env, key_id, tail = m.groups()
    secret, check = tail[:SECRET_CHARS], tail[SECRET_CHARS:]
    if not hmac.compare_digest(check, _checksum(env, key_id, secret)):
        raise KeyFormatError("API key checksum mismatch")
    return ParsedKey(env, key_id, secret)


def check_pepper(pepper: str | None) -> bytes:
    if not pepper or len(pepper) < MIN_PEPPER_CHARS:
        raise ValueError(f"the key pepper is missing or shorter than {MIN_PEPPER_CHARS} characters")
    return pepper.encode("utf-8")


def mac(pepper: bytes, key: ParsedKey) -> bytes:
    msg = b"\x00".join(
        (_MAC_DOMAIN, key.env.encode(), key.key_id.encode(), key.secret.encode())
    )
    return hmac.new(pepper, msg, sha256).digest()


def pepper_check_mac(pepper: bytes) -> bytes:
    """Stored once per pepper version, so a wrong pepper is caught at startup (F15)."""
    return hmac.new(pepper, _PEPPER_CHECK, sha256).digest()


_DUMMY_MAC = bytes(32)


def verify(pepper: bytes, key: ParsedKey, stored_mac: bytes | None) -> bool:
    """Constant-time check. An unknown key id still runs one compare, against a dummy."""
    expected = mac(pepper, key)
    return hmac.compare_digest(expected, stored_mac or _DUMMY_MAC) and stored_mac is not None
