# llm-gateway-smart-fallbacks: rate limiting, security and failure modes

**Verdict**
- Rate limits: one Lua script debits RPM and TPM together or not at all. TPM reserves the worst case, then settles exactly once.
- Budgets: reserved and settled in PostgreSQL only. **A Redis outage therefore costs rate accuracy, never budget money.** Rate limits degrade to a bounded local limiter; budgets fail closed.
- Keys: 256-bit random secrets stored as HMAC-SHA-256 with a pepper. Argon2 is the wrong tool here, and is itself a denial-of-service lever.
- SSRF: callers never supply a URL that llm-gateway-smart-fallbacks connects to. That removes the bug class; DNS pinning is only needed if a fetcher is ever added.
- Before any non-loopback exposure, a reverse proxy is **required**: uvicorn's settings list no header or body read timeout.

Status: design only, nothing built. The bucket arithmetic was checked with a throwaway Python model (300 random runs of 400 steps: no wrong retry-after, no partial debit, no bound violation). The Lua itself has **not** run on a server. Limits, timeouts and sizes below are proposed starting values, not measurements. Decision record: [ADR-003](../docs/adr/ADR-003-rate-limit-and-budget-enforcement.md). Table definitions belong to [02_architecture_and_schemas.md](02_architecture_and_schemas.md).

## 1. Order of enforcement

```mermaid
flowchart LR
  E["Edge proxy: TLS, header and body timeouts"] --> A["Auth from headers, before reading the body"]
  A --> B["Body: byte cap, strict schema"]
  B --> C["Per-team concurrency slot (in process)"]
  C --> R["Redis: admit RPM + TPM"]
  R --> P["Postgres: reserve budget, recheck key"]
  P --> U["Provider call"]
  U --> S["Settle: Postgres first, then Redis"]
```

| Ordering choice | Reason |
|---|---|
| Auth before body | An anonymous caller cannot make the gateway buffer megabytes |
| Redis before Postgres | The cheap check shields the budget row from a flood |
| Budget denied after Redis admitted | TPM is refunded, **RPM is not**. Otherwise a team with no budget could hammer Postgres for free |
| Postgres settles first | Money matters more. A lost Redis settle heals by refill |

## 2. Token bucket

### 2.1 Representation

| Item | Choice | Why |
|---|---|---|
| Unit | 1 token = 60,000 units | A limit of `L` per minute refills exactly `L` units per millisecond, so there is no fractional refill and no drift |
| State | Hash `{level, ts}`; a missing key means a full bucket | An idle team costs no memory |
| Capacity | `burst` tokens, default = one minute of limit | Over any window `T`, charges are at most `burst + L*T + refunds` |
| Number range | Lua numbers are doubles, exact to 2^53 (about 9.0e15) | 1e9 TPM is 6e13 units. Elapsed time is clamped to time-to-full **before** multiplying, or a long idle period would overflow |
| Writing numbers | `string.format('%.0f', x)` | Lua's default `tostring` keeps 14 significant digits and would corrupt large levels |
| Clock | Redis `TIME`, in milliseconds | Replica clocks never matter |
| Clock moves back | No refill, reset `ts` to now | Keeping a future `ts` would freeze refill until the clock caught up |
| TTL | Time until full, plus 1 s | An expired key and a full bucket are the same thing |
| Limit changes | Limit and burst are arguments, not stored | Takes effect on the next call; a lower burst clamps the level |
| Bounds | `1 <= L <= 1e9`, `1 <= burst <= 5*L` | Validated at config load. Zero would divide by zero; use a disabled flag instead |

Keys, all on one cluster slot through the hash tag:
`rl:{<team_id>}:rpm`, `rl:{<team_id>}:tpm`, `rl:{<team_id>}:resv:<request_id>`.
Provider-wide quotas live on other slots and **cannot** join this transaction. They are a routing input (ADR-002), not part of admission.

### 2.2 Admit script (annotated sketch)

