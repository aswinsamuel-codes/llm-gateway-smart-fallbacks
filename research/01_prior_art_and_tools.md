# 01. Prior art and tooling

**Verdict**
- **Build** a small gateway in Python + FastAPI. Do not wrap LiteLLM or import it. Run it only as a benchmark comparator, in a container with no real keys.
- The honest reason to build is to demonstrate the mechanisms. A company that needs a gateway should usually pick LiteLLM or Bifrost, and llm-gateway-smart-fallbacks's README should say so.
- Python is the main risk: LiteLLM is moving its own hot path from Python to Rust. The choice therefore has a numeric exit condition (section 3).
- **Valkey**, not Redis: BSD-3-Clause, works with existing Redis clients, and llm-gateway-smart-fallbacks needs nothing from Redis 8.
- **WSL is not installed on this machine**, so Docker and Valkey both wait on that prerequisite.

Versions and licences come from [VERSION_SNAPSHOT.md](../../../_shared/contracts/VERSION_SNAPSHOT.md). Web facts were read on 2026-12-21; numbers in brackets refer to [Sources](#sources).

## 1. Gateways compared

### 1.1 Features

"OSS" means available without a paid licence. "Not checked" means exactly that.

| Capability | LiteLLM | Bifrost | Portkey Gateway | Kong AI Gateway | llm-gateway-smart-fallbacks (planned) |
|---|---|---|---|---|---|
| Runtime | Python, with a partial Rust fast path [S4] | Go | TypeScript | Nginx/OpenResty + Lua | Python |
| Providers (vendor counts) | 140+ [S5] | 23+ [S9] | 1600+ models [S13] | 8+ named [S17] | 2 adapters: OpenAI-compatible, Anthropic |
| Keys and team budgets | OSS [S6] | OSS: key, team, customer [S10] | Budgets: Enterprise and some Pro plans [S15] | Advanced AI plugins need AI Gateway Enterprise [S18] | Yes |
| Concurrent overspend | Holds an estimate before the call. Can overshoot by default; strict mode is optional [S7][S8] | Checks first, deducts after the response. Its own example ends at $11 spent of $10 [S10] | Not checked | Not checked | Reserve, then settle; refuse if it does not fit (ADR-003) |
| Retry and failover | OSS [S20] | OSS, exponential backoff with jitter [S11] | OSS, up to 5 retries with backoff [S13] | Advanced plugin [S18] | Yes (ADR-002) |
| Breaker | Cooldown after N failures; no half-open state in the docs read [S20] | None found in the retry docs [S11] | Documented for all hosted plans [S16]; OSS build not checked | Advanced plugin, v3.13+ [S18] | Closed, open, half-open (ADR-002) |
| Failure after output has started | Error by default. Opt-in continuation on another model by assistant prefill [S21] | Stays a stream error (documented for Azure) [S11] | Not checked | Not checked | Error event, never spliced |
| More than one gateway node | Shared state through Redis [S7] | **Not supported in OSS** with a Postgres backend; clustering is Enterprise [S10] | Not checked | Not checked | Shared state in Valkey |

### 1.2 Licence, maintenance and operational weight

| | Licence | What is held back | Maintenance signal | Operational weight |
|---|---|---|---|---|
| **LiteLLM** | MIT, **except `litellm/enterprise/`**, which needs a paid agreement for production use [S1][S2] | SSO/SCIM, audit logs, delegated admin, secret managers [S3] | v1.114.2 on 2026-12-19; 194 PyPI releases in the last 6 months [S22] | 27 core and 80 `proxy` dependency entries declared [S22]. Budgets need Postgres [S6]; workers share holds only through Redis [S7] |
| **Bifrost** | Apache-2.0 | Clustering, adaptive load balancing, guardrails [S9][S10] | Active. The snapshot's latest tag, `ent-v2.9.2-base`, looks like an enterprise base tag: do not pin it as the OSS version | Lightest to start: one binary or container |
| **Portkey** | MIT on `main` | README still sends org management and governance to the enterprise version [S13] | **Latest release 2026-01-12**; 2.0 is labelled pre-release [S13]. Palo Alto Networks completed its acquisition on 2026-05-29 [S14] | Light, but in transition |
| **Kong** | Apache-2.0 repository | `ai-proxy-advanced` and `ai-rate-limiting-advanced` [S18] | Official OSS image tags stop at **3.9.x** [S19]; users report no OSS 3.10+ images [S23] | Heaviest: a general API gateway plus Lua |

- GitHub reports LiteLLM as `NOASSERTION`; the split licence is the likely reason. It is not unlicensed.
- Some articles call Portkey Apache-2.0. The LICENSE file says MIT.

### 1.3 Security record

A count of advisories is not a ranking. LiteLLM has by far the most stars of the three LLM-specific gateways and draws the most scrutiny. Few advisories may only mean few people looked.

| Project | Sourced finding | Status |
|---|---|---|
| **LiteLLM: supply chain** | On 2026-03-24, malicious versions **1.82.7 and 1.82.8** were on PyPI for about 40 minutes. They harvested environment variables, SSH keys, cloud credentials and database passwords. 1.82.8 also shipped a `.pth` file, which Python runs at interpreter start. LiteLLM *believes* the entry point was the Trivy dependency in its CI [S24] | Removed. 1.83.0 came from a rebuilt pipeline. The vendor says its official Docker image was not affected |
| **LiteLLM: pre-auth SQL injection** | CVE-2026-42208, critical: a crafted `Authorization` header reached a query during key verification [S25] | Fixed in 1.83.7 |
| **LiteLLM: provider key theft** | CVE-2026-84377, moderate: any authenticated user could redirect a provider call and receive the operator's credentials, because validation was a denylist [S26] | Fixed in 1.88.6 to 1.96.2, by branch |
| **LiteLLM: overall** | OSV lists 30 GHSA records published in 2026: the malware record and 29 vulnerabilities, 4 of them critical [S27] | Check each against the version in use |
| **Bifrost** | 7 published advisories, including a critical MCP stdio RCE and a high-severity unauthenticated RCE through the plugin path [S28][S29] | The critical advisory listed **no patched version** for the `transports` module when read. `[VERIFY]` before running it |
| **Portkey** | CVE-2025-66405, moderate: SSRF through a custom host [S30] | Fixed in 1.14.0 |
| **Kong** | The repository's advisories page showed none. Other disclosure channels were not checked | Not evidence of safety |

**What llm-gateway-smart-fallbacks takes from this**

| Incident | Design rule |
|---|---|
| Poisoned PyPI release | Lockfile with hashes, no floating versions, a waiting period before upgrades, a small dependency tree. A process holding provider keys never installs packages at start |
| `.pth` execution | Not importing a package is no protection. It must not be in the environment at all |
| SQL injection in key check | Parse the key's fixed format before any I/O, look up by `key_id`, bind parameters |
| Credential redirect | The request schema is an **allowlist**. Upstream URLs, provider keys and fallback lists are never accepted from callers |
| RCE through plugins and MCP | No plugin loader, no MCP, no admin endpoint on the public listener |

## 2. FastAPI or Go

| Criterion | Python + FastAPI | Go | Better |
|---|---|---|---|
| Concurrency | One event loop per process. One blocking call stalls **every** stream | Goroutines over all cores; one slow handler does not stall the rest | Go |
| CPU per SSE chunk | Higher; the likely limit at high chunk rates | Lower | Go |
| More cores | More processes; breaker and limit state must be shared | One process | Go |
| Cancellation | A client disconnect must be turned into closing the upstream call, and tested | `context.Context` through the whole call | Go |
| This owner's speed | Existing strength; tooling shared with the two sister projects | New language, toolchain and idioms, not installed | **Python** |
| Interview defence | Can explain every line | Risk of code he cannot defend | **Python** |
| Windows development | Works, but **uvloop does not support Windows** [S31] | Works natively | Go |

Go is the better language for this kind of program. Python is the better choice for this builder and this load. Both statements belong in the interview answer.

### 2.1 What published benchmarks show

Each of these comes from a vendor testing its own product or a competitor's. No source found isolates the SSE relay cost of FastAPI against Go.

| Source | Claim | Caution |
|---|---|---|
| LiteLLM on itself, Nov 2026 [S4] | At 50 RPS with full features, added latency: Python **79.3 ms p50, 1,587.8 ms p99**; Rust 0.9 and 1.8 ms | That Python path does far more work than llm-gateway-smart-fallbacks will. Large contexts. `/chat/completions` still goes to Python |
| LiteLLM on itself, four instances [S32] | 8 ms p95 overhead at 1,170 RPS | Very different number from a different setup, which shows how much setup matters |
| Bifrost on itself [S12] | 11 to 59 µs overhead at 5,000 RPS | Excludes upstream time |
| Ferro Labs, a competitor [S33] | LiteLLM flat at about 175 RPS; Bifrost failing from 300 virtual users | Default settings, one machine. Conflicts with Bifrost's own claim |
| LiteLLM engineering [S34] | `BaseHTTPMiddleware` creates 7 intermediate objects and tasks per request | Directly useful: use pure ASGI middleware |

**Reading:** a *feature-heavy* Python gateway becomes CPU-bound. Whether a thin one does at llm-gateway-smart-fallbacks's scale is unknown and has to be measured here.

### 2.2 Rules for the Python hot path

1. Pure ASGI middleware only, never `BaseHTTPMiddleware`.
2. When the upstream already speaks the OpenAI format, forward the original SSE bytes. Parse a copy only to find usage, errors and the end of the stream.
3. No Pydantic model per chunk. Validate the request once.
4. One shared `httpx.AsyncClient` per upstream, with explicit pool limits and timeouts. Pool exhaustion is a local 503 and never counts against the provider's breaker.
5. No synchronous I/O and no full tokenisation of long prompts on the event loop.
6. Logs, traces and ledger writes never delay a chunk. The budget reservation is the exception: it must finish before the upstream call.

### 2.3 Failure behaviour the runtime choice creates

| Event | Consequence in Python | Required behaviour |
|---|---|---|
| Blocking call on the loop | All streams pause together | Export event-loop lag as a metric; test that a slow dependency does not raise it |
| Client disconnects | The upstream may keep generating billable tokens | Close the upstream response, then settle the budget (ADR-003) |
| Slow client | Chunks build up in memory | Await each send so back-pressure reaches the upstream; end the stream after a write timeout |
| Process crash | Its streams are lost and their reservations stay open | Reservations expire and are reconciled (ADR-003) |
| Deploy or shutdown | Open streams are cut | Stop accepting, drain to a deadline, then send an error event |
| Several workers | Local breaker state differs by worker | Share it in Valkey, or document per-worker breakers (ADR-002) |

## 3. The measurement that would overturn Python

A4 owns the full plan. This section fixes only the language decision rule. All limits are **targets**, not results.

**Setup**
- Mock LLM on a fixed schedule: 100 concurrent streams, 50 chunks per second each. That is 5,000 chunks per second.
- One llm-gateway-smart-fallbacks worker in a Linux container with uvloop. Auth, rate limit, budget, metrics and tracing all on.
- **Added latency = through llm-gateway-smart-fallbacks minus direct to the mock**, compared at the same percentile.
- Five runs of at least 3 minutes after warm-up. Report the median run and the spread.

| Metric | Keep Python | Investigate | **Fails** |
|---|---|---|---|
| Added time to first token, p95 | up to 25 ms | 25 to 50 ms | **over 50 ms** |
| Added inter-chunk gap, p95 | up to 5 ms | 5 to 10 ms | **over 10 ms** |
| Worker CPU, share of one core | up to 50% | 50 to 80% | **over 80%** |

**Why these numbers**
- 50 ms is a tenth of an assumed 500 ms provider time to first token `[VERIFY]`.
- At 50 chunks per second the gap is 20 ms, so 10 ms of extra delay is half a gap.
- 5,000 chunks per second on half a core allows **100 µs of CPU per chunk**. Profile against that figure.

**Decision rule: change language only if all three hold**
1. A metric still fails after one profiling pass that applies section 2.2.
2. The cause is the relay itself, not Valkey, Postgres, the mock or the load generator.
3. A Go spike of the relay path only, making the same auth and Valkey calls, is **at least 3 times better** on the failing metric.

Then move only the **data plane** to Go. The admin API, ledger jobs and evaluation stay in Python, with the Lua scripts and SQL schema as the shared contract.

```mermaid
flowchart TD
    A["Run 100 streams x 50 chunks/s"] --> B{"Any metric fails?"}
    B -- "no" --> K["Keep Python, publish numbers"]
    B -- "yes" --> C["Profile once, apply section 2.2"]
    C --> D{"Still fails, and in the relay?"}
    D -- "no" --> K
    D -- "yes" --> E["Go spike of relay path only"]
    E --> F{"At least 3x better?"}
    F -- "no" --> L["Keep Python, publish the limit"]
    F -- "yes" --> G["Move data plane to Go"]
```

**Validity.** The load generator, mock and gateway share six cores, so the generator can be the bottleneck. Run it directly against the mock first: if that baseline drifts from the schedule, the run is void. Windows numbers without uvloop are for development only.

**Tools.** k6 is not installed. Its AGPL-3.0 licence is no obstacle to using it as a test tool, but it is one more install. Start with an async `httpx` client that records per-chunk timestamps. Locust can drive request rate but needs custom code to time chunks.

## 4. Build or use a library

**Build from scratch: these are the project**

| Part | What it demonstrates | Design owner |
|---|---|---|
| SSE relay with a first-byte commit point | Back-pressure, cancellation, partial failure | A2 |
| Failover and error classification | Which failures may be retried, and when it is too late | A2, ADR-002 |
| Circuit breaker with a single half-open probe | Distributed state and races | A2, ADR-002 |
| Rate limiter as an atomic Lua script | Atomicity, clocks, key expiry | A3, ADR-003 |
| Budget reserve, settle and expire | Correct money under concurrency and crashes | A3, ADR-003 |
| Two provider adapters | Protocol translation, including usage and errors in a stream | A2 |
| Mock LLM with fault injection | Repeatable 429, 5xx, stalls and mid-stream cuts | A4 |

**Use a library: building these proves nothing**

| Need | Choice | Rejected, and why |
|---|---|---|
| HTTP server | FastAPI, Starlette, uvicorn | Hand-written ASGI routing: no benefit |
| Upstream HTTP | httpx | Provider SDKs: own retry logic, and they hide the raw SSE bytes |
| Settings, request validation | pydantic, pydantic-settings | |
| Valkey client | `redis` (redis-py, MIT) | `valkey-py`: works too, but redis-py is better known, and Valkey documents support for existing clients [S35] |
| Database | asyncpg, SQLAlchemy, alembic | |
| Telemetry | OpenTelemetry SDK, prometheus-client, Grafana | A custom metrics format |
| Token estimate | tiktoken, for OpenAI models only | Using it as billing truth: provider-reported usage wins |
| Tests | pytest, respx, fakeredis with Lua | fakeredis alone: race tests need a real Valkey |

**Libraries deliberately not used**

| Library | Reason |
|---|---|
| `litellm` | It would replace the parts being demonstrated and add a large dependency tree |
| `pybreaker`, `tenacity`, `pyrate-limiter` | Each covers a part the project exists to show. The retry loop must also know about budgets and the first byte |

## 5. "Why not just use LiteLLM?"

> For a company, I probably would. It has per-team budgets, spend tracking, fallbacks and over 100 providers, and it reserves budget before the call. I built llm-gateway-smart-fallbacks to show that I understand what those features do under load: how two requests race for the last dollar, when failover becomes unsafe, and what happens to a reservation when a process dies. It supports two provider formats and will not match LiteLLM's coverage. I benchmarked the two side by side, and I can tell you where mine loses.

The last sentence may be used only after the benchmark has been run.

| Tempting claim | Why it fails |
|---|---|
| "LiteLLM has no concurrency-safe budgets" | It has reservations, and optional strict enforcement [S7][S8] |
| "LiteLLM is slow" | True of some Python configurations. It now has a Rust path |
| "LiteLLM is insecure" | It had serious issues and fixed them. llm-gateway-smart-fallbacks will have had no outside review |
| "llm-gateway-smart-fallbacks is a LiteLLM alternative" | It is a reference implementation of a few mechanisms |

**Defensible differences:** refusing by default when a reservation does not fit; a codebase small enough to read in one sitting; published failure tests.

**When to drop llm-gateway-smart-fallbacks for LiteLLM or Bifrost:** more than two provider formats, SSO, an admin UI, or real users with an uptime expectation.

## 6. Redis or Valkey

| | Valkey 9.2.2 | Redis 8.12.2 |
|---|---|---|
| Licence | BSD-3-Clause | Choice of RSALv2, SSPLv1 or AGPLv3 [S36] |
| Running it unmodified behind llm-gateway-smart-fallbacks | No concern | Expected to be fine too; get legal advice for commercial use `[VERIFY]` |
| Clients | Existing Redis clients connect unchanged [S35] | Native |
| Compatibility | Fork of Redis OSS 7.2.4. Data files from Redis 7.4 or later **cannot** be loaded [S35] | |
| Windows | Not officially supported; use WSL [S37] | WSL, or Memurai, a partner product [S38] |

**Decision: Valkey.** The licence is simpler, and llm-gateway-smart-fallbacks needs only hashes, strings, expiry and Lua. This is a mild preference, not a case against Redis: switching should be a change of image. To keep that true:

- Use only commands available in Redis OSS 7.2. No modules, and nothing specific to Valkey 9 or Redis 8.
- Name the setting for the protocol (`redis_url`), not the product.
- Set `maxmemory-policy noeviction`. An eviction policy could silently delete counters and so **reset limits**. With `noeviction`, writes fail instead, and ADR-003 defines what happens then.
- Postgres holds the money ledger. Losing Valkey may lose rate-limit windows, never the spend record.

### Development on this Windows machine

| Level | Needs | Covers | Does not cover |
|---|---|---|---|
| 1. Unit tests | Python only: `fakeredis` with Lua, `server_type="valkey"` [S40] | Script logic; CI without services | Real atomicity, timing, persistence |
| 2. Integration | Valkey container on host port 6380 | Races, expiry, restarts | Performance |
| 3. Benchmark | The `lite` stack in Linux containers | Section 3 | |

Level 1 needs no container runtime. Levels 2 and 3 need WSL and one. Docker Desktop's documentation asks for **8 GB of system RAM** [S39] and this machine reports 7.3 GB usable, so it is at the limit. Memurai is rejected because the tested server should be the deployed server.

## 7. Delta vs. Existing Projects

| Concern | CreatorOS today | llm-gateway-smart-fallbacks | Overlap that remains |
|---|---|---|---|
| Shape | In-process adapter module | Network service shared by several clients | Both adapt Anthropic and OpenAI-compatible formats |
| Failover | Ordered list within one provider | Across providers, with a first-byte commit point | An ordered fallback list |
| Retries | Fixed 4 s and 8 s sleeps, 5xx only | Classified errors, 429 handling, jitter, breaker | Retrying 5xx |
| Streaming | None to the caller | SSE relay with cancellation | None |
| Money | Token counts per model | Budget reserved before the call, in micro-USD | Counting tokens |
| Tenants, keys, limits | None | Team keys, rate limits, budgets | None |

- **SpindleSage** has the closest engineering relative: audit records written in the same transaction as the state change, and an outbox with retries. llm-gateway-smart-fallbacks's ledger can reuse the *idea*. It has no gateway code to reuse.
- **Solomon-Council** avoids rate limits with a fixed 3 s delay between calls. llm-gateway-smart-fallbacks replaces that with a real limiter.
- **PDF-Analyser** is not relevant here.

The adapters are the least novel part, because CreatorOS already does a simpler version. Interview time should go to streaming, budgets and failover.

## 8. Open items

| # | `[VERIFY]` | Decision it could change | How to check |
|---|---|---|---|
| 1 | Python meets the limits in section 3 | Language | Benchmark as soon as the relay and enforcement path exist, before building dashboards |
| 2 | WSL and a container runtime work within 7.3 GB | Valkey in development, and every Compose plan | Install WSL, run only Valkey and Postgres, record free memory |
| 3 | 500 ms provider time to first token | The 50 ms limit | Measure the providers actually used, 50 calls each |
| 4 | `fakeredis` matches Valkey for the final Lua scripts | How much CI proves without services | Run the same test suite against both |
| 5 | Snapshot versions resolve together | Library list | `uv lock` in Phase 2 |
| 6 | Bifrost's critical advisory has a fix in current releases | Whether it can be a second comparator | Re-read the advisory. Until then, compare with LiteLLM only |
| 7 | Exact Valkey image tag for 9.2.2 | Compose file | Check the registry and pin by digest |

## Sources

- S1. [LiteLLM LICENSE](https://raw.githubusercontent.com/BerriAI/litellm/main/LICENSE)
- S2. [LiteLLM enterprise licence](https://raw.githubusercontent.com/BerriAI/litellm/main/litellm/enterprise/LICENSE.md)
- S3. [LiteLLM Enterprise](https://docs.litellm.ai/docs/enterprise)
- S4. [LiteLLM Rust migration](https://docs.litellm.ai/rust-migration) and [Better Benchmarks](https://docs.litellm.ai/blog/better-benchmarks) (vendor)
- S5. [LiteLLM documentation index](https://docs.litellm.ai/llms.txt)
- S6. [LiteLLM budgets](https://docs.litellm.ai/docs/proxy/budgets)
- S7. [LiteLLM budget reservation](https://docs.litellm.ai/docs/proxy/budget_reservation)
- S8. [LiteLLM fail-closed budgets](https://docs.litellm.ai/docs/proxy/fail_closed_budgets)
- S9. [Bifrost README](https://github.com/maximhq/bifrost)
- S10. [Bifrost budgets and limits](https://docs.getbifrost.ai/features/governance/budget-and-limits)
- S11. [Bifrost retries and fallbacks](https://docs.getbifrost.ai/features/retries-and-fallbacks)
- S12. [Bifrost benchmarks](https://www.getmaxim.ai/bifrost/resources/benchmarks.md) (vendor; read through a search summary only)
- S13. [Portkey README](https://github.com/Portkey-AI/gateway), [LICENSE](https://raw.githubusercontent.com/Portkey-AI/gateway/main/LICENSE), [open-source announcement](https://github.com/Portkey-AI/gateway/discussions/1576)
- S14. [Portkey acquisition](https://tetrate.io/learn/ai/portkey-palo-alto-acquisition) (another gateway vendor; read through a search summary only)
- S15. [Portkey budget limits](https://portkey.ai/docs/product/ai-gateway/virtual-keys/budget-limits)
- S16. [Portkey circuit breaker](https://portkey.ai/docs/product/ai-gateway/circuit-breaker)
- S17. [Kong README](https://github.com/Kong/kong)
- S18. [Kong AI Proxy Advanced](https://developer.konghq.com/plugins/ai-proxy-advanced/) and [AI Rate Limiting Advanced](https://developer.konghq.com/plugins/ai-rate-limiting-advanced/)
- S19. [Kong official image](https://hub.docker.com/_/kong)
- S20. [LiteLLM routing](https://docs.litellm.ai/docs/routing)
- S21. [LiteLLM router source](https://github.com/BerriAI/litellm/blob/main/litellm/router.py), `enable_mid_stream_fallback_continuation`
- S22. [LiteLLM PyPI metadata](https://pypi.org/pypi/litellm/json)
- S23. [Kong discussion 14405](https://github.com/Kong/kong/discussions/14405) (user reports; no official statement found)
- S24. [LiteLLM incident report](https://docs.litellm.ai/blog/security-update-march-2026)
- S25. [GHSA-r75f-5x8p-qvmc](https://osv.dev/vulnerability/GHSA-r75f-5x8p-qvmc)
- S26. [GHSA-3cv6-jpf6-8222](https://osv.dev/vulnerability/GHSA-3cv6-jpf6-8222)
- S27. [OSV records for litellm](https://osv.dev/list?ecosystem=PyPI&q=litellm)
- S28. [Bifrost advisories](https://github.com/maximhq/bifrost/security/advisories)
- S29. [Bifrost MCP stdio RCE](https://github.com/maximhq/bifrost/security/advisories/GHSA-hg8m-cwc4-9587) and [plugin path RCE](https://github.com/maximhq/bifrost/security/advisories/GHSA-2qp8-4xgm-fw6g)
- S30. [GHSA-hhh5-2cvx-vmfp](https://osv.dev/vulnerability/GHSA-hhh5-2cvx-vmfp)
- S31. [uvloop setup.py](https://github.com/MagicStack/uvloop/blob/master/setup.py)
- S32. [LiteLLM benchmarks](https://docs.litellm.ai/docs/benchmarks) (vendor)
- S33. [Ferro Labs gateway benchmark](https://dev.to/ferrolabs-ai/ai-gateways-are-not-io-bound-proxies-i-benchmarked-5-of-them-to-prove-it-4iji) (competing vendor)
- S34. [LiteLLM on FastAPI middleware](https://docs.litellm.ai/blog/fastapi-middleware-performance)
- S35. [Valkey migration guide](https://valkey.io/topics/migration/)
- S36. [Redis licence](https://raw.githubusercontent.com/redis/redis/unstable/LICENSE.txt)
- S37. [Valkey installation](https://valkey.io/topics/installation/)
- S38. [Redis on Windows](https://redis.io/docs/latest/operate/oss_and_stack/install/archive/install-redis/install-redis-on-windows/)
- S39. [Docker Desktop for Windows](https://docs.docker.com/desktop/setup/install/windows-install/)
- S40. [fakeredis README](https://github.com/cunla/fakeredis-py)
