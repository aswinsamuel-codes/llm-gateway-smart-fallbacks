"""Cost arithmetic in integer micro-USD (research/02 §5, research/03 §3).

Prices are micro-USD per 1,000,000 tokens. A cost is ``ceil(sum(tokens x price) / 1e6)``,
computed with integers and rounded up once per request. Floats never touch money.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

PER = 1_000_000
MAX_HOLD_MICRO = 2**62  # well inside PostgreSQL bigint, with room for sums


@dataclass(frozen=True, slots=True)
class Price:
    input_micro_per_mtok: int
    output_micro_per_mtok: int

    @property
    def is_free(self) -> bool:
        return self.input_micro_per_mtok == 0 and self.output_micro_per_mtok == 0


@dataclass(frozen=True, slots=True)
class Usage:
    input_tokens: int
    output_tokens: int


def _ceil_div(a: int, b: int) -> int:
    return -(-a // b)


def cost_micro(usage: Usage, price: Price) -> int:
    total = usage.input_tokens * price.input_micro_per_mtok
    total += usage.output_tokens * price.output_micro_per_mtok
    return _ceil_div(total, PER)


def estimate_input_tokens(body: dict[str, Any]) -> int:
    """``ceil(utf8_bytes / 3)`` over messages, tools and response format (research/03 §3.1).

    Deliberately high for English. No tokenizer runs on the event loop.
    """
    parts = {k: body[k] for k in ("messages", "tools", "response_format") if k in body}
    size = len(json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    return _ceil_div(size, 3)


def output_cap(upstream_body: dict[str, Any]) -> int:
    """The output ceiling actually sent upstream, times ``n``. Always present (wire.prepare)."""
    cap = upstream_body.get("max_completion_tokens") or upstream_body["max_tokens"]
    n = upstream_body.get("n") or 1
    if not isinstance(n, int) or isinstance(n, bool) or n < 1:
        n = 1
    return int(cap) * n


def worst_case(body: dict[str, Any], upstream_body: dict[str, Any], price: Price) -> tuple[int, int]:
    """Return ``(input_estimate_tokens, hold_micro)`` for a request about to be sent."""
    input_est = estimate_input_tokens(body)
    hold = cost_micro(Usage(input_est, output_cap(upstream_body)), price)
    return input_est, hold


def usage_from_provider(raw: Any) -> Usage | None:
    """Accept provider usage only if it is sane; otherwise the caller estimates."""
    if not isinstance(raw, dict):
        return None
    pin, pout = raw.get("prompt_tokens"), raw.get("completion_tokens")
    for v in (pin, pout):
        if not isinstance(v, int) or isinstance(v, bool) or v < 0 or v > 100_000_000:
            return None
    return Usage(pin, pout)


def estimated_usage(input_estimate: int, output_bytes: int) -> Usage:
    """Fallback when the provider reported nothing usable: input estimate + bytes seen / 3."""
    return Usage(input_estimate, _ceil_div(max(output_bytes, 0), 3))
