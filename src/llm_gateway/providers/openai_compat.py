"""Upstream adapter for providers that speak the OpenAI Chat Completions wire format.

Only the provider's own credential and ``Content-Type`` are sent upstream. Caller
headers (their key, ``traceparent``, cookies) are never forwarded.

Memory safety (CVE-2026-142228, CWE-409): httpx through 0.29.0 decompresses stacked
``Content-Encoding`` layers without a bound, so one small network read can expand to
gigabytes. No patched httpx exists (0.29.0 is the latest release on 2026-12-22), so:

1. the gateway asks for ``Accept-Encoding: identity``;
2. any response that still declares an encoding other than identity is refused
   *before* a body byte is read, so httpx's decoders never run;
3. bodies are read with ``aiter_raw`` (never decoded) under a byte cap, and streams
   are split into lines by a capped reader instead of ``aiter_lines``.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import anyio
import httpx

from llm_gateway.api.errors import GatewayError
from llm_gateway.config import ProviderSettings, TimeoutSettings, UpstreamSettings, env

log = logging.getLogger("llm_gateway.upstream")

_MAX_ERROR_BODY = 16_384
_IDENTITY = {"", "identity"}


class ResponseTooLarge(Exception):
    """An upstream body exceeded its byte cap."""


def check_identity_encoding(provider: str, resp: httpx.Response) -> None:
    """Refuse any declared content coding before the body is touched."""
    encoding = resp.headers.get("content-encoding", "").strip().lower()
    if encoding not in _IDENTITY:
        log.warning("upstream sent a compressed body provider=%s encoding=%.64s",
                    provider, encoding)
        raise GatewayError(502, "upstream_error",
                           "the upstream provider sent a compressed response, which is refused",
                           type_="server_error", billing="unknown")


async def read_raw_capped(resp: httpx.Response, cap: int) -> bytes:
    """Read the undecoded body, raising :class:`ResponseTooLarge` past ``cap`` bytes."""
    out = bytearray()
    async for part in resp.aiter_raw():
        out += part
        if len(out) > cap:
            raise ResponseTooLarge
    return bytes(out)


class OpenAICompatProvider:
    def __init__(self, settings: ProviderSettings, client: httpx.AsyncClient,
                 limits: UpstreamSettings | None = None) -> None:
        self.name = settings.name
        self._url = settings.base_url.rstrip("/") + "/chat/completions"
        self._api_key_env = settings.api_key_env
        self._client = client
        self.limits = limits or UpstreamSettings()

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept-Encoding": "identity"}
        if self._api_key_env:
            key = env(self._api_key_env)
            if not key:
                # Name the variable, never a value.
                raise GatewayError(
                    502,
                    "upstream_credential_error",
                    f"provider '{self.name}' has no credential configured",
                    type_="server_error",
                )
            headers["Authorization"] = f"Bearer {key}"
        return headers

    def _timeout(self, t: TimeoutSettings, read_s: float | None) -> httpx.Timeout:
        c = t.connect_ms / 1000
        return httpx.Timeout(connect=c, read=read_s, write=c, pool=c)

    async def _send(self, body: dict[str, Any], http_timeout: httpx.Timeout) -> httpx.Response:
        request = self._client.build_request(
            "POST", self._url, content=json.dumps(body).encode(), headers=self._headers(),
            timeout=http_timeout,
        )
        try:
            return await self._client.send(request, stream=True)
        except httpx.ConnectTimeout as exc:
            # On Windows a refused port shows up as a connect timeout: unreachable, not slow.
            raise _unavailable(self.name, exc) from exc
        except httpx.TimeoutException as exc:
            raise _timeout_error(self.name, exc) from exc
        except httpx.TransportError as exc:
            raise _unavailable(self.name, exc) from exc

    async def _raise_for_status(self, resp: httpx.Response) -> None:
        """Map a non-200 answer. Reads at most a small, undecoded error body."""
        if resp.status_code == 200:
            return
        content = b""
        try:
            if resp.headers.get("content-encoding", "").strip().lower() in _IDENTITY:
                try:
                    content = await read_raw_capped(resp, _MAX_ERROR_BODY)
                except (ResponseTooLarge, httpx.TransportError):
                    content = b""
        finally:
            await _close(resp)
        raise map_upstream_status(self.name, resp.status_code, content, resp.headers)

    async def complete(
        self, body: dict[str, Any], timeouts: TimeoutSettings, remaining_s: float
    ) -> dict[str, Any]:
        """Non-streaming call. The whole response must arrive within ``remaining_s``."""
        try:
            async with asyncio.timeout(remaining_s):
                resp = await self._send(body, self._timeout(timeouts, remaining_s))
                await self._raise_for_status(resp)
                try:
                    check_identity_encoding(self.name, resp)
                    raw = await read_raw_capped(resp, self.limits.max_response_bytes)
                except ResponseTooLarge:
                    raise _bad_upstream(self.name, "response exceeds max_response_bytes") from None
                except httpx.TimeoutException as exc:
                    raise _timeout_error(self.name, exc) from exc
                except httpx.TransportError as exc:
                    raise _bad_upstream(self.name, "response interrupted") from exc
                finally:
                    await _close(resp)
        except TimeoutError as exc:
            raise _timeout_error(self.name, exc) from None
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise _bad_upstream(self.name, "response is not JSON") from exc
        if not isinstance(data, dict) or not isinstance(data.get("choices"), list):
            raise _bad_upstream(self.name, "response has no choices")
        return data

    async def open_stream(self, body: dict[str, Any], timeouts: TimeoutSettings) -> httpx.Response:
        """Open a streaming call and check status and encoding. The caller owns ``aclose()``.

        No httpx read timeout here: the relay applies first-event and idle deadlines
        itself, so a ping cannot keep a stalled stream alive and a slow read is never
        cut in the middle of a frame.
        """
        resp = await self._send(body, self._timeout(timeouts, None))
        await self._raise_for_status(resp)
        try:
            check_identity_encoding(self.name, resp)
        except GatewayError:
            await _close(resp)
            raise
        return resp


async def _close(resp: httpx.Response) -> None:
    # Shielded: a cancelled request must still release its upstream connection.
    with anyio.CancelScope(shield=True):
        await resp.aclose()


def _timeout_error(provider: str, exc: Exception) -> GatewayError:
    log.warning("upstream timeout provider=%s kind=%s", provider, type(exc).__name__)
    return GatewayError(504, "deadline_exceeded", "the upstream provider timed out",
                        type_="server_error", billing="unknown")


def _unavailable(provider: str, exc: Exception) -> GatewayError:
    log.warning("upstream unreachable provider=%s kind=%s", provider, type(exc).__name__)
    return GatewayError(502, "upstream_error", "the upstream provider is unreachable",
                        type_="server_error")


def _bad_upstream(provider: str, why: str) -> GatewayError:
    log.warning("upstream protocol error provider=%s why=%s", provider, why)
    return GatewayError(502, "upstream_error", "the upstream provider sent an invalid response",
                        type_="server_error", billing="unknown")


def _upstream_message(content: bytes) -> str | None:
    try:
        message = json.loads(content)["error"]["message"]
    except (ValueError, KeyError, TypeError):
        return None
    return message[:500] if isinstance(message, str) else None


def map_upstream_status(
    provider: str, status: int, content: bytes, headers: httpx.Headers
) -> GatewayError:
    """Map a non-200 upstream answer to the gateway's own error (research/03 failure table)."""
    if status in (400, 404, 413, 422):
        # The request itself is at fault: return it, with the provider's reason.
        msg = _upstream_message(content) or "the upstream provider rejected the request"
        return GatewayError(400, "upstream_rejected_request", msg)
    if status in (401, 403):
        # The caller's key is fine; the gateway's provider credential is not.
        log.error("upstream rejected the gateway credential provider=%s status=%s",
                  provider, status)
        return GatewayError(502, "upstream_credential_error",
                            "the gateway could not authenticate to the provider",
                            type_="server_error")
    if status == 429:
        retry = headers.get("retry-after")
        retry_s = int(retry) if retry and retry.isdigit() else None
        return GatewayError(429, "upstream_rate_limited", "the upstream provider is rate limited",
                            type_="rate_limit_error", retryable=True, retry_after_s=retry_s)
    log.warning("upstream error provider=%s status=%s", provider, status)
    return GatewayError(502, "upstream_error", "the upstream provider failed",
                        type_="server_error")
