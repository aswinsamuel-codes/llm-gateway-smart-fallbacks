# ADR-001: Language, build or wrap, and the shared-state store

- **Status:** Proposed
- **Date:** 2026-12-21
- **Evidence and sources:** [research/01_prior_art_and_tools.md](../../research/01_prior_art_and_tools.md)
- **Related:** [ADR-002](ADR-002-routing-and-failover.md) (failover, breaker), [ADR-003](ADR-003-rate-limit-and-budget-enforcement.md) (limits, budgets)

## Context

llm-gateway-smart-fallbacks is a portfolio project that must show understanding of streaming, failover, rate limiting and budgets. One developer, strongest in Python, builds it on a Windows machine with 7.3 GB of usable RAM. Docker, WSL, Go and k6 are not installed.

Mature gateways already exist. LiteLLM has team budgets, reservations and fallbacks. It is also moving its hot path from Python to Rust: its own test measured 79.3 ms p50 added latency on the Python path with full features at 50 RPS. That is evidence against Python and needs a measurement in reply.

## Options

| Question | Option | For | Against |
|---|---|---|---|
| Build or wrap | **A. Build a small gateway** | Shows the mechanisms; small dependency tree | Two provider formats; no outside security review |
| | B. Wrap LiteLLM | Provider coverage at once | The interesting parts belong to someone else; large dependency tree beside provider keys |
| | C. Extend Bifrost | Fast, Apache-2.0 | Go; multi-node state is an enterprise feature |
| | D. Portkey or Kong | Established names | Portkey is between major versions after an acquisition; Kong's advanced AI plugins need an enterprise licence |
| Language | **A. Python + FastAPI** | Owner's strength; tooling shared with the sister projects | More CPU per chunk; one blocking call stalls every stream |
| | B. Go | Better fit for a streaming proxy | New language and toolchain; weaker interview defence |
| | C. Go data plane, Python control plane | Good end state if Python fails | Two languages before any evidence they are needed |
| Store | **A. Valkey** | BSD-3-Clause; existing Redis clients work | Not officially supported on Windows |
| | B. Redis 8 | Best-known name | RSALv2, SSPLv1 or AGPLv3; none of its new features are needed |
| | C. Postgres only | One fewer service | Every request writes hot rows for rate limits |
| | D. In-process memory | Simplest | Wrong with more than one worker; limits reset on restart |

## Decision

1. **Build the gateway.** Write the SSE relay, failover, breaker, limiter, budget reservation, two provider adapters and the fault-injecting mock. Use libraries for everything else.
2. **Python + FastAPI**, with pure ASGI middleware, byte passthrough where formats match, and no per-chunk model validation.
3. **Valkey** through redis-py, using only commands available in Redis OSS 7.2, with `maxmemory-policy noeviction`. The setting is called `redis_url`.
4. **LiteLLM is a benchmark comparator only.** It runs in its own container, pinned by digest, against the mock, with no real keys. It is never a dependency, not even for development.

## Consequences

**Better**
- The owner can explain every mechanism from his own code.
- The gateway core shares one language with the sister projects.
- Changing between Valkey and Redis means changing an image.

**Worse**
- Lower throughput per core than Go. Scaling needs several processes with shared state.
- Provider coverage stays narrow. Each new format is work that LiteLLM users get free.
- llm-gateway-smart-fallbacks must find its own security bugs, with no user base reporting them.
- uvloop does not support Windows, so valid performance numbers need a Linux container.
- Integration tests wait on WSL and a container runtime.
- `noeviction` turns a full store into write errors. ADR-003 must define the response.

## What would change this decision

**Language.** Run 100 concurrent streams at 50 chunks per second each through one worker in a Linux container, with all enforcement and telemetry on, and compare with direct calls to the mock. The limits are targets, not results.

| Metric | Fails when |
|---|---|
| Added time to first token, p95 | over 50 ms |
| Added inter-chunk gap, p95 | over 10 ms |
| Worker CPU | over 80% of one core |

Move the data plane to Go (option C) only if a metric still fails after one profiling pass, the cause is the relay itself, **and** a Go spike of the same path is at least 3 times better on that metric. Otherwise keep Python and publish the limit.

**Build or wrap.** Use LiteLLM or Bifrost if llm-gateway-smart-fallbacks must serve real users with an uptime expectation, or needs SSO, an admin UI, or more than two provider formats.

**Store.** Use Redis if a hosting provider offers only Redis, or if a Redis 8 feature becomes necessary. Use Postgres only if the container runtime does not fit in memory, and accept a lower request rate.
