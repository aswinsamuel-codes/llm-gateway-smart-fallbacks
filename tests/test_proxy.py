"""Milestone 1 exit tests: gateway and mock on real sockets, no network beyond 127.0.0.1."""

from __future__ import annotations

import json
import time
from typing import Any

import httpx
import openai
import pytest
from _servers import ServerThread, gateway_settings

from llm_gateway.app import create_app

MESSAGES = [{"role": "user", "content": "Say something deterministic."}]
# The SDK requires a key; Milestone 1 has no caller auth, so any string works.
DUMMY_KEY = "m1-no-auth"  # pragma: allowlist secret


def sdk(gateway: ServerThread) -> openai.OpenAI:
    # Milestone 1 has no caller keys; the SDK insists on one, so any value works.
    return openai.OpenAI(base_url=gateway.url + "/v1", api_key=DUMMY_KEY, max_retries=0)


def direct_text(mock: ServerThread, messages: list[dict[str, Any]], **extra: Any) -> str:
    """What the mock itself answers, called without the gateway."""
    r = httpx.post(mock.url + "/v1/chat/completions",
                   json={"model": "mock-small", "messages": messages, **extra})
    r.raise_for_status()
    return r.json()["choices"][0]["message"]["content"]


def journal(mock: ServerThread) -> list[dict[str, Any]]:
    return httpx.get(mock.url + "/__mock/requests").json()


def with_marker(marker: str) -> list[dict[str, str]]:
    return [{"role": "user", "content": f"Hello {marker}"}]


def raw_stream(gateway: ServerThread, messages: list[dict[str, Any]], **extra: Any) -> tuple[
        httpx.Response, list[str]]:
    with httpx.stream("POST", gateway.url + "/v1/chat/completions", timeout=10,
                      json={"model": "demo-chat", "messages": messages, "stream": True,
                            **extra}) as r:
        lines = [line for line in r.iter_lines() if line]
        return r, lines


# ---- happy path through the unmodified OpenAI SDK --------------------------------------

def test_json_via_openai_sdk_matches_mock_exactly(gateway, mock):
    out = sdk(gateway).chat.completions.create(model="demo-chat", messages=MESSAGES)
    expected = direct_text(mock, MESSAGES)
    assert out.choices[0].message.content == expected
    assert out.choices[0].finish_reason == "stop"
    assert out.usage is not None and out.usage.completion_tokens == 12


def test_stream_via_openai_sdk_matches_mock_exactly(gateway, mock):
    stream = sdk(gateway).chat.completions.create(model="demo-chat", messages=MESSAGES,
                                                  stream=True)
    parts, finish = [], None
    for chunk in stream:
        for choice in chunk.choices:
            parts.append(choice.delta.content or "")
            finish = choice.finish_reason or finish
    assert "".join(parts) == direct_text(mock, MESSAGES)
    assert finish == "stop"


def test_gateway_headers_on_json_and_stream(gateway):
    r = httpx.post(gateway.url + "/v1/chat/completions",
                   json={"model": "demo-chat", "messages": MESSAGES})
    assert r.status_code == 200
    for resp in (r, raw_stream(gateway, MESSAGES)[0]):
        assert resp.headers["X-Gateway-Provider"] == "mock-a"
        assert resp.headers["X-Gateway-Model"] == "mock-small"
        assert resp.headers["X-Gateway-Fallback-Count"] == "0"
        assert len(resp.headers["X-Gateway-Request-Id"]) == 36
        assert "x-ratelimit-remaining-requests" in resp.headers


def test_caller_headers_never_reach_the_provider(gateway, mock):
    httpx.post(gateway.url + "/v1/chat/completions",
               json={"model": "demo-chat", "messages": MESSAGES},
               headers={"Authorization": "Bearer caller-secret",
                        "traceparent": "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01",
                        "Cookie": "session=1"})
    names = journal(mock)[-1]["header_names"]
    assert "authorization" not in names  # mock provider has no api_key_env
    assert "traceparent" not in names and "cookie" not in names


def test_models_lists_aliases(gateway):
    ids = [m.id for m in sdk(gateway).models.list()]
    assert ids == ["demo-chat"]


# ---- request checks: bad requests never reach the provider -----------------------------

