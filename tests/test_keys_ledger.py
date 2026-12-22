"""Milestone 2: team keys and the ledger, on real sockets and a real PostgreSQL 18.

S2 exit test (research/05): unknown and revoked keys never reach the mock (its
journal stays empty), and ledger cost equals mock usage times the configured price.
"""

from __future__ import annotations

import os
import secrets
import threading
import time
import uuid
from collections.abc import Iterator
from typing import Any

import _db
import asyncpg
import httpx
import pytest
from _servers import ServerThread, gateway_settings
from _tcpproxy import TcpProxy

from llm_gateway import keys
from llm_gateway.app import create_app
from llm_gateway.store import admin
from llm_gateway.store.admin import revoke_key
from llm_gateway.store.postgres import APP_ROLE, connect

URL = "/v1/chat/completions"
MESSAGES = [{"role": "user", "content": "Ledger check."}]
BODY = {"model": "demo-chat", "messages": MESSAGES}
PRICE_IN, PRICE_OUT = 3_000_000, 15_000_000


def journal(mock: ServerThread) -> list[dict[str, Any]]:
    return httpx.get(mock.url + "/__mock/requests").json()


def expected_cost(usage: dict[str, int]) -> int:
    return -(-(usage["prompt_tokens"] * PRICE_IN + usage["completion_tokens"] * PRICE_OUT)
             // 1_000_000)


@pytest.fixture(autouse=True)
def _ledger_stays_consistent() -> Iterator[None]:
    yield
    assert _db.run(_db.invariant_problems) == []


def wait_for(cond: Any, timeout: float = 5.0) -> None:
    end = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > end:
            raise AssertionError("condition not reached in time")
        time.sleep(0.02)


# ---- auth ------------------------------------------------------------------------------

@pytest.mark.parametrize("header", [None, "Bearer nope", "Basic abc",
                                    "Bearer " + keys.format_key(keys.generate("test")),
                                    "Bearer " + keys.format_key(keys.generate("live"))])
def test_unknown_or_missing_keys_are_401_and_never_reach_the_mock(gateway, mock, header):
    headers = {"Authorization": header} if header else {}
    r = httpx.post(gateway.url + URL, json=BODY, headers=headers)
    assert r.status_code == 401
    err = r.json()["error"]
    assert err["code"] == "invalid_api_key" and r.headers["x-should-retry"] == "false"
    assert journal(mock) == []
    for path in ("/v1/models", "/v1/responses"):
        assert httpx.request("GET" if path.endswith("models") else "POST", gateway.url + path,
                             headers=headers).status_code == 401


def test_revoked_key_is_refused_at_once_for_paid_calls(gateway, mock):
    team = _db.make_team("revoke")
    assert httpx.post(gateway.url + URL, json=BODY, headers=team.headers).status_code == 200

    async def revoke() -> bool:
        conn = await _db.owner()
        try:
            return await revoke_key(conn, team.key_id)
        finally:
            await conn.close()

    assert _db.run(revoke)
    # The auth cache still holds the key, but gw_open rechecks it in the same statement
    # that would hold the budget, so the call stops before the provider.
    r = httpx.post(gateway.url + URL, json=BODY, headers=team.headers)
    assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_api_key"
    assert len(journal(mock)) == 1
    assert _db.q1("SELECT count(*) FROM gateway_requests WHERE team_id = $1", team.team_id) == 1


def test_expired_key_is_refused(gateway, mock):
    team = _db.make_team("expired")
    _db.q("UPDATE api_keys SET expires_at = now() - interval '1 second' WHERE id = $1",
          team.api_key_id)
    r = httpx.post(gateway.url + URL, json=BODY, headers=team.headers)
    assert r.status_code == 401 and journal(mock) == []


def test_suspended_team_is_refused(gateway, mock):
    team = _db.make_team("suspended")
    _db.q("UPDATE teams SET status = 'suspended' WHERE id = $1", team.team_id)
    assert httpx.post(gateway.url + URL, json=BODY, headers=team.headers).status_code == 401
    assert journal(mock) == []


def test_raw_keys_are_never_stored_or_logged(gateway, caplog):
    team = _db.make_team("nolog")
    with caplog.at_level("DEBUG"):
        httpx.post(gateway.url + URL, json=BODY, headers=team.headers)
        httpx.post(gateway.url + URL, json=BODY,
                   headers={"Authorization": team.headers["Authorization"][:-1] + "x"})
    secret = team.key.split("_")[-1]
    assert secret not in caplog.text and team.key not in caplog.text
    dump = _db.q("SELECT k.*, t.* FROM api_keys k JOIN teams t ON t.id = k.team_id "
                 "WHERE k.id = $1", team.api_key_id)
    assert secret not in repr([dict(r) for r in dump])


# ---- ledger ----------------------------------------------------------------------------

def test_json_ledger_cost_equals_mock_usage_times_price(gateway, mock):
    team = _db.make_team("json")
    direct = httpx.post(mock.url + URL, json={"model": "mock-small", "messages": MESSAGES}).json()
    r = httpx.post(gateway.url + URL, json=BODY, headers=team.headers)
    assert r.status_code == 200
    row = _db.request_row(r.headers["X-Gateway-Request-Id"])
    assert row["state"] == "succeeded" and row["usage_source"] == "provider"
    assert row["cost_micro"] == expected_cost(direct["usage"])
    assert row["hold_micro"] == _db.hold_for(gateway_settings(mock.url), BODY)
    attempt = _db.q("SELECT * FROM request_attempts WHERE request_id = $1", row["id"])[0]
    assert (attempt["input_tokens"], attempt["output_tokens"]) == (
        direct["usage"]["prompt_tokens"], direct["usage"]["completion_tokens"])
    assert (attempt["input_price_micro"], attempt["output_price_micro"]) == (PRICE_IN, PRICE_OUT)
    assert _db.team_period(team) == (0, row["cost_micro"])


@pytest.mark.parametrize("wants_usage", [False, True])
def test_stream_ledger_uses_provider_usage_even_when_caller_did_not_ask(gateway, mock,
                                                                         wants_usage):
    team = _db.make_team("stream")
    direct = httpx.post(mock.url + URL, json={"model": "mock-small", "messages": MESSAGES}).json()
    body: dict[str, Any] = {**BODY, "stream": True}
    if wants_usage:
        body["stream_options"] = {"include_usage": True}
    with httpx.stream("POST", gateway.url + URL, json=body, headers=team.headers) as r:
        lines = [line for line in r.iter_lines() if line]
        request_id = r.headers["X-Gateway-Request-Id"]
    assert lines[-1] == "data: [DONE]"
    assert any('"usage"' in line for line in lines) == wants_usage
    wait_for(lambda: _db.request_row(request_id)["state"] != "in_progress")
    row = _db.request_row(request_id)
    assert (row["state"], row["usage_source"]) == ("succeeded", "provider")
    assert row["cost_micro"] == expected_cost(direct["usage"])


def test_missing_usage_is_estimated_and_capped(gateway, mock):
    team = _db.make_team("estimate")
    body = {"model": "demo-chat", "messages": [{"role": "user", "content": "x [[mock:missing_usage]]"}]}
    r = httpx.post(gateway.url + URL, json=body, headers=team.headers)
    row = _db.request_row(r.headers["X-Gateway-Request-Id"])
    assert (row["state"], row["usage_source"]) == ("succeeded", "estimated")
    assert 0 < row["cost_micro"] <= row["hold_micro"]


def test_refused_upstream_releases_the_hold(gateway, mock):
    team = _db.make_team("refused")
    body = {"model": "demo-chat",
            "messages": [{"role": "user", "content": "x [[mock:http_error status=503]]"}]}
    r = httpx.post(gateway.url + URL, json=body, headers=team.headers)
    assert r.status_code == 502
    row = _db.request_row(r.headers["X-Gateway-Request-Id"])
    assert (row["state"], row["cost_micro"], row["usage_source"]) == ("failed", 0, "none")
    assert _db.team_period(team) == (0, 0)


def test_blind_timeout_is_charged_the_full_hold(mock):
    settings = gateway_settings(mock.url, timeouts={"connect_ms": 500, "first_event_ms": 600,
                                                    "stream_idle_ms": 600, "total_ms": 1500})
    gw = ServerThread(create_app(settings)).start()
    team = _db.make_team("blind")
    try:
        body = {"model": "demo-chat",
                "messages": [{"role": "user", "content": "x [[mock:hang_headers]]"}]}
        r = httpx.post(gw.url + URL, json=body, headers=team.headers, timeout=10)
        assert r.status_code == 504
        row = _db.request_row(r.headers["X-Gateway-Request-Id"])
        # Sent, nothing back: the provider may have generated and billed everything.
        assert (row["state"], row["usage_source"]) == ("failed", "unknown")
        assert row["cost_micro"] == row["hold_micro"] > 0
    finally:
        gw.stop()


def test_client_disconnect_mid_stream_settles_once_as_cancelled(gateway, mock):
    team = _db.make_team("disconnect")
    body = {"model": "demo-chat", "stream": True, "messages": [
        {"role": "user", "content": "x [[mock:stall_midstream after_events=2]]"}]}
    with httpx.stream("POST", gateway.url + URL, json=body, headers=team.headers,
                      timeout=10) as r:
        request_id = r.headers["X-Gateway-Request-Id"]
        next(r.iter_lines())  # committed: at least one event arrived
    wait_for(lambda: _db.request_row(request_id)["state"] != "in_progress")
    row = _db.request_row(request_id)
    assert (row["state"], row["usage_source"]) == ("cancelled", "estimated")
    assert 0 < row["cost_micro"] <= row["hold_micro"]
    assert _db.team_period(team) == (0, row["cost_micro"])


def test_team_without_budget_cannot_make_paid_calls(gateway, mock):
    team = _db.make_team("nobudget", budget_micro=None)
    r = httpx.post(gateway.url + URL, json=BODY, headers=team.headers)
    assert r.status_code == 429
    err = r.json()["error"]
    assert (err["code"], err["type"]) == ("budget_exceeded", "insufficient_quota")
    assert r.headers["x-should-retry"] == "false" and "retry-after" not in r.headers
    assert journal(mock) == []
    assert _db.q1("SELECT count(*) FROM gateway_requests WHERE team_id = $1", team.team_id) == 0


def test_free_targets_need_no_budget_but_are_still_recorded(mock):
    settings = gateway_settings(mock.url, models=[{
        "alias": "demo-chat", "default_max_output": 256,
        "targets": [{"provider": "mock-a", "model": "mock-small"}]}])  # price 0 and 0
    gw = ServerThread(create_app(settings)).start()
    team = _db.make_team("free", budget_micro=None)
    try:
        r = httpx.post(gw.url + URL, json=BODY, headers=team.headers)
        assert r.status_code == 200
        row = _db.request_row(r.headers["X-Gateway-Request-Id"])
        assert (row["state"], row["cost_micro"], row["hold_micro"]) == ("succeeded", 0, 0)
        assert _db.q1("SELECT count(*) FROM budget_reservations WHERE request_id = $1",
                      row["id"]) == 0
    finally:
        gw.stop()


def test_a_refusing_budget_undoes_holds_on_earlier_budgets(gateway, mock):
    team = _db.make_team("partial", budget_micro=10**9)
    hold = _db.hold_for(gateway_settings(mock.url), BODY)
    # A per-key budget too small for one hold. Budgets are locked in id order and UUIDv7
    # ids grow, so the team budget (older) is held first, then this one refuses.
    _db.q("INSERT INTO budgets (team_id, api_key_id, period, limit_micro) VALUES ($1, $2, 'day', $3)",
          team.team_id, team.api_key_id, hold - 1)
    r = httpx.post(gateway.url + URL, json=BODY, headers=team.headers)
    assert r.status_code == 429 and journal(mock) == []
    assert _db.q1("SELECT COALESCE(sum(reserved_micro), 0) FROM budget_periods bp "
                  "JOIN budgets b ON b.id = bp.budget_id WHERE b.team_id = $1",
                  team.team_id) == 0
    assert _db.q1("SELECT count(*) FROM gateway_requests WHERE team_id = $1", team.team_id) == 0


def test_record_only_budget_never_refuses(gateway, mock):
    team = _db.make_team("recordonly", budget_micro=None)
    _db.q("INSERT INTO budgets (team_id, period, limit_micro, enforce) VALUES ($1, 'month', 0, false)",
          team.team_id)
    r = httpx.post(gateway.url + URL, json=BODY, headers=team.headers)
    assert r.status_code == 200
    reserved, settled = _db.team_period(team)
    assert reserved == 0 and settled == _db.request_row(r.headers["X-Gateway-Request-Id"])["cost_micro"]


# ---- database privileges and exactly-once settlement -----------------------------------

async def _as_app(sql: str, *args: Any) -> Any:
    conn = await connect(_db.db_settings(), APP_ROLE)
    try:
        return await conn.fetch(sql, *args)
    finally:
        await conn.close()


@pytest.mark.parametrize("sql", [
    "UPDATE gateway_requests SET cost_micro = 0",
    "DELETE FROM gateway_requests",
    "INSERT INTO gateway_requests (id) VALUES (uuidv7())",
    "UPDATE budget_periods SET settled_micro = 0",
    "DELETE FROM budget_reservations",
    "UPDATE budgets SET limit_micro = 1",
    "UPDATE api_keys SET revoked_at = NULL",
    "SELECT * FROM gateway_requests",
    "SELECT * FROM schema_migrations",
])
def test_the_app_role_cannot_touch_the_ledger_directly(sql):
    _db.ensure_ready()
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        _db.run(lambda: _as_app(sql))


def test_settle_is_exactly_once_and_a_repeat_changes_nothing():
    team = _db.make_team("once", budget_micro=1000)
    rid = uuid.uuid4()
    opened = _db.run(lambda: _as_app("SELECT * FROM gw_open($1, $2, $3, 'r', false, 60, 400)",
                                     rid, team.team_id, team.api_key_id))[0]
    assert opened["ok"]
    assert _db.team_period(team) == (400, 0)
    settle = "SELECT gw_settle($1, 'succeeded', 150, 'provider', NULL, '[]'::jsonb) AS ok"
    assert _db.run(lambda: _as_app(settle, rid))[0]["ok"] is True
    assert _db.run(lambda: _as_app(settle, rid))[0]["ok"] is False
    assert _db.team_period(team) == (0, 150)


@pytest.mark.parametrize(("state", "cost"), [("expired", 1), ("in_progress", 1), ("succeeded", -1)])
def test_settle_rejects_bad_arguments(state, cost):
    team = _db.make_team("badsettle", budget_micro=1000)
    rid = uuid.uuid4()
    _db.run(lambda: _as_app("SELECT * FROM gw_open($1, $2, $3, 'r', false, 60, 10)",
                            rid, team.team_id, team.api_key_id))
    with pytest.raises(asyncpg.InvalidParameterValueError):
        _db.run(lambda: _as_app("SELECT gw_settle($1, $2, $3, 'none', NULL, '[]'::jsonb)",
                                rid, state, cost))
    _db.run(lambda: _as_app("SELECT gw_settle($1, 'failed', 0, 'none', NULL, '[]'::jsonb)", rid))


# ---- PostgreSQL down: fail closed ------------------------------------------------------

@pytest.fixture
def proxied(mock: ServerThread) -> Iterator[tuple[ServerThread, TcpProxy]]:
    proxy = TcpProxy(_db.db_settings().port)
    settings = gateway_settings(mock.url, database=_db.db_settings(
        port=proxy.port, connect_timeout_ms=800, statement_timeout_ms=800,
        settle_attempts=2).model_dump())
    gw = ServerThread(create_app(settings)).start()
    try:
        yield gw, proxy
    finally:
        proxy.restore()
        gw.stop()
        proxy.close()


def test_database_down_means_503_and_no_unmetered_call(proxied, mock):
    gw, proxy = proxied
    team = _db.make_team("dbdown")
    assert httpx.post(gw.url + URL, json=BODY, headers=team.headers).status_code == 200
    proxy.down()
    r = httpx.post(gw.url + URL, json=BODY, headers=team.headers, timeout=10)
    assert r.status_code == 503
    assert r.json()["error"]["code"] in ("budget_store_unavailable", "auth_store_unavailable")
    assert r.headers.get("retry-after") == "1"
    assert len(journal(mock)) == 1  # nothing was sent unmetered
    proxy.restore()
    assert httpx.post(gw.url + URL, json=BODY, headers=team.headers).status_code == 200


def test_database_lost_before_settle_leaves_the_hold_reserved(proxied, mock):
    gw, proxy = proxied
    team = _db.make_team("lostsettle")
    body = {"model": "demo-chat", "messages": [{"role": "user", "content": "x [[mock:hold]]"}]}
    with httpx.Client(timeout=15) as client:
        result: dict[str, httpx.Response] = {}
        t = threading.Thread(target=lambda: result.setdefault(
            "r", client.post(gw.url + URL, json=body, headers=team.headers)))
        t.start()
        wait_for(lambda: httpx.get(mock.url + "/__mock/state").json()["held"] == 1)
        proxy.down()
        httpx.post(mock.url + "/__mock/release", json={"n": 1})
        t.join(15)
    assert result["r"].status_code == 200  # the caller still gets the answer
    row = _db.request_row(result["r"].headers["X-Gateway-Request-Id"])
    # Never released: an orphan is charged in full later (ADR-003), not forgiven.
    assert row["state"] == "in_progress"
    assert _db.team_period(team) == (row["hold_micro"], 0)
    # Clean up so later invariant checks and the team's totals stay meaningful.
    _db.q("SELECT gw_settle($1, 'failed', $2, 'unknown', 'test_cleanup', '[]'::jsonb)",
          row["id"], row["hold_micro"])


def test_wrong_pepper_refuses_to_start(mock, capsys):
    _db.ensure_ready()
    os.environ["LLM_GATEWAY_TEST_OTHER_PEPPER"] = secrets.token_urlsafe(32)
    settings = gateway_settings(mock.url, auth=_db.auth_settings(
        pepper_env="LLM_GATEWAY_TEST_OTHER_PEPPER").model_dump())
    with pytest.raises(RuntimeError):
        ServerThread(create_app(settings)).start()
    err = capsys.readouterr().err  # uvicorn reports startup failures on stderr
    assert "does not match pepper version 1 on record" in err
    assert os.environ["LLM_GATEWAY_TEST_OTHER_PEPPER"] not in err


@pytest.mark.parametrize("extra", [{"max_tokens": 10**18}, {"max_completion_tokens": 2**62},
                                   {"max_tokens": 10**6, "n": 10**13}])
def test_absurd_output_caps_are_a_clean_400_not_a_database_overflow(gateway, mock, extra):
    team = _db.make_team("overflow")
    r = httpx.post(gateway.url + URL, json={**BODY, **extra}, headers=team.headers)
    assert r.status_code == 400, r.text
    assert journal(mock) == []
    assert _db.q1("SELECT count(*) FROM gateway_requests WHERE team_id = $1", team.team_id) == 0


def test_revocation_also_stops_free_calls_at_once(mock):
    """Free targets hold nothing, so gw_open's own key check is their only recheck."""
    settings = gateway_settings(mock.url, models=[{
        "alias": "demo-chat", "default_max_output": 256,
        "targets": [{"provider": "mock-a", "model": "mock-small"}]}])
    gw = ServerThread(create_app(settings)).start()
    team = _db.make_team("freerevoke", budget_micro=None)
    try:
        assert httpx.post(gw.url + URL, json=BODY, headers=team.headers).status_code == 200
        _db.q("UPDATE api_keys SET revoked_at = now() WHERE id = $1", team.api_key_id)
        r = httpx.post(gw.url + URL, json=BODY, headers=team.headers)  # auth cache still warm
        assert r.status_code == 401 and len(journal(mock)) == 1
    finally:
        gw.stop()


def test_changing_a_budget_limit_keeps_the_period_spend(gateway, mock):
    team = _db.make_team("raise", budget_micro=10**9)
    r = httpx.post(gateway.url + URL, json=BODY, headers=team.headers)
    spent = _db.request_row(r.headers["X-Gateway-Request-Id"])["cost_micro"]
    assert spent > 0 and _db.team_period(team) == (0, spent)

    async def set_limit(limit: int) -> None:
        conn = await _db.owner()
        try:
            await admin.set_budget(conn, team.name, period="month", limit_micro=limit)
        finally:
            await conn.close()

    # Raising or lowering the limit mid-month must not forget month-to-date spend.
    _db.run(lambda: set_limit(2 * 10**9))
    assert _db.team_period(team) == (0, spent)
    _db.run(lambda: set_limit(spent))  # now exactly used up
    r = httpx.post(gateway.url + URL, json=BODY, headers=team.headers)
    assert r.status_code == 429 and r.json()["error"]["code"] == "budget_exceeded"
    assert _db.q1("SELECT count(*) FROM budgets WHERE team_id = $1", team.team_id) == 1
