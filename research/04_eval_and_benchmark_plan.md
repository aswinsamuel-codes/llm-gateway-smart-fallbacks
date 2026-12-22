# 04: Observability, evaluation and load-test plan

**Owner:** A4 · **Status:** Proposed, nothing built or measured · **Checked online:** 2026-12-21
**Run protocol and result format:** [../benchmarks/README.md](../benchmarks/README.md)

## Verdict

- Emit **traces through OpenTelemetry** and **metrics through `prometheus-client`** under our own `llm_gateway_` names. The GenAI conventions are still in Development, and their metric names broke again in v0.1.0 (2026-11-21).
- One CLIENT span **per upstream attempt**. Tokens go only on attempt spans, so failover is visible and tokens are not counted twice.
- **Do not plan on k6 latest.** The snapshot's k6 v2.4.0 has an open report that breaks its SSE extension. Use a small open-loop Python probe as the primary tool and pinned k6 v2.3.0 as an optional second opinion. Reject Locust.
- CI gates on **counts and invariants**, never on wall-clock latency. Latency is gated locally, by an interleaved A/B run.
- Every latency figure below is a **target** or an **injected input**. There are no measured results yet.

## 1. What the owner's spec should change

| Assumption | Problem | Change |
|---|---|---|
| "OTel GenAI conventions" are a fixed standard | Every GenAI item is `Development`. v0.1.0 replaced `gen_ai.client.operation.duration`, `gen_ai.client.token.usage` and `gen_ai.usage.cache_creation.input_tokens`, names most articles still teach | Pin v0.1.0 and keep all names in one constants module |
| The Python semconv package supplies current names | The `main` branch still lists the **old** metric names, and most `gen_ai` attributes are marked deprecated as moved | Define the strings ourselves. Do not import `_incubating` GenAI constants |
| k6 is the obvious load tool | Core k6 has no SSE: the request was closed as not planned. The community extension fails on v2.4.0 | Section 6 |
| "Gateway overhead" is one number | It mixes work before the upstream call, per-chunk relay and time lost to failed attempts | Three separate measures, section 3.2 |

