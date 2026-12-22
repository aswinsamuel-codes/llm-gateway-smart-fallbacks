"""Stream relay with a commit point (research/02 §2 "Streaming contract").

1. Read upstream until the first *visible* event. Nothing reaches the caller before it,
   not even headers, so until then the request can still fail cleanly (and, from
   Milestone 4, fail over).
2. Commit: send 200, headers, the buffered events, then relay the rest.
3. After commit, a failure becomes an error event and the stream closes without [DONE].
   A stream is complete only with a finish reason *and* [DONE].
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import anyio
import httpx

from llm_gateway.api.errors import GatewayError, sse_error_event
from llm_gateway.streaming.sse import (
    SSEProtocolError,
    has_finish,
    is_usage_only,
    is_visible,
    iter_lines_capped,
    iter_sse_data,
)

log = logging.getLogger("llm_gateway.stream")

KEEPALIVE_S = 15.0


@dataclass(slots=True)
class StreamOutcome:
    """Filled in while relaying; read by the caller for logging (and the ledger later)."""

    completed: bool = False
    error_code: str | None = None
    client_disconnected: bool = False
    usage: dict[str, Any] | None = None
    events: int = field(default=0)
    output_bytes: int = 0  # generated text seen, for an estimate when usage never arrives


def _generated_bytes(chunk: dict[str, Any]) -> int:
    """UTF-8 bytes of generated text in one chunk: content, refusal, tool call parts."""
    total = 0
    choices = chunk.get("choices")
    if not isinstance(choices, list):
        return 0
    for choice in choices:
        delta = choice.get("delta") if isinstance(choice, dict) else None
        if not isinstance(delta, dict):
            continue
        for key in ("content", "refusal"):
            if isinstance(delta.get(key), str):
                total += len(delta[key].encode("utf-8"))
        for call in delta.get("tool_calls") or []:
            fn = call.get("function") if isinstance(call, dict) else None
            if isinstance(fn, dict):
                for key in ("name", "arguments"):
                    if isinstance(fn.get(key), str):
                        total += len(fn[key].encode("utf-8"))
    return total


class CommittedStream:
    """An upstream stream that has passed the commit point."""

    def __init__(
        self,
        resp: httpx.Response,
        events: AsyncIterator[str],
        buffered: list[str],
        *,
        client_wants_usage: bool,
        idle_s: float,
        deadline: float,
        request_id: str,
    ) -> None:
        self._resp = resp
        self._events = events
        self._buffered = buffered
        self._client_wants_usage = client_wants_usage
        self._idle_s = idle_s
        self._deadline = deadline
        self._request_id = request_id
        self.outcome = StreamOutcome()

    async def aclose(self) -> None:
        """Close the upstream response. Idempotent; safe if body() never started."""
        with anyio.CancelScope(shield=True):
            await self._resp.aclose()

    def _frame(self, data: str) -> bytes | None:
        chunk = json.loads(data)
        self.outcome.output_bytes += _generated_bytes(chunk)
        if isinstance(chunk.get("usage"), dict):
            self.outcome.usage = chunk["usage"]
        if is_usage_only(chunk):
            if not self._client_wants_usage:
                return None
        self.outcome.events += 1
        return f"data: {data}\n\n".encode()

    def _fail(self, code: str, message: str) -> bytes:
        self.outcome.error_code = code
        log.warning("stream ended with error request_id=%s code=%s", self._request_id, code)
        return sse_error_event(code, message, self._request_id)

    async def body(self) -> AsyncIterator[bytes]:
        pending: asyncio.Task[str] | None = None
        saw_finish = False
        try:
            for data in self._buffered:
                saw_finish = saw_finish or has_finish(json.loads(data))
                frame = self._frame(data)
                if frame:
                    yield frame
            while True:
                pending = asyncio.ensure_future(anext(self._events))
                idle_started = time.monotonic()
                while True:
                    now = time.monotonic()
                    idle_left = self._idle_s - (now - idle_started)
                    total_left = self._deadline - now
                    wait = min(KEEPALIVE_S, idle_left, total_left)
                    if wait <= 0:
                        break
                    done, _ = await asyncio.wait({pending}, timeout=wait)
                    if done:
                        break
                    if min(idle_left, total_left) > KEEPALIVE_S:
                        yield b": keep-alive\n\n"
                if not pending.done():
                    total_hit = self._deadline - time.monotonic() <= 0
                    if total_hit:
                        yield self._fail("stream_max_duration", "the stream exceeded its time limit")
                    else:
                        yield self._fail("stream_idle_timeout", "the upstream stream stalled")
                    return
                try:
                    data = pending.result()
                except StopAsyncIteration:
                    break
                except (httpx.TransportError, httpx.StreamError, SSEProtocolError):
                    yield self._fail("stream_interrupted", "the upstream stream was interrupted")
                    return
                finally:
                    pending = None
                if data == "[DONE]":
                    if saw_finish:
                        self.outcome.completed = True
                        yield b"data: [DONE]\n\n"
                    else:
                        yield self._fail("stream_interrupted", "the upstream stream ended early")
                    return
                try:
                    saw_finish = saw_finish or has_finish(json.loads(data))
                    frame = self._frame(data)
                except ValueError:
                    yield self._fail("stream_interrupted", "the upstream sent a malformed event")
                    return
                if frame:
                    yield frame
            # Upstream closed without [DONE]: truncated, even after a finish reason.
            yield self._fail("stream_interrupted", "the upstream stream ended early")
        except (asyncio.CancelledError, GeneratorExit):
            # The caller went away: Starlette cancels this generator.
            self.outcome.client_disconnected = True
            raise
        finally:
            # Starlette cancels this generator through an anyio cancel scope, which
            # re-cancels every await here. Without the shield, aclose() never runs and
            # the provider keeps generating (and billing) after the caller has left.
            with anyio.CancelScope(shield=True):
                if pending is not None and not pending.done():
                    pending.cancel()
                    with contextlib.suppress(BaseException):
                        await pending
                await self._resp.aclose()


async def commit(
    resp: httpx.Response,
    *,
    first_event_s: float,
    idle_s: float,
    deadline: float,
    client_wants_usage: bool,
    request_id: str,
    max_event_bytes: int,
) -> CommittedStream:
    """Read until the first visible event or fail. On failure the upstream is closed."""
    # aiter_raw, never aiter_lines/aiter_bytes: httpx must not decode anything.
    events = iter_sse_data(iter_lines_capped(resp.aiter_raw(), max_event_bytes), max_event_bytes)
    buffered: list[str] = []
    budget = min(first_event_s, deadline - time.monotonic())
    try:
        async with asyncio.timeout(max(budget, 0)):
            async for data in events:
                if data == "[DONE]":
                    raise GatewayError(502, "upstream_error",
                                       "the upstream stream ended before any output",
                                       type_="server_error", billing="unknown")
                try:
                    chunk = json.loads(data)
                except ValueError as exc:
                    raise GatewayError(502, "upstream_error",
                                       "the upstream provider sent an invalid response",
                                       type_="server_error", billing="unknown") from exc
                buffered.append(data)
                if is_visible(chunk):
                    return CommittedStream(
                        resp, events, buffered,
                        client_wants_usage=client_wants_usage, idle_s=idle_s,
                        deadline=deadline, request_id=request_id,
                    )
        raise GatewayError(502, "upstream_error", "the upstream stream ended before any output",
                           type_="server_error", billing="unknown")
    except TimeoutError:
        await resp.aclose()
        raise GatewayError(504, "deadline_exceeded",
                           "the upstream provider sent no output in time",
                           type_="server_error", billing="unknown") from None
    except (httpx.TransportError, httpx.StreamError, SSEProtocolError):
        with anyio.CancelScope(shield=True):
            await resp.aclose()
        raise GatewayError(502, "upstream_error", "the upstream stream was interrupted",
                           type_="server_error", billing="unknown") from None
    except BaseException:
        with anyio.CancelScope(shield=True):
            await resp.aclose()
        raise
