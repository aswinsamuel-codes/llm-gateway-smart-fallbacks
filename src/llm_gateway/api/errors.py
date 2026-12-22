"""The OpenAI-shaped error envelope (research/02 §2 "Error envelope")."""

from __future__ import annotations

import json
from typing import Any

from fastapi.responses import JSONResponse


class GatewayError(Exception):
    """An error the gateway returns to its caller, before any byte of a stream was sent."""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        *,
        type_: str = "invalid_request_error",
        param: str | None = None,
        retryable: bool = False,
        retry_after_s: int | None = None,
        billing: str = "none",
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.type = type_
        self.param = param
        self.retryable = retryable
        self.retry_after_s = retry_after_s
        # Ledger hint (research/03 §3.2): "none" = refused before generation, charge 0;
        # "unknown" = the provider may have generated and billed, charge the full hold.
        self.billing = billing


def error_payload(
    code: str,
    message: str,
    *,
    type_: str,
    request_id: str,
    param: str | None = None,
    retryable: bool = False,
    attempts: int = 0,
) -> dict[str, Any]:
    return {
        "error": {
            "message": message,
            "type": type_,
            "param": param,
            "code": code,
            "gateway": {"request_id": request_id, "retryable": retryable, "attempts": attempts},
        }
    }


def error_response(err: GatewayError, request_id: str, attempts: int = 0) -> JSONResponse:
    headers = {"X-Gateway-Request-Id": request_id}
    if not err.retryable:
        # The OpenAI SDK honours this header, so a caller that forgot to turn off
        # SDK retries does not retry what cannot succeed.
        headers["x-should-retry"] = "false"
    if err.retry_after_s is not None:
        headers["Retry-After"] = str(err.retry_after_s)
    body = error_payload(
        err.code,
        err.message,
        type_=err.type,
        request_id=request_id,
        param=err.param,
        retryable=err.retryable,
        attempts=attempts,
    )
    return JSONResponse(body, status_code=err.status, headers=headers)


def sse_error_event(code: str, message: str, request_id: str) -> bytes:
    """Error sent inside a stream after commit. The stream then closes without [DONE]."""
    body = error_payload(code, message, type_="server_error", request_id=request_id)
    return f"data: {json.dumps(body, separators=(',', ':'))}\n\n".encode()
