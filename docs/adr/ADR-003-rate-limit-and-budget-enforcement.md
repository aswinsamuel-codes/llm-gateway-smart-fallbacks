# ADR-003: Rate-limit and budget enforcement

**Status:** Proposed
**Date:** 2026-12-21
**Detail:** [research/03_security_and_failure_modes.md](../../research/03_security_and_failure_modes.md). Table definitions: [research/02_architecture_and_schemas.md](../../research/02_architecture_and_schemas.md)

## Context

- Each team has a requests-per-minute limit, a tokens-per-minute limit and a money budget.
- Output tokens are unknown at admission, so a check against past usage alone lets parallel requests overrun together.
- A rate limit protects fairness and provider quota, and a mistake heals within minutes. A budget protects money, and a mistake is permanent. **They deserve different stores and different failure behaviour.**
- One solo builder and one 7.3 GB machine. Provider latency is expected to dominate `[VERIFY]`.

## Options

### Rate limiting

| Option | Verdict |
|---|---|
| Fixed window counters | Rejected: allows twice the limit across a window edge |
| Sliding log | Rejected: exact, but memory grows with every request, and refunds are awkward |
| GCRA | Close second. One timestamp per bucket, but refunds and debts are harder to read and explain |
| Two separate bucket calls | Rejected: RPM can be charged when TPM then refuses, and compensation can fail |
| `MULTI`/`EXEC` with `WATCH` | Rejected: retries under contention, on exactly the busiest keys |
| **One Lua token-bucket script over all buckets** | **Chosen** |

### Budget

| Option | Worst overspend | Verdict |
|---|---|---|
| Check past spend, record later | Grows with concurrency, no fixed bound | Rejected |
| Redis counter, synced to Postgres | Everything since the last sync, if Redis loses data | Rejected: two sources of truth |
| Budget leases: replicas pre-claim slices | Same as the chosen option, but slices strand on crashes | Rejected for now. Right answer at far higher traffic |
| **Reserve and settle in Postgres on every call** | Input estimation error only | **Chosen** |

### When Redis is down

| Option | Verdict |
|---|---|
| Fail open | Rejected: removes noisy-neighbour protection |
| Fail closed | Rejected: a cache restart becomes a full outage |
| **Local limiter at half the limit, split across replicas** | **Chosen** |

## Decision

1. Admission debits RPM and TPM in one Lua script: all buckets or none. Redis server time, integer units (60,000 per token), a TTL on every key, one hash tag per team.
2. TPM reserves estimated input plus the full output cap. If the caller sets no cap, the gateway injects the model's default.
3. Settlement happens exactly once, keyed by request id. Surplus is refunded if it arrives within the bucket's fill time; later refunds are dropped. Overuse becomes a bounded debt.
4. Budgets are reserved by a single conditional update in Postgres and settled with the ledger row in one transaction. The reserving statement also rechecks that the API key is active.
5. Redis down: bounded local limiter; budgets unaffected. Postgres down: **paid calls get 503.** There is no unmetered mode.
6. Uncertain outcomes are charged at the reservation and flagged `unknown`. A sweeper settles orphans in full and never releases them.

## Consequences

**Better**
- Redis can be lost at any time without losing money, so it needs no persistence or replica.
- Bounds can be stated. Rate, across any outages: `(1 + f)(cap + L*T) + k*cap`, plus refunds. Budget: input estimation error times concurrent slots.
- Revoked keys stop new paid calls as soon as the revocation commits.

**Worse**
- **Postgres is a single point of failure for every paid call.** This deliberately trades availability for spend control.
- Two extra Postgres transactions per request, serialised on one row per team; latency under contention is `[VERIFY]`.
- Callers with a large `max_tokens` get less concurrency than real usage would allow, and streams longer than the fill time get no TPM refund.
- Injecting an output cap can truncate answers for callers who never set one.
- Charging in full after crashes and blind timeouts can overcharge teams. Corrections are manual ledger entries.
- Requests larger than the local burst are refused while Redis is down.
- Lua is a second language to test, against a real server.

## Objections to the baseline

- **Admin port.** The baseline gives llm-gateway-smart-fallbacks one port, so `/admin/v1` shares 8100 with tenants and depends on an edge deny rule. A second listener on loopback (8101 proposed) fails safer.
- **`traceparent` "everywhere".** llm-gateway-smart-fallbacks should not send it to external providers. Proposed reading: internal services only.

## What would change this decision

| Evidence | Change |
|---|---|
| Budget reservation p99 above 10 ms at target load (**target**, not measured) | Leases, or splitting the budget row into shards |
| Callers often blocked by reservations while real usage is low | Reserve a fraction of the output cap for TPM; keep the full cap for budgets |
| More than one region | Per-region limits; global atomicity is not worth the latency |
| A need to serve during Postgres outages | Small pre-claimed leases per replica, with the exposure stated |
| Zero-price local models must survive Postgres outages | A no-budget route class with buffered usage records |