Evidence: [GenAI changelog][gl], [conventions index][gi], [Python constants][py], [k6 #746][k746], [xk6-sse #90][sse90].

## 2. Trace design

### 2.1 Span taxonomy

```mermaid
flowchart TD
  C["CLIENT span in the calling service (rag-pipeline-hybrid-search, multi-agent-workflow-system)"] -->|traceparent| S["SERVER: POST /v1/chat/completions"]
  S --> A["INTERNAL: llm_gateway.auth"]
  S --> L["INTERNAL: llm_gateway.admission"]
  S --> R["INTERNAL: llm_gateway.route"]
  S --> U1["CLIENT: chat model-a, attempt 1, ERROR rate_limited"]
  S --> U2["CLIENT: chat model-b, attempt 2, OK"]
  S --> F["INTERNAL: llm_gateway.settle"]
```

| Span | Kind | Key attributes | Error when |
|---|---|---|---|
| `POST /v1/chat/completions` | SERVER | Stable HTTP attributes; `llm_gateway.request.id`, `llm_gateway.team`, `llm_gateway.model.alias`, `llm_gateway.fallback.count`, `llm_gateway.outcome` | 5xx, or a stream broken after commit |
| `llm_gateway.auth` | INTERNAL | `llm_gateway.auth.result`, `llm_gateway.auth.cache_hit` | Dependency failure. A bad key is an outcome, not a span error |
| `llm_gateway.admission` | INTERNAL | `llm_gateway.limit.decision`, `llm_gateway.limit.name`, `llm_gateway.budget.reserved_microusd`, `llm_gateway.queue.wait_ms` | Limiter or ledger unreachable |
| `llm_gateway.route` | INTERNAL | `llm_gateway.route.candidates` (count). Event `candidate_skipped` with `provider`, `model`, `reason` | No candidate left |
| `chat {gen_ai.request.model}` | CLIENT | Section 2.2 | The attempt failed |
| `llm_gateway.settle` | INTERNAL | `llm_gateway.usage.source` = `provider`, `estimated` or `missing`; `llm_gateway.cost.microusd` | Ledger write failed |

Rules:

1. **A candidate skipped by an open breaker gets an event, not a CLIENT span.** No network call happened, so a span would lie.
2. **No span event per chunk.** One `first_chunk` event only. A 2,000-chunk stream must not create 2,000 events.
3. `llm_gateway.settle` runs in a task shielded from client cancellation and may end after its parent. That is valid.
4. Turn off automatic HTTP client instrumentation for provider calls, or each attempt appears twice.
5. Backoff is visible as the gap between attempts and recorded as `llm_gateway.attempt.backoff_ms` on the next one.

### 2.2 Attempt span attributes

Requirement levels come from the [client inference span definition][span]. `error.type`, `server.address` and `server.port` are Stable; every `gen_ai.*` name is Development.

| Attribute | Value |
|---|---|
| `gen_ai.operation.name` | `chat` or `embeddings` (required) |
| `gen_ai.provider.name` | Well-known value such as `openai`, `anthropic`, `groq`, `ollama` (required) |
| `gen_ai.request.model`, `gen_ai.response.model` | Sent and returned. The returned name is allowed on spans, never on metrics |
| `gen_ai.request.stream`, `gen_ai.request.max_tokens` | From the translated request |
| `gen_ai.response.time_to_first_chunk` | Seconds, first **content** chunk only. Role-only events, keep-alives and usage events do not count |
| `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens` | Provider-reported. Input **includes** cached tokens |
| `gen_ai.usage.cache_read.input_tokens`, `gen_ai.usage.cache_write.input_tokens` | When non-zero. `cache_write` replaced `cache_creation` |
| `gen_ai.response.finish_reasons`, `gen_ai.response.id` | As returned |
| `error.type` | One `error_class` value from section 3.1 |
| `llm_gateway.attempt.number`, `llm_gateway.attempt.reason` | 1-based; `primary`, `retry` or `failover` |
| `llm_gateway.breaker.state` | State seen at dispatch |

**Deliberate deviation.** The convention says an inference span *should* cover the logical operation including automatic retries. We emit one per attempt, because a logical span crossing two providers has no single truthful `gen_ai.provider.name`. The calling service owns the logical span. Consequences:

- Token queries over traces must filter by `service.name`, since caller and gateway both report usage. The conventions warn about [this double count][gi].
- `gen_ai.response.time_to_first_chunk` here is per attempt. The time the client saw is `llm_gateway_ttft_seconds`.

### 2.3 Privacy and sampling

- Never record prompts, completions, system text, tool arguments, keys, or the opt-in `gen_ai.input.messages` family. CI enforces this with a canary string (section 8).
- Local: keep 100% of traces. Later: tail sampling in the collector that keeps every error, every trace with fallback count above 0, slow traces and a small random share. Head sampling would discard the rare failovers this design exists to show.
- Export through a bounded queue that drops when full. A dead collector must never slow a request; test X4 proves it.

## 3. Prometheus metrics

### 3.1 Bounded label values

| Label | Values | Bound |
|---|---|---|
| `team` | Team slug from the database, overflow to `_other` | 35 |
| `provider`, `model` | From the route config. Never the raw request string | 4 providers, 12 pairs |
| `route` | `chat`, `embeddings`, `models` | 3 |
| `outcome` | `ok`, `client_error`, `rate_limited`, `budget_exceeded`, `upstream_failed`, `stream_broken`, `client_disconnect`, `internal_error` | 8 |
| `error_class` | `rate_limited`, `quota_exhausted`, `server_error`, `connect_failed`, `timeout_first_token`, `timeout_idle`, `timeout_total`, `stream_truncated`, `malformed_stream`, `bad_request`, `auth_failed`, `content_filtered` | 12 |
| `limit` / `decision` | `rpm`, `tpm`, `concurrency`, `budget` / `allow`, `deny`, `fail_open`, `fail_closed` | 4 × 4 |

### 3.2 Catalogue

Buckets, in seconds. G, T and P are the boundaries the GenAI conventions specify for [duration and time to first chunk][ttfc] and [time per output token][tpot].

- **G** (TTFT, durations): `0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60`
- **P** (TPOT): `0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1`
- **O** (overhead): `0.0005, 0.001, 0.002, 0.003, 0.005, 0.0075, 0.01, 0.015, 0.025, 0.05, 0.1, 0.25`
- **Q** (queue wait): `0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5`

| Metric | Type | Labels | Series |
|---|---|---|---|
| `llm_gateway_requests_total` | Counter | `team, route, outcome` | 480 |
| `llm_gateway_request_duration_seconds` | Histogram G | `route, streaming` | 90 |
| `llm_gateway_ttft_seconds` | Histogram G | `provider, model` (the one that served) | 180 |
| `llm_gateway_tpot_seconds` | Histogram P | `provider, model` | 156 |
| `llm_gateway_upstream_ttft_seconds` | Histogram G | `provider, model` | 180 |
| `llm_gateway_upstream_attempts_total` | Counter | `provider, model, result` (`ok`, `error`, `cancelled`) | 36 |
| `llm_gateway_upstream_errors_total` | Counter | `provider, error_class` | 48 |
| `llm_gateway_requests_by_fallback_total` | Counter | `depth` (`0`, `1`, `2`, `3+`), `result` | 8 |
| `llm_gateway_fallbacks_total` | Counter | `from_provider, to_provider, reason` | 192 |
| `llm_gateway_breaker_state` | Gauge: 0 closed, 1 half-open, 2 open | `provider, model` | 12 |
| `llm_gateway_breaker_transitions_total` | Counter | `provider, model, to_state` | 36 |
| `llm_gateway_tokens_total` | Counter | `team, provider, model, kind` | 960 |
| `llm_gateway_spend_microusd_total` | Counter | `team, provider, model` | 240 |
| `llm_gateway_budget_used_ratio` | Gauge | `team, window` (`day`, `month`) | 40 |
| `llm_gateway_limiter_decisions_total` | Counter | `team, limit, decision` | 320 |
| `llm_gateway_queue_wait_seconds` | Histogram Q | `provider` | 60 |
| `llm_gateway_overhead_seconds` | Histogram O | `phase, streaming` | 90 |
| `llm_gateway_failover_penalty_seconds` | Histogram G | none | 15 |
| `llm_gateway_inflight_requests` | Gauge | `streaming` | 2 |
| `llm_gateway_dependency_errors_total` | Counter | `dependency, operation` | 8 |
| `llm_gateway_dependency_up` | Gauge | `dependency` (`redis`, `postgres`) | 2 |
| `llm_gateway_unpriced_requests_total` | Counter | `provider, model` | 12 |
| `llm_gateway_usage_missing_total` | Counter | `provider, reason` | 12 |
| `llm_gateway_price_table_age_seconds`, `llm_gateway_ledger_pending` | Gauges | none | 2 |
| `llm_gateway_event_loop_lag_seconds` | Histogram O | none | 15 |
| `llm_gateway_telemetry_dropped_total` | Counter | `signal` | 2 |
| `llm_gateway_build_info`, `process_*`, `python_*` | mixed | fixed | about 31 `[VERIFY]` |
| **Total at 20 teams** | | | **about 3,230** |

Definitions that must not drift:

- **TTFT** = first content chunk written to the client minus request received. It includes queueing and failed attempts. Not recorded if no chunk was sent.
- **TPOT** = (last chunk − first chunk) / (output tokens − 1), recorded only when the provider reported at least 2 output tokens. It is a mean over the stream and can hide a stall, so check `timeout_idle` as well.
- **Overhead**, `phase`: `pre_upstream` = request received to first upstream dispatch, minus queue wait; `relay` = total per request of chunk received to chunk written; `finalize` = last chunk to settled. `relay` includes time blocked on a slow client, so read it beside loop lag.
- **Failover penalty** = first dispatch to the winning dispatch. Provider failure is not gateway overhead, and mixing them hides both.
- **`kind` is disjoint:** `input_uncached`, `cache_read`, `cache_write`, `output`. Provider input totals include cached tokens, so using them directly would double count.
- **Spend** is a counter for dashboards. The Postgres ledger is the truth for budgets and invoices.

### 3.3 Cardinality budget

- **Budget: 5,000 series per instance. CI fails above it.** Each team costs 102 series and everything else about 1,190, so 35 teams give about 4,760. That is where the `team` cap comes from.
- Past 35 teams, drop `model` from `llm_gateway_tokens_total` first. Exact per-team, per-model figures belong in SQL.
- Disable the client's `_created` series, which add one series per counter and histogram child `[VERIFY in prometheus-client 0.27.0]`.

**Never a label:** API key or key id, request, trace or idempotency id, user or session id, `X-Gateway-Budget-Tag`, prompt text or its hash, the raw `model` string from the request, `gen_ai.response.model`, error messages, URLs, IP addresses. Caller-controlled values let one client create unlimited series. They belong on spans or ledger rows.

### 3.4 One process per instance

`prometheus-client` multiprocess mode drops exemplars, custom collectors and `process_*` metrics, and needs shared files ([docs][mp]). Run **one Uvicorn worker per container** and scale by adding scrape targets. If ADR-001 chooses several workers per container, this section must change.

## 4. Grafana dashboard

One dashboard with a `provider` variable. Alert on ratios only when there is traffic.

| # | Panel | Type | PromQL sketch |
|---|---|---|---|
| 1 | Request rate by outcome | Stacked series | `sum by (outcome) (rate(llm_gateway_requests_total[5m]))` |
| 2 | Gateway-caused error ratio | Stat | `sum(rate(llm_gateway_requests_total{outcome=~"upstream_failed\|stream_broken\|internal_error"}[5m])) / sum(rate(llm_gateway_requests_total[5m]))` |
| 3 | TTFT p50, p95 by model | Series | `histogram_quantile(0.95, sum by (le, model) (rate(llm_gateway_ttft_seconds_bucket[5m])))` |
| 4 | TPOT p50, p95 by model | Series | Same shape on `llm_gateway_tpot_seconds_bucket` |
| 5 | Overhead p50, p99 by phase | Series | `histogram_quantile(0.99, sum by (le, phase) (rate(llm_gateway_overhead_seconds_bucket[5m])))` |
| 6 | Upstream errors | Stacked series | `sum by (provider, error_class) (rate(llm_gateway_upstream_errors_total[5m]))` |
| 7 | Fallback rate | Stat and series | `sum(rate(llm_gateway_requests_by_fallback_total{depth!="0"}[5m])) / sum(rate(llm_gateway_requests_by_fallback_total[5m]))` |
| 8 | Failover flow | Table | `sum by (from_provider, to_provider, reason) (increase(llm_gateway_fallbacks_total[1h]))` |
| 9 | Breaker state | State timeline | `max by (provider, model) (llm_gateway_breaker_state)` |
| 10 | Spend per hour by team, USD | Bars | `topk(10, sum by (team) (increase(llm_gateway_spend_microusd_total[1h]))) / 1e6` |
| 11 | Budget used | Bar gauge | `max by (team) (llm_gateway_budget_used_ratio{window="month"})` |
| 12 | Limiter decisions | Stacked series | `sum by (limit, decision) (rate(llm_gateway_limiter_decisions_total[5m]))` |
| 13 | Queue wait p95 | Series | Quantile over `llm_gateway_queue_wait_seconds_bucket` by `provider` |
| 14 | In flight, loop lag, ledger pending | Series | Gauges and lag p99 |

Bucket quantiles interpolate: between 1 s and 2.5 s the true p95 could be anywhere. Use them for trends. Published benchmark figures come from raw samples only.

## 5. Alert rules

Thresholds are **starting targets** `[VERIFY after a week of real traffic]`. There is no Alertmanager in v1: rules are evaluated and shown, but notify nobody. A solo local project does not need paging, and the README should say so.

| Alert | Expression sketch | For | Severity |
|---|---|---|---|
| `LlmGatewayDown` | `up{job="llm_gateway"} == 0` | 1m | critical |
| `LlmGatewayErrorRatioHigh` | Panel 2 `> 0.05` and request rate `> 0.1` | 5m | critical |
| `LlmGatewayNoRouteLeft` | `min(llm_gateway_breaker_state) == 2` | 1m | critical |
| `LlmGatewayBreakerOpen` | `llm_gateway_breaker_state == 2` | 5m | warning |
| `LlmGatewayFallbackRateHigh` | Panel 7 `> 0.10` with the same traffic guard | 10m | warning |
| `LlmGatewayOverheadHigh` | p99 of `phase="pre_upstream"` `> 0.025` | 10m | warning |
| `LlmGatewayLimiterDegraded` | `sum(increase(llm_gateway_limiter_decisions_total{decision=~"fail_open\|fail_closed"}[5m])) > 0` | 0m | critical |
| `LlmGatewayUnpricedTraffic` | `sum(increase(llm_gateway_unpriced_requests_total[10m])) > 0` | 0m | critical |
| `LlmGatewayLedgerBacklog` | `llm_gateway_ledger_pending > 0` | 5m | critical |
| `LlmGatewayUsageMissing` | `sum(rate(llm_gateway_usage_missing_total[15m])) / sum(rate(llm_gateway_upstream_attempts_total{result="ok"}[15m])) > 0.02` | 15m | warning |
| `LlmGatewayBudgetNearLimit` | `llm_gateway_budget_used_ratio > 0.9` | 5m | info |
| `LlmGatewaySeriesBudget` | `scrape_samples_post_metric_relabeling{job="llm_gateway"} > 5000` | 10m | warning |

A counter that first appears already at 1 gives `increase()` nothing to compare, so the first event can be missed. Initialise every bounded label set of the critical counters to 0 at startup.

## 6. Load tool decision

| | Python probe (`httpx`, `httpx-sse`) | k6 | Locust |
|---|---|---|---|
| SSE | Full control, timestamps each chunk | Only through community `xk6-sse`. **v0.2.0 throws on k6 v2.4.0; reported working on v2.3.0** ([#90][sse90]) | `FastHttpUser` can stream; SSE parsing and TTFT are ours to write |
| Arrival model | Open loop, seeded schedule | Open loop, reports `dropped_iterations` ([docs][k6d]) | Users wait after each task. The docs say wait time cannot launch users to reach the target rate ([docs][loc]) |
| Precision | Raw samples | Script-side timing `[VERIFY resolution]` | Rounds to about 2 significant figures by default |
| Windows | Works | Binary, **not installed** | `--processes` needs `fork`, so it is unavailable |
| Licence | Ours | AGPL-3.0 | MIT |
| Weakness | Its own CPU ceiling | A pinned old version plus a small extension | Costs a dependency and gains little |

**Decision.** The probe is primary for overhead, load and chaos. k6 v2.3.0 with xk6-sse v0.2.0 is optional, and is used to check that the probe is not the bottleneck. Its open issue [#16][sse16] (one stream blocks the VU) is acceptable, since each VU here needs one stream.

**AGPL.** Running an unmodified k6 binary as a separate tool does not place llm-gateway-smart-fallbacks's code under AGPL, as I read the licence. Modifying and distributing k6, or offering a modified version over a network, would carry obligations. This is not legal advice. Do not vendor the binary; document the install step.

**Review this when** xk6-sse ships a release that fixes #90 or k6 gains core SSE support.

## 7. Mock LLM server and chaos matrix

### 7.1 Mock contract (port 8190)

- Each fake provider has its own base path, `/p/{provider}/v1/chat/completions`, so failover between providers is real HTTP to different upstreams.
- `PUT /__mock/plan/{provider}` sets the fault plan, `GET /__mock/journal` returns what arrived, `POST /__mock/reset` clears both. The gateway needs no test-only header or code path.
- **Determinism:** the fault for call *n* is a function of `(seed, provider, n)`. Under concurrency, which client gets a fault may vary, but the count does not. Assert counts, not identities.
- The journal records receive, first-emit and close times, whether the peer disconnected, and usage. It never stores credentials.

```json
{"seed": 42,
 "default": {"ttft_ms": 0, "chunk_interval_ms": 0, "chunks": 64, "usage": {"input": 100, "output": 64}},
 "rules": [{"calls": "1-20", "fault": "http_429", "retry_after_s": 1},
           {"calls": "21-", "fault": "none"}]}
```

Fault names: `none`, `http_429`, `http_5xx`, `http_401`, `refuse`, `hang_before_headers`, `slow_first_token`, `hang_mid_stream`, `disconnect_mid_stream`, `malformed_json`, `html_200`, `no_done`, `error_in_stream`, `usage_missing`, `split_utf8`, `keepalive_only`.

### 7.2 Commit point

Failover is allowed only until the first byte reaches the client. The gateway must therefore **hold its 200 status and headers until the first valid content chunk arrives**. Sending early headers or keep-alives would end its right to fail over.

### 7.3 Chaos matrix

Times are test configuration, not results. Config for these runs: first-token deadline 500 ms, idle deadline 500 ms, at most 3 attempts, breaker opens after 5 failures. Every row also asserts the **global invariants**: in-flight and concurrency slots return to 0, no key or prompt appears in telemetry, and ledger totals equal the journal's usage plus rows explicitly marked estimated.

| ID | Injected fault | Expected behaviour | Pass or fail assertion |
|---|---|---|---|
| C1 | **429 storm:** A returns 429 with `Retry-After` for 200 calls; B healthy | Fail over to B; stop sending to A during the retry period | 200/200 succeed through B; calls to A ≤ breaker threshold + in-flight limit + probes; `rate_limited` errors equal the journal count |
| C2 | 429 from **every** provider | Bounded attempts, then 429 or 503 with `Retry-After` | Attempts per request ≤ 3; no retry before `Retry-After`; no spend recorded |
| C3 | **Hung stream** before headers | First-token deadline fires, fail over | Client gets one complete answer from B; one `timeout_first_token` per hang; A's connection closed |
| C4 | **Hung stream** after 10 chunks | End with an SSE error event. No splice | Client has exactly 10 chunks, one error event, no `[DONE]`; `stream_broken`; B's journal is empty |
| C5 | **Slow first token:** 400 ms, then 600 ms | 400 ms passes; 600 ms fails over | Fallback count is 0, then 1. `keepalive_only` must also fail over: keep-alives do not reset the deadline |
| C6 | **Mid-stream disconnect** by A after chunk 10 | As C4 | As C4, with `stream_truncated`; partial usage is marked estimated, not 0 |
| C7 | **Malformed SSE** as first event (`malformed_json`, `html_200`) | Fail over: nothing has been sent | Success through B; `malformed_stream` = 1; no raw provider body reaches the client |
| C8 | Malformed SSE after chunk 10; also `no_done` | Error event. If a finish reason arrived without `[DONE]`, complete normally | Exact terminal event for each variant; `split_utf8` and keep-alive comments pass byte for byte |
| C9 | **Full outage of A** for 60 s, then recovery | Breaker opens, traffic moves to B, a half-open probe closes it | Client errors = 0; open calls to A ≤ probe limit; state goes 0→2→1→0; no candidate span while open |
| C10 | Outage of A and B | Fast 503 with a stable error code | No upstream call while both are open; response within 100 ms in fake-clock tests; budget reservation released |
| C11 | **Redis lost:** refused (`stop`) and hung (`pause`) | The policy in ADR-003, applied on purpose | Decision label equals the configured policy; added wait ≤ Redis timeout; back to normal within one health interval. The hung case matters more: refused connections fail fast |
| C12 | **Postgres lost:** before admission, and between response and settle | Before: no upstream call without a durable reservation, unless ADR-003 says otherwise. After: settle retries, never discards | Journal usage = ledger + pending; after recovery `llm_gateway_ledger_pending` = 0 with no duplicate rows |
| C13 | **Client disconnects** before the first token, and at chunk 10 | Cancel upstream, release the slot, settle partial usage | Mock sees the close within 1 s; `client_disconnect` = 1; result `cancelled`; breaker failure count unchanged |
| C14 | **Price-table gap** for A's model; B priced | Skip the candidate as `unpriced`; reject a wholly unpriced alias at startup | No call to A; `llm_gateway_unpriced_requests_total` = 1; no ledger row with cost 0 and tokens above 0 |
| X1 | `usage_missing` from the provider | Estimate, mark it, count it | `usage.source=estimated`; never 0 |
| X2 | Slow client reading 1 chunk/s | Backpressure reaches upstream | Gateway memory stays flat; other requests unaffected |
| X3 | Breaker recovery with 50 waiting requests | Only the probe quota reaches A | Journal count for A ≤ probe quota |
| X4 | OTel collector down or hung | Requests unaffected, telemetry dropped and counted | Same outcomes as with it up; `llm_gateway_telemetry_dropped_total` > 0 |

C1 depends on ADR-002 (does a 429 open the breaker or only start a cooldown?), and C11, C12 and C14 on ADR-003. If those differ, their policy wins and the assertion follows it. The invariants do not change.

## 8. CI gates that do not flake

| Gate | Fails when | Why it is stable |
|---|---|---|
| Chaos suite, in process | Any count or terminal-event assertion fails | Fake clock, seeded faults, no sleeps |
| Work per request | Redis round trips or SQL statements exceed the recorded budget (**targets:** 2 and 2) | A count, and a good early signal for latency |
| Series budget | Over 5,000 series, or a label outside the allowlist | Scrape and count |
| Privacy canary | A canary prompt or test key appears in spans, metrics or logs | String search |
| Span shape | Attempts ≠ CLIENT spans, a parent is missing, or tokens appear on the SERVER span | In-memory exporter |
| Alert rules | `promtool test rules` fails | Synthetic series, no clock |
| Dashboard | A panel uses a metric that is not in the catalogue | Static comparison |
| Load smoke | At 5 rps for 20 s: any lost request, or a leaked slot | Correctness only. Latency is reported and **never gates** |

All run without network access, keys or a real model. Redis and Postgres tests use service containers on Linux CI; without Docker, the in-process suite still runs on Windows.

**Latency is not a CI gate** because shared runners vary in hardware and load. It is a manual release gate on the laptop: interleaved A/B against the last tag, failing only if the 95% interval of the paired p99 change lies wholly above **+2 ms (target)**. Never retry a failed test until it passes. Quarantine it and open an issue.

## 9. Measuring overhead honestly on one laptop

The full protocol is in [benchmarks/README.md](../benchmarks/README.md). The reasoning:

| Threat | What goes wrong | Control |
|---|---|---|
| Shared CPU | The generator starves the gateway, or the reverse, and we publish contention | Separate CPU sets for gateway, mock, probe and stores; record CPU per process; a direct-to-mock run must sustain 2× the tested rate |
| Coordinated omission | A closed loop stops sending while the server stalls. Example: 10 users at 10 ms make 1,000 rps. In a 1 s stall they record about 10 slow samples, while an open schedule records about 1,000 | Fixed arrival schedule. Latency runs from the **intended** send time. Late or unsent requests are counted, never dropped |
| Open or closed model | Each answers a different question | Open for latency at a rate; closed only for "maximum concurrent streams", and labelled so |
| Warm-up | Imports, pools and caches distort early samples | Discard a 30 s warm-up, fixed before the run |
| One lucky run | Turbo, thermals and background work | 5 repeats in interleaved order. Report the median run with min and max. **Never average p99s** |
| Too few samples | A p99 from 500 samples rests on 5 values | At least 10,000 samples per cell. The 95% interval for p99 then spans roughly the 98.8th to 99.2nd percentile, if samples are independent |
| Wrong subtraction | p99(gateway) − p99(direct) is not the p99 of the overhead | Join probe and mock timestamps by request id and take the quantile of per-request overhead |
| Clock mismatch | Windows and the Docker VM have separate clocks | Probe, gateway and mock run in one clock domain. `perf_counter` is system-wide |
| Coarse timers | Windows event-loop wake-ups may be about 15.6 ms apart `[VERIFY by measuring]`, larger than the effect | Overhead runs use zero mock delay. Pacing uses recorded emit times, not requested ones |
| Observer effect | Prometheus, Grafana and tracing compete for RAM and CPU | Headline runs use the `lite` profile. The cost of tracing is measured separately, on versus off |

**What a laptop result can claim:** added latency at stated rates on this machine, and relative change between versions. It cannot claim production throughput, or a ranking against LiteLLM, Portkey or Bifrost unless each runs under this same protocol.

### Targets (none measured)

| Quantity | Target `[VERIFY]` | If missed |
|---|---|---|
| Added TTFT at 50 rps, zero-delay mock | p50 ≤ 5 ms, p99 ≤ 20 ms | Profile first, then reopen ADR-001 |
| Relay cost per chunk | p99 ≤ 2 ms | Check JSON re-serialisation |
| Concurrent streams | 200 with no lost chunk | Publish the real limit |
| Gateway RSS at 200 streams | ≤ 300 MB | Look for unbounded buffers |
| Tracing cost, on versus off | ≤ 10% of p50 overhead | Sample or trim attributes |

**Proposed trigger for ADR-001:** Python stays unless p99 added TTFT is still above 25 ms at 25 rps after one profiling pass.

## Delta vs. Existing Projects

| Project | What exists | What llm-gateway-smart-fallbacks adds here | Honest overlap |
|---|---|---|---|
| SpindleSage | Evaluation harness with synthetic cases, reporting mean latency per run; hash-chained audit log | Distributed traces, live metrics, open-loop load, percentiles from raw samples, infrastructure faults | Deterministic synthetic evaluation and labelling results honestly are the same habits. The audit log is evidence, not observability |
| CreatorOS | Token counts per model; fixed 4 s and 8 s sleeps on retry | Tokens and cost by team, visible attempts, breaker state, proof that retries are bounded | Counting tokens is not new |
| Solomon-Council | A 3 s delay to avoid free-tier limits | Tests that show behaviour during a 429 storm | None of substance |
| PDF-Analyser | Known only from the owner's description | No comparison possible | Unknown |

A text search of the first three found no OpenTelemetry or Prometheus use in their own source.

## Open items

| `[VERIFY]` | Decision it could change | How to check |
|---|---|---|
| xk6-sse #90 is fixed, and v2.3.0 works on this laptop | k6's role | Read the issue, then run one stream against the mock |
| Event-loop timer granularity on Windows | Whether native runs are publishable | Time 1,000 short `asyncio.sleep` calls |
| Python overhead against the 25 ms trigger | ADR-001 | Phase 2 spike: cells B1 and B2 |
| `opentelemetry-sdk` 1.46.2 works with FastAPI 0.168.4 on streaming responses, with the SERVER span ending at the last byte | Automatic or manual SERVER span | One streamed request with the in-memory exporter |
| `_created` series can be disabled in 0.27.0 | Series budget | Scrape and count |
| Exemplars need a Prometheus feature flag and OpenMetrics scraping | Metric-to-trace links, optional in v1 | Prometheus 3.17 docs |
| Providers send final usage on streams, including after cancellation | C6, C13 and X1 accuracy | Provider docs, then one real call each after approval |
| RAM of the `full` profile within 7.3 GB | Whether Grafana runs beside a load test | `docker stats` once Docker is installed |

## Sources

- OpenTelemetry GenAI conventions: [index and token guidance][gi], [changelog v0.1.0][gl], [client inference span][span], [time to first chunk][ttfc], [time per output token][tpot]
- [OpenTelemetry HTTP spans](https://github.com/open-telemetry/semantic-conventions/blob/main/docs/http/http-spans.md) (Stable)
- [OpenTelemetry Python GenAI metric constants][py]
- k6: [SSE request #746][k746], [dropped iterations][k6d]; xk6-sse: [#90][sse90], [#16][sse16], [releases](https://github.com/phymbert/xk6-sse/releases)
- [Locust documentation][loc]
- [prometheus-client multiprocess mode][mp], [Prometheus instrumentation practices](https://prometheus.io/docs/practices/instrumentation/)
- [Python `time` module](https://docs.python.org/3/library/time.html)
- Versions and licences: the author's version snapshot of 2026-12-21 (kept outside this repo); the pinned versions are in `pyproject.toml` and `uv.lock`

[gi]: https://github.com/open-telemetry/semantic-conventions-genai/blob/main/docs/README.md
[gl]: https://github.com/open-telemetry/semantic-conventions-genai/blob/main/CHANGELOG.md
[span]: https://github.com/open-telemetry/semantic-conventions-genai/blob/main/docs/gen-ai/registry/spans/gen_ai.client.inference.md
[ttfc]: https://github.com/open-telemetry/semantic-conventions-genai/blob/main/docs/gen-ai/registry/metrics/gen_ai.client.inference.time_to_first_chunk.md
[tpot]: https://github.com/open-telemetry/semantic-conventions-genai/blob/main/docs/gen-ai/registry/metrics/gen_ai.server.time_per_output_token.md
[py]: https://github.com/open-telemetry/opentelemetry-python/blob/main/opentelemetry-semantic-conventions/src/opentelemetry/semconv/_incubating/metrics/gen_ai_metrics.py
[k746]: https://github.com/grafana/k6/issues/746
[k6d]: https://grafana.com/docs/k6/latest/using-k6/scenarios/concepts/dropped-iterations/
[sse90]: https://github.com/phymbert/xk6-sse/issues/90
[sse16]: https://github.com/phymbert/xk6-sse/issues/16
[loc]: https://docs.locust.io/en/stable/llms-full.txt
[mp]: https://prometheus.github.io/client_python/multiprocess/
