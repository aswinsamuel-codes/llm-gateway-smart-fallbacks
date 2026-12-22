"""Concurrent budget races on a real PostgreSQL 18 (ADR-003, research/05 S3 exit test).

Invariant under test: a hold is granted only while ``reserved + settled + hold <= limit``,
however many requests race, and every hold is settled exactly once.
"""

from __future__ import annotations

import asyncio
import random
import threading
import time
import uuid
from collections import Counter
from typing import Any

import _db
import asyncpg
import httpx
import pytest
from _servers import ServerThread, gateway_settings

from llm_gateway.app import create_app
from llm_gateway.store.postgres import APP_ROLE, connect_kwargs

URL = "/v1/chat/completions"


@pytest.fixture(autouse=True)
def _ledger_stays_consistent():
    yield
    assert _db.run(_db.invariant_problems) == []


# ---- database level: many connections race gw_open on one hot row ----------------------

async def _race(team: _db.Team, *, hold: int, attempts: int, conns: int) -> tuple[list[uuid.UUID], Counter]:
    pool = await asyncpg.create_pool(min_size=conns, max_size=conns,
                                     **connect_kwargs(_db.db_settings(statement_timeout_ms=10_000),
                                                      APP_ROLE))
    granted: list[uuid.UUID] = []
    reasons: Counter = Counter()
    start = asyncio.Event()

    async def one() -> None:
        rid = uuid.uuid4()
        await start.wait()
        async with pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                "SELECT ok, reason FROM gw_open($1, $2, $3, 'race', false, 60, $4)",
                rid, team.team_id, team.api_key_id, hold)
            if not row["ok"]:
                reasons[row["reason"]] += 1
                raise _Rollback
        granted.append(rid)

    async def guarded() -> None:
        try:
            await one()
        except _Rollback:
            pass

    try:
        tasks = [asyncio.create_task(guarded()) for _ in range(attempts)]
        await asyncio.sleep(0.05)
        start.set()
        await asyncio.gather(*tasks)
        return granted, reasons
    finally:
        await pool.close()


class _Rollback(Exception):
    pass


async def _settle_all(rids: list[uuid.UUID], costs: dict[uuid.UUID, int], conns: int) -> list[bool]:
    pool = await asyncpg.create_pool(min_size=conns, max_size=conns,
                                     **connect_kwargs(_db.db_settings(), APP_ROLE))

    async def one(rid: uuid.UUID) -> bool:
        async with pool.acquire() as conn, conn.transaction():
            return await conn.fetchval(
                "SELECT gw_settle($1, 'succeeded', $2, 'provider', NULL, '[]'::jsonb)",
                rid, costs[rid])

    try:
        # Every request settled twice, concurrently: exactly one of each pair may win.
        return await asyncio.gather(*(one(r) for r in rids + rids))
    finally:
        await pool.close()


@pytest.mark.parametrize("round_no", range(3))
def test_no_overspend_when_many_connections_race_for_the_last_holds(round_no):
    hold, fits = 7_919, 13
    team = _db.make_team(f"race{round_no}", budget_micro=hold * fits + hold - 1)
    granted, reasons = _db.run(lambda: _race(team, hold=hold, attempts=200, conns=20))
    assert len(granted) == fits
    assert reasons == Counter({"budget_exceeded": 200 - fits})
    assert _db.team_period(team) == (hold * fits, 0)
    assert _db.q1("SELECT count(*) FROM gateway_requests WHERE team_id = $1", team.team_id) == fits

    rng = random.Random(round_no)
    costs = {rid: rng.randint(0, hold) for rid in granted}
    results = _db.run(lambda: _settle_all(granted, costs, conns=10))
    assert results.count(True) == fits and results.count(False) == fits
    assert _db.team_period(team) == (0, sum(costs.values()))
    assert _db.ledger_sum(team) == sum(costs.values())


