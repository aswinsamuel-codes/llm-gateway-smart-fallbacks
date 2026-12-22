"""End-to-end pipeline with a fake model: mock provider -> gateway -> OpenAI SDK.

Runs both ways required by the house rules:

    uv run python tests/test_pipeline.py
    uv run pytest
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import _db
import httpx
import openai
from _servers import ServerThread, gateway_settings

from llm_gateway.app import create_app
from mockllm.app import create_mock_app

MESSAGES = [{"role": "user", "content": "Pipeline check."}]
PRICE_IN, PRICE_OUT = 3_000_000, 15_000_000  # micro-USD per 1M tokens, as in gateway_settings


def run_pipeline() -> list[str]:
    mock = ServerThread(create_mock_app(seed="pipeline")).start()
    gateway = ServerThread(create_app(gateway_settings(mock.url))).start()
    team = _db.make_team("pipeline")
    checks: list[str] = []
    try:
        client = openai.OpenAI(base_url=gateway.url + "/v1", api_key=team.key, max_retries=0)
        direct = httpx.post(mock.url + "/v1/chat/completions",
                            json={"model": "mock-small", "messages": MESSAGES}).json()
        expected = direct["choices"][0]["message"]["content"]

        out = client.chat.completions.create(model="demo-chat", messages=MESSAGES)
        assert out.choices[0].message.content == expected, "JSON text differs from the mock"
        checks.append("JSON completion matches the mock exactly")

        streamed = "".join(
            c.choices[0].delta.content or ""
            for c in client.chat.completions.create(model="demo-chat", messages=MESSAGES,
                                                    stream=True)
            if c.choices)
        assert streamed == expected, "streamed text differs from the mock"
        checks.append("SSE stream matches the mock exactly")

        httpx.put(mock.url + "/__mock/scenario",
                  json={"scenario": "http_error", "params": {"status": 503}}).raise_for_status()
        failed = httpx.post(gateway.url + "/v1/chat/completions", headers=team.headers,
                            json={"model": "demo-chat", "messages": MESSAGES})
        assert failed.status_code == 502, failed.status_code
        checks.append("upstream 503 becomes a clean 502 envelope")

        usage = direct["usage"]
        expected_cost = -(-(usage["prompt_tokens"] * PRICE_IN
                            + usage["completion_tokens"] * PRICE_OUT) // 1_000_000)
        rows = _db.q("SELECT state, cost_micro, usage_source FROM gateway_requests "
                     "WHERE team_id = $1 ORDER BY id", team.team_id)
        got = [(r["state"], r["cost_micro"], r["usage_source"]) for r in rows]
        assert got == [("succeeded", expected_cost, "provider")] * 2 + [("failed", 0, "none")], got
        assert _db.run(_db.invariant_problems) == []
        checks.append("ledger: one settled row per call, cost = mock usage x price")
    finally:
        gateway.stop()
        mock.stop()
    return checks


def test_pipeline() -> None:
    assert len(run_pipeline()) == 4


if __name__ == "__main__":
    for line in run_pipeline():
        print("PASS", line)
    print("pipeline OK")
