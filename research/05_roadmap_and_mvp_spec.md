# llm-gateway-smart-fallbacks 05: roadmap, MVP and developer experience

**Status:** R&D, awaiting approval. Nothing described here is built.

**Verdict**
- The MVP proves one claim end to end: *a team's traffic survives a killed provider, and its budget still adds up afterwards.* Anything that does not serve that claim moves to v1 or v2.
- Two mock providers are enough to prove it at zero cost. Real providers, OpenTelemetry and Grafana are v1.
- **The MVP is built and demonstrated natively on Windows, with no Docker and no WSL** (owner decision, 2026-12-22): native PostgreSQL 18 for the ledger, an in-process rate limiter, and mock providers. Valkey arrives in v1, under Docker Engine inside WSL2. Docker Desktop is not used.
- The `lite` profile is capped at 768 MB of containers. Observability is a separate profile and never runs beside a local model.

Ownership: schemas and routing belong to [02](02_architecture_and_schemas.md) and [ADR-002](../docs/adr/ADR-002-routing-and-failover.md); limits, budgets and security to [03](03_security_and_failure_modes.md) and [ADR-003](../docs/adr/ADR-003-rate-limit-and-budget-enforcement.md); measurement to [04](04_eval_and_benchmark_plan.md). Where a setting below touches those topics, their document wins.

## 1. Slices

```mermaid
flowchart LR
  S0["S0 Skeleton and mock"] --> S1["S1 Proxy and streaming"]
  S1 --> S2["S2 Keys and ledger"]
  S2 --> S3["S3 Limits and budget"]
  S1 --> S4["S4 Failover and breaker"]
  S3 --> S5["S5 Lite stack and demo"]
  S4 --> S5
  S5 --> V1["v1 Operable with real providers"]
  V1 --> V2["v2 Only if evidence asks for it"]
```

### MVP

| Slice | Delivers | Exit test | Leaves out |
|---|---|---|---|
| **S0** Skeleton | Repo, secret scan in the first commit, CI, config loader, `/healthz`, mock server with `ok` and the `hold` barrier | CI is green with no keys and no outbound calls after dependency install; a planted fake key fails the secret scan | All gateway logic |
| **S1** Proxy | `POST /v1/chat/completions` (JSON and SSE), `GET /v1/models`, one upstream, `X-Gateway-*` headers | The unmodified `openai` SDK completes both modes against the gateway; mock text and received text match exactly; closing the client closes the upstream call | Auth, fallback, any non-OpenAI wire format |
| **S2** Keys and ledger | `llm_gateway keys create/revoke` CLI, hashed team keys, one ledger row per request with integer micro-USD cost | Unknown and revoked keys never reach the mock (its journal is empty); ledger cost equals mock usage times configured price | Admin HTTP API, roles, UI |
| **S3** Limits | Requests per minute per team; one hard monthly budget per team with reserve then settle | Budget covers exactly N worst-case reservations. Send 5N calls while the mock holds every reply: exactly N reach the mock. After release, reserved is 0 and spent equals the ledger sum | Token-per-minute limits, soft alerts, per-model budgets |
| **S4** Failover | Ordered fallback list, connect and first-event timeouts, breaker with half-open probe | Every row of the scenario table in section 3 gives its expected outcome | Weighted, cost or latency routing; hedged requests |
| **S5** Demo | `/metrics`, `lite` Compose profile, load script, terminal status view, README quickstart | On a clean checkout the documented commands bring up `lite`, and the scripted kill in section 7 finishes with zero failures among requests that had not yet received a byte | Grafana, tracing, real providers |

**MVP is done** when the S0 to S5 exit tests pass in CI against real PostgreSQL and Valkey, not only against fakes. S4 does not depend on S2 or S3, so the failover story survives if budget work runs late.

### v1: something a small team could operate

