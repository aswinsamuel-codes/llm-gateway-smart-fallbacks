from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import get_args, get_origin

import pytest
import yaml
from pydantic import BaseModel, ValidationError

from llm_gateway.api import wire
from llm_gateway.api.errors import GatewayError
from llm_gateway.config import ModelSettings, Settings, env, load_settings
from llm_gateway.streaming.sse import is_visible, iter_sse_data

ROOT = Path(__file__).resolve().parents[2]
MODEL = ModelSettings(alias="demo-chat", default_max_output=99,
                      targets=[{"provider": "p", "model": "up-model"}])
BASE = {"model": "demo-chat", "messages": [{"role": "user", "content": "hi"}]}


# ---- config ----------------------------------------------------------------------------

def test_shipped_config_yaml_loads():
    s = load_settings(ROOT / "config.yaml")
    assert s.server.port == 8100 and s.limits.backend == "memory"


def test_config_rejects_typos_and_dangling_references():
    good = {"providers": [{"name": "p", "base_url": "http://x"}],
            "models": [{"alias": "m", "targets": [{"provider": "p", "model": "x"}]}]}
    Settings.model_validate(good)
    with pytest.raises(ValidationError):
        Settings.model_validate({**good, "servr": {}})
    with pytest.raises(ValidationError):
        Settings.model_validate({**good, "models": [
            {"alias": "m", "targets": [{"provider": "missing", "model": "x"}]}]})
    with pytest.raises(ValidationError):
        Settings.model_validate({**good, "env": "prod"})  # dev only for now


def _setting_paths(model: type[BaseModel], prefix: str = "") -> list[str]:
    """Every leaf setting, derived from the models, so a new setting cannot be missed."""
    paths: list[str] = []
    for name, info in model.model_fields.items():
        ann = info.annotation
        if isinstance(ann, type) and issubclass(ann, BaseModel):
            paths += _setting_paths(ann, f"{prefix}{name}.")
        elif get_origin(ann) is list and issubclass(get_args(ann)[0], BaseModel):
            paths += _setting_paths(get_args(ann)[0], f"{prefix}{name}[].")
        else:
            paths.append(prefix + name)
    return paths


def test_every_setting_is_documented():
    doc = (ROOT / "docs" / "CONFIGURATION.md").read_text(encoding="utf-8")
    paths = _setting_paths(Settings)
    assert "database.app_password_env" in paths and "auth.pepper_env" in paths
    missing = [p for p in paths if f"`{p}`" not in doc]
    assert not missing


def test_every_setting_has_a_default_in_config_yaml():
    shipped = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    for section in ("server", "timeouts", "limits", "upstream", "database", "auth"):
        model = Settings.model_fields[section].annotation
        assert set(shipped[section]) == set(model.model_fields), section


def test_env_prefers_process_environment_then_dotenv(tmp_path, monkeypatch):
    f = tmp_path / ".env"
    f.write_text("GW_TEST_A=from-file\nGW_TEST_B=from-file\n", encoding="utf-8")
    monkeypatch.setenv("GW_TEST_A", "from-env")
    monkeypatch.delenv("GW_TEST_B", raising=False)
    assert env("GW_TEST_A", env_file=f) == "from-env"
    assert env("GW_TEST_B", env_file=f) == "from-file"
    assert env("GW_TEST_C", "default", env_file=f) == "default"


# ---- request rules ---------------------------------------------------------------------

def test_prepare_sets_cap_model_and_strips_gateway_fields():
    p = wire.prepare({**BASE, "user": "u1", "metadata": {"a": 1}, "temperature": 0}, MODEL,
                     "up-model")
    assert p.upstream_body["model"] == "up-model"
    assert p.upstream_body["max_tokens"] == 99
    assert "user" not in p.upstream_body and "metadata" not in p.upstream_body
    assert p.upstream_body["temperature"] == 0


def test_prepare_always_requests_usage_upstream_when_streaming():
    p = wire.prepare({**BASE, "stream": True}, MODEL, "up-model")
    assert p.upstream_body["stream_options"] == {"include_usage": True}
    assert not p.client_wants_usage
    p = wire.prepare({**BASE, "stream": True, "stream_options": {"include_usage": True}},
                     MODEL, "up-model")
    assert p.client_wants_usage


def test_prepare_keeps_callers_cap():
    p = wire.prepare({**BASE, "max_completion_tokens": 7}, MODEL, "up-model")
    assert p.upstream_body["max_completion_tokens"] == 7 and "max_tokens" not in p.upstream_body


@pytest.mark.parametrize("body", [
    {**BASE, "stream": "yes"},
    {**BASE, "max_tokens": 0},
    {**BASE, "max_tokens": True},
    {**BASE, "messages": [{"content": "no role"}]},
    {**BASE, "stream_options": {"include_usage": True}},  # without stream: true
])
def test_prepare_rejects(body):
    with pytest.raises(GatewayError) as e:
        wire.prepare(body, MODEL, "up-model")
    assert e.value.status == 400


# ---- SSE -------------------------------------------------------------------------------

def test_sse_parser_handles_comments_multiline_and_missing_final_blank():
    async def lines():
        for line in [": ping", "data: a", "", "event: x", "data: b1", "data: b2", "",
                     "data:c"]:
            yield line

    async def collect():
        return [d async for d in iter_sse_data(lines())]

    assert asyncio.run(collect()) == ["a", "b1\nb2", "c"]


@pytest.mark.parametrize(("chunk", "visible"), [
    ({"choices": [{"delta": {"role": "assistant", "content": ""}}]}, False),
    ({"choices": []}, False),
    ({"choices": [{"delta": {"content": "x"}}]}, True),
    ({"choices": [{"delta": {"tool_calls": [{"index": 0}]}}]}, True),
    ({"choices": [{"delta": {}, "finish_reason": "stop"}]}, True),
])
def test_visible_events(chunk, visible):
    assert is_visible(chunk) is visible


# ---- architecture rules ----------------------------------------------------------------

def _sources(sub: str = "") -> list[Path]:
    return list((ROOT / "src" / "llm_gateway" / sub).rglob("*.py"))


def test_gateway_never_imports_the_mock():
    for path in _sources():
        assert not re.search(r"^\s*(from|import)\s+mockllm", path.read_text(encoding="utf-8"),
                             re.M), path


def test_proxy_depends_only_on_the_rate_limiter_interface():
    app = (ROOT / "src" / "llm_gateway" / "app.py").read_text(encoding="utf-8")
    assert "from llm_gateway.limits import RateLimiter, build_limiter" in app
    assert "InMemoryTokenBucket" not in app and "limits.memory" not in app


def test_proxy_depends_only_on_the_store_interfaces():
    app = (ROOT / "src" / "llm_gateway" / "app.py").read_text(encoding="utf-8")
    assert "from llm_gateway.store import Store, StoreUnavailable, build_store" in app
    for word in ("asyncpg", "store.postgres", "PostgresStore"):
        assert word not in app, word


def test_secrets_are_read_only_through_config_env():
    for path in _sources():
        if path.name == "config.py":
            continue
        text = path.read_text(encoding="utf-8")
        assert "os.environ" not in text and "getenv" not in text and "dotenv" not in text, path
