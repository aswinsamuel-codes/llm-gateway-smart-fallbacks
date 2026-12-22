"""Deterministic, fault-injecting OpenAI-compatible mock provider (research/05 §3).

One process is one provider, so killing the process is a real outage. It speaks the
wire format on real sockets. ``llm_gateway`` never imports this package.

Scenario selection order for each request:
1. a marker in the last user message, e.g. ``[[mock:http_error status=503]]``;
2. the next queued step from ``POST /__mock/script``;
3. the default from ``PUT /__mock/scenario``.

Output text and token counts derive from SHA-256 of (seed, model, messages): no
randomness and no clock in the content, so tests compare text exactly.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import zlib
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

# Includes multi-byte words so split_frames cuts UTF-8 characters in half.
WORDS = (
    "alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima mike "
    "november oscar papa quebec romeo sierra tango uniform victor whiskey xray yankee "
    "zulu café naïve résumé 東京 ünïcödé déjà-vu"
).split()

# Allowed parameters per scenario; anything else is a 422, never a silent "ok".
SCENARIOS: dict[str, set[str]] = {
    "ok": {"output_tokens", "event_interval_ms"},
    "hold": {"output_tokens", "event_interval_ms"},
    "http_error": {"status", "retry_after", "message"},
    "hang_headers": set(),
    "hang_after_headers": set(),
    "stall_midstream": {"after_events", "output_tokens"},
    "truncated": {"after_events", "output_tokens"},
    "malformed_event": {"at_event", "output_tokens"},
    "missing_usage": {"output_tokens", "event_interval_ms"},
    "split_frames": {"output_tokens", "event_interval_ms"},
    # Hostile providers, for the CVE-2026-142228 guards:
    "compressed": {"layers", "mb", "status"},  # stacked-gzip bomb with matching Content-Encoding
    "oversized": {"kb"},  # plain JSON body of about kb KiB
    "long_event": {"kb", "after_events"},  # one SSE line of kb KiB that never ends
}
DEFAULT_OUTPUT_TOKENS = 12
MARKER = re.compile(r"\[\[mock:([a-z_]+)((?:\s+[a-z_]+=[^\s\]]+)*)\s*\]\]")
POLL_S = 0.02
HANG_LIMIT_S = 600.0


_BOMBS: dict[tuple[int, int], bytes] = {}


def gzip_bomb(layers: int, mb: int) -> bytes:
    """``mb`` MiB of zeros under ``layers`` gzip layers, built in chunks (never held whole)."""
    key = (layers, mb)
    if key not in _BOMBS:
        data: bytes | None = None
        for layer in range(layers):
            comp = zlib.compressobj(9, zlib.DEFLATED, 31)
            out = bytearray()
            if layer == 0:
                block = bytes(1 << 20)
                for _ in range(mb):
                    out += comp.compress(block)
            else:
                out += comp.compress(data or b"")
            out += comp.flush()
            data = bytes(out)
        _BOMBS[key] = data or b""
    return _BOMBS[key]


class ScenarioError(ValueError):
    pass


@dataclass(frozen=True)
class Scenario:
    name: str
    params: dict[str, Any] = field(default_factory=dict)

    @staticmethod
    def parse(name: Any, params: Any) -> Scenario:
        if not isinstance(name, str) or name not in SCENARIOS:
            raise ScenarioError(f"unknown scenario {name!r}")
        params = params or {}
        if not isinstance(params, dict):
            raise ScenarioError("params must be an object")
        unknown = set(params) - SCENARIOS[name]
        if unknown:
            raise ScenarioError(f"unknown params for {name}: {sorted(unknown)}")
        return Scenario(name, dict(params))

    def int(self, key: str, default: int) -> int:
        value = self.params.get(key, default)
        if isinstance(value, bool) or not isinstance(value, int):
            raise ScenarioError(f"param {key} must be an integer")
        return value


@dataclass
class MockState:
    seed: str
    default: Scenario = field(default_factory=lambda: Scenario("ok"))
    script: deque[list[Any]] = field(default_factory=deque)  # [scenario, times_left]
    held: int = 0
    releases: int = 0
    active_streams: int = 0
    journal: list[dict[str, Any]] = field(default_factory=list)
    generation: int = 0  # bumped by reset; ends hangs and holds from before it

    def next_scripted(self) -> Scenario | None:
        if not self.script:
            return None
        step = self.script[0]
        step[1] -= 1
        if step[1] <= 0:
            self.script.popleft()
        return step[0]


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(p.get("text", "") for p in content if isinstance(p, dict))
    return ""


def generate(seed: str, model: str, messages: list[Any], n_tokens: int) -> list[str]:
    """The deterministic completion, as a list of tokens (one word each)."""
    material = json.dumps([seed, model, messages], sort_keys=True, ensure_ascii=False).encode()
    tokens: list[str] = []
    counter = 0
    while len(tokens) < n_tokens:
        digest = hashlib.sha256(material + counter.to_bytes(4, "big")).digest()
        tokens.extend(WORDS[b % len(WORDS)] for b in digest)
        counter += 1
    return tokens[:n_tokens]


def prompt_tokens(messages: list[Any]) -> int:
    return sum(len(_content_text(m.get("content")).split()) for m in messages if isinstance(m, dict))


def create_mock_app(seed: str = "mock") -> FastAPI:
    app = FastAPI(title="mockllm", docs_url=None, redoc_url=None, openapi_url=None)
    state = MockState(seed=seed)
    app.state.mock = state

    def choose(messages: list[Any]) -> Scenario:
        last_user = next(
            (m for m in reversed(messages) if isinstance(m, dict) and m.get("role") == "user"), None
        )
        if last_user:
            match = MARKER.search(_content_text(last_user.get("content")))
            if match:
                params: dict[str, Any] = {}
                for pair in match.group(2).split():
                    k, _, v = pair.partition("=")
                    params[k] = int(v) if v.lstrip("-").isdigit() else v
                return Scenario.parse(match.group(1), params)
        return state.next_scripted() or state.default

    async def wait_while(request: Request, gen: int, cond: Any, limit_s: float) -> bool:
        """Wait while ``cond()`` holds. Returns False if the client left or reset happened."""
        loop = asyncio.get_running_loop()
        end = loop.time() + limit_s
        while cond() and loop.time() < end:
            if state.generation != gen or await request.is_disconnected():
                return False
            await asyncio.sleep(POLL_S)
        return True

    # ---- control plane --------------------------------------------------------------

    @app.put("/__mock/scenario")
    async def set_scenario(request: Request) -> Response:
        body = await request.json()
        try:
            state.default = Scenario.parse(body.get("scenario"), body.get("params"))
        except ScenarioError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        return JSONResponse({"default": state.default.name})

    @app.post("/__mock/script")
    async def add_script(request: Request) -> Response:
        body = await request.json()
        try:
            steps = [
                [Scenario.parse(s.get("scenario"), s.get("params")), int(s.get("times", 1))]
                for s in body.get("steps", [])
            ]
        except (ScenarioError, AttributeError, TypeError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        state.script.extend(steps)
        return JSONResponse({"queued": len(state.script)})

    @app.post("/__mock/release")
    async def release(request: Request) -> Response:
        body = await request.json()
        state.releases += int(body.get("n", 1))
        return JSONResponse({"releases": state.releases, "held": state.held})

    @app.get("/__mock/state")
    async def get_state() -> Response:
        return JSONResponse({
            "default": state.default.name,
            "queued": len(state.script),
            "held": state.held,
            "active_streams": state.active_streams,
            "requests": len(state.journal),
        })

    @app.get("/__mock/requests")
    async def get_journal() -> Response:
        return JSONResponse(state.journal)

    @app.post("/__mock/reset")
    async def reset() -> Response:
        state.default = Scenario("ok")
        state.script.clear()
        state.journal.clear()
        state.releases = 0
        state.generation += 1
        return JSONResponse({"reset": True})

    # ---- data plane -----------------------------------------------------------------

    @app.get("/v1/models")
    async def models() -> Response:
        return JSONResponse({"object": "list", "data": [
            {"id": "mock-small", "object": "model", "created": 0, "owned_by": "mockllm"}]})

    @app.post("/v1/chat/completions")
    async def chat(request: Request) -> Response:
        raw = await request.body()
        try:
            body = json.loads(raw)
            messages = body["messages"]
            model = str(body.get("model", ""))
            scenario = choose(messages)
            n_out = scenario.int("output_tokens", DEFAULT_OUTPUT_TOKENS)
        except ScenarioError as exc:
            return JSONResponse({"error": {"message": str(exc), "type": "mock_error"}},
                                status_code=422)
        except (ValueError, KeyError, TypeError):
            return JSONResponse({"error": {"message": "bad request", "type": "invalid_request_error"}},
                                status_code=400)

        stream = bool(body.get("stream"))
        entry: dict[str, Any] = {
            "seq": len(state.journal) + 1,
            "model": model,
            "body_sha256": hashlib.sha256(raw).hexdigest(),
            "header_names": sorted(k.lower() for k in request.headers),
            "scenario": scenario.name,
            "stream": stream,
            "bytes_sent": 0,
            "client_disconnected": False,
            "completed": False,
        }
        state.journal.append(entry)
        gen = state.generation

        if scenario.name == "hold":
            state.held += 1
            try:
                still_here = await wait_while(request, gen, lambda: state.releases <= 0, HANG_LIMIT_S)
            finally:
                state.held -= 1
            if not still_here:
                entry["client_disconnected"] = True
                return Response(status_code=499)
            state.releases -= 1

        if scenario.name == "http_error":
            status = scenario.int("status", 500)
            headers = {}
            if "retry_after" in scenario.params:
                headers["Retry-After"] = str(scenario.int("retry_after", 1))
            message = str(scenario.params.get("message", f"mock error {status}"))
            entry["completed"] = True
            return JSONResponse({"error": {"message": message, "type": "mock_error",
                                           "code": str(status)}},
                                status_code=status, headers=headers)

        if scenario.name == "compressed":
            layers = scenario.int("layers", 2)
            media = "text/event-stream" if stream else "application/json"
            entry["completed"] = True
            return Response(gzip_bomb(layers, scenario.int("mb", 64)),
                            status_code=scenario.int("status", 200), media_type=media,
                            headers={"Content-Encoding": ", ".join(["gzip"] * layers)})

        if scenario.name == "oversized":
            filler = "x" * (scenario.int("kb", 64) * 1024)
            out = json.dumps({"id": "big", "object": "chat.completion", "created": 0, "model": model,
                              "choices": [{"index": 0, "finish_reason": "stop",
                                           "message": {"role": "assistant", "content": filler}}]}).encode()
            entry["bytes_sent"] = len(out)
            entry["completed"] = True
            return Response(out, media_type="application/json")

        if scenario.name == "hang_headers":
            await wait_while(request, gen, lambda: True, HANG_LIMIT_S)
            entry["client_disconnected"] = True
            return Response(status_code=499)

        cap = body.get("max_completion_tokens") or body.get("max_tokens")
        tokens = generate(state.seed, model, messages, n_out)
        finish = "stop"
        if isinstance(cap, int) and cap < len(tokens):
            tokens, finish = tokens[:cap], "length"
        usage = {"prompt_tokens": prompt_tokens(messages), "completion_tokens": len(tokens),
                 "total_tokens": prompt_tokens(messages) + len(tokens)}
        cid = "mockcmpl-" + hashlib.sha256(raw).hexdigest()[:12]

        if scenario.name == "hang_after_headers":
            async def silent() -> AsyncIterator[bytes]:
                try:
                    await wait_while(request, gen, lambda: True, HANG_LIMIT_S)
                    entry["client_disconnected"] = True
                    return
                    yield b""  # pragma: no cover - makes this an async generator
                except (asyncio.CancelledError, GeneratorExit):
                    entry["client_disconnected"] = True
                    raise
            media = "text/event-stream" if stream else "application/json"
            return StreamingResponse(silent(), media_type=media)

        if not stream:
            payload: dict[str, Any] = {
                "id": cid, "object": "chat.completion", "created": 0, "model": model,
                "choices": [{"index": 0, "finish_reason": finish,
                             "message": {"role": "assistant", "content": " ".join(tokens)}}],
            }
            if scenario.name != "missing_usage":
                payload["usage"] = usage
            out = json.dumps(payload, ensure_ascii=False).encode()
            entry["bytes_sent"] = len(out)
            entry["completed"] = True
            return Response(out, media_type="application/json")

        include_usage = bool((body.get("stream_options") or {}).get("include_usage"))
        interval = scenario.int("event_interval_ms", 0) / 1000

        def chunk(delta: dict[str, Any], finish_reason: str | None = None) -> dict[str, Any]:
            return {"id": cid, "object": "chat.completion.chunk", "created": 0, "model": model,
                    "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}]}

        frames: list[bytes] = []
        events: list[dict[str, Any] | str] = [chunk({"role": "assistant", "content": ""})]
        for i, tok in enumerate(tokens):
            events.append(chunk({"content": tok if i == len(tokens) - 1 else tok + " "}))
        events.append(chunk({}, finish))
        if include_usage and scenario.name != "missing_usage":
            events.append({"id": cid, "object": "chat.completion.chunk", "created": 0,
                           "model": model, "choices": [], "usage": usage})
        events.append("[DONE]")
        for ev in events:
            data = ev if isinstance(ev, str) else json.dumps(ev, ensure_ascii=False)
            frames.append(f"data: {data}\n\n".encode())

        cut = len(frames)
        if scenario.name in ("truncated", "stall_midstream"):
            cut = scenario.int("after_events", 3)
        if scenario.name == "long_event":
            # Valid frames, then one line that keeps growing and never ends.
            cut = scenario.int("after_events", 0)
            line = b"data: " + b"y" * (scenario.int("kb", 2048) * 1024)
            frames = [*frames[:cut], *(line[j:j + 65536] for j in range(0, len(line), 65536))]
            cut = len(frames)
        bad_at = scenario.int("at_event", 2) if scenario.name == "malformed_event" else -1

        async def body_iter() -> AsyncIterator[bytes]:
            state.active_streams += 1
            try:
                for i, frame in enumerate(frames[:cut]):
                    # Uvicorn drops writes to a closed socket silently, so ask explicitly.
                    if await request.is_disconnected():
                        entry["client_disconnected"] = True
                        return
                    if i == bad_at:
                        frame = b"data: {not json\n\n"
                    pieces = ([frame[j:j + 3] for j in range(0, len(frame), 3)]
                              if scenario.name == "split_frames" else [frame])
                    for piece in pieces:
                        entry["bytes_sent"] += len(piece)
                        yield piece
                    if interval:
                        await asyncio.sleep(interval)
                if scenario.name == "stall_midstream":
                    await wait_while(request, gen, lambda: True, HANG_LIMIT_S)
                    entry["client_disconnected"] = True
                    return
                entry["completed"] = True
            except (asyncio.CancelledError, GeneratorExit):
                entry["client_disconnected"] = True
                raise
            finally:
                state.active_streams -= 1

        return StreamingResponse(body_iter(), media_type="text/event-stream")

    return app