| Slice | Delivers | Exit test | Leaves out |
|---|---|---|---|
| V1.1 Observability | OTel traces with `traceparent` propagation, Prometheus, provisioned Grafana dashboard, `obs` profile | One trace shows the failed attempt and the successful fallback as sibling spans; no prompt text appears in any exported span | Log aggregation, alert routing |
| V1.2 Real providers | One hosted OpenAI-compatible provider, and one Anthropic adapter with a documented mapping | Contract tests replay hand-written fixtures in CI; a manual, spend-capped smoke test passes per provider | Full parity across providers |
| V1.3 Operations | Admin API, key rotation with overlap, budget alerts, token-per-minute limits, reservation sweeper for crashed workers | Kill a worker mid-request: its reservation is released or settled within the configured TTL | SSO, web console |
| V1.4 Measured overhead | Benchmark from [04](04_eval_and_benchmark_plan.md), published with hardware and method | A second run on the same machine reproduces the result within the tolerance 04 defines | Claims about other gateways not run on the same harness |
| V1.5 First consumers | multi-agent-workflow-system and rag-pipeline-hybrid-search call through llm-gateway-smart-fallbacks, SDK retries set to 0 | Both budget tags appear in the ledger; a provider outage triggers one retry layer, not two | Cross-project database access (never) |

### v2: each item needs a reason first

| Candidate | Build only if | Current view |
|---|---|---|
| Latency or cost-aware routing | Real traffic shows ordered fallback picks badly | Likely later |
| Multiple gateway replicas behind a balancer | One worker is shown to be the limit | State is already shared, so test it before claiming it |
| Embeddings endpoint | rag-pipeline-hybrid-search moves embeddings off the local CPU | Small, wait for demand |
| Semantic cache | A workload has measured repeat questions | Lean no: wrong-answer and cross-tenant leakage risk |
| Web console | Someone other than the author operates it | Grafana plus CLI is enough |
| Kubernetes, multi-region | Never for a portfolio demo | Reject |

**Challenge to the spec.** The owner's list treats OTel, Prometheus and Grafana as equal to failover. They are not needed to prove the core claim, and their planned memory is larger than the whole `lite` stack. The MVP ships `/metrics` only, so dashboards can follow without reworking the request path.

## 2. Machine and Compose plan

### What was checked on this machine (2026-12-21)

