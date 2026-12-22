# LLM Gateway with Smart Fallbacks

**Status: Milestone 1 of the MVP built** (approved 2026-12-22): proxy with JSON and SSE, one upstream, the commit point, a fault-injecting mock provider and an in-process rate limiter. Caller keys, the PostgreSQL ledger, budgets and failover are not built yet. No performance figure in this README has been measured.

## What This Project Is

- One OpenAI-compatible HTTP endpoint that every LLM call in a company passes through. A team changes its `base_url`, API key and model alias, and keeps its existing SDK.
- **In:** chat-completion and embedding requests with a team key. **Out:** the model's answer (JSON or SSE stream) plus headers saying which provider and model really served it and what it cost.
- Along the way it enforces per-team budgets and rate limits, trips circuit breakers on failing providers, and fails over to the next provider, but only before the first byte reaches the client.
- Stack: Python 3.12, FastAPI, httpx, PostgreSQL (keys and money ledger). Valkey, OpenTelemetry, Prometheus and Grafana come in v1. Providers: OpenAI, Anthropic, Ollama and deterministic mock providers.

## How This Differs from Similar Tools & Open Source

| Tool | Licence and form | Better than this repo at | This repo differs by |
|---|---|---|---|
| [LiteLLM](https://github.com/BerriAI/litellm) | MIT core; `enterprise/` needs a paid licence (SSO, audit logs) | 100+ providers, admin UI, maturity | Budget and failover rules written down and tested under concurrency and crashes. LiteLLM's core is open but large: 27 core and 80 proxy dependency entries, and malicious 1.82.7/1.82.8 releases reached PyPI on 2026-03-24 |
| [Bifrost](https://github.com/maximhq/bifrost) | Go, Apache-2.0 | Raw throughput, a single binary | Python and readable rather than fast; a critical advisory still needs re-checking `[VERIFY]` |
| [Agent Router](https://github.com/theagentrouter/agent-router) (formerly Envoy AI Gateway) | Apache-2.0; renamed September 2026 and moved to the Agentic AI Foundation | Envoy data plane, Kubernetes-native traffic control | Runs as one process on a laptop; no Kubernetes |
| [Kong AI Gateway](https://github.com/Kong/kong) | Apache-2.0 core, enterprise plugins | A full API-management platform | Built only for LLM traffic, with explicit money semantics |
| [LLM Gateway](https://github.com/theopenco/llmgateway) (llmgateway.io) | AGPLv3; `ee/` under a commercial licence | Hosted analytics and product UI | Permissive licence, no hosted service |
| [Portkey Gateway](https://github.com/Portkey-AI/gateway) | MIT; acquired by Palo Alto Networks 2026-05-29; last release 2026-01-12 | Guardrails, product polish | Not tied to a vendor's roadmap |
| Helicone | Apache-2.0; in maintenance mode since Mintlify acquired it ([Mintlify, 2026-03-03](https://www.mintlify.com/blog/mintlify-acquires-helicone)) | Request logging and observability | Enforcement (limits, budgets, failover) rather than observation |
| OpenRouter, Vercel AI Gateway, Cloudflare AI Gateway | Hosted services | Zero operations, many models behind one bill | Self-hosted; your keys and data stay with you |

- **Use LiteLLM or Bifrost for production.** They support more providers, have more users and cover more edge cases. This repo does not compete with them.
- What this repo adds is **inspectable correctness**: budgets reserved before a call and settled after it, so parallel requests cannot overspend; a single, documented point after which failover is no longer allowed; and a chaos test suite run against a fault-injecting mock provider.
- Unify's router is reported to be discontinued, by a competitor's page only `[VERIFY]`. Comparisons with it are omitted.
- Details and sources: [research/01_prior_art_and_tools.md](research/01_prior_art_and_tools.md).

## How It Differs from My Prior Projects

- **CreatorOS** (`llm.py`) has in-process adapters and falls back between models of *one* provider, with fixed sleeps. This repo is a network service with cross-provider failover, breakers, tenants, budgets and rate limits.
- **Solomon-Council** spaces out sequential calls to stay inside free-tier limits. This repo enforces limits for many callers. **SpindleSage** falls back to rules when its model fails; it has no shared state under concurrency and no streaming.

## Architecture

```mermaid
flowchart LR
  C["Client: OpenAI SDK"] -->|"Bearer team key"| API
  subgraph GW["llm-gateway-smart-fallbacks (FastAPI, one process in MVP)"]
    API["Key auth"] --> LIM["Rate limit (in-process) and budget reserve"]
    LIM --> RT["Router: ordered fallback, per-process breakers"]
    RT --> ST["Stream relay and commit point"]
    ST --> SET["Settle cost"]
  end
  API --> PG[("PostgreSQL: teams, keys, ledger")]
  SET --> PG
  RT -->|"attempt 1"| PA["Provider A or mock A"]
  RT -.->|"attempt 2, before first byte only"| PB["Provider B or mock B"]
  PA --> ST
  PB --> ST
  ST -->|"SSE or JSON, X-Gateway headers"| C
  GW -.->|"v1"| V1["Valkey limiter, OpenTelemetry, Prometheus, Grafana"]
```

[02 Architecture and schemas](research/02_architecture_and_schemas.md) is authoritative where this overview simplifies.

## MVP Scope

The MVP proves one claim: *a team's traffic survives a killed provider, and its budget still adds up afterwards.*

- [x] Chat completions, JSON and streaming, on the OpenAI wire format (Milestone 1)
- [ ] Two fault-injecting mock providers; free-tier hosted providers as optional smoke tests
- [ ] Hashed team keys created through a CLI
- [ ] Requests-per-minute limit, in process; hard monthly budget in PostgreSQL
- [ ] Ordered failover with a commit point; per-process circuit breaker
- [ ] Reserve and settle ledger with a sweeper for crashed requests; real-PostgreSQL race tests
- [ ] `/metrics` endpoint; runs natively on Windows without Docker

**Deferred to v1:** Valkey + Lua token buckets (RPM and TPM), Anthropic adapter, admin API and key rotation, OpenTelemetry and Grafana, the overhead benchmark, and use by the other two repos. **Known limits by design:** streams already open when a provider dies end with an error event; a failed attempt may still be billed by the provider; reservations are pessimistic, so some calls near the limit are refused early.

## Documents

| Document | Covers |
|---|---|
| [01 Prior art and tools](research/01_prior_art_and_tools.md) | Gateways compared, build or wrap, licences |
| [02 Architecture and schemas](research/02_architecture_and_schemas.md) | API surface, routing, breaker, ledger DDL |
| [03 Security and failure modes](research/03_security_and_failure_modes.md) | Limiter, keys, SSRF, failure table |
| [04 Evaluation and benchmark plan](research/04_eval_and_benchmark_plan.md) | Metrics, traces, chaos matrix |
| [05 Roadmap and MVP spec](research/05_roadmap_and_mvp_spec.md) | Slices, native and WSL2 setup, configuration, demo script |
| [Benchmarks](benchmarks/README.md) | Method; no results yet |
| [ADR-001](docs/adr/ADR-001-language-and-build-vs-wrap.md), [ADR-002](docs/adr/ADR-002-routing-and-failover.md), [ADR-003](docs/adr/ADR-003-rate-limit-and-budget-enforcement.md) | Language and build vs wrap; routing and failover; limits and budgets |

## Running it (Milestone 1, native Windows, no Docker)

Needs [uv](https://docs.astral.sh/uv/). Python 3.12 is fetched by uv.

```powershell
uv sync
```

```powershell
uv run mockllm --port 8190 --seed mock-a
```

```powershell
uv run llm-gateway
```

Then point any OpenAI SDK at `http://127.0.0.1:8100/v1` with model `demo-chat`. Milestone 1 has **no caller keys** (they arrive in Milestone 2), so the SDK's `api_key` can be any string, and the gateway refuses any `env` other than `dev` and binds to `127.0.0.1`.

Checks (house rules):

```powershell
uv run ruff check .
```

```powershell
uv run pytest
```

```powershell
uv run python tests/test_pipeline.py
```

Install the secret-scan hook once per clone with `cp scripts/pre-commit .git/hooks/pre-commit` (Git Bash).

### Rate limits versus budgets

- Rate limiting sits behind the abstract `RateLimiter` interface ([limits/base.py](src/llm_gateway/limits/base.py)). The proxy calls only `acquire()`. A Valkey/Redis Lua backend plugs in through `limits.backend` without changing the request path.
- The current backend is an **in-memory token bucket: limits are per process and reset on restart.** Run one worker. Milestone 1 has no caller keys, so all callers share one bucket.
- **Money is never decided by the rate limiter.** Durable spend and budget ledgers belong to PostgreSQL 18 (Milestone 2 on), and they survive restarts.

### Upstream hardening

httpx through 0.29.0, the latest release, decompresses stacked `Content-Encoding` layers without a bound ([CVE-2026-142228](https://nvd.nist.gov/vuln/detail/CVE-2026-142228), CWE-409); on this machine one 64 KiB read of a 0.3 KiB body cost 192 MiB. Until a fixed httpx ships, the gateway asks providers for `identity`, refuses any encoded body before reading it, reads raw bytes under `upstream.max_response_bytes`, and splits stream lines itself under `upstream.max_event_bytes`. [tests/test_hardening.py](tests/test_hardening.py) reproduces the issue against unguarded httpx and checks the gateway's peak memory stays under 8 MiB.

### Milestones

| Milestone | Slices | State |
|---|---|---|
| 1. Proxy vertical slice | S0 skeleton and mock, S1 proxy and streaming | Built; 82 tests |
| 2. Keys and ledger | S2: hashed team keys, PostgreSQL 18 on 127.0.0.1:5434, micro-USD ledger | Next |
| 3. Limits and budget | S3: per-team limits, reserve and settle with race tests | |
| 4. Failover | S4: ordered targets, breaker, scenario table | |
| 5. Demo | S5: `/metrics`, load script, demo | |

Shared rules: [R&D baseline](../../_shared/contracts/RND_BASELINE.md), [version snapshot](../../_shared/contracts/VERSION_SNAPSHOT.md). Configuration: [docs/CONFIGURATION.md](docs/CONFIGURATION.md).