```lua
#!lua
-- Shebang: refuses to start when out of memory, and refuses cross-slot keys.
-- KEYS[1] = reservation; KEYS[2..n] = buckets (RPM, TPM, optional per-key pair)
-- ARGV[1] = reservation TTL ms; ARGV[2] = TPM tokens reserved
-- then per bucket: limit per minute, burst tokens, cost tokens
local U = 60000
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local function s(x) return string.format('%.0f', x) end

-- Replay: the client timed out but the first call did run. Never debit twice.
if redis.call('EXISTS', KEYS[1]) == 1 then return {1, 0, 0} end

-- PHASE 1: read and decide. No writes, so any error here changes nothing.
local lv, wait, worst = {}, 0, 0
for i = 2, #KEYS do
  local a = 3 + (i - 2) * 3
  local L, cap = tonumber(ARGV[a]), tonumber(ARGV[a+1]) * U
  local cost = tonumber(ARGV[a+2]) * U
  if cost > cap then return {-1, 0, i - 1} end       -- can never fit: not retryable
  local h = redis.call('HMGET', KEYS[i], 'level', 'ts')
  local level = cap
  if h[1] then
    level = tonumber(h[1])
    local el = math.max(0, now - tonumber(h[2]))     -- clock moved back: no refill
    el = math.min(el, math.max(0, math.ceil((cap - level) / L)))  -- clamp, then multiply
    level = math.min(cap, level + el * L)
  end
  lv[i] = level - cost
  if lv[i] < 0 then
    local w = math.ceil(-lv[i] / L)                  -- exact ms until the cost fits
    if w > wait then wait, worst = w, i - 1 end      -- slowest bucket decides
  end
end
if wait > 0 then return {0, wait, worst} end         -- denied: NO bucket is debited

-- PHASE 2: every bucket passed, so debit all of them.
for i = 2, #KEYS do
  local a = 3 + (i - 2) * 3
  local L, cap = tonumber(ARGV[a]), tonumber(ARGV[a+1]) * U
  redis.call('HSET', KEYS[i], 'level', s(lv[i]), 'ts', s(now))
  redis.call('PEXPIRE', KEYS[i], s(math.ceil((cap - lv[i]) / L) + 1000))
end
redis.call('HSET', KEYS[1], 'tpm', ARGV[2], 't0', s(now))
redis.call('PEXPIRE', KEYS[1], ARGV[1])
return {1, 0, 0}
```

