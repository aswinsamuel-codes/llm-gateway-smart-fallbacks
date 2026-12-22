"""Milestone 2 units that need no database. Store-backed behaviour is tested against a
real PostgreSQL 18 in tests/test_keys_ledger.py and tests/test_budget_race.py."""

from __future__ import annotations

import asyncio
import time
import uuid
from pathlib import Path

import pytest

from llm_gateway import billing, keys
from llm_gateway.__main__ import _usd_to_micro
from llm_gateway.api.errors import GatewayError
from llm_gateway.auth import Authenticator
from llm_gateway.billing import Price, Usage
from llm_gateway.config import AuthSettings
from llm_gateway.ids import uuid7
from llm_gateway.store.base import KeyRecord, KeyStore, StoreUnavailable
from llm_gateway.store.migrate import MigrationError, discover

PEPPER = b"p" * 32


# ---- key format ------------------------------------------------------------------------

def test_generated_keys_round_trip_and_match_the_scanner_pattern():
    for env in ("test", "live"):
        k = keys.generate(env)
        raw = keys.format_key(k)
        assert keys.KEY_PATTERN.fullmatch(raw)
        assert keys.parse(raw) == k
        assert len(k.key_id) == 12 and len(k.secret) == 43


def test_one_wrong_character_fails_the_checksum_without_a_lookup():
    raw = keys.format_key(keys.generate("test"))
    i = len(raw) - 20
    flipped = raw[:i] + ("A" if raw[i] != "A" else "B") + raw[i + 1:]
    with pytest.raises(keys.KeyFormatError):
        keys.parse(flipped)


@pytest.mark.parametrize("raw", ["", "gw_test_", "sk-abc", "gw_prod_aaaaaaaaaaaa_" + "A" * 49,
                                 "gw_test_AAAAAAAAAAAA_" + "A" * 49, "gw_test_aaaaaaaaaaaa_" + "A" * 48])
def test_malformed_keys_are_rejected(raw):
    with pytest.raises(keys.KeyFormatError):
        keys.parse(raw)


def test_errors_and_reprs_never_contain_the_secret():
    k = keys.generate("test")
    raw = keys.format_key(k)
    assert k.secret not in repr(k)
    try:
        keys.parse(raw[:-1] + ("x" if raw[-1] != "x" else "y"))
    except keys.KeyFormatError as exc:
        assert k.secret not in str(exc)


def test_mac_depends_on_pepper_and_every_key_part():
    k = keys.generate("test")
    base = keys.mac(PEPPER, k)
    assert keys.verify(PEPPER, k, base)
    assert not keys.verify(b"q" * 32, k, base)
    other = keys.ParsedKey("live", k.key_id, k.secret)
    assert not keys.verify(PEPPER, other, base)
    assert not keys.verify(PEPPER, k, None)  # unknown key id still compares, then fails


def test_short_or_missing_pepper_is_refused():
    with pytest.raises(ValueError):
        keys.check_pepper(None)
    with pytest.raises(ValueError):
        keys.check_pepper("x" * 31)
    assert keys.check_pepper("x" * 32) == b"x" * 32


# ---- money -----------------------------------------------------------------------------

def test_cost_rounds_up_once_in_integers():
    price = Price(3_000_000, 15_000_000)
    assert billing.cost_micro(Usage(0, 0), price) == 0
    assert billing.cost_micro(Usage(1, 0), price) == 3          # exactly $0.000003
    assert billing.cost_micro(Usage(1, 1), price) == 18
    assert billing.cost_micro(Usage(1, 0), Price(1, 0)) == 1    # 1e-6 micro rounds up to 1
    assert billing.cost_micro(Usage(10**9, 10**9), price) == 18_000_000_000