@pytest.mark.parametrize(("extra", "code"), [
    ({"frobnicate": 1}, "unknown_parameter"),
    ({"functions": []}, "unsupported_parameter"),
    ({"store": True}, "unsupported_parameter"),
    ({"max_tokens": 5, "max_completion_tokens": 6}, "invalid_request"),
    ({"messages": []}, "invalid_request"),
])
def test_bad_requests_rejected_before_upstream(gateway, mock, extra, code):
    body = {"model": "demo-chat", "messages": MESSAGES, **extra}
    r = httpx.post(gateway.url + "/v1/chat/completions", json=body)
    assert r.status_code == 400
    assert r.json()["error"]["code"] == code
    assert r.headers["x-should-retry"] == "false"
    assert journal(mock) == []


def test_unknown_model_is_404(gateway, mock):
    with pytest.raises(openai.NotFoundError):
        sdk(gateway).chat.completions.create(model="nope", messages=MESSAGES)
    assert journal(mock) == []


def test_unsupported_endpoint(gateway):
    r = httpx.post(gateway.url + "/v1/responses", json={})
    assert r.status_code == 404 and r.json()["error"]["code"] == "unsupported_endpoint"


def test_default_output_cap_applies_when_caller_sends_none(mock):
    settings = gateway_settings(mock.url, models=[{
        "alias": "demo-chat", "default_max_output": 4,
        "targets": [{"provider": "mock-a", "model": "mock-small"}]}])
    gw = ServerThread(create_app(settings)).start()
    try:
        out = sdk(gw).chat.completions.create(model="demo-chat", messages=MESSAGES)
        assert out.choices[0].finish_reason == "length"
        assert out.usage.completion_tokens == 4
    finally:
        gw.stop()


# ---- upstream failures before commit: a clean error, no partial stream -----------------

@pytest.mark.parametrize(("marker", "status", "code"), [
    ("[[mock:http_error status=503]]", 502, "upstream_error"),
    ("[[mock:http_error status=500]]", 502, "upstream_error"),
    ("[[mock:http_error status=401]]", 502, "upstream_credential_error"),
    ("[[mock:http_error status=400]]", 400, "upstream_rejected_request"),
    ("[[mock:http_error status=429 retry_after=7]]", 429, "upstream_rate_limited"),
])
@pytest.mark.parametrize("stream", [False, True])
def test_upstream_status_mapping(gateway, marker, status, code, stream):
    r = httpx.post(gateway.url + "/v1/chat/completions",
                   json={"model": "demo-chat", "messages": with_marker(marker), "stream": stream})
    assert r.status_code == status
    assert r.json()["error"]["code"] == code
    if code == "upstream_rate_limited":
        assert r.headers["Retry-After"] == "7"
    else:
        assert r.headers["x-should-retry"] == "false"


@pytest.mark.parametrize("stream", [False, True])
def test_hang_after_headers_never_commits(mock, stream):
    # Headers alone must not commit: the gateway waits for a visible event.
    settings = gateway_settings(mock.url, timeouts={
        "connect_ms": 500, "first_event_ms": 800, "stream_idle_ms": 800, "total_ms": 1500})
    gw = ServerThread(create_app(settings)).start()
    try:
        started = time.monotonic()
        r = httpx.post(gw.url + "/v1/chat/completions", timeout=10,
                       json={"model": "demo-chat", "stream": stream,
                             "messages": with_marker("[[mock:hang_after_headers]]")})
        elapsed = time.monotonic() - started
        assert r.status_code == 504
        assert r.json()["error"]["code"] == "deadline_exceeded"
        assert elapsed < 3
    finally:
        gw.stop()


def test_hang_headers_times_out(gateway):
    started = time.monotonic()
    r = httpx.post(gateway.url + "/v1/chat/completions", timeout=15,
                   json={"model": "demo-chat", "stream": True,
                         "messages": with_marker("[[mock:hang_headers]]")})
    assert r.status_code == 504
    assert time.monotonic() - started < 3


def test_unreachable_provider_is_502():
    with ServerThreadless() as port:
        settings = gateway_settings(f"http://127.0.0.1:{port}")
    gw = ServerThread(create_app(settings)).start()
    try:
        r = httpx.post(gw.url + "/v1/chat/completions",
                       json={"model": "demo-chat", "messages": MESSAGES})
        assert r.status_code == 502 and r.json()["error"]["code"] == "upstream_error"
    finally:
        gw.stop()


class ServerThreadless:
    """Reserve a free port and release it, so nothing listens there."""

    def __enter__(self) -> int:
        import socket

        self._s = socket.socket()
        self._s.bind(("127.0.0.1", 0))
        return self._s.getsockname()[1]

    def __exit__(self, *exc: object) -> None:
        self._s.close()


def test_malformed_first_event_is_502(gateway):
    r = httpx.post(gateway.url + "/v1/chat/completions",
                   json={"model": "demo-chat", "stream": True,
                         "messages": with_marker("[[mock:malformed_event at_event=0]]")})
    assert r.status_code == 502


