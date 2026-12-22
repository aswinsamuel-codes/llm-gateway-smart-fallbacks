# ADR-002: Routing and failover

- **Status:** Proposed
- **Date:** 2026-12-22
- **Details:** [research/02](../../research/02_architecture_and_schemas.md)
- **Related:** [ADR-001](ADR-001-language-and-build-vs-wrap.md), [ADR-003](ADR-003-rate-limit-and-budget-enforcement.md)

## Context

llm-gateway-smart-fallbacks must keep serving when a provider fails, without misleading the caller. Three facts constrain it.

- **Providers are not interchangeable.** Ollama's OpenAI endpoint [does not support `tool_choice`](https://docs.ollama.com/api/openai-compatibility). Several current Claude models [reject forced tool use](https://platform.claude.com/docs/en/agents-and-tools/tool-use/define-tools). Each provider accepts a different subset of JSON Schema.
- **Committed output cannot change hands.** Once a token reaches the caller, no other model can continue the answer honestly. The baseline already allows failover only before the first byte.
- **Retries have costs.** They can make an overload worse, and a call that timed out may still be billed.

Expected deployment: one or two Python processes on one machine.

## Options

| Question | Option | Verdict |
|---|---|---|
| A fallback lacks a requested feature | Drop the feature and continue | Rejected: returns a wrong answer with status 200 |
| | Imitate it through the prompt | Rejected: no guarantee, and it hides the difference |
| | **Filter candidates by capability** | **Chosen** |
| A sampling parameter is unsupported | Treat it as a required capability | Rejected as the default: `temperature: 0` would exclude every Claude model on API version 2026-10-21 |
| | **Drop it, report it in a header, and let a route opt into strict mode** | **Chosen** |
| Route structure | One weighted score over cost, latency and priority | Rejected: weights are hard to explain or test |
| | **Ordered tiers, one policy inside each tier** | **Chosen** |
| Where breaker state lives | Shared in Redis | Rejected for now: adds a network round trip and a dependency to the failure path |
| | **In each process** | **Chosen** |
| Breaker implementation | `pybreaker` | Rejected: we need neutral outcomes, epochs, probe leases and async cancellation. The breaker is also a core part of the portfolio ([ADR-001](ADR-001-language-and-build-vs-wrap.md)) |
| How to treat a 429 | Count it as a breaker failure | Rejected: the provider is healthy and usually says when to return |
| | **Start a separate cooldown** | **Chosen** |
| Controlling retries | Attempt cap only | Rejected: allows about 3x load during an outage |
| | One budget shared by retries and failover | Rejected: in-flight requests would fail in exactly the outage that failover exists for |
| | **10% budget for same-target retries; bulkhead and breaker limit failover** | **Chosen** |
| A slow provider | Hedge: send to two providers at once | Rejected: pays twice and complicates budget holds |

## Decision

1. **Filter.** Derive the required capabilities from the request. Exclude any deployment that:
   - lacks a capability;
   - rejects the JSON schema;
   - would overflow its context window;
   - has no current price.

   If none remain, return `400 capability_unavailable`.
2. **Order.** Sort by tier, then by the route's policy inside each tier: `priority` (the default), `cost` or `latency`.
3. **Commit point.** Fail over only before the first visible output event. Send no status line or headers before it. After it, end the stream with an error event and no `[DONE]`.
4. **Attempts.** At most 3, inside one overall deadline. Prefer a different target. Retry the same target only if it is the last one, at most once, with full jitter, and only while the per-deployment retry budget allows.
5. **Breakers.** One breaker per deployment and one per credential.
   - Count as failures: connect errors and timeouts, 5xx, first-token timeouts, broken streams.
   - Count as neutral: 429, 400 and caller cancellation.
   - Open after 5 consecutive failures, or when at least 10 outcomes in 30 s include 50% failures.
   - Stay open for 15 s, then double each time, up to 120 s.
6. **Half-open.** Allow one probe at a time, with a lease. Close after 2 successes in a row. Discard outcomes from earlier epochs.
7. **Budget.** Before failing over after an `unknown` attempt, raise the budget hold to cover it ([ADR-003](ADR-003-rate-limit-and-budget-enforcement.md)). If the higher hold is refused, skip that target. Never switch to a cheaper model because the budget is short.
8. **Embeddings.** Fail over only within the same `embedding_space`.
9. **Disconnects.** Cancel the upstream call when the caller disconnects.

## Consequences

**Better**
- A fallback either honours the whole request or does not run.
- Retries add at most about 10% load per deployment. Failover traffic is capped by each deployment's bulkhead.
- Failover keeps working when Redis is down.

**Worse**
- Requests that use rare features have fewer fallbacks. Forced `tool_choice` may have only one provider, so startup warns about such routes.
- Capability tables need upkeep. A stale entry causes either 400s or needless exclusions. Contract tests against real providers are manual, because CI has no keys.
- The caller hears nothing until the commit point: up to 60 s, or 150 s on routes that include Ollama.
- Failures after the commit point stay visible. The project must not claim "zero failed requests".
- Each worker detects an outage on its own: up to W x 5 failures and W probes for W workers.
- Failing over to the local model is a sharp drop in quality. `X-Gateway-Model` reports it, but only callers that read it will notice. A local tier is opt-in per route.
- Changing provider mid-conversation loses prompt caches and Claude's thinking blocks.

## What would change this decision

| Evidence | Change |
|---|---|
| More than about 4 workers, or more than one host | Share breaker state through Redis, with a local fallback |
| A4 measures too many failed requests before an outage is detected | Lower the consecutive-failure threshold, or share state |
| multi-agent-workflow-system needs OpenAI reasoning and tools together | Add a stateless Responses upstream adapter |
| Dropping thinking blocks clearly hurts tool tasks | Carry the blocks in an opaque extension field, and pin those conversations to one deployment |
| Providers do not bill calls that timed out | Stop holding budget for `unknown` attempts |
| Callers cannot accept silence before the commit point | Commit early on selected routes, giving up their failover |
