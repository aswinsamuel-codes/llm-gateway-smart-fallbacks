"""The gateway's HTTP application.

Order per request (research/03 §1): auth from headers, rate limit per team, parse and
validate the body, hold the budget in PostgreSQL, call the provider, settle once.
No database connection is held while the provider is called.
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

import anyio
import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from llm_gateway import billing
from llm_gateway.api import wire
from llm_gateway.api.errors import GatewayError, error_payload, error_response
from llm_gateway.auth import Authenticator, Caller, load_pepper
from llm_gateway.config import Settings
from llm_gateway.ids import uuid7
from llm_gateway.limits import RateLimiter, build_limiter
from llm_gateway.metering import Meter
from llm_gateway.providers.openai_compat import OpenAICompatProvider
from llm_gateway.store import Store, StoreUnavailable, build_store
from llm_gateway.streaming.relay import CommittedStream, commit

log = logging.getLogger("llm_gateway.access")

LEDGER_GRACE_S = 60
"""A request row expires this long after the hard request limit (research/02 §5)."""


class MeteredStreamingResponse(StreamingResponse):
    """A committed stream whose budget hold is settled however the response ends.

    Starlette may cancel the response before the body generator ever starts (a caller
    that leaves at once), and an unstarted generator never runs its ``finally``. So the
    close and the settlement live here, around the whole ASGI call, shielded.
    """

    def __init__(self, stream: CommittedStream, meter: Meter, headers: dict[str, str]) -> None:
        super().__init__(stream.body(), media_type="text/event-stream", headers=headers)
        self._stream = stream
        self._meter = meter

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                body = self.body_iterator
                if hasattr(body, "aclose"):
                    await body.aclose()  # runs the relay's own cleanup if it was paused
                await self._stream.aclose()
                await self._meter.settle_stream(self._stream.outcome)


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
            request_id = str(uuid7())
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
    """Build the app. Tests inject a limiter or HTTP client; production uses the defaults.

    Startup needs the database (the pepper self-check) and refuses to start without it.
    """
    limiter = limiter or build_limiter(settings.limits)
    pepper = load_pepper(settings.auth)  # fails before binding if the pepper is missing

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
        store = await build_store(settings.database)
        try:
            auth = Authenticator(settings.auth, store, pepper)
            try:
                await auth.self_check()
            except StoreUnavailable:
                raise RuntimeError("the database is unreachable; refusing to start") from None
            app.state.store = store
            app.state.auth = auth
            yield
        finally:
            await store.aclose()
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

    async def authenticate(request: Request) -> Caller:
        client_ip = request.client.host if request.client else "-"
        return await request.app.state.auth.authenticate(
            request.headers.get("authorization"), client_ip
        )

    @app.get("/v1/models", response_model=None)
    async def list_models(request: Request) -> dict[str, Any] | Response:
        try:
            await authenticate(request)
        except GatewayError as err:
            return error_response(err, str(uuid7()))
        return {
            "object": "list",
            "data": [
                {"id": m.alias, "object": "model", "created": 0, "owned_by": "llm-gateway"}
                for m in settings.models
            ],
        }

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request) -> Response:
        request_id = str(uuid7())
        started = time.monotonic()
        deadline = started + settings.timeouts.total_ms / 1000
        try:
            return await _chat(request, request_id, deadline)
        except GatewayError as err:
            return error_response(err, request_id)

    async def _chat(request: Request, request_id: str, deadline: float) -> Response:
        caller = await authenticate(request)  # headers only: the body is not read yet
        decision = await limiter.acquire(str(caller.team_id))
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

        meter = await _open_ledger(request, caller, request_id, body, prepared, target)
        try:
            return await _dispatch(provider, prepared, meter, headers, request_id, deadline)
        except GatewayError as err:
            await meter.settle_error(err)
            raise
        except BaseException:
            # Cancelled or crashed before an outcome: the provider may have generated.
            await meter.settle_abandoned()
            raise

    async def _open_ledger(request: Request, caller: Caller, request_id: str,
                           body: dict[str, Any], prepared: wire.PreparedRequest,
                           target: Any) -> Meter:
        price = billing.Price(target.input_micro_per_mtok, target.output_micro_per_mtok)
        input_est, hold = billing.worst_case(body, prepared.upstream_body, price)
        if hold > billing.MAX_HOLD_MICRO:
            raise GatewayError(400, "request_exceeds_budget_capacity",
                               "this request's worst-case cost is too large to hold")
        store: Store = request.app.state.store
        ttl_s = math.ceil(settings.timeouts.total_ms / 1000) + LEDGER_GRACE_S
        try:
            opened = await store.open(uuid.UUID(request_id), caller.team_id, caller.api_key_id,
                                      prepared.alias, prepared.stream, ttl_s, hold)
        except StoreUnavailable:
            raise GatewayError(503, "budget_store_unavailable",
                               "the budget store is unavailable; no unmetered calls are made",
                               type_="server_error", retryable=True, retry_after_s=1) from None
        if not opened.ok:
            if opened.reason == "key_inactive":
                raise GatewayError(401, "invalid_api_key", "invalid or missing API key")
            # Matches OpenAI's own spend-limit answer: 429, insufficient_quota, no retry.
            raise GatewayError(429, "budget_exceeded", "the team's budget is exhausted",
                               type_="insufficient_quota")
        return Meter(store, uuid.UUID(request_id), provider=target.provider,
                     upstream_model=target.model, price=price, input_estimate=input_est,
                     output_cap=billing.output_cap(prepared.upstream_body), hold_micro=hold,
                     settle_attempts=settings.database.settle_attempts)

    async def _dispatch(provider: OpenAICompatProvider, prepared: wire.PreparedRequest,
                        meter: Meter, headers: dict[str, str], request_id: str,
                        deadline: float) -> Response:
        if not prepared.stream:
            data = await provider.complete(
                prepared.upstream_body, settings.timeouts, max(deadline - time.monotonic(), 0.001)
            )
            await meter.settle_json(data)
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
                               type_="server_error", billing="unknown") from None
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
        # From here the response owns the hold: it settles however the stream ends.
        return MeteredStreamingResponse(stream, meter, headers)

    @app.api_route("/v1/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
    async def unsupported(path: str, request: Request) -> JSONResponse:
        request_id = str(uuid7())
        try:
            await authenticate(request)  # unknown routes are not revealed to anonymous callers
        except GatewayError as err:
            return error_response(err, request_id)
        body = error_payload("unsupported_endpoint", f"'/v1/{path}' is not supported",
                             type_="invalid_request_error", request_id=request_id)
        return JSONResponse(body, status_code=404,
                            headers={"X-Gateway-Request-Id": request_id,
                                     "x-should-retry": "false"})

    # Outermost first: the access log sees the guard's 503s too.
    app.add_middleware(InflightGuard, max_inflight=settings.server.max_inflight)
    app.add_middleware(AccessLog)
    return app
