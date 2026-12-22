"""Settle one request's budget hold exactly once (research/02 §5, research/03 §3.2).

| Ending                                   | State       | Charge                  | usage_source |
|------------------------------------------|-------------|-------------------------|--------------|
| Success, sane provider usage             | succeeded   | usage x price           | provider     |
| Success, usage missing or insane         | succeeded   | input est. + bytes / 3  | estimated    |
| Refused before generation (4xx, 5xx...)  | failed      | 0                       | none         |
| Sent, then timeout or garbage            | failed      | the full hold           | unknown      |
| Stream broke after commit                | interrupted | provider usage or est.  | either       |
| Caller left mid-stream                   | cancelled   | input est. + bytes / 3  | estimated    |
| Handler abandoned before an outcome      | cancelled   | the full hold           | unknown      |

Settlement runs shielded from cancellation, so a client disconnect cannot leak a hold.
If the store stays unavailable after ``settle_attempts`` tries, the hold is left
reserved (never released) and logged; ADR-003's sweeper charges such holds in full.
"""

from __future__ import annotations

import logging
import time
from typing import Any
from uuid import UUID

import anyio

from llm_gateway import billing
from llm_gateway.api.errors import GatewayError
from llm_gateway.billing import Price, Usage
from llm_gateway.store.base import Attempt, Ledger, StoreUnavailable
from llm_gateway.streaming.relay import StreamOutcome

log = logging.getLogger("llm_gateway.ledger")

SETTLE_TIMEOUT_S = 5.0


def _message_bytes(data: dict[str, Any]) -> int:
    total = 0
    for choice in data.get("choices") or []:
        msg = choice.get("message") if isinstance(choice, dict) else None
        if isinstance(msg, dict):
            for key in ("content", "refusal"):
                if isinstance(msg.get(key), str):
                    total += len(msg[key].encode("utf-8"))
            for call in msg.get("tool_calls") or []:
                fn = call.get("function") if isinstance(call, dict) else None
                if isinstance(fn, dict) and isinstance(fn.get("arguments"), str):
                    total += len(fn["arguments"].encode("utf-8"))
    return total


class Meter:
    def __init__(self, ledger: Ledger, request_id: UUID, *, provider: str, upstream_model: str,
                 price: Price, input_estimate: int, output_cap: int, hold_micro: int,
                 settle_attempts: int) -> None:
        self._ledger = ledger
        self.request_id = request_id
        self._provider = provider
        self._model = upstream_model
        self._price = price
        self._input_estimate = input_estimate
        self._output_cap = output_cap
        self.hold_micro = hold_micro
        self._attempts = settle_attempts
        self._started = time.monotonic()
        self.settled = False
        self.cost_micro: int | None = None

    def _estimate(self, output_bytes: int) -> Usage:
        est = billing.estimated_usage(self._input_estimate, output_bytes)
        return Usage(est.input_tokens, min(est.output_tokens, self._output_cap))

    async def _settle(self, *, state: str, usage: Usage | None, usage_source: str,
                      cost: int, outcome: str, http_status: int | None,
                      error_code: str | None) -> None:
        if self.settled:
            return
        self.settled = True
        self.cost_micro = cost
        attempt = Attempt(
            attempt_no=1, provider=self._provider, upstream_model=self._model,
            input_price_micro=self._price.input_micro_per_mtok,
            output_price_micro=self._price.output_micro_per_mtok,
            outcome=outcome, http_status=http_status,
            input_tokens=usage.input_tokens if usage else None,
            output_tokens=usage.output_tokens if usage else None,
            usage_source=usage_source, cost_micro=cost,
            duration_ms=int((time.monotonic() - self._started) * 1000),
        )
        with anyio.CancelScope(shield=True):
            for i in range(self._attempts):
                try:
                    with anyio.fail_after(SETTLE_TIMEOUT_S):
                        await self._ledger.settle(self.request_id, state, cost, usage_source,
                                                  error_code, [attempt])
                    return
                except (StoreUnavailable, TimeoutError):
                    if i + 1 < self._attempts:
                        await anyio.sleep(0.2 * 2**i)
            log.error("settle failed, hold left reserved request_id=%s hold_micro=%d",
                      self.request_id, self.hold_micro)

    async def settle_json(self, data: dict[str, Any]) -> None:
        usage = billing.usage_from_provider(data.get("usage"))
        source = "provider"
        if usage is None:
            usage, source = self._estimate(_message_bytes(data)), "estimated"
            log.warning("provider usage missing or invalid request_id=%s", self.request_id)
        await self._settle(state="succeeded", usage=usage, usage_source=source,
                           cost=billing.cost_micro(usage, self._price), outcome="success",
                           http_status=200, error_code=None)

    async def settle_error(self, err: GatewayError) -> None:
        if err.billing == "unknown":
            await self._settle(state="failed", usage=None, usage_source="unknown",
                               cost=self.hold_micro, outcome=err.code, http_status=None,
                               error_code=err.code)
        else:
            await self._settle(state="failed", usage=None, usage_source="none", cost=0,
                               outcome=err.code, http_status=None, error_code=err.code)

    async def settle_abandoned(self) -> None:
        await self._settle(state="cancelled", usage=None, usage_source="unknown",
                           cost=self.hold_micro, outcome="abandoned", http_status=None,
                           error_code="abandoned")

    async def settle_stream(self, outcome: StreamOutcome) -> None:
        if outcome.completed:
            state, code = "succeeded", None
        elif outcome.error_code is not None:
            state, code = "interrupted", outcome.error_code
        else:  # the caller left, whether or not the body had started
            state, code = "cancelled", "client_disconnected"
        usage = billing.usage_from_provider(outcome.usage)
        source = "provider"
        if usage is None:
            usage, source = self._estimate(outcome.output_bytes), "estimated"
        await self._settle(state=state, usage=usage, usage_source=source,
                           cost=billing.cost_micro(usage, self._price),
                           outcome="success" if outcome.completed else (code or "cancelled"),
                           http_status=200, error_code=code)