def test_settled_spend_frees_room_for_new_holds_and_still_never_overspends():
    hold = 1_000
    team = _db.make_team("refill", budget_micro=10 * hold)
    total_granted = 0
    for _ in range(4):
        granted, _ = _db.run(lambda: _race(team, hold=hold, attempts=40, conns=10))
        reserved, settled = _db.team_period(team)
        assert reserved + settled <= 10 * hold
        total_granted += len(granted)
        # Settle each at a third of its hold: room comes back, but only that much.
        _db.run(lambda g=granted: _settle_all(g, {r: hold // 3 for r in g}, conns=5))
    reserved, settled = _db.team_period(team)
    assert reserved == 0 and settled == total_granted * (hold // 3) <= 10 * hold


# ---- HTTP level: the S3 exit test ------------------------------------------------------

@pytest.fixture
def race_gateway(mock: ServerThread):
    # Long first-event and total limits: the mock holds replies on purpose here.
    settings = gateway_settings(mock.url, server={"host": "127.0.0.1", "port": 0,
                                                  "max_inflight": 200},
                                timeouts={"connect_ms": 500, "first_event_ms": 25_000,
                                          "stream_idle_ms": 25_000, "total_ms": 30_000})
    gw = ServerThread(create_app(settings)).start()
    try:
        yield gw, settings
    finally:
        gw.stop()


def _fire(gw: ServerThread, team: _db.Team, bodies: list[dict[str, Any]]
          ) -> tuple[list[threading.Thread], list[Any]]:
    """Start every call at once from its own thread; results fill in as they finish."""
    results: list[Any] = [None] * len(bodies)
    barrier = threading.Barrier(len(bodies))

    def call(i: int) -> None:
        with httpx.Client(timeout=30) as client:
            barrier.wait()
            if bodies[i].get("stream"):
                with client.stream("POST", gw.url + URL, json=bodies[i], headers=team.headers) as r:
                    r.read()
                    results[i] = r
            else:
                results[i] = client.post(gw.url + URL, json=bodies[i], headers=team.headers)

    threads = [threading.Thread(target=call, args=(i,)) for i in range(len(bodies))]
    for t in threads:
        t.start()
    return threads, results


@pytest.mark.parametrize("run_no", range(3))
def test_budget_for_n_holds_admits_exactly_n_of_5n_concurrent_calls(race_gateway, mock, run_no):
    gw, settings = race_gateway
    n = 6
    body = {"model": "demo-chat", "messages": [{"role": "user", "content": "race [[mock:hold]]"}]}
    hold = _db.hold_for(settings, body)
    assert hold == _db.hold_for(settings, {**body, "stream": True})
    team = _db.make_team(f"s3exit{run_no}", budget_micro=n * hold)
    bodies = [{**body, "stream": i % 2 == 0} for i in range(5 * n)]

    threads, results = _fire(gw, team, bodies)
    # While the mock holds every reply, exactly n requests have reached it.
    end = time.monotonic() + 15
    while time.monotonic() < end:
        state = httpx.get(mock.url + "/__mock/state").json()
        refused = sum(1 for r in results if r is not None and r.status_code == 429)
        if state["held"] == n and refused == 4 * n:
            break
        time.sleep(0.05)
    assert httpx.get(mock.url + "/__mock/state").json()["requests"] == n
    assert _db.team_period(team) == (n * hold, 0)

    httpx.post(mock.url + "/__mock/release", json={"n": n})
    for t in threads:
        t.join(30)
    statuses = Counter(r.status_code for r in results)
    assert statuses == Counter({200: n, 429: 4 * n})
    assert all(r.json()["error"]["code"] == "budget_exceeded"
               for r in results if r.status_code == 429)

    ids = [r.headers["X-Gateway-Request-Id"] for r in results if r.status_code == 200]
    end = time.monotonic() + 10
    while any(_db.request_row(i)["state"] == "in_progress" for i in ids):
        assert time.monotonic() < end, "a hold was never settled"
        time.sleep(0.05)
    reserved, settled = _db.team_period(team)
    assert reserved == 0
    assert settled == _db.ledger_sum(team) > 0
    assert settled <= n * hold


def test_revocation_during_a_race_stops_new_calls_and_settles_running_ones(race_gateway, mock):
    gw, settings = race_gateway
    body = {"model": "demo-chat", "messages": [{"role": "user", "content": "rv [[mock:hold]]"}]}
    team = _db.make_team("racerevoke", budget_micro=10 * _db.hold_for(settings, body))
    threads, results = _fire(gw, team, [body] * 4)
    end = time.monotonic() + 15
    while httpx.get(mock.url + "/__mock/state").json()["held"] < 4:
        assert time.monotonic() < end
        time.sleep(0.05)
    _db.q("UPDATE api_keys SET revoked_at = now() WHERE id = $1", team.api_key_id)
    late = httpx.post(gw.url + URL, json=body, headers=team.headers, timeout=10)
    assert late.status_code == 401
    httpx.post(mock.url + "/__mock/release", json={"n": 4})
    for t in threads:
        t.join(30)
    assert [r.status_code for r in results] == [200] * 4  # admitted before the revocation
    assert httpx.get(mock.url + "/__mock/state").json()["requests"] == 4
    end = time.monotonic() + 10
    while _db.team_period(team)[0] != 0:
        assert time.monotonic() < end
        time.sleep(0.05)