| Check | Result | Consequence |
|---|---|---|
| Memory | 8.00 GB installed, 7.34 GB visible to Windows, 0.72 GB free during this R&D session | Close browsers and agents before running containers. Free RAM is the real limit |
| Docker Desktop requirement | [8 GB system RAM](https://docs.docker.com/desktop/setup/install/windows-install/) | This machine sits at the documented minimum |
| WSL default memory cap | [50% of host memory](https://learn.microsoft.com/en-us/windows/wsl/wsl-config) | About 3.7 GB here. Set a lower explicit cap |
| Connect to a closed loopback port | About 2.05 s on `127.0.0.1`, 4.09 s on `localhost` (3 tries each, Python socket) | See the Windows trap below |

**Windows trap.** Windows retries the SYN after a refusal ([background](https://daniel.haxx.se/blog/2024/08/14/slow-tcp-connect-on-windows/)), so a killed provider looks like a two-second stall, not an instant refusal. Rules:
1. Local upstream URLs use `127.0.0.1`, never `localhost`, which took twice as long here.
2. The connect timeout defaults to 500 ms, below the stall.
3. The breaker counts a connect *timeout* and a connect *refusal* as the same failure class. Otherwise the kill demo behaves differently on Windows and in a Linux container.

### Containers and memory limits

All limits are planning figures `[VERIFY]`; replace them with observed peaks in S5.

| Service | Profile | Limit | Settings that make it fit |
|---|---|---|---|
| `llm_gateway` (1 Uvicorn worker) | lite, full | 256 MB | Bounded in-flight requests; streams are not buffered whole |
| `postgres` | lite, full | 256 MB | `shared_buffers=64MB`, `max_connections=30`, pool size 5 |
| `valkey` | lite, full | 64 MB | `maxmemory 32mb`, **`noeviction`**: evicting a counter would silently refund a budget |
| `mock-a`, `mock-b` | lite, full | 96 MB each | Same image, different `--name` |
| **`lite` total** | | **768 MB** | WSL cap 2 GB |
| `prometheus` | obs, full | 256 MB | 24 h retention, 5 s scrape of one target |
| `grafana` | obs, full | 512 MB | Grafana's own [minimum recommendation](https://grafana.com/docs/grafana/latest/setup-grafana/installation/) |
| `jaeger` | obs, full | 256 MB | In-memory storage with a trace cap |
| **`full` total** | | **1,792 MB** | WSL cap 3 GB; nothing else running |

- `obs` is an add-on to `lite`. `full` is shorthand for both.
- **No separate OTel collector.** Jaeger all-in-one publishes OTLP on 4317 and its UI on 16686 ([docs](https://www.jaegertracing.io/docs/latest/getting-started/)). That keeps the baseline port, so a collector can take it over later. Add one only when traces need two destinations or tail sampling.
- **Valkey rather than Redis**: BSD-3-Clause against `NOASSERTION` in the snapshot. The Python client is still `redis`.
- `llm_gateway` waits for `service_healthy` on PostgreSQL and Valkey, but **not** on the mocks: it must start with a provider down.
- Every published port binds to `127.0.0.1`. The mocks' control API must never be reachable from the LAN.
- Pin images by digest at build time. The snapshot has no PostgreSQL server version, so that choice is open `[VERIFY]`.
- `.wslconfig`: `memory=2GB` for lite, `3GB` for full. Leave `autoMemoryReclaim` at its documented default, `dropCache`.
- If all three projects share one stack, PostgreSQL uses a pgvector image. llm-gateway-smart-fallbacks itself needs no extension.

### Working before Docker is installed

| Stage | Needs | Runs | Proves | Does not prove |
|---|---|---|---|---|
| **A. Native** | uv, Python | Gateway and two mocks as processes; `fakeredis[lua]`; in-memory ledger | Proxying, streaming, routing, breaker, demo flow | Durability, SQL, true server-side atomicity |
| **B. CI** | A Git remote with Linux runners | Everything in A, plus PostgreSQL and Valkey service containers | S2 and S3 correctness, migrations | Behaviour under this laptop's memory pressure |
| **C. WSL2 + Docker Engine** | WSL2 with Ubuntu | `lite`, later `obs` | The full local demo | Production capacity |

- `fakeredis` needs its [`lua` extra](https://fakeredis.readthedocs.io/en/latest/supported-commands/Redis/SCRIPTING/). It is a quick check on script logic only, so **every Lua test also runs in stage B**.
- Stage A selects `store.backend: memory`, prints a "not durable" warning, and refuses to start with more than one worker or with `env: prod`.
- Rejected: SQLite as a stand-in (dialect and locking differ exactly where budget correctness matters); native Windows servers for Redis ([Valkey's docs](https://valkey.io/topics/installation/) point Windows users to WSL); Docker Desktop first (its documented minimum equals the installed RAM).
- Docker's virtual disk and `OLLAMA_MODELS` go on D:, because C: has 27 GB free.

**Recommendation for Q1:** start with stages A and B, and install WSL2 plus Docker Engine before S5. The MVP needs no remote VM.

### Owner decision (2026-12-22): the whole MVP runs natively

This supersedes stage C for the MVP and narrows stage A. It also applies critique F09: the MVP limiter is in-process, so it needs neither Valkey nor fakeredis.

| Piece | Native setup | RAM `[VERIFY]` |
|---|---|---|
| Gateway | `uv run`, one Uvicorn worker, `store.backend: postgres` | ~0.15 GB |
| Mock A and mock B | Two `uv run` processes on 127.0.0.1:8190 and 8191, killable on demand | ~0.1 GB each |
| PostgreSQL 18 | Official Windows installer, run as a Windows service on **127.0.0.1:5434** (5433 stays free for the shared WSL2 server later), data directory on D:, `shared_buffers=64MB`, `max_connections=30` | ~0.15–0.25 GB |
| Rate limiter | In-process token bucket behind the `Limiter` interface; Valkey + Lua is v1 | none |
| Hosted providers, optional | Free-tier OpenAI-compatible endpoints as smoke tests only, keys in `.env`, never in CI. Free-tier limits and terms are `[VERIFY]` on the day | none |
| Ollama, optional | Off by default. At most `qwen2.5:0.5b`, only when nothing else heavy is running | ~0.5 GB when loaded |

- Total about 0.6 GB of processes, on top of Windows, an editor and a browser. No Docker Desktop, WSL2 or Valkey.
- CI (stage B) still runs the same tests against PostgreSQL in a Linux service container, so the ledger is tested on two platforms.
- The race tests (200 parallel reserves, kill -9 at every step) run locally against this native PostgreSQL. That is the point of installing it rather than using an in-memory ledger.

## 3. Zero-cost test harness

### Mock provider

One process is one provider, so killing the process is a real outage. It speaks the OpenAI wire format on real sockets, because the failures that matter (resets, half-finished streams, split frames) do not exist in an in-process stub.

**Existing tools considered:** [llmposter](https://docs.rs/crate/llmposter/latest) has error codes, truncation and connection resets, but is AGPL-3.0 and adds a Rust binary. [CopilotKit's llmock](https://github.com/copilotkit/llmock) is MIT with stream faults, but adds Node. Whether either offers the `hold` barrier that the budget race test needs was not established `[VERIFY]`. Decision: write a small one.

| Control endpoint | Purpose |
|---|---|
| `PUT /__mock/scenario` | Set the default behaviour: `{"scenario": "http_error", "params": {"status": 503}}` |
| `POST /__mock/script` | Queue behaviours, used in arrival order, then return to the default |
| `POST /__mock/release` | Release `n` requests waiting on `hold`: `{"n": 1}` |
| `GET /__mock/state` | Scenario, queue length, held count, active streams |
| `GET /__mock/requests` | Journal: sequence, model, body SHA-256, header **names**, scenario used, bytes sent, `client_disconnected` |
| `POST /__mock/reset` | Clear everything, including the journal |

```json
{
  "steps": [
    {"scenario": "http_error", "params": {"status": 503}, "times": 2},
    {"scenario": "midstream_reset", "params": {"after_events": 5}},
    {"scenario": "ok", "params": {"output_tokens": 40, "event_interval_ms": 20}}
  ]
}
```

**Determinism rules**
1. Selection order: marker in the last user message (`[[mock:hang_headers]]`), then script queue, then default scenario. Markers give concurrent tests a fixed outcome per request without the gateway knowing that a mock exists.
2. Output text and token counts derive from SHA-256 of `(seed, model, messages)`. No random source, and no clock in the content.
3. Tests wait on state (`held == 5`), never on `sleep`. The breaker takes an injected clock, so "after the cooldown" is a clock step.
4. Unknown scenarios or parameters return 422. A typo must not quietly become `ok`.
5. The mock lives outside the `llm_gateway` package and is not in its image.

### Scenarios and expected gateway behaviour

"Falls over" means the next provider is tried before the client has received a byte. "Commit" is the moment the first byte goes to the client. Exact status codes and breaker weights belong to 02 and 03.

| Scenario | Mock behaviour | Expected outcome |
|---|---|---|
| `ok` | Normal JSON or SSE with usage and `[DONE]` | Served; breaker success |
| process killed | Nothing is listening | Falls over within the connect timeout; breaker failure |
| `reset_before_headers` | Accepts, then resets | Falls over; attempt cost is recorded as unknown, not zero |
| `hang_headers` | Accepts, never answers | Falls over at the first-event timeout |
| `hang_after_headers` | Sends 200, then no event | Falls over: the gateway must not commit on upstream headers alone |
| `http_error` 500, 502, 503, 504 | Status and JSON error | Falls over; breaker failure |
| `http_error` 429 with `retry_after` | Rate limited | Falls over; provider cools down for `Retry-After`; not counted as an outage |
| `http_error` 400 | Bad request | Returned to the caller. No fallback, no breaker change |
| `http_error` 401 | Provider rejects the gateway's key | Falls over and raises an operator signal; never shown to the caller as *their* 401 |
| `midstream_reset` | Resets after `after_events` | Client gets a stream error event. No splice, no silent retry; budget settles on an estimate |
| `truncated` | Closes cleanly without `[DONE]` | Treated as an error, not as a short success |
| `stall_midstream` | Stops sending, keeps the socket open | Ends at the idle timeout with an error event |
| `malformed_event` | Invalid JSON in one event | Before commit, falls over; after commit, error event |
| `split_frames` | Splits events and UTF-8 characters across writes | Output is identical to `ok` |
| `missing_usage` | No usage block | Served; ledger row is marked estimated |
| `flap` | Fails and succeeds in a fixed pattern | Breaker follows the ADR-002 state table |
| `hold` | Waits for `release` | Fixes the order for budget races, the single half-open probe and client cancellation |

### Test layers

| Layer | Uses | Runs |
|---|---|---|
| Unit | Pure functions, injected clock | Every commit, Windows and Linux |
| Pipeline | Gateway and mocks on ephemeral ports, fakes for storage | Every commit; also through `python tests/test_pipeline.py` |
| Integration | Real PostgreSQL and Valkey | CI, and locally from stage C |
| Real model | Ollama | Manual only; never a CI gate |

### Small local model

| Model | Download | Licence | Verdict |
|---|---|---|---|
| [`qwen2.5:0.5b`](https://ollama.com/library/qwen2.5:0.5b) | 398 MB | Apache-2.0 | **Default.** The smaller of the two, with no separate reasoning output to handle |
| [`qwen3:0.6b`](https://ollama.com/library/qwen3:0.6b) | 523 MB | Apache-2.0 | Optional second check, useful because it can emit reasoning content |

- Its job is to prove wire compatibility with a server we did not write. Answer quality is irrelevant.
- Ollama documents `stream_options.include_usage` on its [OpenAI-compatible endpoint](https://docs.ollama.com/api/openai-compatibility). Confirm that the final usage event really arrives `[VERIFY]`.
- **Plan for CPU.** The RX 6500M is not in Ollama's [ROCm list](https://docs.ollama.com/gpu). Its Vulkan backend may work `[VERIFY]`, but nothing depends on it.
- Loaded memory is probably under 1 GB at a 4K context `[VERIFY]`. Set `OLLAMA_NUM_PARALLEL=1` and a short `OLLAMA_KEEP_ALIVE`.
- Run it with stage A, not with containers. That saves RAM and avoids opening Ollama beyond loopback so that WSL can reach it.

## 4. Dependencies

Versions come from [VERSION_SNAPSHOT.md](../../../_shared/contracts/VERSION_SNAPSHOT.md). They are candidates until `uv lock` resolves on Windows and Linux `[VERIFY]`. Python 3.11 is what this machine has, and it meets every listed package's minimum.

| Package | Pin | Slice | Why |
|---|---|---|---|
| fastapi / uvicorn | 0.168.4 / 0.58.0 | S0 | Baseline choice, subject to [ADR-001](../docs/adr/ADR-001-language-and-build-vs-wrap.md) |
| httpx | 0.29.0 | S1 | Async streaming with separate connect, read and pool timeouts |
| httpx-sse | 0.4.3 | S1 | SSE framing is easy to get subtly wrong. Predates httpx 0.29, so test the pair `[VERIFY]` |
| pydantic / pydantic-settings | 2.14.4 / 2.16.4 | S0 | Request validation; typed config with a YAML source |
| sqlalchemy / asyncpg / alembic | 2.1.10 / 0.32.0 / 1.20.1 | S2 | Core only, no ORM; async driver; migrations |
| redis | 8.2.1 | S3 | Client for Valkey, with script support |
| prometheus-client | 0.27.0 | S5 | `/metrics` |
| opentelemetry-sdk / exporter-otlp | 1.46.2 | V1.1 | Traces |
| opentelemetry-instrumentation-fastapi | 0.67b2 | V1.1 | Beta: pin exactly and keep it behind one module |
| *dev:* pytest / pytest-asyncio / ruff / mypy | 9.2.0 / 1.5.0 / 0.17.8 / 2.5.0 | S0 | House rules, plus types on money and state code |
| *dev:* fakeredis[lua] | 2.42.0 | S3 | Stage A only |
| *dev:* openai | 3.74.1 | S1 | A **client under test**: proves compatibility with an unmodified SDK |

**Leave out**

| Package | Reason |
|---|---|
| litellm | It already contains most of this product. Wrapping it hides the parts being demonstrated; ADR-001 owns the argument |
| pybreaker, tenacity | Retry and breaker policy are the core design and must share one attempt budget |
| argon2-cffi | Slow hashing protects weak passwords. Team keys are long random strings checked on every request; 03 decides the scheme |
| tiktoken | Matches only some models' tokenizers and may fetch encodings on first use, which breaks offline CI. Reserve on a conservative byte-based bound, settle on reported usage |
| respx | Patches the HTTP client, so it cannot produce the socket failures that matter |
| celery, arq | No job needs a queue. The v1 sweeper is one periodic task |
| anthropic | V1.2 needs a wire mapping, not an SDK with its own retries |
| structlog | Standard logging with a JSON formatter and a redaction filter is enough |
| locust or k6 | The choice belongs to 04. Needed in V1.4, not in the MVP |

## 5. Configuration

**House rules applied:** secrets live only in `.env`, are read only through `config.env()`, and are never logged. Every other setting has a default in `config.yaml` and a line in `docs/CONFIGURATION.md`. A unit test compares `config.yaml`, the typed settings and that document, so an undocumented setting fails CI.

### Ports

| Service | Host port | Slice |
|---|---|---|
| llm-gateway-smart-fallbacks API and `/metrics` | 8100 | S0 |
| Mock A | 8190 | S0 |
| Mock B | **8191** (new, see the note) | S4 |
| PostgreSQL, native MVP / shared WSL2 server from v1 | **5434** / 5433 | S2 |
| Valkey | 6380 | v1 |
| Prometheus / Grafana | 9090 / 3001 | V1.1 |
| Jaeger OTLP gRPC / UI | 4317 / 16686 | V1.1 |
| Ollama | 11434 | Optional |

*Note:* the baseline reserves only 8190 for "the" mock. Killing one provider while another survives needs two processes, so 8191 is an addition.

### Environment variables (`.env`; `.env.example` lists names with empty values)

| Name | Required | Purpose |
|---|---|---|
| `LLM_GATEWAY_DATABASE_URL` | When `store.backend: postgres` | Contains the password |
| `LLM_GATEWAY_REDIS_URL` | When `store.backend: postgres` | May contain a password |
| `LLM_GATEWAY_KEY_PEPPER` | Only if 03 chooses a keyed hash | HMAC secret for team keys |
| `LLM_GATEWAY_ADMIN_TOKEN` | V1.3 | Admin API |
| `LLM_GATEWAY_PROVIDER_<NAME>_API_KEY` | Per real provider, V1.2 | Upstream credential |
| `POSTGRES_PASSWORD`, `GRAFANA_ADMIN_PASSWORD` | Compose only | No default; Compose fails if unset |

### `config.yaml`

Defaults are starting points `[VERIFY]`, not tuned values.

| Key | Default | Meaning |
|---|---|---|
| `env` | `dev` | `prod` forbids the memory store and mock providers |
| `server.host` / `server.port` | `127.0.0.1` / `8100` | Containers override the host |
| `server.max_inflight` | `100` | Above this, reject at once rather than queue |
| `store.backend` | `postgres` | PostgreSQL plus Valkey. `memory` is for stage A only |
| `timeouts.connect_ms` | `500` | Must stay under the Windows refusal stall. May need raising for remote providers |
| `timeouts.first_event_ms` | `10000` | Per attempt, before commit |
| `timeouts.stream_idle_ms` | `20000` | Longest gap between events |
| `timeouts.total_ms` | `120000` | Whole request, all attempts included |
| `routing.max_attempts` | `3` | Across all providers |
| `breaker.failure_threshold` / `breaker.cooldown_ms` | `5` / `15000` | Semantics in ADR-002 |
| `limits.default_rpm` | `60` | Per team |
| `budget.default_monthly_micro_usd` | `1000000` | 1 USD, hard stop |
| `budget.reservation_ttl_s` | `180` | Must exceed `timeouts.total_ms`; checked at startup |
| `telemetry.capture_content` | `false` | Prompt and completion text stay out of traces |
| `providers[]` | `mock-a`, `mock-b` | `name`, `kind`, `base_url`, `api_key_env` |
| `models[]` | `demo-chat` | Alias, ordered `targets[]`, price per million tokens in micro-USD |

Mock prices are invented and labelled so. They make the budget path testable without spending anything.

## 6. Repository layout for Phase 2

```text
llm_gateway/
  README.md  pyproject.toml  uv.lock  config.yaml  .env.example  .gitignore
  compose.yaml                  # profiles: lite, obs, full
  Dockerfile                    # gateway only
  .github/workflows/ci.yml      # lint, types, unit, pipeline, integration, secret scan
  docs/  CONFIGURATION.md  adr/
  research/  benchmarks/
  migrations/                   # Alembic
  src/llm_gateway/
    app.py  cli.py  config.py   # config.env() is the only reader of secrets
    api/                        # routes, wire schemas, error mapping
    auth/                       # key parsing, hashing, lookup
    limits/                     # rate limit, reserve and settle; lua/*.lua
    routing/                    # attempt loop, breaker, clock
    providers/                  # base interface, openai_compat.py; anthropic.py in v1
    streaming/                  # SSE parse and relay, commit point
    ledger/                     # postgres.py, memory.py
    telemetry/                  # metrics; tracing in v1
  mockllm/                      # own package and Dockerfile, never imported by llm_gateway
  demo/                         # load script, terminal status view
  ops/                          # prometheus.yml, grafana/ (v1)
  tests/  unit/  integration/  test_pipeline.py
```

- `routing/` must not import FastAPI, Redis or SQLAlchemy, so failover logic is tested without I/O.
- `tests/test_pipeline.py` runs both under pytest and as a script, which satisfies both test commands in the house rules.

## 7. Demo video: 2 min 30 s

Record only after S5. The script describes intended behaviour; narrate only what the recording really shows. **If a take shows a failure, fix the product, not the edit.**

| Time | On screen | Narration |
|---|---|---|
| 0:00-0:15 | Diagram: one app, one gateway, two providers | "When an LLM provider goes down, the apps calling it go down too. llm-gateway-smart-fallbacks is a gateway I built to contain that. Both providers here are local mocks, so I can break them on purpose." |
| 0:15-0:35 | A few lines of `openai` SDK code; only `base_url`, key and model alias change. A reply streams | "The client is the standard OpenAI SDK. This header says which provider really answered." |
| 0:35-0:50 | Load script beside the status view: provider A serving, breaker closed | "Steady streaming load from one team. Every call is on provider A." |
| 0:50-1:25 | **Kill provider A's process in a visible terminal.** A few open streams end with an error event; new calls move to B; the breaker opens | "I kill provider A. Streams already in progress end with an explicit error, because joining two models' output would be worse. New requests move to B. After enough failures the breaker opens, and calls stop waiting on a dead provider." |
| 1:25-1:45 | Restart A. Breaker goes half-open, then closed | "A comes back. One probe goes through, not the whole crowd. It succeeds, and traffic returns." |
| 1:45-2:10 | A team with a tiny budget sends a parallel burst; some calls are refused; reserved returns to zero | "Budgets are reserved before the call and settled after it, so a parallel burst cannot overspend. The refused calls never reached a provider." |
| 2:10-2:30 | Reconciliation: ledger sum against team spend, then the limits section of the README | "The ledger and the budget agree after all of that. The README lists what this does not do." |

Preparation: warm up first, and use a short cooldown from a demo config that is shown on screen. In v1, replace the terminal view with the Grafana dashboard and add one trace of a failed-over request.

## 8. Interview talking points

These answers assume the MVP has been built and its exit tests pass. Do not use them before that.

| Hard question | Honest answer |
|---|---|
| Why not use LiteLLM? | For a company, I would evaluate it first. It has [budgets and virtual keys](https://docs.litellm.ai/docs/proxy/budgets), [fallbacks and cooldowns](https://docs.litellm.ai/docs/proxy/reliability). I built this to understand and defend the hard parts: concurrent budgets, the stream commit point and breaker state. It is narrower and has no production users |
| Why does failover stop once streaming starts? | The client already holds part of model A's answer. Model B would continue text it did not write, and tool-call JSON could be corrupted. An explicit error lets the caller decide |
| So users do see failures when a provider dies? | Yes, for streams already open. The claim covers only requests that have not received a byte |
| How do you stop a parallel burst from overspending? | Reserve the worst case atomically, call, then settle to actual use. The cost is false refusals near the limit, because reservations are pessimistic |
| What if the gateway crashes between reserve and settle? | The reservation expires, but the provider may have charged us. That is a known gap in the MVP; v1's sweeper marks such rows as estimated |
| What if Valkey dies? | It is a choice between refusing traffic and risking overspend. ADR-003 records which one and why. Neither is free |
| What if the first provider did the work but the reply was lost? | The caller gets one answer, but we may pay twice. We record both attempts rather than hide it |
| Python for a proxy? | Model latency probably dominates, but that is a hypothesis until overhead is measured. ADR-001 owns the decision and what would change it |
| Does a mock prove anything about real providers? | It proves control flow under failures that real providers cannot produce on demand. It does not prove compatibility, so v1 adds contract fixtures and a manual smoke test |
| Is swapping models on failure even acceptable? | Not always: quality and format can change. The fallback list is explicit per alias, and the headers show what served the call. An alias with one target opts out |
| What breaks first at scale? | I would expect the shared counters for one very busy team, or a single event loop relaying many streams. I would measure before naming one |
| What surprised you? | On my Windows machine a refused loopback connection took about two seconds, not zero. A breaker that only counted "refused" could have missed the outage |

## 9. Delta vs. Existing Projects

| Project | Already has | What llm-gateway-smart-fallbacks adds in this area | Overlap that remains |
|---|---|---|---|
| **CreatorOS** `llm.py` | Fallback list within one provider, fixed sleeps on 500/502/503/504, token counts | A network service with cross-provider failover, breaker, budgets, and faults that can be reproduced on demand | Both call OpenAI-compatible APIs and count tokens |
| **SpindleSage** | Evaluation harness with synthetic cases, transactional audit, rule-based fallback | Socket-level fault injection, concurrency barriers, tests against PostgreSQL and Valkey | Same FastAPI base, similar append-only record keeping |
| **Solomon-Council** | A 3 s delay to stay inside free tiers | Enforced shared limits instead of a fixed pause | None of substance |
| **PDF-Analyser** | Keyword RAG over PDFs, per the owner's description | Unrelated | None known |

The new portfolio evidence is shared state under concurrency and failure. FastAPI, adapters and token counting are not new.

## Open items

| `[VERIFY]` | Decision it affects | How to check |
|---|---|---|
| Real memory use of `lite` and `full` | Whether local Compose is viable at all | Peak `docker stats` plus Windows free memory during the section 7 script |
| Docker Engine in WSL2 is comfortable on this machine | Answer to Q1 | Install after approval, run `lite` for 30 minutes, watch paging |
| Pins resolve together, above all `httpx-sse` with httpx 0.29 | S0 and S1 | `uv lock` on Windows and Linux, then the `split_frames` test |
| `fakeredis` runs the ADR-003 script as Valkey does, including any use of `TIME` | How far stage A can be trusted | Run the same test module against both in CI |
| Existing mocks lack a `hold`-style barrier | Build or reuse the mock | Read both projects' docs before starting S0 |
| Usage event from Ollama streaming | Ledger accuracy for the smoke test | One streamed call with `include_usage` |
| `qwen2.5:0.5b` memory, and Vulkan on the RX 6500M | Only convenience | `ollama ps` after one call |
| PostgreSQL major version and image digest | S2 migrations | Check supported releases when building starts |
| CI minutes for the chosen repository visibility | Stage B at zero cost | Read the host's current pricing page |

## Sources

- Docker: [Windows install](https://docs.docker.com/desktop/setup/install/windows-install/), [Compose profiles](https://docs.docker.com/reference/compose-file/profiles/), [Compose services](https://docs.docker.com/reference/compose-file/services/)
- Microsoft: [WSL configuration](https://learn.microsoft.com/en-us/windows/wsl/wsl-config)
- Windows refused connections: [Stenberg, 2024](https://daniel.haxx.se/blog/2024/08/14/slow-tcp-connect-on-windows/)
- Ollama: [GPU support](https://docs.ollama.com/gpu), [OpenAI compatibility](https://docs.ollama.com/api/openai-compatibility), [FAQ](https://docs.ollama.com/faq), [qwen2.5:0.5b](https://ollama.com/library/qwen2.5:0.5b), [qwen3:0.6b](https://ollama.com/library/qwen3:0.6b)
- Services: [Valkey installation](https://valkey.io/topics/installation/), [Jaeger getting started](https://www.jaegertracing.io/docs/latest/getting-started/), [Grafana requirements](https://grafana.com/docs/grafana/latest/setup-grafana/installation/)
- Test tools: [fakeredis scripting](https://fakeredis.readthedocs.io/en/latest/supported-commands/Redis/SCRIPTING/), [llmposter](https://docs.rs/crate/llmposter/latest), [llmock](https://github.com/copilotkit/llmock)
- LiteLLM: [budgets](https://docs.litellm.ai/docs/proxy/budgets), [reliability](https://docs.litellm.ai/docs/proxy/reliability)
