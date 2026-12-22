"""The gateway's HTTP application (Milestone 1: proxy, one upstream, rate limit).

Milestone 1 has no caller keys yet (they arrive in Milestone 2), so every caller
shares one rate-limit bucket and the server binds to 127.0.0.1 only.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from llm_gateway.api import wire
from llm_gateway.api.errors import GatewayError, error_payload, error_response
from llm_gateway.config import Settings
from llm_gateway.limits import RateLimiter, build_limiter
from llm_gateway.providers.openai_compat import OpenAICompatProvider
from llm_gateway.streaming.relay import commit

log = logging.getLogger("llm_gateway.access")

ANONYMOUS_CALLER = "anonymous"
"""Rate-limit key for every caller until Milestone 2 adds team keys."""


class InflightGuard:
    """Pure ASGI middleware: refuse /v1 work above ``max_inflight`` instead of queueing.

    It wraps the whole ASGI call, so a stream counts until its last byte or until
    the client disconnects.
    """

    def __init__(self, app: ASGIApp, max_inflight: int) -> None:
        self.app = app
        self.max_inflight = max_inflight
        self.inflight = 0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith("/v1/"):
            await self.app(scope, receive, send)
            return
        if self.inflight >= self.max_inflight:
            request_id = str(uuid.uuid4())
            err = GatewayError(503, "capacity", "the gateway is at capacity",
                               type_="server_error", retryable=True, retry_after_s=1)
            await error_response(err, request_id)(scope, receive, send)
            return
        self.inflight += 1
        try:
            await self.app(scope, receive, send)
        finally:
            self.inflight -= 1


class AccessLog:
    """Pure ASGI access log: ids, route, status and duration. Never bodies or headers
    such as Authorization. Pure ASGI (not BaseHTTPMiddleware) so stream cancellation on
    client disconnect reaches the relay unchanged."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = time.monotonic()
        seen: dict[str, Any] = {"status": 0, "request_id": "-"}

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                seen["status"] = message["status"]
                for k, v in message.get("headers", []):
                    if k.lower() == b"x-gateway-request-id":
                        seen["request_id"] = v.decode("latin-1")
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            log.info("request_id=%s method=%s path=%s status=%s ms=%d",
                     seen["request_id"], scope["method"], scope["path"], seen["status"],
                     (time.monotonic() - started) * 1000)


def _rate_headers(limit: int, remaining: int, reset_s: float) -> dict[str, str]:
    return {
        "x-ratelimit-limit-requests": str(limit),
        "x-ratelimit-remaining-requests": str(remaining),
        "x-ratelimit-reset-requests": f"{reset_s:.3f}s",
    }


def create_app(
    settings: Settings,
    *,
    limiter: RateLimiter | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> FastAPI:
    """Build the app. Tests inject a limiter or HTTP client; production uses the defaults."""
    limiter = limiter or build_limiter(settings.limits)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        client = http_client or httpx.AsyncClient(
            limits=httpx.Limits(max_connections=settings.server.max_inflight * 2),
            follow_redirects=False,
            trust_env=False,  # never route upstream calls through an ambient proxy
        )
        app.state.providers = {
            p.name: OpenAICompatProvider(p, client, settings.upstream) for p in settings.providers
        }
        try:
            yield
        finally:
            if http_client is None:
                await client.aclose()
            await limiter.aclose()

    app = FastAPI(title="llm-gateway-smart-fallbacks", version="0.1.0", lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = settings
    app.state.limiter = limiter

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/v1/models")
    async def list_models() -> dict[str, Any]:
        return {
            "object": "list",
            "data": [
                {"id": m.alias, "object": "model", "created": 0, "owned_by": "llm-gateway"}
                for m in settings.models
            ],
        }

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request) -> Response:
        request_id = str(uuid.uuid4())
        started = time.monotonic()
        deadline = started + settings.timeouts.total_ms / 1000
        try:
            return await _chat(request, request_id, deadline)
        except GatewayError as err:
            return error_response(err, request_id)

    async def _chat(request: Request, request_id: str, deadline: float) -> Response:
        decision = await limiter.acquire(ANONYMOUS_CALLER)
        rate_headers = _rate_headers(decision.limit, decision.remaining, decision.reset_s)
        if not decision.allowed:
            if math.isinf(decision.retry_after_s):
                raise GatewayError(400, "request_exceeds_rate_capacity",
                                   "this request can never pass the rate limit")
            err = GatewayError(429, "rate_limited", "rate limit exceeded",
                               type_="rate_limit_error", retryable=True,
                               retry_after_s=max(1, math.ceil(decision.retry_after_s)))
            resp = error_response(err, request_id)
            resp.headers.update(rate_headers)
            return resp

        try:
            body = await request.json()
        except ValueError:
            raise GatewayError(400, "invalid_request", "request body is not valid JSON") from None
        alias = wire.parse_alias(body)
        model = settings.model(alias)
        if model is None:
            raise GatewayError(404, "model_not_found", f"model '{alias}' does not exist",
                               param="model")
        target = model.targets[0]  # Milestone 4 walks the ordered list
        prepared = wire.prepare(body, model, target.model)
        provider: OpenAICompatProvider = request.app.state.providers[target.provider]

        headers = {
            **rate_headers,
            "X-Gateway-Request-Id": request_id,
            "X-Gateway-Provider": provider.name,
            "X-Gateway-Model": target.model,
            "X-Gateway-Fallback-Count": "0",
        }

        if not prepared.stream:
            data = await provider.complete(
                prepared.upstream_body, settings.timeouts, max(deadline - time.monotonic(), 0.001)
            )
            return JSONResponse(data, headers=headers)

        # One first-event deadline covers connecting, upstream headers and the first
        # visible event, so neither a silent socket nor bare headers can stall us.
        first_deadline = min(time.monotonic() + settings.timeouts.first_event_ms / 1000,
                             deadline)
        try:
            async with asyncio.timeout(max(first_deadline - time.monotonic(), 0)):
                upstream = await provider.open_stream(prepared.upstream_body, settings.timeouts)
        except TimeoutError:
            raise GatewayError(504, "deadline_exceeded",
                               "the upstream provider sent no output in time",
                               type_="server_error") from None
        stream = await commit(
            upstream,
            first_event_s=max(first_deadline - time.monotonic(), 0),
            idle_s=settings.timeouts.stream_idle_ms / 1000,
            deadline=deadline,
            client_wants_usage=prepared.client_wants_usage,
            request_id=request_id,
            max_event_bytes=settings.upstream.max_event_bytes,
        )
        headers["Cache-Control"] = "no-cache"
        headers["X-Accel-Buffering"] = "no"
        return StreamingResponse(stream.body(), media_type="text/event-stream", headers=headers)

    @app.api_route("/v1/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
    async def unsupported(path: str) -> JSONResponse:
        request_id = str(uuid.uuid4())
        body = error_payload("unsupported_endpoint", f"'/v1/{path}' is not supported",
                             type_="invalid_request_error", request_id=request_id)
        return JSONResponse(body, status_code=404,
                            headers={"X-Gateway-Request-Id": request_id,
                                     "x-should-retry": "false"})

    # Outermost first: the access log sees the guard's 503s too.
    app.add_middleware(InflightGuard, max_inflight=settings.server.max_inflight)
    app.add_middleware(AccessLog)
    return app