def test_worst_case_holds_estimated_input_plus_full_output_cap():
    body = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
    upstream = {**body, "max_tokens": 100, "n": 2}
    est, hold = billing.worst_case(body, upstream, Price(3_000_000, 15_000_000))
    assert est == -(-len(b'{"messages":[{"role":"user","content":"hi"}]}') // 3)
    assert hold == billing.cost_micro(Usage(est, 200), Price(3_000_000, 15_000_000))


@pytest.mark.parametrize("raw", [None, {}, {"prompt_tokens": -1, "completion_tokens": 1},
                                 {"prompt_tokens": 1}, {"prompt_tokens": True, "completion_tokens": 1},
                                 {"prompt_tokens": 1.5, "completion_tokens": 1},
                                 {"prompt_tokens": 10**12, "completion_tokens": 1}])
def test_insane_provider_usage_is_not_trusted(raw):
    assert billing.usage_from_provider(raw) is None


@pytest.mark.parametrize(("text", "micro"), [("5", 5_000_000), ("0.000001", 1), ("0", 0),
                                              ("12.34", 12_340_000)])
def test_cli_usd_parsing_is_exact(text, micro):
    assert _usd_to_micro(text) == micro


@pytest.mark.parametrize("text", ["-1", "abc", "0.0000001", "NaN", "Infinity"])
def test_cli_usd_parsing_rejects(text):
    with pytest.raises(SystemExit):
        _usd_to_micro(text)


# ---- ids and migrations ----------------------------------------------------------------

def test_uuid7_is_versioned_and_time_ordered():
    ids = [uuid7() for _ in range(200)]
    assert all(u.version == 7 and u.variant == uuid.RFC_4122 for u in ids)
    stamps = [u.int >> 80 for u in ids]
    assert stamps == sorted(stamps)
    assert abs((stamps[-1] / 1000) - time.time()) < 5


def test_shipped_migrations_are_well_formed():
    found = discover()
    assert [m.version for m in found] == list(range(1, len(found) + 1))
    assert "\r\n" not in found[0].sql


def test_migration_gaps_and_bad_names_are_refused(tmp_path: Path):
    (tmp_path / "0001_a.sql").write_text("SELECT 1;", encoding="utf-8")
    (tmp_path / "0003_c.sql").write_text("SELECT 1;", encoding="utf-8")
    with pytest.raises(MigrationError):
        discover(tmp_path)
    (tmp_path / "0003_c.sql").unlink()
    (tmp_path / "2_bad.sql").write_text("SELECT 1;", encoding="utf-8")
    with pytest.raises(MigrationError):
        discover(tmp_path)


# ---- authenticator logic (cache and throttle; the real store is tested separately) ----

class CountingStore(KeyStore):
    def __init__(self, record: KeyRecord | None = None, key_id: str = "") -> None:
        self.record, self.key_id, self.down, self.lookups = record, key_id, False, 0

    async def lookup(self, key_id: str) -> KeyRecord | None:
        self.lookups += 1
        if self.down:
            raise StoreUnavailable
        return self.record if key_id == self.key_id else None

    async def pepper_check(self, version: int) -> bytes | None:
        return None


def _record_for(k: keys.ParsedKey, *, active: bool = True) -> KeyRecord:
    return KeyRecord(uuid.uuid4(), uuid.uuid4(), k.env, keys.mac(PEPPER, k), 1, None, active)


def _auth(store: KeyStore, clock=time.monotonic, **kw) -> Authenticator:
    return Authenticator(AuthSettings(**kw), store, PEPPER, clock=clock)


def test_valid_key_authenticates_and_is_cached():
    k = keys.generate("test")
    store = CountingStore(_record_for(k), k.key_id)
    auth = _auth(store)
    for _ in range(5):
        caller = asyncio.run(auth.authenticate("Bearer " + keys.format_key(k), "1.2.3.4"))
        assert caller.key_id == k.key_id
    assert store.lookups == 1


@pytest.mark.parametrize("header", [None, "", "Basic abc", "Bearer ", "Bearer gw_test_x"])
def test_missing_or_malformed_headers_never_reach_the_store(header):
    store = CountingStore()
    with pytest.raises(GatewayError) as e:
        asyncio.run(_auth(store).authenticate(header, "1.2.3.4"))
    assert e.value.status == 401 and store.lookups == 0


def test_wrong_secret_inactive_and_wrong_env_all_give_the_same_401():
    k = keys.generate("test")
    wrong = keys.ParsedKey("test", k.key_id, keys.generate("test").secret)
    cases = [(_record_for(k), wrong), (_record_for(k, active=False), k)]
    live = keys.ParsedKey("live", k.key_id, k.secret)
    cases.append((KeyRecord(uuid.uuid4(), uuid.uuid4(), "live", keys.mac(PEPPER, live), 1, None,
                            True), live))
    messages = set()
    for record, presented in cases:
        store = CountingStore(record, k.key_id)
        with pytest.raises(GatewayError) as e:
            asyncio.run(_auth(store).authenticate("Bearer " + keys.format_key(presented), "ip"))
        assert e.value.status == 401
        messages.add((e.value.code, e.value.message))
    assert len(messages) == 1


def test_random_key_ids_are_throttled_per_client_ip():
    store = CountingStore()
    auth = _auth(store, lookups_per_minute=1, lookup_burst=3)

    async def flood() -> list[int]:
        statuses = []
        for _ in range(10):
            raw = keys.format_key(keys.generate("test"))
            try:
                await auth.authenticate("Bearer " + raw, "6.6.6.6")
            except GatewayError as e:
                statuses.append(e.status)
        return statuses

    statuses = asyncio.run(flood())
    assert statuses[:3] == [401, 401, 401] and set(statuses[3:]) == {429}
    assert store.lookups == 3
    # Another client is not affected.
    with pytest.raises(GatewayError) as e:
        asyncio.run(auth.authenticate("Bearer " + keys.format_key(keys.generate("test")), "7.7.7.7"))
    assert e.value.status == 401


def test_store_down_is_503_and_cache_expiry_is_respected():
    k = keys.generate("test")
    now = [0.0]
    store = CountingStore(_record_for(k), k.key_id)
    auth = _auth(store, clock=lambda: now[0], cache_ttl_s=10)
    asyncio.run(auth.authenticate("Bearer " + keys.format_key(k), "ip"))
    store.down = True
    now[0] = 9.9
    asyncio.run(auth.authenticate("Bearer " + keys.format_key(k), "ip"))  # still cached
    now[0] = 10.1
    with pytest.raises(GatewayError) as e:  # never served from a stale cache entry
        asyncio.run(auth.authenticate("Bearer " + keys.format_key(k), "ip"))
    assert e.value.status == 503 and e.value.code == "auth_store_unavailable"


def test_prices_are_bounded_so_costs_fit_a_bigint():
    from pydantic import ValidationError

    from llm_gateway.config import TargetSettings

    TargetSettings(provider="p", model="m", input_micro_per_mtok=10**12)
    with pytest.raises(ValidationError):
        TargetSettings(provider="p", model="m", output_micro_per_mtok=10**12 + 1)
    worst = billing.cost_micro(Usage(10**8, 10**6 * 128), Price(10**12, 10**12))
    assert worst < billing.MAX_HOLD_MICRO
