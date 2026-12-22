# llm-gateway-smart-fallbacks benchmarks

> **Status: no benchmark has been run.** This file defines the tests, the run protocol and the result format. Every number here is an input or a **target**, not a result.

Reasoning, metric definitions, the mock server contract and the chaos matrix are in [research/04_eval_and_benchmark_plan.md](../research/04_eval_and_benchmark_plan.md).

## 1. Prerequisites

| Item | State on 2026-12-21 | Needed for |
|---|---|---|
| Python and `uv` | Installed | The probe, the mock and the in-process chaos suite |
| Docker | Not found on PATH | Headline runs, Redis and Postgres faults |
| k6 **v2.3.0** and xk6-sse v0.2.0 | Not installed, optional | Cross-check K1. v2.4.0 has an [open failure report](https://github.com/phymbert/xk6-sse/issues/90) with this extension |

Benchmarks talk only to the mock server on port 8190. They never call a paid provider.

## 2. Test matrix

**Stream shapes:** S = 16 chunks, M = 64 chunks, L = 512 chunks. "Zero delay" means that the mock emits as fast as it can; "paced" means 300 ms to the first token, then 20 ms per chunk.

| ID | Question | Model | Load | Shape | Samples per repeat |
|---|---|---|---|---|---|
| B0 | Can the probe and mock outrun the gateway? | Open, direct to mock | 2× the highest rate used below | M, zero delay | 10,000 |
| B1 | Added TTFT at low load | Open, paired | 10 rps | M, zero delay | 10,000 |
| B2 | Added TTFT against rate | Open, paired | 25, 50, 100, 200 rps | M, zero delay | 10,000 each |
| B3 | Relay cost per chunk | Open, paired | 10 rps | L, zero delay | 2,000 streams |
| B4 | Behaviour with realistic streams | Open | 50 rps | M, paced | 10,000 |
| B5 | Maximum concurrent streams | **Closed** | 50, 100, 200, 400 streams | L, paced | 5 min each |
| B6 | Cost of tracing | Open, on versus off | 50 rps | M, zero delay | 10,000 each |
| B7 | Failover penalty | Open | 25 rps, provider A always 503 | M, zero delay | 10,000 |
| B8 | Leaks over time | Open | 10 rps for 60 min | M, paced | All |
| K1 | Does k6 agree with the probe? | Open | 50 rps | M, paced | 10,000 |

- **Expected concurrency** is rate × duration. B4 at 50 rps with streams of about 1.6 s holds about 80 streams open.
- **Time cost:** 10,000 samples at 10 rps take about 17 minutes, so B1 with 5 repeats needs about 1.4 hours per path before warm-up. Run B1 overnight, not in CI.
- Chaos cases C1 to C14 and X1 to X4 are correctness tests under `tests/`, not benchmarks.

## 3. Run protocol

**Environment**

1. Use AC power and one fixed Windows power plan. Close Ollama, browsers and IDEs, and pause updates and indexing.
2. **Headline environment:** probe, gateway, mock, Redis and Postgres in Linux containers inside the one Docker VM, so they share a clock. Until Docker is installed, run everything natively on Windows and mark the result `native-windows`. Never compare the two environments.
3. Use the `lite` profile, with no Prometheus, Grafana, collector or trace UI, except in B6.
4. Give the gateway, the probe, the mock and the stores separate CPU sets. Record the sets used.

**Order**

5. Run B0 first. If it fails, stop.
6. Generate the seeded arrival schedule before the run and store its seed.
7. Discard a 30 s warm-up. Its length is fixed in advance.
8. Do 5 repeats. Interleave the variants (direct, gateway, gateway, direct) so that heat and drift affect both.
9. Pause 60 s between cells. Restart the gateway between repeats.
10. Stamp four times per request: intended send, actual send, first content chunk and end. The mock journal supplies receive and first-emit times. Join on the request id.

**Calculation**

- Client latency = event time − **intended** send time.
- Added TTFT per request = (first chunk − actual send) − (mock first emit − mock receive), minus the median transport time from the paired direct run.
- Take quantiles over per-request values. Never subtract two p99s and never average p99s across repeats.
- Report the median repeat, plus the minimum and maximum of the five.

**A run is invalid, and is kept and marked so, if any of these holds**

| Check | Limit (target) |
|---|---|
| Probe send lag (actual − intended), p99 | > 5 ms |
| Probe or mock CPU | > 70% of its CPU set |
| Requests unsent, or missing from the output | > 0 |
| Unexpected errors | > 0.1% |
| Free RAM at any time | < 700 MB |
| Working tree | Uncommitted changes |

If the send lag cannot meet its limit on native Windows because of coarse timers, publish only container results. A slow repeat that passes every check stays in the data.

## 4. Result files

```text
benchmarks/results/<yyyy-mm-dd>_<test-id>_<short-commit>/
  run.json        committed
  summary.json    committed
  samples.ndjson.gz   not committed; its SHA-256 is in run.json
```

`run.json`:

```json
{
  "schema_version": 1,
  "run_id": "<uuidv7>",
  "test_id": "B2",
  "status": "valid | invalid",
  "invalid_reasons": [],
  "started_at": "<utc timestamp>",
  "commit": "<sha>", "dirty": false, "lockfile_sha256": "<hash>",
  "environment": {"kind": "docker | native-windows", "os": "", "cpu": "", "ram_gb": 0,
                  "python": "", "power_plan": "", "cpu_sets": {"gateway": "", "probe": "", "mock": "", "stores": ""}},
  "workload": {"model": "open | closed", "rate_rps": 0, "concurrency": null, "shape": "M",
               "seed": 42, "warmup_s": 30, "repeats": 5, "order": ["direct", "gateway", "gateway", "direct"]},
  "gateway_config_sha256": "<hash>", "tracing": "on | off",
  "samples_sha256": "<hash>"
}
```

`summary.json`, one entry per quantity:

```json
{
  "run_id": "<uuidv7>",
  "metrics": [{
    "name": "added_ttft_ms", "variant": "gateway",
    "n_per_repeat": 10000,
    "p50": {"median": null, "min": null, "max": null},
    "p95": {"median": null, "min": null, "max": null},
    "p99": {"median": null, "min": null, "max": null}
  }],
  "health": {"send_lag_p99_ms": null, "unsent": 0, "errors": 0,
             "cpu_pct": {"gateway": null, "probe": null, "mock": null}, "gateway_rss_mb_max": null}
}
```

One `samples.ndjson` line per request, with no prompt text and no keys:

```json
{"repeat": 1, "variant": "gateway", "request_id": "", "intended_ns": 0, "sent_ns": 0, "mock_recv_ns": 0, "mock_first_ns": 0, "first_ns": 0, "end_ns": 0, "chunks": 64, "status": 200, "attempts": 1, "outcome": "ok"}
```

## 5. Publishing rules

1. Targets and measurements never share a table. Each published number links to its `summary.json`.
2. State the machine, environment, rate, stream shape, sample count and repeats beside every number.
3. Publish invalid and disappointing runs too.
4. Say "added latency on this laptop", never "production throughput".
5. Compare with another gateway only if it ran under this same protocol, and publish its version and configuration.

## 6. Results

None yet.

| Test | Date | Commit | Environment | Result file |
|---|---|---|---|---|
| | | | | |
