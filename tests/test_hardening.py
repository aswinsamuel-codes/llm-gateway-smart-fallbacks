"""Regression tests for CVE-2026-142228 (CWE-409): hostile provider bodies must not
exhaust the gateway's memory.

httpx through 0.29.0 decompresses stacked Content-Encoding layers without a bound, and
no patched release exists. The gateway therefore refuses encoded bodies before reading
them, reads raw bytes under caps, and splits stream lines itself. Peak memory is
measured with tracemalloc, which traces every thread, including the in-process servers.
"""

from __future__ import annotations

import json
import tracemalloc
from collections.abc import Iterator

import httpx
import pytest
from _db import authed
from _servers import ServerThread, gateway_settings

from llm_gateway.app import create_app
from mockllm.app import gzip_bomb

BOMB_MB = 64
PEAK_LIMIT = 8 * 1024 * 1024  # far below the 64 MiB the bomb expands to


def ask(gw: ServerThread, marker: str, *, stream: bool) -> httpx.Response:
    return authed.post(gw.url + "/v1/chat/completions", timeout=30, json={
        "model": "demo-chat", "stream": stream,
        "messages": [{"role": "user", "content": f"hi {marker}"}]})


@pytest.fixture(scope="module")
def small_caps_gateway(mock: ServerThread) -> Iterator[ServerThread]:
    settings = gateway_settings(mock.url, upstream={"max_response_bytes": 65536,
                                                    "max_event_bytes": 65536})
    gw = ServerThread(create_app(settings)).start()
    yield gw
    gw.stop()


def peak_during(fn) -> tuple[object, int]:
    gzip_bomb(2, BOMB_MB)  # build the mock's payload before measuring
    gzip_bomb(3, BOMB_MB)
    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        result = fn()
        return result, tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


@pytest.mark.parametrize("layers", [1, 2])
def test_unguarded_httpx_is_vulnerable_so_the_guard_matters(mock, layers):
    """Reproduces the advisory on the pinned httpx: asking for ONE 64 KiB chunk of a
    small stacked-gzip body makes the client allocate far more than 64 KiB, because the
    decoders expand everything they are fed before chunk_size applies. If a future httpx
    bounds this, the test fails and the guard can be revisited."""
    body = {"model": "m", "messages": [{"role": "user",
                                        "content": f"[[mock:compressed layers={layers} mb={BOMB_MB}]]"}]}

    def first_chunk_unguarded() -> tuple[int, int]:
        with httpx.Client() as c, c.stream("POST", mock.url + "/v1/chat/completions", json=body) as r:
            wire = int(r.headers["content-length"])
            return wire, len(next(r.iter_bytes(chunk_size=65536)))

    (wire, got), peak = peak_during(first_chunk_unguarded)
    assert wire < 128 * 1024 and got == 65536
    assert peak > 32 * 1024 * 1024, f"peak {peak / 1e6:.1f} MB"


@pytest.mark.parametrize("layers", [1, 2, 3])
@pytest.mark.parametrize("stream", [False, True])
def test_compressed_upstream_is_refused_without_decoding(gateway, mock, layers, stream):
    r, peak = peak_during(lambda: ask(gateway, f"[[mock:compressed layers={layers} mb={BOMB_MB}]]",
                                      stream=stream))
    assert r.status_code == 502
    assert r.json()["error"]["code"] == "upstream_error"
    assert "compressed" in r.json()["error"]["message"]
    assert peak < PEAK_LIMIT, f"peak {peak / 1e6:.1f} MB"


def test_compressed_upstream_error_body_is_not_read(gateway):
    r, peak = peak_during(lambda: ask(gateway, f"[[mock:compressed layers=2 mb={BOMB_MB} status=500]]",
                                      stream=False))
    assert r.status_code == 502 and r.json()["error"]["code"] == "upstream_error"
    assert peak < PEAK_LIMIT


def test_identity_encoding_is_accepted(gateway, mock):
    httpx.put(mock.url + "/__mock/scenario", json={"scenario": "ok"})
    # The mock never compresses ok responses; the gateway always asks for identity.
    r = ask(gateway, "", stream=False)
    assert r.status_code == 200
    assert "accept-encoding" in httpx.get(mock.url + "/__mock/requests").json()[-1]["header_names"]


def test_oversized_json_body_is_capped(small_caps_gateway):
    r, peak = peak_during(lambda: ask(small_caps_gateway, "[[mock:oversized kb=4096]]", stream=False))
    assert r.status_code == 502 and r.json()["error"]["code"] == "upstream_error"
    # The mock's 4 MiB body is built in this process too, so allow for it once.
    assert peak < PEAK_LIMIT + 3 * 4 * 1024 * 1024


def test_endless_sse_line_before_commit_is_502(small_caps_gateway):
    r = ask(small_caps_gateway, "[[mock:long_event kb=2048]]", stream=True)
    assert r.status_code == 502


def test_endless_sse_line_after_commit_ends_the_stream(small_caps_gateway):
    with authed.stream("POST", small_caps_gateway.url + "/v1/chat/completions", timeout=30, json={
            "model": "demo-chat", "stream": True,
            "messages": [{"role": "user", "content": "hi [[mock:long_event kb=2048 after_events=4]]"}]}) as r:
        assert r.status_code == 200
        lines = [ln for ln in r.iter_lines() if ln]
    assert "data: [DONE]" not in lines
    errors = [json.loads(ln[6:])["error"]["code"] for ln in lines
              if ln.startswith("data: {") and '"error"' in ln]
    assert errors == ["stream_interrupted"]


def test_normal_traffic_unaffected_by_caps(small_caps_gateway):
    r = ask(small_caps_gateway, "[[mock:split_frames output_tokens=200]]", stream=True)
    assert r.status_code == 200 and r.text.rstrip().endswith("data: [DONE]")
