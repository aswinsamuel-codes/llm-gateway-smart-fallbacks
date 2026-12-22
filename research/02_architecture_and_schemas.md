# llm-gateway-smart-fallbacks: architecture, API surface and schemas

**Verdict**
- Expose stateless `POST /v1/chat/completions` and `POST /v1/embeddings`. Do not implement the Responses API in the MVP. Section 2 states what that costs.
- Use native adapters. Anthropic goes through `/v1/messages`, not its OpenAI-compatible endpoint, which Anthropic calls [not a long-term or production-ready solution for most use cases](https://platform.claude.com/docs/en/cli-sdks-libraries/libraries/openai-sdk). OpenAI and Ollama go through their Chat Completions endpoints.
- Turn each request into a set of required capabilities. A deployment that lacks one is never a candidate, so a fallback cannot silently drop a feature.
- Reserve and settle budgets in PostgreSQL, using the protocol in [ADR-003](../docs/adr/ADR-003-rate-limit-and-budget-enforcement.md). A crash can overcharge a team until someone corrects it. It never loses a charge.
- Failover is invisible to the caller only before the first output byte. After that, a failure shows up as an error event.

Design only; nothing has been built or run. Every number is a starting default or a **target** `[VERIFY]`. The routing rationale is in [ADR-002](../docs/adr/ADR-002-routing-and-failover.md). The limiter internals, key hashing and failure policy belong to A3 ([03](03_security_and_failure_modes.md)). Metric and span names belong to A4 ([04](04_eval_and_benchmark_plan.md)).

## 1. Components

```mermaid
flowchart LR
  C["Caller (OpenAI SDK)"] --> A["Auth (A3)"]
  subgraph GW["llm-gateway-smart-fallbacks process :8100"]
    A --> V["Validate, derive capabilities"]
    V --> R["Router: filter, then order"]
    R --> L["Limiter client (A3 interface)"]
    L --> B["Ledger client"]
    B --> X["Attempt loop: deadline, breaker, bulkhead"]
    X --> O["OpenAI adapter"]
    X --> N["Anthropic adapter"]
    X --> M["Ollama adapter"]
    X --> S["Shielded settlement tasks"]
    W["Sweeper"]
  end
  L --> RD[("Redis: rate buckets")]
  B --> PG[("PostgreSQL: llm_gateway")]
  S --> PG
  W --> PG
  O --> OA["OpenAI"]
  N --> AN["Anthropic"]
  M --> OL["Ollama :11434"]
```

Steps run in this order: auth, validate, route, rate limit, reserve budget, dispatch. An invalid request consumes nothing. The process never holds a database connection or transaction during an upstream call.

Deployments and routes live in `config.yaml`, following the house rule. Teams, keys, budgets, prices and the ledger live in PostgreSQL, because they change at runtime or need history. Two terms:
- A **deployment** is one `(provider, credential, base_url, upstream_model)`.
- A **route** is the alias the caller sends as `model`.

## 2. API surface

| Endpoint | MVP behaviour |
|---|---|
| `POST /v1/chat/completions` | JSON and SSE |
| `POST /v1/embeddings` | Supported. Failover only within the same embedding space |
| `GET /v1/models` | Lists the routes this key may use |
| `GET /healthz`, `/readyz`, `/metrics` | Readiness requires PostgreSQL. `/metrics` is not public |
| `POST /v1/responses`, Assistants, files, batches, audio, images, legacy completions | `404 unsupported_endpoint` |

**Why not the Responses API.** OpenAI [recommends Responses for new projects, while Chat Completions "remains supported"](https://developers.openai.com/api/docs/guides/migrate-to-responses.md). But Anthropic's compatibility layer does not support Responses, and Ollama supports [only its non-stateful form](https://docs.ollama.com/api/openai-compatibility). Its server-side state would also pin a conversation to one provider.

**Cost of that choice.** The same OpenAI guide says that from GPT-5.4, Chat Completions does not support tool calling with `reasoning_effort` other than `none`. Those deployments declare `tools_with_reasoning: false`. If multi-agent-workflow-system needs reasoning and tools together on OpenAI, the first extension is a stateless Responses *upstream* adapter.

### Request fields

Every known field falls into one class. An unknown field returns `400 unknown_parameter`, because ignoring it silently would hide a difference from the caller.

| Class | Fields | Rule |
|---|---|---|
| Structural | `messages`, `stream`, `stop`, `max_tokens`, `max_completion_tokens` | Translated. If both caps are sent, they must be equal |
| Required capability | `tools`, `tool_choice` other than `auto`, `parallel_tool_calls: false`, tool `strict`, `response_format`, image parts, `logprobs`, `n > 1`, `logit_bias`, `reasoning_effort` | Filters candidates. If none remain: `400 capability_unavailable`, naming the capability |
| Soft | `temperature`, `top_p`, `seed`, `presence_penalty`, `frequency_penalty` | Dropped where unsupported and listed in `X-Gateway-Dropped-Params`. A route with `strict_params: true` treats them as required |
| Gateway-owned | `stream_options.include_usage`, `user`, `metadata` | Usage is always requested upstream. `user` and `metadata` are not forwarded |
| Rejected | `store: true`, `audio`, audio `modalities`, `web_search_options`, `prediction`, `functions`, `service_tier` | `400 unsupported_parameter` |

- **Why sampling is soft.** Anthropic API version `2026-10-21` [removes `temperature`, `top_p` and `top_k`, so sending them returns 400 on every model](https://platform.claude.com/docs/en/api/versioning). If `temperature: 0` were a requirement, Claude could never be a fallback.
- **An output cap is always sent.** Anthropic requires one, and a budget hold needs one. If the caller sends none, the deployment's `default_max_output` applies, as in [03 §3.1](03_security_and_failure_modes.md). The caller may then see `finish_reason: "length"` where OpenAI would not have stopped.
- **`X-Gateway-Dropped-Params`** is a new response header and an addition to the baseline header table.

### Translation, and what cannot be made faithful

| Topic | OpenAI | Anthropic Messages | Ollama `/v1` | Gap and handling |
|---|---|---|---|---|
| System text | Pass through | Leading system messages go to `system` | Pass through | A system message later in the chat needs `mid_system`, which [only some Claude models support](https://platform.claude.com/docs/en/build-with-claude/mid-conversation-system-messages). Never hoisted: that changes its meaning |
| Tool definitions | `function.parameters` | `input_schema` | Pass through | None for plain schemas |
| Tool arguments | JSON string | JSON object; streamed as `input_json_delta` | JSON string | A malformed argument string in history returns 400 before dispatch |
| Tool results | One `tool` message each | Consecutive results become one user message of `tool_result` blocks | Pass through | `is_error` has no OpenAI field |
| Forced tool | Supported | `any` or `tool`, but [Opus 5.5, Sonnet 5.5 and others return 400](https://platform.claude.com/docs/en/agents-and-tools/tool-use/define-tools) | **No `tool_choice` field** in the [request struct](https://github.com/ollama/ollama/blob/main/openai/openai.go), so it is silently ignored | Capability `tool_choice_forced`. For `none`, the Ollama adapter omits `tools` |
| Strict tools | `strict` | `strict`, native API only | No | Capability `strict_tools` |
| `json_schema` | Supported | `output_config.format` | Passed as `format` | Subsets differ, see below |
| `json_object` | Supported | No equivalent | Supported | Anthropic is excluded. No prompt-based imitation |
| Reasoning | Hidden, counted as output | Thinking blocks | Depends on the model | Chat Completions cannot carry thinking blocks, see below |
| Images | URL or base64 | URL or base64 | Base64 only | The gateway never fetches URLs, which avoids SSRF. Capability `vision_url` |
| Context overflow | Error | Error, or a stop reason | Chat prompts [can be truncated without an error](https://github.com/ollama/ollama/blob/main/server/prompt.go) | Filter on estimated input plus output cap against the configured `num_ctx` |

**Schema subsets.** Anthropic [rejects](https://platform.claude.com/docs/en/build-with-claude/structured-outputs/schema-rules) `oneOf`, numeric bounds and recursive `$defs`. It requires `additionalProperties: false`, and it accepts `minLength` without enforcing it. Each deployment names a `schema_profile`, and the schema is checked against it during filtering. llm-gateway-smart-fallbacks never rewrites a schema. A refusal or a token cap can still produce invalid JSON, so callers must check `finish_reason`.

**Claude tool loops lose reasoning.** Anthropic says to return the assistant message whole, thinking blocks included. [Dropping all thinking blocks gives no error, but Claude loses that reasoning. Dropping only some of them can return 400.](https://platform.claude.com/docs/en/build-with-claude/thinking/reference/tool-use) llm-gateway-smart-fallbacks drops all of them. That is a documented quality limit, and A4 measures it.

| Anthropic `stop_reason` | `finish_reason` |
|---|---|
| `end_turn`, `stop_sequence` | `stop` |
| `max_tokens`, `model_context_window_exceeded` | `length` |
| `tool_use` | `tool_calls` |
| `refusal` | `content_filter` |
| Any other value | `stop`, and a warning counter |

**Embeddings.** Vectors from different models cannot be compared, so failover happens only between deployments with the same `embedding_space`: model, revision, dimensions and normalisation. The startup check enforces it. Anthropic [has no embedding model](https://platform.claude.com/docs/en/build-with-claude/embeddings). Token-array input is routed away from Ollama, which does not accept it.

### Streaming contract

1. **Commit point.** llm-gateway-smart-fallbacks reads upstream until the first *visible* event: a text delta, tool-call delta or refusal delta, or a finish reason. Only then does it send status 200 and headers. Thinking events and pings do not commit.
2. **The price is silence.** The caller receives nothing before the commit point, not even a keep-alive. Any proxy in front needs an idle timeout longer than the time-to-commit limit.
3. After commit, `: keep-alive` comments go out after every 15 s of silence.
4. **Usage.** Usage is always requested upstream. [That final chunk has empty `choices`, and an interrupted stream may never deliver it](https://github.com/openai/openai-python/blob/main/src/openai/types/chat/chat_completion_stream_options_param.py). llm-gateway-smart-fallbacks forwards it only if the caller asked. Anthropic's `message_delta` usage is [cumulative](https://platform.claude.com/docs/en/build-with-claude/streaming), so each value replaces the last and is never added.
5. **Completion needs a finish reason.** An upstream stream counts as complete only after a finish reason. `[DONE]` alone proves nothing: [Ollama writes it after a mid-stream error](https://github.com/ollama/ollama/blob/main/middleware/openai.go).
6. **Failure after commit.** llm-gateway-smart-fallbacks sends `data: {"error": {...}}` and closes **without** `[DONE]`. The [OpenAI Python SDK raises `APIError`](https://github.com/openai/openai-python/blob/main/src/openai/_streaming.py) on that payload.

### Error envelope

```json
{"error": {"message": "string", "type": "string", "param": null, "code": "string",
           "gateway": {"request_id": "uuid", "retryable": false, "attempts": 2}}}
```

| Status | `code` | Notes |
|---|---|---|
| 400 | `unknown_parameter`, `unsupported_parameter`, `capability_unavailable`, `context_length_exceeded`, `request_exceeds_rate_capacity` | The last is from A3: this request can never pass the limit |
| 401, 403 | `invalid_api_key`, `route_not_allowed` | An upstream 401 is never passed through as 401, because the caller's key is valid |
| 409 | `idempotency_in_progress` | See section 5 |
| 429 | `rate_limited` | A3's limiter; sends `Retry-After` |
| 429 | `budget_exceeded`, `type: insufficient_quota` | No `Retry-After`; `x-should-retry: false`. Matches A3 and OpenAI's own spend-limit 429 |
| 429 | `upstream_rate_limited` | Every candidate is cooling down; sends `Retry-After` |
| 502 | `upstream_error`, `upstream_credential_error` | The provider's error text is not returned |
| 503 | `no_healthy_deployment`, `capacity`, `budget_store_unavailable` | The first two send `Retry-After` |
| 504 | `deadline_exceeded` | |
| In stream | `stream_interrupted`, `stream_idle_timeout`, `stream_max_duration` | Status is already 200 |

Every error that llm-gateway-smart-fallbacks has already retried, or that retrying cannot fix, carries `x-should-retry: false`. The OpenAI SDK [honours that header](https://github.com/openai/openai-python/blob/main/src/openai/_base_client.py). That protects callers that forgot to turn SDK retries off.

## 3. Routing and resilience

```yaml
deployments:
  claude-main:
    provider: anthropic
    upstream_model: "<model id>"
    credential_env: ANTHROPIC_API_KEY
    context_window: 0            # required; startup fails if 0
    default_max_output: 1024
    max_in_flight: 16            # bulkhead, per process
    schema_profile: anthropic
    capabilities: [stream, tools, strict_tools, json_schema, vision_base64]
    timeouts: {connect_s: 3, first_token_s: 45, idle_s: 30}
routes:
  chat-default:
    policy: priority             # priority | cost | latency
    tiers: [[claude-main, openai-main], [ollama-local]]
    expected_output_tokens: 400  # used by the cost policy only
    strict_params: false
```

The **fallback chain** is the order of the tiers. The **policy** orders deployments only *inside* a tier, so "cheapest" can never jump ahead of "last resort".

| Policy | Order inside a tier | Weakness |
|---|---|---|
| `priority` (default) | Config order | Fixed order; does not react to cost or speed |
| `cost` | Estimated input and `expected_output_tokens` at current prices | Tokenisers differ, so near-ties are noise |
| `latency` | Per-process EWMA of time to first token. 5% of requests go to a non-leader. Samples older than 5 min are ignored | Sparse traffic gives poor estimates. Switching providers loses their prompt caches |

**Eligible** means all of these hold:
- the key may use the route;
- the deployment has every required capability;
- its schema profile accepts the schema;
- estimated input plus the output cap fits within `context_window`;
- a current price exists.

A *missing* price excludes a deployment. A *zero* price, as for local Ollama, is valid. Breaker and cooldown are checked at each attempt, not during filtering. That keeps "cannot ever serve this" (400) separate from "cannot serve this right now" (503).

### Failure classification

| Upstream result | Breaker | Next action | `usage_source` (A3) |
|---|---|---|---|
| Connect refused or timed out, DNS, TLS | Failure (one class, per [05](05_roadmap_and_mvp_spec.md)) | Fail over | `none` |
| 500, 502, 503, 504, 529 | Failure | Fail over. Retry the same target only if it is the last one | `none` `[VERIFY]` |
| Request sent, nothing received before the timeout | Failure | Fail over, after topping up the hold | `unknown`: charged in full |
| 429 with `Retry-After` | **Neutral**; starts a cooldown | Fail over. Wait only if it is the last target and the wait fits the deadline | `none` |
| 429 for spend or credit; 401, 402, 403 | Opens the **credential** breaker and alerts | Fail over | `none` |
| 404 model not found | Opens the deployment breaker and alerts | Fail over | `none` |
| 400, 413, 422 | Neutral | Returned to the caller | `none` |
| Error or idle timeout after commit | Failure | Error event; no failover | `estimated` |
| Caller disconnects | Neutral | Cancel upstream | `estimated` |

- An upstream `x-should-retry: false` forbids a same-target retry. Failover is still allowed.
- OpenAI [uses 429 for spend limits and exhausted credit](https://developers.openai.com/api/docs/guides/error-codes.md), told apart by `code`. Anthropic's [spend-cap 429 has no `retry-after`, and a self-set spend limit returns 400](https://platform.claude.com/docs/en/api/errors). The Anthropic adapter treats a 429 without `retry-after` as a 60 s cooldown. It cannot reliably tell that 400 from a bad request, so the 400 rate needs an alert.
- A 429 does not count as a breaker failure. The provider is healthy and said when to come back; opening a breaker would replace that answer with a guess.

### Circuit breaker

```mermaid
stateDiagram-v2
  [*] --> CLOSED
  CLOSED --> OPEN: "5 consecutive failures, or >= 10 outcomes in 30 s with >= 50% failed"
  OPEN --> HALF_OPEN: "open interval elapsed and a request arrives"
  HALF_OPEN --> CLOSED: "2 probes succeed in a row"
  HALF_OPEN --> OPEN: "probe fails; interval doubles, max 120 s"
  CLOSED --> CLOSED: "429, 400, caller cancel: not counted"
```

- **Breaker key.** One breaker per deployment, so one bad model does not block its siblings. A second breaker per credential catches auth and spend errors: it opens on the first one and stays open 5 min.
- **Open interval.** 15 s, matching [05's](05_roadmap_and_mvp_spec.md) `breaker.cooldown_ms`, with 20% jitter. It doubles up to 120 s and resets when the breaker closes.
- **Half-open.** One probe at a time, using real traffic; other requests skip the deployment. The probe permit has a lease and is released in `finally`, so a cancelled probe cannot block recovery.
- **When a probe counts as successful.** A stream probe succeeds at commit; a non-stream probe at the full response. A later mid-stream failure is recorded as a new CLOSED-state failure.
- **Stale outcomes.** Each transition increments an `epoch`, and outcomes from older epochs are discarded. Slow calls started before an outage therefore cannot close or reopen the breaker.
- **Atomicity.** The check and the permit grant have no `await` between them, so the single event loop needs no lock.
- **Scope: per process.** With W workers, up to W x 5 failures can occur before every worker has opened, and up to W probes can run at once. That is fine at 1 to 2 workers, and it keeps failover independent of Redis.

### Deadlines, retries, cancellation

| Limit | Default | Scope |
|---|---|---|
| Connect | 3 s | Each attempt |
| First visible token | 45 s; 120 s for an Ollama cold load | Each streaming attempt |
| Idle between upstream events | 30 s | After the first event. Pings do not reset it |
| Time to commit | 60 s; 150 s if a tier includes Ollama | Whole request: every attempt and wait |
| Non-streaming total | 120 s | Whole request |
| Streaming total | 600 s, same as A3's per-stream cap | Hard stop. Also bounds the reservation lease |

Each attempt gets `min(its own limit, time left)`. No attempt starts with less than 2 s left.

- **Attempts.** At most 3 per request. At most one retry of the same target, and only when it is the last eligible target. Backoff is full jitter: `uniform(0, min(4 s, 0.5 s x 2^n))`. `Retry-After` is a floor: jitter is added to it, never subtracted.
- **Retry budget.** One token bucket per deployment. Each first attempt adds 0.1 token; each same-target retry spends 1. Capacity is 10 and the bucket starts full, so a quiet system can still retry. This is [Google SRE's three attempts and 10% ratio](https://sre.google/sre-book/handling-overload/), which cuts worst-case amplification from about 3x to 1.1x.
- **Failover does not spend the retry budget.** If a provider dies with 100 requests in flight, a 10-token budget would fail 90 of them, in exactly the outage failover exists for. Instead, each request sends at most one failover attempt to any deployment. That load is bounded by `max_in_flight` and the breaker. A full bulkhead means "skip this target", never "queue".
- **Caller disconnect.** One task owns ASGI `receive` for the whole request and cancels the attempt on `http.disconnect`. `StreamingResponse` cannot do this job. It does not exist before commit, and [under ASGI spec 2.4 or later it only notices a disconnect when a send fails](https://github.com/encode/starlette/blob/master/starlette/responses.py). Cancelling closes the upstream response. Ollama [ties generation to the request context](https://github.com/ollama/ollama/blob/main/server/routes.go).
- **Settlement survives cancellation**, as A3 requires. It runs in an application-owned task, not in the request task and not as a `BackgroundTask`. On shutdown, llm-gateway-smart-fallbacks stops accepting requests and then drains these tasks.

```text
reserve(ceiling(first healthy candidate))      # denied: 429 budget_exceeded, no downgrade
for target in ordered(candidates):
  if attempts == 3 or time_left < 2s: break
  if cooling(target) or not breaker.try_acquire(target) or not bulkhead.try_enter(target): continue
  need = sum(hold(a) for a in attempts marked unknown) + ceiling(target)
  if need > held and not ledger.reserve(request, need): release permits; continue
  result = attempt(target, min(target.limits, time_left))
  record(target, result, epoch); release bulkhead
  if committed or ok or caller_error or cancelled: stop
if no attempt ran: 429 when every target is cooling, else 503; Retry-After = earliest recovery
```

If the budget is refused, llm-gateway-smart-fallbacks does not switch to a cheaper model. That would change answer quality without the caller's consent.

## 4. Sequences

**Happy path**

```mermaid
sequenceDiagram
  participant C as Caller
  participant G as llm-gateway-smart-fallbacks
  participant R as Redis
  participant P as PostgreSQL
  participant U as Provider A
  C->>G: "POST /v1/chat/completions (stream)"
  G->>G: "auth, validate, filter, order"
  G->>R: "acquire(request_id, team, estimate)"
  R-->>G: "allowed"
  G->>P: "insert request; gw_reserve(ceiling); COMMIT"
  G->>U: "request with output cap"
  U-->>G: "first visible token"
  G-->>C: "200, X-Gateway-* headers, first chunk"
  U-->>G: "rest of stream, usage"
  G-->>C: "rest of stream, [DONE]"
  G->>P: "gw_settle(actual, attempts); COMMIT"
  G->>R: "settle(actual tokens)"
```

**Failover before commit**

```mermaid
sequenceDiagram
  participant C as Caller
  participant G as llm-gateway-smart-fallbacks
  participant P as PostgreSQL
  participant A as Provider A
  participant B as Provider B
  G->>P: "gw_reserve(ceiling A)"
  G->>A: "attempt 1"
  A--xG: "no token before timeout (unknown)"
  G->>G: "breaker A: failure; close connection"
  G->>P: "gw_reserve(ceiling A + ceiling B)"
  P-->>G: "ok"
  G->>B: "attempt 2"
  B-->>G: "first visible token"
  G-->>C: "200, X-Gateway-Fallback-Count: 1"
  B-->>G: "finish, usage"
  G->>P: "gw_settle(hold A + actual B)"
```

**Failure after commit**

```mermaid
sequenceDiagram
  participant C as Caller
  participant G as llm-gateway-smart-fallbacks
  participant P as PostgreSQL
  participant A as Provider A
  A-->>G: "tokens"
  G-->>C: "200, chunks"
  A--xG: "connection reset, no finish reason"
  G->>G: "breaker A: failure; no failover"
  G-->>C: "data: error stream_interrupted; close without [DONE]"
  G->>P: "gw_settle(estimated), state interrupted"
  Note over G,P: "PostgreSQL down: bounded retry in memory. Process dies: sweeper charges the full hold"
```

## 5. PostgreSQL schema

These are the tables and functions that satisfy A3's requirements ([03 §3.3](03_security_and_failure_modes.md)). Assumptions:
- PostgreSQL 15 or later, for `NULLS NOT DISTINCT`.
- The application generates UUIDv7 ids.
- The app role gets `SELECT` and `INSERT`, and `EXECUTE` on the `gw_*` functions. It has **no `UPDATE` or `DELETE`** on ledger tables, as A3 requires.
- The functions are `SECURITY DEFINER` and set a fixed `search_path`. The `gw_settle` and `gw_adjust` bodies are written the same way as `gw_reserve`; only their contracts are shown.

The SQL has been checked by hand only. It has **not been executed**.

```sql
CREATE EXTENSION IF NOT EXISTS btree_gist;

CREATE TABLE teams (
  id uuid PRIMARY KEY, name text NOT NULL UNIQUE,
  status text NOT NULL DEFAULT 'active' CHECK (status IN ('active','suspended')),
  created_at timestamptz NOT NULL DEFAULT now());

CREATE TABLE api_keys (
  id uuid PRIMARY KEY,
  team_id uuid NOT NULL REFERENCES teams,
  key_id text NOT NULL UNIQUE,                 -- public part; format per A3
  secret_mac bytea NOT NULL,                   -- HMAC-SHA-256 per A3
  pepper_version smallint NOT NULL,
  allowed_routes text[] NOT NULL DEFAULT '{}', -- empty = none
  created_at timestamptz NOT NULL DEFAULT now(),
  expires_at timestamptz, revoked_at timestamptz,
  UNIQUE (id, team_id));

CREATE TABLE budgets (                         -- period is immutable; replace the row instead
  id uuid PRIMARY KEY,
  team_id uuid NOT NULL REFERENCES teams,
  api_key_id uuid,                             -- NULL = whole team
  period text NOT NULL CHECK (period IN ('day','month','total')),
  limit_micro bigint NOT NULL CHECK (limit_micro >= 0),
  enforce boolean NOT NULL DEFAULT true,       -- false = alert only
  active boolean NOT NULL DEFAULT true,
  FOREIGN KEY (api_key_id, team_id) REFERENCES api_keys (id, team_id));
CREATE UNIQUE INDEX budgets_one_active ON budgets (team_id, api_key_id, period)
  NULLS NOT DISTINCT WHERE active;

CREATE TABLE budget_periods (                  -- the row that serialises one budget
  budget_id uuid NOT NULL REFERENCES budgets,
  period_start timestamptz NOT NULL,           -- UTC; database clock (A3 F19)
  reserved_micro bigint NOT NULL DEFAULT 0 CHECK (reserved_micro >= 0),
  settled_micro  bigint NOT NULL DEFAULT 0 CHECK (settled_micro >= 0),
  PRIMARY KEY (budget_id, period_start));

CREATE TABLE model_prices (                    -- micro-USD per 1,000,000 tokens
  id uuid PRIMARY KEY,
  provider text NOT NULL, upstream_model text NOT NULL,
  valid tstzrange NOT NULL CHECK (NOT isempty(valid)),
  input_micro bigint NOT NULL CHECK (input_micro >= 0),
  cached_input_micro bigint NOT NULL CHECK (cached_input_micro >= 0),
  cache_write_micro bigint NOT NULL CHECK (cache_write_micro >= 0),
  output_micro bigint NOT NULL CHECK (output_micro >= 0),
  source_url text NOT NULL,
  EXCLUDE USING gist (provider WITH =, upstream_model WITH =, valid WITH &&));

CREATE TABLE gateway_requests (                -- the ledger; no prompt or output text
  id uuid PRIMARY KEY,                         -- = X-Gateway-Request-Id
  team_id uuid NOT NULL REFERENCES teams,
  api_key_id uuid NOT NULL REFERENCES api_keys,
  endpoint text NOT NULL, route text NOT NULL, streaming boolean NOT NULL,
  budget_tag text CHECK (budget_tag ~ '^[a-z0-9:_-]{1,64}$'),   -- A3 format
  idempotency_key text CHECK (length(idempotency_key) <= 255),
  trace_id text,
  state text NOT NULL DEFAULT 'in_progress' CHECK (state IN
    ('in_progress','succeeded','failed','cancelled','interrupted','expired')),
  created_at timestamptz NOT NULL DEFAULT now(),
  expires_at timestamptz NOT NULL,             -- now() + hard request limit + 60 s
  finished_at timestamptz,
  final_deployment text,
  fallback_count smallint NOT NULL DEFAULT 0,
  cost_micro bigint CHECK (cost_micro >= 0),
  usage_source text CHECK (usage_source IN ('provider','estimated','none','unknown')),
  error_code text,
  CHECK ((state = 'in_progress') = (cost_micro IS NULL)));
CREATE UNIQUE INDEX requests_idem_live ON gateway_requests (api_key_id, idempotency_key)
  WHERE state = 'in_progress' AND idempotency_key IS NOT NULL;
CREATE INDEX requests_due ON gateway_requests (expires_at) WHERE state = 'in_progress';
CREATE INDEX requests_team_time ON gateway_requests (team_id, created_at);

CREATE TABLE request_attempts (                -- inserted by gw_settle, same transaction
  request_id uuid NOT NULL REFERENCES gateway_requests,
  attempt_no smallint NOT NULL,
  deployment text NOT NULL, provider text NOT NULL, upstream_model text NOT NULL,
  price_id uuid NOT NULL REFERENCES model_prices,       -- pinned when the attempt starts
  outcome text NOT NULL, http_status smallint, upstream_request_id text,
  input_tokens bigint, cached_input_tokens bigint,      -- input excludes both cache columns
  cache_write_tokens bigint, output_tokens bigint,      -- output includes reasoning
  usage_source text NOT NULL,
  cost_micro bigint NOT NULL CHECK (cost_micro >= 0),
  ttft_ms integer, duration_ms integer NOT NULL,
  PRIMARY KEY (request_id, attempt_no));

CREATE TABLE budget_reservations (
  request_id uuid NOT NULL REFERENCES gateway_requests,
  budget_id uuid NOT NULL, period_start timestamptz NOT NULL,
  reserved_micro bigint NOT NULL CHECK (reserved_micro >= 0),
  charged_micro bigint CHECK (charged_micro >= 0),      -- NULL while the hold is live
  PRIMARY KEY (request_id, budget_id),
  FOREIGN KEY (budget_id, period_start) REFERENCES budget_periods);

CREATE TABLE budget_adjustments (              -- manual corrections, append-only (A3)
  id uuid PRIMARY KEY,
  budget_id uuid NOT NULL, period_start timestamptz NOT NULL,
  amount_micro bigint NOT NULL,                -- signed
  request_id uuid REFERENCES gateway_requests,
  reason text NOT NULL, actor text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (budget_id, period_start) REFERENCES budget_periods);
```

**Pricing.** An attempt costs `ceil(sum(tokens x price) / 1,000,000)`, computed with integers and rounded up once per request. OpenAI's prompt count *includes* cached tokens, while Anthropic's `input_tokens` *excludes* them, so each adapter normalises before pricing.

### Reserve, settle, release

`gw_reserve` sets the request's hold to `p_total`. It serves both the first hold and the top-up before a failover. Each budget gets **one conditional `UPDATE`**, which also checks that the key is active (A3 §3.3, items 1 and 2). Budgets are processed in id order. A subtransaction makes the whole call all-or-nothing.

```sql
CREATE FUNCTION gw_reserve(p_request uuid, p_total bigint,
                           OUT ok boolean, OUT reason text, OUT blocked_by uuid)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE r gateway_requests; b record; ps timestamptz; held bigint; delta bigint;
BEGIN
  SELECT * INTO r FROM gateway_requests
   WHERE id = p_request AND state = 'in_progress' FOR UPDATE;   -- lock 1: the request
  IF NOT FOUND THEN ok := false; reason := 'not_in_progress'; RETURN; END IF;
  ok := false; reason := 'no_budget';                           -- no budget means denied
  BEGIN
    FOR b IN SELECT id, period, limit_micro, enforce FROM budgets
              WHERE active AND team_id = r.team_id
                AND (api_key_id IS NULL OR api_key_id = r.api_key_id)
              ORDER BY id                                       -- lock 2..n: global order
    LOOP
      ps := CASE b.period WHEN 'total' THEN 'epoch'::timestamptz
                          ELSE date_trunc(b.period, r.created_at, 'UTC') END;
      INSERT INTO budget_periods (budget_id, period_start) VALUES (b.id, ps)
        ON CONFLICT DO NOTHING;
      SELECT reserved_micro INTO held FROM budget_reservations
       WHERE request_id = p_request AND budget_id = b.id;
      delta := GREATEST(p_total - COALESCE(held, 0), 0);
      UPDATE budget_periods bp SET reserved_micro = bp.reserved_micro + delta
       WHERE bp.budget_id = b.id AND bp.period_start = ps
         AND (NOT b.enforce OR bp.reserved_micro + bp.settled_micro + delta <= b.limit_micro)
         AND EXISTS (SELECT 1 FROM api_keys k JOIN teams t ON t.id = k.team_id
                      WHERE k.id = r.api_key_id AND k.revoked_at IS NULL
                        AND (k.expires_at IS NULL OR k.expires_at > now())
                        AND t.status = 'active');
      IF NOT FOUND THEN blocked_by := b.id; RAISE EXCEPTION USING ERRCODE = 'RG001'; END IF;
      INSERT INTO budget_reservations (request_id, budget_id, period_start, reserved_micro)
      VALUES (p_request, b.id, ps, COALESCE(held, 0) + delta)
      ON CONFLICT (request_id, budget_id) DO UPDATE SET reserved_micro = EXCLUDED.reserved_micro;
      ok := true; reason := NULL;
    END LOOP;
  EXCEPTION WHEN SQLSTATE 'RG001' THEN                          -- rolls back every budget
    ok := false;
    reason := CASE WHEN EXISTS (SELECT 1 FROM api_keys WHERE id = r.api_key_id
                                AND revoked_at IS NULL) THEN 'budget_exceeded'
                   ELSE 'key_inactive' END;
  END;
END $$;
```

Contracts of the other functions, all in the same transaction as their caller:

| Function | Effect | Guard |
|---|---|---|
| `gw_settle(request, state, cost, usage_source, attempts jsonb) -> boolean` | Locks the request, then its `budget_periods` in id order. Moves each hold from `reserved` to `settled` at `cost`, sets `charged_micro`, inserts `request_attempts`, sets the final state. Release is `cost = 0`, `usage_source = 'none'` | Acts only if `state = 'in_progress'`, or `'expired'` with real usage arriving late. Otherwise returns false. A repeat has no effect |
| Late settlement after `expired` | `settled += actual - charged_micro` | Only once, and only with real usage |
| `gw_adjust(budget, period, amount, reason, actor)` | Inserts `budget_adjustments` and changes `settled_micro` | Operator role only |
| Sweeper, every 30 s | Selects one due `in_progress` request `FOR UPDATE SKIP LOCKED` and calls `gw_settle(id, 'expired', max(reserved_micro), 'unknown', '[]')`. Repeats, one request per transaction | One request per transaction, so two sweepers cannot deadlock across teams |

```mermaid
stateDiagram-v2
  [*] --> in_progress: "insert + gw_reserve commit"
  in_progress --> in_progress: "failover top-up"
  in_progress --> succeeded: "settle, provider usage"
  in_progress --> failed: "settle, usually 0"
  in_progress --> cancelled: "caller left, estimated"
  in_progress --> interrupted: "stream broke, estimated"
  in_progress --> expired: "sweeper, full hold, unknown"
  expired --> succeeded: "late real usage replaces the charge"
```

**Why it stays correct**

| Hazard | Mechanism |
|---|---|
| Two requests race for the last dollar | Both update the same `budget_periods` row. Under `READ COMMITTED`, the waiter [re-evaluates its `WHERE` on the updated row](https://www.postgresql.org/docs/current/transaction-iso.html), so the condition sees the first request's hold |
| Deadlock | Every path locks the request first, then budgets in id order. The sweeper handles one request per transaction. [Consistent lock order](https://www.postgresql.org/docs/current/explicit-locking.html) is the documented remedy |
| Partial hold across several budgets | The subtransaction undoes earlier budgets when a later one refuses |
| Double settlement, or sweeper against a live settle | Both lock the request row; the first wins and the second returns false |
| Crash before the reserve commits | Nothing is held and nothing was sent |
| Crash at any point after it | The sweeper charges the full hold as `unknown`; it never releases it (A3) |
| Request spans midnight or month end | The period comes from `created_at` for both reserve and settle |
| Price or limit changes mid-request | Each attempt's `price_id` is pinned. A new limit affects only new holds |
| Wrong isolation level | Must be `READ COMMITTED`. Stricter levels raise serialisation errors on the hot row |
| PostgreSQL down | Reserve fails closed with `503 budget_store_unavailable`. Settle retries in memory, then the sweeper takes over |

- **Guarantee.** `reserved + settled <= limit` holds whenever a hold is granted. Real spend can still exceed the limit by the input-estimation error, bounded in [03 §3.3](03_security_and_failure_modes.md).
- **Zero-price attempts** skip `gw_reserve` but still get ledger rows. Local models therefore never contend for the hot row and keep working after a budget runs out.
- **Cost.** A large `max_tokens` holds a lot of budget, so a team near its limit can be refused while its real spend is lower. After a crash, holds last up to about 11 min.
- **Invariant check**, run in tests and hourly. For each period: `reserved_micro = sum(reserved_micro where charged_micro is null)`, and `settled_micro = sum(charged_micro) + sum(adjustments)`. Any difference is a bug and alerts.
- **`Idempotency-Key`.** A duplicate that arrives while the original is in progress gets 409. Once the original finishes, the same key runs and bills again. True replay would require storing model output, which breaks the no-text default. The promise is "no concurrent duplicate", **not** exactly-once.

## 6. Limiter interface (A3 implements it)

```python
class Limiter(Protocol):
    async def acquire(self, request_id: UUID, team_id: UUID, key_id: str, route: str,
                      est_tokens: int, ttl_ms: int) -> Admit | Wait | Never | Degraded: ...
    async def settle(self, request_id: UUID, actual_tokens: int) -> None: ...
# Admit(headers) | Wait(retry_after_ms) -> 429 | Never() -> 400 | Degraded(local limiter)
```

| Agreement | Detail |
|---|---|
| Idempotent | Keyed by `request_id`. A second `settle` has no effect (A3 §2.3) |
| Lease | `ttl_ms` = hard request limit + 60 s. A crash heals by expiry |
| Budget denied after admission | `settle(request_id, 0)` refunds TPM. RPM is not refunded (A3) |
| Failover | Does not call `acquire` again: one admission per caller request |
| Order at the end | PostgreSQL settles first, then Redis (A3) |
| Money | Redis never approves spending |

## 7. Delta vs. Existing Projects

| Project | Already has | New here | Honest overlap |
|---|---|---|---|
| CreatorOS | In-process Anthropic and OpenAI-compatible adapters; fallback within one provider; fixed 4 s and 8 s sleeps on 5xx; token counts | Cross-provider failover with capability filtering, 429 handling, breaker, jitter, deadlines, streaming to the caller, tenants, transactional budgets, a network API | The adapter shape and "try the next model". The lessons carry over; the code does not |
| SpindleSage | SQLite approval state machine; audit in the same transaction; rule-based fallback; outbox retries | Contended PostgreSQL rows, leases, crash sweeper, breaker | Explicit states and "write in the same transaction" |
| Solomon-Council | Sequential calls with a 3 s delay | Cooldowns read from provider responses | Little |
| PDF-Analyser | Per the owner's description, keyword RAG over PDFs | All of this | None known |

## 8. Open items

| `[VERIFY]` | Decision it could change | How to check |
|---|---|---|
| Whether providers bill 5xx, cancelled and timed-out calls | Charge rules; holds for `unknown` attempts | Small test calls compared against each provider's usage page |
| How much quality is lost when Claude tool loops drop thinking blocks | Whether to carry the blocks in an opaque extension field | A4: the same tool tasks through the native API and through llm-gateway-smart-fallbacks |
| Whether hidden thinking emits stream events | First-token and idle timeouts | Capture one raw stream per Claude model in use |
| Whether Ollama `/v1` stops generating on disconnect and truncates at `num_ctx` | Bulkhead size and the context-filter margin | Disconnect mid-stream and watch CPU; send an over-long prompt with a marker in its first message |
| Whether the SQL behaves as argued | The ledger | Real-PostgreSQL tests: 200 parallel reserves on one team, kill -9 at every step, sweeper against settle, invariant check after each |
| Reserve latency in Docker on Windows | Whether the hot row matters (ADR-003 target: p99 10 ms) | A4 load test |

## 9. Sources

- Anthropic: [OpenAI compatibility](https://platform.claude.com/docs/en/cli-sdks-libraries/libraries/openai-sdk), [streaming](https://platform.claude.com/docs/en/build-with-claude/streaming), [errors](https://platform.claude.com/docs/en/api/errors), [API versions](https://platform.claude.com/docs/en/api/versioning), [structured outputs](https://platform.claude.com/docs/en/build-with-claude/structured-outputs), [schema rules](https://platform.claude.com/docs/en/build-with-claude/structured-outputs/schema-rules), [forced tool use](https://platform.claude.com/docs/en/agents-and-tools/tool-use/define-tools), [thinking with tools](https://platform.claude.com/docs/en/build-with-claude/thinking/reference/tool-use), [mid-conversation system messages](https://platform.claude.com/docs/en/build-with-claude/mid-conversation-system-messages), [embeddings](https://platform.claude.com/docs/en/build-with-claude/embeddings)
- OpenAI: [migrate to Responses](https://developers.openai.com/api/docs/guides/migrate-to-responses.md), [error codes](https://developers.openai.com/api/docs/guides/error-codes.md), [Python SDK source](https://github.com/openai/openai-python)
- Ollama: [OpenAI compatibility](https://docs.ollama.com/api/openai-compatibility), [source](https://github.com/ollama/ollama)
- [Google SRE: Handling Overload](https://sre.google/sre-book/handling-overload/); PostgreSQL [isolation](https://www.postgresql.org/docs/current/transaction-iso.html) and [locking](https://www.postgresql.org/docs/current/explicit-locking.html); [Starlette `responses.py`](https://github.com/encode/starlette/blob/master/starlette/responses.py)

Source files were read on their main branches on 2026-12-21. Recheck them against the pinned versions.
