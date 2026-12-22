# Configuration

Settings live in [`config.yaml`](../config.yaml), or in the file named by `LLM_GATEWAY_CONFIG` or `--config`. Unknown keys are errors. Secrets never go in `config.yaml`: a setting ending in `_env` names an environment variable, which `llm_gateway.config.env()` reads from the process environment or from `.env`. Those values are never logged.

| Setting | Default | Meaning |
|---|---|---|
| `env` | `dev` | Only `dev` is accepted until caller keys exist (Milestone 2) |
| `server.host` | `127.0.0.1` | Bind address. Keep it on loopback until Milestone 2 adds caller keys |
| `server.port` | `8100` | Gateway port |
| `server.max_inflight` | `100` | Concurrent `/v1` requests. Above it the gateway answers `503 capacity` at once instead of queueing. A stream counts until it ends |
| `timeouts.connect_ms` | `500` | TCP connect to a provider. Kept under the Windows refused-connection stall |
| `timeouts.first_event_ms` | `10000` | Streaming: connect, upstream headers and the first visible event must all arrive within it. Nothing is sent to the caller before then |
| `timeouts.stream_idle_ms` | `20000` | Longest gap between upstream events after commit; then the stream ends with `stream_idle_timeout` |
| `timeouts.total_ms` | `120000` | Whole request. Also the read limit for non-streaming calls |
| `limits.backend` | `memory` | Rate-limiter implementation behind the `RateLimiter` interface. `memory` is per process and resets on restart; `valkey` comes in v1 |
| `limits.default_rpm` | `60` | Sustained requests per minute per caller (refill rate) |
| `limits.burst` | `10` | Bucket size: requests allowed back to back |
| `limits.max_keys` | `10000` | Buckets kept in memory. Above it, full (idle) buckets are dropped, which changes nothing |
| `upstream.max_response_bytes` | `8388608` | Largest non-streaming provider body read into memory (8 MiB). Larger is a `502 upstream_error` |
| `upstream.max_event_bytes` | `1048576` | Largest single SSE line or event from a provider (1 MiB). Larger ends the stream with `stream_interrupted` (or `502` before commit) |
| `providers[].name` | `mock-a`, `mock-b` | Provider id, shown in `X-Gateway-Provider` |
| `providers[].kind` | `openai_compat` | Wire format. Only OpenAI-compatible in Milestone 1 |
| `providers[].base_url` | `http://127.0.0.1:8190/v1` | Base URL. Use `127.0.0.1`, not `localhost`, on Windows |
| `providers[].api_key_env` | `null` | Name of the variable holding the provider's key; `null` sends no key |
| `models[].alias` | `demo-chat` | Name callers send as `model` |
| `models[].default_max_output` | `256` | Output cap sent upstream when the caller sends none |
| `models[].targets` | `mock-a`, then `mock-b` | Ordered `provider` + upstream `model`. Milestone 1 uses the first only |

A provider response that declares any `Content-Encoding` other than `identity` is refused before its body is read (CVE-2026-142228: httpx through 0.29.0 decompresses without a bound). The gateway always asks for `identity`.

Rate limits are not budgets. Spend and budgets are durable rows in PostgreSQL from Milestone 2 on.
