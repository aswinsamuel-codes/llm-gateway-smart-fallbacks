# Configuration

Settings live in [`config.yaml`](../config.yaml), or in the file named by `LLM_GATEWAY_CONFIG` or `--config`. Unknown keys are errors. Secrets never go in `config.yaml`: a setting ending in `_env` names an environment variable, which `llm_gateway.config.env()` reads from the process environment or from `.env`. Those values are never logged.

| Setting | Default | Meaning |
|---|---|---|
| `env` | `dev` | Only `dev` is accepted for now |
| `server.host` | `127.0.0.1` | Bind address. Loopback until there is TLS in front of it |
| `server.port` | `8100` | Gateway port |
| `server.max_inflight` | `100` | Concurrent `/v1` requests. Above it the gateway answers `503 capacity` at once instead of queueing. A stream counts until it ends |
| `timeouts.connect_ms` | `500` | TCP connect to a provider. Kept under the Windows refused-connection stall |
| `timeouts.first_event_ms` | `10000` | Streaming: connect, upstream headers and the first visible event must all arrive within it. Nothing is sent to the caller before then |
| `timeouts.stream_idle_ms` | `20000` | Longest gap between upstream events after commit; then the stream ends with `stream_idle_timeout` |
| `timeouts.total_ms` | `120000` | Whole request. Also the read limit for non-streaming calls |
| `limits.backend` | `memory` | Rate-limiter implementation behind the `RateLimiter` interface. `memory` is per process and resets on restart; `valkey` comes in v1 |
| `limits.default_rpm` | `60` | Sustained requests per minute per team (refill rate) |
| `limits.burst` | `10` | Bucket size: requests allowed back to back |
| `limits.max_keys` | `10000` | Buckets kept in memory. Above it, full (idle) buckets are dropped, which changes nothing |
| `upstream.max_response_bytes` | `8388608` | Largest non-streaming provider body read into memory (8 MiB). Larger is a `502 upstream_error` |
| `upstream.max_event_bytes` | `1048576` | Largest single SSE line or event from a provider (1 MiB). Larger ends the stream with `stream_interrupted` (or `502` before commit) |
| `database.host` | `127.0.0.1` | PostgreSQL 18 host |
| `database.port` | `5434` | PostgreSQL 18 port (5434 keeps clear of an existing PostgreSQL 16) |
| `database.name` | `llm_gateway` | Database. Tests use `llm_gateway_test` |
| `database.app_password_env` | `LLM_GATEWAY_DB_APP_PASSWORD` | Variable holding the `gw_app` password. `gw_app` may only read keys and call `gw_open`/`gw_settle` |
| `database.owner_password_env` | `LLM_GATEWAY_DB_OWNER_PASSWORD` | Variable holding the `gw_owner` password, for migrations and admin commands |
| `database.pool_max` | `10` | Pooled connections per gateway process. None is held during a provider call |
| `database.connect_timeout_ms` | `2000` | Connect, or wait for a pooled connection. Then `503 budget_store_unavailable` |
| `database.statement_timeout_ms` | `2000` | Per statement, set on the server. A hung database becomes a 503, not a hang |
| `database.settle_attempts` | `3` | Tries to settle a hold. After that the hold stays reserved (never released) and is logged |
| `auth.key_env` | `test` | Which keys are accepted: `gw_test_...` or `gw_live_...` |
| `auth.pepper_env` | `LLM_GATEWAY_KEY_PEPPER` | Variable holding the HMAC pepper (32+ characters). Losing it invalidates every key: back it up apart from the database |
| `auth.pepper_version` | `1` | Pepper version stored with each key. A different pepper under the same version stops startup |
| `auth.cache_ttl_s` | `10` | Key lookup cache (hits and misses). Revocation reaches free calls within this; paid calls see it at once |
| `auth.cache_max` | `10000` | Key ids cached |
| `auth.lookups_per_minute` | `60` | Database lookups per client IP for uncached key ids; above it `429 auth_throttled` |
| `auth.lookup_burst` | `20` | Lookups allowed back to back per client IP |
| `providers[].name` | `mock-a`, `mock-b` | Provider id, shown in `X-Gateway-Provider` |
| `providers[].kind` | `openai_compat` | Wire format. Only OpenAI-compatible in Milestone 1 |
| `providers[].base_url` | `http://127.0.0.1:8190/v1` | Base URL. Use `127.0.0.1`, not `localhost`, on Windows |
| `providers[].api_key_env` | `null` | Name of the variable holding the provider's key; `null` sends no key |
| `models[].alias` | `demo-chat` | Name callers send as `model` |
| `models[].default_max_output` | `256` | Output cap sent upstream when the caller sends none |
| `models[].targets` | `mock-a`, then `mock-b` | Ordered `provider` + upstream `model`. Only the first is used until failover (Milestone 4) |
| `models[].targets[].provider` | `mock-a` | Provider name from `providers[]` |
| `models[].targets[].model` | `mock-small` | Model name sent upstream |
| `models[].targets[].input_micro_per_mtok` | `0` (`3000000` in the shipped file) | Price in micro-USD per million input tokens. `0` and `0` means free: no budget hold, still a ledger row |
| `models[].targets[].output_micro_per_mtok` | `0` (`15000000` in the shipped file) | Price in micro-USD per million output tokens |

A provider response that declares any `Content-Encoding` other than `identity` is refused before its body is read (CVE-2026-142228: httpx through 0.29.0 decompresses without a bound). The gateway always asks for `identity`.

Rate limits are not budgets. The rate limiter is in process and forgets on restart; spend and budgets are durable rows in PostgreSQL.

Every paid request holds its worst case before it is sent: estimated input (`ceil(bytes / 3)`) plus the full output cap, times the target's price. The hold is settled once, at the real cost, when the request ends. A team with no budget cannot make paid calls. If PostgreSQL is down, paid calls get `503 budget_store_unavailable`; there is no unmetered mode.