# ---- failures after commit: an error event, and never [DONE] ---------------------------

def _error_code(lines: list[str]) -> str | None:
    for line in lines:
        if line.startswith("data: {") and '"error"' in line:
            return json.loads(line[6:])["error"]["code"]
    return None


@pytest.mark.parametrize(("marker", "code"), [
    ("[[mock:truncated after_events=4]]", "stream_interrupted"),
    ("[[mock:malformed_event at_event=4]]", "stream_interrupted"),
    ("[[mock:stall_midstream after_events=4]]", "stream_idle_timeout"),
])
def test_failure_after_commit_is_an_error_event_without_done(gateway, marker, code):
    r, lines = raw_stream(gateway, with_marker(marker))
    assert r.status_code == 200
    assert "data: [DONE]" not in lines
    assert _error_code(lines) == code


def test_truncated_stream_raises_in_the_sdk(gateway):
    stream = sdk(gateway).chat.completions.create(
        model="demo-chat", stream=True, messages=with_marker("[[mock:truncated after_events=4]]"))
    with pytest.raises(openai.APIError):
        for _ in stream:
            pass


def test_finish_reason_without_done_is_still_truncated(gateway):
    # 12 tokens: frames are role, 12 words, finish -> cut after the finish frame (14).
    _, lines = raw_stream(gateway, with_marker("[[mock:truncated after_events=14]]"))
    assert "data: [DONE]" not in lines
    assert _error_code(lines) == "stream_interrupted"


# ---- wire details ----------------------------------------------------------------------

def test_split_frames_and_utf8_give_identical_output(gateway, mock):
    marker_msgs = with_marker("[[mock:split_frames output_tokens=40]]")
    ok_text = direct_text(mock, marker_msgs)
    _, lines = raw_stream(gateway, marker_msgs)
    text = "".join(
        (json.loads(line[6:])["choices"][0]["delta"].get("content") or "")
        for line in lines if line.startswith("data: {") and json.loads(line[6:])["choices"])
    assert text == ok_text
    assert lines[-1] == "data: [DONE]"


def test_usage_chunk_forwarded_only_when_asked(gateway):
    _, without = raw_stream(gateway, MESSAGES)
    _, with_usage = raw_stream(gateway, MESSAGES, stream_options={"include_usage": True})
    usage_only = [ln for ln in with_usage if ln.startswith("data: {")
                  and json.loads(ln[6:])["choices"] == []]
    assert len(usage_only) == 1
    assert json.loads(usage_only[0][6:])["usage"]["completion_tokens"] == 12
    assert not [ln for ln in without if ln.startswith("data: {")
                and json.loads(ln[6:])["choices"] == []]


def test_missing_usage_is_still_served(gateway):
    out = sdk(gateway).chat.completions.create(
        model="demo-chat", messages=with_marker("[[mock:missing_usage]]"))
    assert out.choices[0].message.content and out.usage is None


def test_client_disconnect_closes_the_upstream_call(gateway, mock):
    body = {"model": "demo-chat", "stream": True,
            "messages": with_marker("[[mock:ok output_tokens=400 event_interval_ms=20]]")}
    with httpx.stream("POST", gateway.url + "/v1/chat/completions", json=body, timeout=10) as r:
        seen = 0
        for line in r.iter_lines():
            seen += bool(line)
            if seen >= 3:
                break
    # Wait on the mock's state, not a fixed sleep.
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        entry = journal(mock)[-1]
        if entry["client_disconnected"]:
            break
        time.sleep(0.05)
    assert entry["client_disconnected"] is True
    assert entry["completed"] is False


# ---- rate limit behind the RateLimiter interface ---------------------------------------

def test_rate_limit_refuses_before_the_provider(mock):
    settings = gateway_settings(mock.url, limits={"backend": "memory", "default_rpm": 1,
                                                  "burst": 3})
    gw = ServerThread(create_app(settings)).start()
    try:
        statuses = [httpx.post(gw.url + "/v1/chat/completions",
                               json={"model": "demo-chat", "messages": MESSAGES})
                    for _ in range(5)]
        assert [r.status_code for r in statuses] == [200, 200, 200, 429, 429]
        refused = statuses[3]
        assert refused.json()["error"]["code"] == "rate_limited"
        assert int(refused.headers["Retry-After"]) >= 1
        assert refused.headers["x-ratelimit-remaining-requests"] == "0"
        assert len(journal(mock)) == 3
    finally:
        gw.stop()