**Atomic is not transactional.** Redis runs a script without interleaving but does not roll back earlier writes if a later command errors. All type errors surface in phase 1, and the shebang rejects the out-of-memory case before the script starts ([Redis flags](https://redis.io/docs/latest/develop/programmability/lua-api/)). `TIME` followed by a write is safe because current versions replicate effects, not the script ([Redis scripting](https://redis.io/docs/latest/develop/programmability/eval-intro/)).

### 2.3 Settle script (annotated sketch)

```lua
#!lua
-- KEYS[1] = reservation, KEYS[2] = TPM bucket; ARGV = actual tokens, limit, burst
-- U, now, s, L and cap as above
local r = redis.call('HMGET', KEYS[1], 'tpm', 't0')
if not r[1] then return {0} end                      -- already settled, expired or lost: no-op
-- level = refilled level, read exactly as in the admit script; missing key = cap
local delta = (tonumber(r[1]) - tonumber(ARGV[1])) * U
if delta > 0 and now - tonumber(r[2]) > cap / L then delta = 0 end  -- late refund: drop
level = math.max(-cap, math.min(cap, level + delta)) -- may go negative: a debt
-- HSET level and ts, then PEXPIRE, as above
redis.call('DEL', KEYS[1])                           -- exactly once
return {1}
```

| Case | Behaviour | Reason |
|---|---|---|
| Actual below reserved, in time | Credit, clamped to capacity | |
| **Late refund** (older than time-to-full, 60 s by default) | Dropped | The minute it was charged to is over and refill already covered it. Crediting it would be fresh allowance. **Cost:** streams over 60 s are effectively limited on their reservation |
| Refund in time, but the bucket was full in between | Credited in full; can over-credit by at most that surplus | The exact correction needs a history log. The instant burst never exceeds capacity |
| Actual above reserved | Level goes negative; new calls wait | Debt is floored at one capacity so one bad estimate cannot lock a team out for long |
| Settle twice (disconnect races completion) | Second is a no-op | `DEL` in the same script |
| Gateway crash | Reservation expires, bucket refills | No sweeper needed. **Budgets do need one**, see 3.3 |

### 2.4 Caller-visible result

| Script result | HTTP | Notes |
|---|---|---|
| `1` | continue | |
| `0, wait` | 429, `Retry-After: ceil(wait/1000)` | Earliest possible success if nobody else spends. Clients must add jitter |
| `-1` | **400** `request_exceeds_rate_capacity` | Not 429: SDKs retry 429, and this request can never pass |
| budget denied | 429 `budget_exceeded`, no `Retry-After` | Distinct code so callers stop. A2 owns the final error schema |

Client rules: call `EVALSHA`, and on `NOSCRIPT` fall back to `EVAL` (the script cache is volatile). Retrying is safe because of the reservation key. Use `maxmemory-policy noeviction`: an evicted bucket silently becomes a full one, while an out-of-memory error is loud and triggers the fallback. Never share this instance with a cache that needs eviction.

## 3. Unknown output tokens

### 3.1 Estimate and reserve

| Part | Rule | Weakness |
|---|---|---|
| Input text | `ceil(utf8_bytes / 3)` over messages, tools and response schema | About a third high for English `[VERIFY]`, low for base64-like text. Avoids tokenising on the event loop, and no single tokenizer fits every provider |
| Images | Fixed token figure per model from config; base64 bytes excluded | Needs upkeep `[VERIFY]` |
| Output | `max_completion_tokens` or `max_tokens`, times `n` | If absent, **the gateway injects the model's configured default**, because without a ceiling no hard budget exists. This can truncate answers, so document it |
| Reasoning tokens | Assumed to sit inside the output cap | Confirm per provider `[VERIFY]` |

Large providers face the same problem: Azure estimates from the prompt plus `max_tokens` at admission ([Microsoft](https://learn.microsoft.com/azure/foundry/openai/how-to/quota)), and OpenAI warns that an output limit set too high can itself cause rate-limit errors ([OpenAI](https://developers.openai.com/api/docs/guides/rate-limits)). llm-gateway-smart-fallbacks also refunds the difference. TPM could later reserve a fraction of the cap, since debt absorbs misses. Budgets must always reserve the full cap.

### 3.2 Reconcile

llm-gateway-smart-fallbacks always requests usage in streams (`stream_options.include_usage`) and strips that chunk if the caller did not ask for it.

| Ending | Tokens for TPM | Charge for budget | `usage_source` |
|---|---|---|---|
| Normal, usage present | Reported | Reported | `provider` |
| Usage negative, absent or above the context window | Input estimate + bytes seen / 3 | Same, plus an alert | `estimated` |
| Refused before generation (connect error, 4xx, 429, 503) | 0 | 0 for that attempt | `none` |
| Client disconnects mid-stream | Input estimate + bytes seen / 3 | Same. Cancel upstream at once | `estimated` |
| Provider stream dies mid-stream | Same | Same | `estimated` |
| **Timeout after sending, nothing received** | Full reservation | Full reservation: the provider may have generated and billed everything | `unknown` |

- Whether a provider bills tokens generated after a cancel is provider-specific `[VERIFY]`. Compare `estimated` and `unknown` rows with provider usage reports.
- **Cancellation race:** a client disconnect cancels the request task. Settlement must run in a separate, shielded task that owns the reservation, or disconnects leak reservations.
- **Failover:** the budget reservation must cover the attempt *about to be sent* plus any earlier attempt charged as `unknown`. If the fallback model costs more, top up first; if the top-up is denied, do not send.

### 3.3 Budgets (requirements on A2's schema)

1. Reserve with one conditional statement: add to `reserved` only where `spent + reserved + amount <= limit`. No read-then-write.
2. In the same statement, require the API key to be active. This makes revocation immediate for paid calls (section 5).
3. Settle with a state change guarded by `status = 'reserved'`; the ledger row goes in the same transaction. Zero rows updated means already settled.
4. A sweeper settles reservations older than the maximum request time plus grace **at the full reserved amount**, flagged `unknown`. Releasing them would let a crash loop spend for free.
5. The request keeps the budget period it reserved in, even if it finishes after midnight.
6. Integer micro-USD, rounded up per request.

**Residual overspend.** Output is capped, so only input can be underestimated. For `B` text bytes and context window `W`, true input is at most `min(B, W)` tokens `[VERIFY: byte-level tokenizers, ignoring template tokens]` and `B/3` was reserved, so:

`overspend <= concurrency_cap * replicas * (2/3) * W * input_price`

Example with an illustrative price: 8 slots, 1 replica, W = 200,000, $3 per million tokens gives 8 x 133,333 x $0.000003 = **$3.20**, once per budget period, and only with adversarial text. The next reservation is then refused.

## 4. When Redis or Postgres drops

| Dependency down | Rate limits | Budgets | Caller sees |
|---|---|---|---|
| Redis | Bounded local fallback | **Unaffected** | Normal, lower limits; `limiter="local"` in metrics |
| Postgres | Work, but moot | **Fail closed** | 503 `budget_store_unavailable` |
| Postgres at settle time | n/a | Reservation stays held; bounded in-memory retry, then the sweeper charges in full | Nothing; the answer was already delivered |
| Both | Local | Fail closed | 503 |

| Option for Redis loss | Verdict |
|---|---|
| Fail open, unlimited | Rejected: a Redis restart removes all noisy-neighbour protection, and one team can burn the shared provider quota |
| Fail closed | Rejected: a cache restart becomes a full outage while budgets are still enforced |
| **Local fallback** | Chosen. Per-team buckets in process at `f / N` of the limit; `f = 0.5`, `N` = configured replica count |

**Fallback rules.** Redis timeout 50 ms `[VERIFY]`. Three straight failures open a breaker for 2 s, then one probe. Local buckets **keep their state across outages**, so a flapping Redis does not hand out a fresh burst each time. Each reservation remembers which limiter took it, and settles there. A request larger than the local burst gets 503 `limiter_degraded`, not a false 429.

**Worst case**, for limit `L`, capacity `cap`, window `T` minutes, `k` = times Redis lost its data (each restores full buckets):

| Situation | Admitted tokens, at most (plus refunds) |
|---|---|
| Healthy | `cap + L*T` |
| Redis down for the whole window | `f * (cap + L*T)`: *below* the limit |
| Any mix of outages and flapping | `(1 + f) * (cap + L*T) + k * cap` |
| More replicas than configured | The `f` term scales by `N_actual / N` |

Example: L = cap = 60,000, T = 10, f = 0.5, k = 1. Healthy bound 660,000; worst case 1,050,000, so 390,000 extra. At an illustrative $15 per million that is $5.85, **and it still comes out of the team's budget**. The overshoot is a fairness and provider-429 risk, not unbudgeted spend.

## 5. API keys

`gw_<env>_<key_id>_<secret>`

| Part | Definition |
|---|---|
| `env` | `live` or `test` |
| `key_id` | 12 lowercase base32 characters. Public, indexed, safe to log |
| `secret` | 43 base62 characters (32 random bytes) + 6-character checksum |

**Contract trap:** base64url contains `_`, which breaks splitting on `_`. Secrets must be base62. The checksum rejects typos without a query and makes secret scanning precise: `rg_(live|test)_[a-z2-7]{12}_[0-9A-Za-z]{49}`. It is not a security control; attackers can compute it.

| Storage option | Offline attack on a stolen table | Hot-path cost | Verdict |
|---|---|---|---|
| Argon2id, OWASP minimum (19 MiB, 2 passes) | Infeasible | Tens of ms `[VERIFY]` and 19 MiB per check; 50 parallel checks take 950 MiB of a 7.3 GB machine | Rejected |
| Argon2id plus a cache | Infeasible | Caching helps valid keys only. **Bad keys always miss**, so attackers choose the cost | Rejected |
| Plain SHA-256 | Infeasible at 256 bits | Microseconds `[VERIFY]` | Acceptable |
| **HMAC-SHA-256 with pepper** | Infeasible, and guesses cannot even be tested | Microseconds `[VERIFY]` | **Chosen** |

Slow hashes exist to make *guessable* secrets expensive to guess. A 256-bit random secret cannot be guessed at any hash speed. NIST draws the same line for look-up secrets: salted password hashing is required only below 112 bits ([SP 800-63B-4](https://pages.nist.gov/800-63-4/sp800-63b.html)). The pepper's real value is different: someone who can *write* to the table still cannot mint a valid key. If humans ever log in with passwords, those use Argon2id.

- MAC input is `"gw-key-v1" || env || key_id || secret` with separators, compared in constant time. An unknown `key_id` runs a dummy compare and returns the same 401.
- The pepper is in `.env`, never in the database or its backups. Store `pepper_version`; re-hash on next successful use. **Losing the pepper invalidates every key**, so back it up separately.
- SQL is parameterised without exception. LiteLLM's 2026 pre-authentication SQL injection was in its API key check ([LiteLLM](https://docs.litellm.ai/blog/cve-2026-42208-litellm-proxy-sql-injection)).
- Failed-auth throttle per client IP, in process, plus a small bounded negative cache. Random `key_id` values would otherwise turn into database queries.

**Rotation.** The new key records `rotated_from`; the old one gets `expires_at = now + overlap` (default 24 h, maximum 7 days). Buckets belong to the team, so overlap does not double the limit. Any future per-key limit must be keyed on the rotation family. `last_used_at` (written at most once a minute) shows when the old key is unused.

**Revocation.**

| Path | Worst-case delay |
|---|---|
| New paid call | None after commit: the budget reservation rechecks the key |
| Auth-only routes such as model listing | 10 s, the positive cache TTL |
| Running stream, reason `compromised` | About 20 s: the stream loop rechecks every 10 s against that cache, then ends with an error event |
| Running stream, reason `rotated` | Drains, up to the maximum stream time |

No pub/sub invalidation: Redis pub/sub is at-most-once, so the TTL would still be the only guarantee. The auth cache holds hashes, never raw keys, and is not extended when Postgres is down.

## 6. Tenant isolation

| Channel | Leak | Control |
|---|---|---|
| Identity | Team taken from a header or body | Team comes **only** from the key. `X-Gateway-Budget-Tag` is a label, matched to `^[a-z0-9:_-]{1,64}$`, and never a Prometheus label |
| Gateway response cache | A fast answer proves another team asked the same thing | None in MVP. If added: exact match only, team id in the key. **Cross-team semantic cache rejected permanently** |
| `Idempotency-Key` | Guessing a key replays another team's answer | Unique per `(team_id, key)` plus a body fingerprint; mismatch is 422 |
| **Provider prompt cache** | See below | See below |
| Circuit breakers | One team's bad requests open a breaker for all | Count only provider faults (5xx, connect errors, provider timeouts). Never 400s, content refusals or a caller's own short deadline |
| Shared provider quota | One team causes provider 429s for all | Team limits should sum to less than the provider quota; alert if they do not |
| Metrics and traces | Team names and volumes | `/metrics` is never reachable by tenants |

**Provider prompt cache.** Researchers detected prompt caching by timing at 8 of 17 API providers, and sharing across users at 7 ([Gu et al., ICML 2025](https://proceedings.mlr.press/v267/gu25b.html)). A gateway can make this worse: a provider that isolates caches per account sees *all* llm-gateway-smart-fallbacks teams as **one account**. [CacheProbe](https://arxiv.org/abs/2605.30613) studies this gateway case. One team could test whether another recently sent a given prefix, by timing or by the `cached_tokens` field.

| Mitigation | Effect | Decision |
|---|---|---|
| Separate provider credential (account or workspace) per sensitive team | Real isolation, if the provider isolates at that level `[VERIFY]` | Supported: credentials are chosen per team and route |
| Team-specific salt at the start of the prompt | Separates prefixes; changes the prompt, loses shared savings | Opt-in, off by default |
| Hide `cached_tokens` | Removes the easy signal, not timing; breaks cost reporting | Rejected |
| Accept and document | Teams of one company usually trust each other | **MVP default** |

A shared local Ollama may have the same property `[VERIFY]`.

## 7. SSRF and outbound calls

The closest precedent: an authenticated LiteLLM user could redirect a provider call and receive the operator's provider key, because the request-body check was a **denylist** that missed nested fields ([GHSA-3cv6-jpf6-8222](https://osv.dev/vulnerability/GHSA-3cv6-jpf6-8222), CVE-2026-84377).

| Vector | Control |
|---|---|
| Caller supplies `base_url`, `api_base`, `fallbacks` or credentials | Strict typed schema at every level. Unknown fields get 400, never pass-through |
| Admin API changes a base URL | Not possible. Provider URLs live in `config.yaml` and need a deploy |
| Credential sent to the wrong host | Each credential is bound to one origin; the client refuses any other |
| Redirects | Never followed; a 3xx is a provider error. httpx defaults to this; set it explicitly |
| Proxy variables | `trust_env=False`. httpx defaults to `True`, so a stray `HTTPS_PROXY` would reroute every call |
| Path tricks | Fixed path per adapter. No generic pass-through route |
| **DNS rebinding, HTTPS provider** | Certificate verification already defeats it: an internal service cannot present a trusted certificate for the provider's name. No setting can disable TLS verification |
| **DNS rebinding, URLs from callers** | No such feature. If one is added: resolve once, reject if *any* address is non-public, connect to that address, keep the original `Host` and `sni_hostname` ([httpcore](https://github.com/encode/httpcore/blob/master/docs/extensions.md)), recheck every hop, and use a separate network-restricted process |
| `image_url`: remote | Rejected with 400 by default. A per-provider `remote_images` flag forwards HTTPS URLs for the *provider* to fetch; never enable it for self-hosted providers. llm-gateway-smart-fallbacks never fetches |
| `image_url`: `data:` | PNG, JPEG, WebP, GIF only; size-capped; passed through undecoded |

**Challenge to the brief:** connection pinning is standard SSRF advice, but with operator-set HTTPS hosts it adds failover bugs and little protection. It is specified above, not built.

**Ollama exception.** Set `allow_private: true` per provider, matching one exact scheme, host and port. Plain `http` is allowed only there. Never relax the rule globally. Ollama's own API includes model management and has no authentication by default `[VERIFY]`, so only the fixed chat path is reachable through llm-gateway-smart-fallbacks. Its OpenAI-compatible route refuses remote image URLs ([source](https://github.com/ollama/ollama/blob/main/openai/openai.go)). Inside a container, `localhost` is the container: use `host.docker.internal`, and check that this does not expose Ollama to the LAN `[VERIFY]`.

llm-gateway-smart-fallbacks passes tool-call text through and never executes tools, so it has no path to machine control.

## 8. Headers

Outbound requests are **built from nothing**; caller headers are never copied and then filtered.

| Direction | Allowed |
|---|---|
| Caller in, read | `Authorization`, `Content-Type`, `Content-Length`, `Accept`, `Idempotency-Key`, `X-Gateway-Budget-Tag`, `traceparent`, `tracestate` |
| To provider | Provider credential, `Content-Type`, `Accept`, `Accept-Encoding: identity`, fixed `User-Agent`, and version headers from config |
| To caller | `Content-Type`, `Retry-After`, `X-Gateway-*`. Provider headers are dropped: they can reveal account ids and shared quota |

- `traceparent` is accepted for continuity, but the sampling decision is local, or a caller could force 100% sampling. It is **not sent to external providers**.
- CR, LF, NUL and non-ASCII are rejected in every value used. Duplicate `Authorization` or `Content-Length` gets 400.
- `X-Forwarded-For` is trusted only from the edge proxy's address (`--forwarded-allow-ips`, never `*`).

## 9. Size, decompression and slow clients

| Attack | Limit (starting values, `[VERIFY]` under load) |
|---|---|
| Large body | 1 MiB of text, 8 MiB including images. Count bytes as they arrive; `Content-Length` is only an early reject |
| Many medium bodies | 128 MiB of request bodies in flight for the process, then 503 |
| Compressed body | **415 for any `Content-Encoding` but identity.** No decompression means no bomb |
| Compressed or huge provider reply | Ask for identity, reject anything else; 16 MiB per reply, 1 MiB per SSE event |
| JSON shape | At most 2,048 messages, 128 tools, nesting depth 32 |
| Slow headers | Edge proxy only. Uvicorn offers keep-alive, not header or body read, timeouts ([settings](https://github.com/Kludex/uvicorn/blob/main/docs/settings.md)) |
| Slow body | Edge proxy, plus a 10 s total deadline in the app. A total deadline, not an idle one that dripping bytes can reset |
| **Slow reader of a stream** | Bounded buffer; 30 s per write, 600 s per stream; then cancel upstream and settle. Without this, a slow reader holds a slot and paid tokens |
| Connection flood | `--limit-concurrency`, per-team slots (default 8 per replica) |

## 10. Logging and redaction

Logs are built from an **allowlist of fields**. Pattern redaction is a second net: it cannot recognise every secret or name.

| Logged | Never logged |
|---|---|
| Request id, team id, `key_id`, route, provider, model, status, error code | Raw keys, pepper, provider credentials, `Authorization`, any `.env` value |
| Token counts, micro-USD, timings, fallback count, `usage_source` | Prompts, completions, tool arguments, image data |
| Limiter and breaker state | Provider error bodies, full request or response headers, DSNs |

| Leak path | Control |
|---|---|
| Validation errors echo the input | Drop input values from errors, in logs and replies |
| Provider error text echoes prompts or key fragments | Log type and code; send the caller a fixed message |
| Tracebacks with local variables | Turn locals off in every formatter |
| OTel message-content capture | Off, and a test asserts it |
| Prompt hashes | A plain SHA-256 of a short prompt can be guessed. **Use HMAC with a separate log key** |
| Second net | Processor masks `gw_*`, `gwa_*`, `sk-*`, `Bearer *`, JWTs and emails; a counter alerts on each hit, since a hit means an allowlist bug |
| Canary test | CI sends a marker in prompt, key and provider error, then searches all logs, spans and metrics for it |

Client IPs are kept 14 days for abuse handling. Presidio on every request is rejected: it is probabilistic, adds CPU work, and is unnecessary when content is not logged.

## 11. Admin API

| Control | Detail |
|---|---|
| Separate credentials | `gwa_` keys, separate table, scopes `admin:read` and `admin:write`. A team key is always 403 on `/admin` |
| Reachability | `/admin/v1` on port 8100 to match the baseline, denied at the edge proxy, bound to loopback in development. A separate listener would be stronger (see the ADR) |
| Bootstrap | First admin key from a CLI on the host. No default credential, no "first caller wins" |
| Browser risk | Bearer only, no cookies, no CORS, so no CSRF surface |
| Audit | Every change writes actor, before, after and reason in the same transaction. The app role has no `UPDATE` or `DELETE` on audit or ledger |
| Risky changes | Budget increases need a reason and notify. Four-eyes is excessive for one operator |
| Secrets | A key is shown once at creation. Provider credentials are never readable or writable here |
| Least privilege | App database role is not the owner and cannot run DDL. Redis user limited to `rl:*` and the commands the scripts use |

## 12. Threat model

| # | Threat | Actor | Main control | Residual risk |
|---|---|---|---|---|
| T1 | Stolen team key | Outsider | Budget, limits, revocation, scanning | Spend up to the remaining budget |
| T2 | Stolen database dump | Outsider | HMAC, pepper held elsewhere | Usage metadata exposed |
| T3 | Database write access | Insider | Pepper stops forged keys; append-only grants | A database owner can still raise budgets |
| T4 | Provider key theft through redirected calls | Tenant | Strict schema, config-only URLs, origin-bound credentials | Host compromise |
| T5 | SSRF to internal services | Tenant | No caller-supplied URLs, no fetcher | Low |
| T6 | Concurrent budget overrun | Tenant | Atomic reserve in Postgres | Section 3.3 bound |
| T7 | Disconnecting to dodge charges | Tenant | Shielded settle, estimate from bytes seen | Estimation error |
| T8 | Learning another team's prompts by cache timing | Tenant | Separate provider credentials | **Accepted by default** |
| T9 | Noisy neighbour | Tenant | Buckets, slots, breaker counts provider faults only | Shared provider quota |
| T10 | Memory or CPU exhaustion | Anyone | Edge timeouts, byte caps, fast hash | Volumetric DDoS out of scope |
| T11 | Admin takeover | Outsider | Separate keys, edge deny, audit | Stolen `gwa_` key |
| T12 | Prompt text in logs | Insider | Field allowlist, canary test | Provider-side retention |
| T13 | Malicious dependency | Supply chain | Lockfile with hashes, secret scan in the first commit | Zero-day |
| T14 | Self-hosted provider misreports usage | Operator error | Usage range checks | Under-reporting within range |

Out of scope: prompt injection, which belongs to the calling applications.

## 13. Failure modes

| # | Trigger | Blast radius | Detection | Mitigation | Fallback |
|---|---|---|---|---|---|
| F1 | Redis unreachable | Rate accuracy, all teams | Limiter source metric, breaker state | 50 ms timeout, breaker | Local limiter |
| F2 | Redis restarts empty | One extra burst per team | `run_id` change | None needed | `NOSCRIPT` reload |
| F3 | Redis out of memory | New admissions | Script error rate | `noeviction`, TTLs, alert at 80% | Local limiter |
| F4 | Admit times out but ran | One request | Timeout counter | Reservation key makes retries safe | Local decision; Redis over-counts, then refills |
| F5 | Redis clock jumps | Up to one burst | Clock drift alert | Elapsed clamp, `ts` reset | Self-heals |
| F6 | Postgres down | **All paid calls** | Health check, 503 rate | Pool timeout, fast failure | 503; no unmetered mode |
| F7 | Postgres fails at settle | Budget held too high | Age of oldest reservation | Bounded retry | Sweeper charges in full |
| F8 | Hot budget row | One team's latency | Lock wait time | Short transaction; never held during the provider call | 503 on lock timeout |
| F9 | Gateway crash mid-stream | Its running requests | Orphaned reservations | Sweeper, TTL | Charged in full, `unknown` |
| F10 | Client disconnects | One request | Cancel counter | Shielded settle | Estimated usage |
| F11 | Provider dies before the first byte | One attempt | Breaker | Fail over (ADR-002), top up first | Error to caller |
| F12 | Provider dies after the first byte | One request | Stream error counter | Error event, no splicing | Caller retries |
| F13 | Usage missing | Cost accuracy | `usage_source` ratio | Estimate | Manual reconciliation |
| F14 | Price table stale | Every budget on that model | Weekly invoice comparison | Versioned prices; unknown model refused | Correcting ledger entry |
| F15 | Pepper missing or wrong | **Every key** | Startup self-check key | Refuse to start | Restore from backup |
| F16 | Provider key revoked | One provider | 401 from provider | Open the breaker, page | Fail over |
| F17 | Slow stream readers | Slots, memory | Write stall timer | Per-write deadline | Cancel and settle |
| F18 | Replica count misconfigured | Fallback bound | Live count against `N` | Alert | Provider quota |
| F19 | Gateway clock wrong | Key expiry, budget period | Drift from the database clock | Use database time for both | None |

## 14. Delta vs. Existing Projects

| Project | Overlap | New here |
|---|---|---|
| CreatorOS (`llm.py`) | Counts tokens per model | It has no keys, tenants, budgets or limits, so sections 2 to 6 are new. It runs in-process and is not a network service |
| SpindleSage | **Real overlap:** audit written in the same transaction, guarded state changes, four-eyes | Reservation accounting under concurrency, Redis atomicity, multi-tenancy. Its hash-chained audit is not copied: append-only grants are enough here |
| Solomon-Council | None. It waits 3 s between calls to avoid provider limits | A limiter that enforces limits on others |
| PDF-Analyser | None, per the owner's description | n/a |

Honest limit: token buckets and hashed API keys are well-known patterns. The defensible parts are exactly-once settlement across dying streams, the stated overspend bounds, and the prompt-cache analysis.

## 15. Open items

| # | `[VERIFY]` | Changes what | How to check |
|---|---|---|---|
| 1 | Scripts run unchanged on the chosen server (Redis or Valkey) and in fakeredis | CI approach | Property tests on a real container: 100 concurrent admits, a type error in each key, forced out-of-memory |
| 2 | Billing after a cancel, and usage in aborted streams | The `estimated` rule | 20 cancelled streams per provider, compared with its usage page |
| 3 | Bytes / 3 against real token counts for English, code, Hindi, base64; reasoning tokens inside the cap | Estimator, overspend bound | Offline comparison on a small corpus; one reasoning call per provider |
| 4 | Provider cache isolation level (account, workspace, key) | Whether per-team credentials help | Provider docs, then a timing test with own accounts |
| 5 | Conditional budget update latency under contention | Whether Postgres can stay on the hot path | Load test, 50 clients on one team row (A4) |
| 6 | Ollama: no default auth, and reachable from Docker Desktop without LAN exposure | Compose networking | Test after installing Docker, from a second device |
| 7 | Uvicorn still has no read timeouts at the pinned version | Edge proxy requirement | Slow-header test against the lockfile version |
| 8 | Redis timeout and breaker thresholds | F1 behaviour | Fault injection with added latency |

## 16. Sources

- Redis: [scripting with Lua](https://redis.io/docs/latest/develop/programmability/eval-intro/), [Lua API and flags](https://redis.io/docs/latest/develop/programmability/lua-api/)
- NIST: [SP 800-63B-4](https://pages.nist.gov/800-63-4/sp800-63b.html), look-up secret verifiers
- OWASP: [Password Storage](https://cheatsheetseries.owasp.org/cheatsheets/Password_Storage_Cheat_Sheet.html) (Argon2id minimums), [SSRF Prevention](https://cheatsheetseries.owasp.org/cheatsheets/Server_Side_Request_Forgery_Prevention_Cheat_Sheet.html) (allowlists, no redirects, bind to the validated address)
- LiteLLM: [GHSA-3cv6-jpf6-8222](https://osv.dev/vulnerability/GHSA-3cv6-jpf6-8222), [CVE-2026-42208](https://docs.litellm.ai/blog/cve-2026-42208-litellm-proxy-sql-injection) (search summary only)
- Prompt caching: [Gu et al.](https://proceedings.mlr.press/v267/gu25b.html) (search summary only), [CacheProbe](https://arxiv.org/abs/2605.30613) (abstract only)
- Token estimation: [Azure quota](https://learn.microsoft.com/azure/foundry/openai/how-to/quota) (search summary only), [OpenAI rate limits](https://developers.openai.com/api/docs/guides/rate-limits)
- Code and settings: [uvicorn](https://github.com/Kludex/uvicorn/blob/main/docs/settings.md), [httpx client defaults](https://github.com/encode/httpx/blob/master/httpx/_client.py), [httpcore extensions](https://github.com/encode/httpcore/blob/master/docs/extensions.md), [Ollama OpenAI route](https://github.com/ollama/ollama/blob/main/openai/openai.go)
