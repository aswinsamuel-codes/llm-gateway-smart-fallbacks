"""Upstream adapter for providers that speak the OpenAI Chat Completions wire format.

Only the provider's own credential and ``Content-Type`` are sent upstream. Caller
headers (their key, ``traceparent``, cookies) are never forwarded.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any

import httpx

from llm_gateway.api.errors import GatewayError
from llm_gateway.config import ProviderSettings, TimeoutSettings, env

log = logging.getLogger("llm_gateway.upstream")

_MAX_ERROR_BODY = 16_384


@dataclass(frozen=True, slots=True)
class Attempt:
    provider: str
    model: str


class OpenAICompatProvider:
    def __init__(self, settings: ProviderSettings, client: httpx.AsyncClient) -> None:
        self.name = settings.name
        self._url = settings.base_url.rstrip("/") + "/chat/completions"
        self._api_key_env = settings.api_key_env
        self._client = client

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

    async def complete(
        self, body: dict[str, Any], timeouts: TimeoutSettings, remaining_s: float
    ) -> dict[str, Any]:
        """Non-streaming call. The whole response must arrive within ``remaining_s``."""
        try:
            resp = await self._client.post(
                self._url,
                content=json.dumps(body).encode(),
                headers=self._headers(),
                timeout=self._timeout(timeouts, remaining_s),
            )
        except httpx.ConnectTimeout as exc:
            # On Windows a refused port shows up as a connect timeout: unreachable, not slow.
            raise _unavailable(self.name, exc) from exc
        except httpx.TimeoutException as exc:
            raise _timeout_error(self.name, exc) from exc
        except httpx.TransportError as exc:
            raise _unavailable(self.name, exc) from exc
        if resp.status_code != 200:
            raise map_upstream_status(self.name, resp.status_code, resp.content, resp.headers)
        try:
            data = resp.json()
        except ValueError as exc:
            raise _bad_upstream(self.name, "response is not JSON") from exc
        if not isinstance(data, dict) or not isinstance(data.get("choices"), list):
            raise _bad_upstream(self.name, "response has no choices")
        return data

    async def open_stream(self, body: dict[str, Any], timeouts: TimeoutSettings) -> httpx.Response:
        """Open a streaming call and check its status. The caller owns ``aclose()``.

        No httpx read timeout here: the relay applies first-event and idle deadlines
        itself, so a ping cannot keep a stalled stream alive and a slow read is never
        cut in the middle of a frame.
        """
        request = self._client.build_request(
            "POST",
            self._url,
            content=json.dumps(body).encode(),
            headers=self._headers(),
            timeout=self._timeout(timeouts, None),
        )
        try:
            resp = await self._client.send(request, stream=True)
        except httpx.ConnectTimeout as exc:
            # On Windows a refused port shows up as a connect timeout: unreachable, not slow.
            raise _unavailable(self.name, exc) from exc
        except httpx.TimeoutException as exc:
            raise _timeout_error(self.name, exc) from exc
        except httpx.TransportError as exc:
            raise _unavailable(self.name, exc) from exc
        if resp.status_code != 200:
            try:
                content = await _read_capped(resp)
            finally:
                await resp.aclose()
            raise map_upstream_status(self.name, resp.status_code, content, resp.headers)
        return resp


async def _read_capped(resp: httpx.Response) -> bytes:
    out = bytearray()
    async for part in resp.aiter_bytes():
        out += part
        if len(out) >= _MAX_ERROR_BODY:
            break
    return bytes(out[:_MAX_ERROR_BODY])


def _timeout_error(provider: str, exc: Exception) -> GatewayError:
    log.warning("upstream timeout provider=%s kind=%s", provider, type(exc).__name__)
    return GatewayError(504, "deadline_exceeded", "the upstream provider timed out",
                        type_="server_error")


def _unavailable(provider: str, exc: Exception) -> GatewayError:
    log.warning("upstream unreachable provider=%s kind=%s", provider, type(exc).__name__)
    return GatewayError(502, "upstream_error", "the upstream provider is unreachable",
                        type_="server_error")


def _bad_upstream(provider: str, why: str) -> GatewayError:
    log.warning("upstream protocol error provider=%s why=%s", provider, why)
    return GatewayError(502, "upstream_error", "the upstream provider sent an invalid response",
                        type_="server_error")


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
