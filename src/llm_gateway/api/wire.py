"""Request checks and the upstream body (research/02 §2 "Request fields").

Every known field falls into one class. An unknown field is a 400, because silently
ignoring it would hide a difference from what the caller asked for.

Milestone 1 forwards required-capability fields unchanged to the single target.
Filtering candidates by capability arrives with failover (Milestone 4).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from llm_gateway.api.errors import GatewayError
from llm_gateway.config import ModelSettings

STRUCTURAL = {"model", "messages", "stream", "stop", "max_tokens", "max_completion_tokens"}
CAPABILITY = {
    "tools",
    "tool_choice",
    "parallel_tool_calls",
    "response_format",
    "logprobs",
    "top_logprobs",
    "n",
    "logit_bias",
    "reasoning_effort",
}
SOFT = {"temperature", "top_p", "seed", "presence_penalty", "frequency_penalty"}
GATEWAY_OWNED = {"stream_options", "user", "metadata", "store"}
REJECTED = {
    "audio",
    "modalities",
    "web_search_options",
    "prediction",
    "functions",
    "function_call",
    "service_tier",
}
KNOWN = STRUCTURAL | CAPABILITY | SOFT | GATEWAY_OWNED
MAX_OUTPUT_CAP = 1_000_000
MAX_N = 128  # OpenAI's own limit


def _bad(code: str, message: str, param: str | None = None) -> GatewayError:
    return GatewayError(400, code, message, param=param)


@dataclass(frozen=True, slots=True)
class PreparedRequest:
    alias: str
    stream: bool
    client_wants_usage: bool
    upstream_body: dict[str, Any]


def parse_alias(body: Any) -> str:
    if not isinstance(body, dict):
        raise _bad("invalid_request", "request body must be a JSON object")
    alias = body.get("model")
    if not isinstance(alias, str) or not alias:
        raise _bad("invalid_request", "'model' is required and must be a string", "model")
    return alias


def prepare(body: dict[str, Any], model: ModelSettings, upstream_model: str) -> PreparedRequest:
    for field in body:
        if field in REJECTED:
            raise _bad("unsupported_parameter", f"'{field}' is not supported", field)
        if field not in KNOWN:
            raise _bad("unknown_parameter", f"unknown parameter '{field}'", field)
    if body.get("store") is True:
        raise _bad("unsupported_parameter", "'store: true' is not supported", "store")

    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise _bad("invalid_request", "'messages' must be a non-empty array", "messages")
    for m in messages:
        if not isinstance(m, dict) or not isinstance(m.get("role"), str):
            raise _bad("invalid_request", "each message needs a string 'role'", "messages")

    stream = body.get("stream", False)
    if not isinstance(stream, bool):
        raise _bad("invalid_request", "'stream' must be a boolean", "stream")

    caps = {k: body[k] for k in ("max_tokens", "max_completion_tokens") if body.get(k) is not None}
    for k, v in caps.items():
        if not isinstance(v, int) or isinstance(v, bool) or v < 1:
            raise _bad("invalid_request", f"'{k}' must be a positive integer", k)
        if v > MAX_OUTPUT_CAP:
            # Bounded so a budget hold can never overflow (and no model goes this high).
            raise _bad("invalid_request", f"'{k}' must be at most {MAX_OUTPUT_CAP}", k)
    n = body.get("n")
    if n is not None and (not isinstance(n, int) or isinstance(n, bool) or not 1 <= n <= MAX_N):
        raise _bad("invalid_request", f"'n' must be an integer from 1 to {MAX_N}", "n")
    if len(set(caps.values())) > 1:
        raise _bad(
            "invalid_request",
            "'max_tokens' and 'max_completion_tokens' differ; send one",
            "max_tokens",
        )

    options = body.get("stream_options")
    if options is not None and (not isinstance(options, dict) or not stream):
        raise _bad(
            "invalid_request", "'stream_options' needs an object and stream: true", "stream_options"
        )
    client_wants_usage = bool(options and options.get("include_usage"))

    upstream = {k: v for k, v in body.items() if k not in GATEWAY_OWNED}
    upstream["model"] = upstream_model
    if not caps:
        # An output cap is always sent upstream (research/02 §2).
        upstream["max_tokens"] = model.default_max_output
    if stream:
        # Usage is always requested upstream; it is forwarded only if the caller asked.
        upstream["stream_options"] = {"include_usage": True}
    return PreparedRequest(model.alias, stream, client_wants_usage, upstream)
