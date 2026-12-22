"""Configuration.

Two sources, kept apart on purpose:

* ``config.yaml``: every non-secret setting, each with a default and a line in
  ``docs/CONFIGURATION.md``.
* ``.env`` (git-ignored): secrets only, read through :func:`env` and nowhere else.
  Values returned by :func:`env` must never be logged or put in an error message.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Literal

import yaml
from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, model_validator

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.yaml"
DEFAULT_ENV_PATH = PROJECT_ROOT / ".env"


def env(name: str, default: str | None = None, *, env_file: Path | None = None) -> str | None:
    """Return a secret by name: process environment first, then ``.env``.

    The only function in this package that reads secrets. Never log its result.
    """
    value = os.environ.get(name)
    if value:
        return value
    path = env_file or DEFAULT_ENV_PATH
    if path.is_file():
        value = dotenv_values(path).get(name)
        if value:
            return value
    return default


class _Strict(BaseModel):
    # A typo in config.yaml is an error, never a silently ignored key.
    model_config = ConfigDict(extra="forbid", frozen=True)


class ServerSettings(_Strict):
    host: str = "127.0.0.1"
    port: int = Field(8100, ge=0, le=65535)
    max_inflight: int = Field(100, ge=1)


class TimeoutSettings(_Strict):
    connect_ms: int = Field(500, ge=1)
    first_event_ms: int = Field(10_000, ge=1)
    stream_idle_ms: int = Field(20_000, ge=1)
    total_ms: int = Field(120_000, ge=1)


class LimitSettings(_Strict):
    backend: Literal["memory"] = "memory"
    default_rpm: int = Field(60, ge=1)
    burst: int = Field(10, ge=1)
    max_keys: int = Field(10_000, ge=1)


class UpstreamSettings(_Strict):
    # Caps on what a provider may make the gateway hold in memory (CVE-2026-142228).
    max_response_bytes: int = Field(8_388_608, ge=1024)
    max_event_bytes: int = Field(1_048_576, ge=1024)


class DatabaseSettings(_Strict):
    # PostgreSQL 18, native on Windows for the MVP. Role names are fixed (gw_app serves,
    # gw_owner migrates and administers); only their passwords are secrets.
    host: str = "127.0.0.1"
    port: int = Field(5434, ge=1, le=65535)
    name: str = Field("llm_gateway", pattern=r"^[a-z][a-z0-9_]{0,62}$")
    # The *_env fields name a variable in .env; they are not passwords themselves.
    app_password_env: str = "LLM_GATEWAY_DB_APP_PASSWORD"  # noqa: S105 (a variable name)
    owner_password_env: str = "LLM_GATEWAY_DB_OWNER_PASSWORD"  # noqa: S105 (a variable name)
    pool_max: int = Field(10, ge=1, le=100)
    connect_timeout_ms: int = Field(2000, ge=1)
    statement_timeout_ms: int = Field(2000, ge=1)
    settle_attempts: int = Field(3, ge=1, le=10)


class AuthSettings(_Strict):
    key_env: Literal["test", "live"] = "test"
    pepper_env: str = "LLM_GATEWAY_KEY_PEPPER"
    pepper_version: int = Field(1, ge=1, le=32767)
    cache_ttl_s: float = Field(10.0, ge=0, le=300)
    cache_max: int = Field(10_000, ge=1)
    lookups_per_minute: int = Field(60, ge=1)
    lookup_burst: int = Field(20, ge=1)


class ProviderSettings(_Strict):
    name: str
    kind: Literal["openai_compat"] = "openai_compat"
    base_url: str
    api_key_env: str | None = None


class TargetSettings(_Strict):
    provider: str
    model: str
    # Micro-USD per 1,000,000 tokens. 0 and 0 = free: no budget hold, still a ledger row.
    # Bounded ($1M per million tokens) so integer costs always fit a PostgreSQL bigint.
    input_micro_per_mtok: int = Field(0, ge=0, le=10**12)
    output_micro_per_mtok: int = Field(0, ge=0, le=10**12)


class ModelSettings(_Strict):
    alias: str
    default_max_output: int = Field(256, ge=1)
    targets: list[TargetSettings] = Field(min_length=1)


class Settings(_Strict):
    env: Literal["dev"] = "dev"
    server: ServerSettings = ServerSettings()
    timeouts: TimeoutSettings = TimeoutSettings()
    limits: LimitSettings = LimitSettings()
    upstream: UpstreamSettings = UpstreamSettings()
    database: DatabaseSettings = DatabaseSettings()
    auth: AuthSettings = AuthSettings()
    providers: list[ProviderSettings] = Field(min_length=1)
    models: list[ModelSettings] = Field(min_length=1)

    @model_validator(mode="after")
    def _check_references(self) -> Settings:
        names = [p.name for p in self.providers]
        if len(set(names)) != len(names):
            raise ValueError("provider names must be unique")
        aliases = [m.alias for m in self.models]
        if len(set(aliases)) != len(aliases):
            raise ValueError("model aliases must be unique")
        for m in self.models:
            for t in m.targets:
                if t.provider not in names:
                    raise ValueError(f"model {m.alias!r} names unknown provider {t.provider!r}")
        if self.timeouts.first_event_ms > self.timeouts.total_ms:
            raise ValueError("timeouts.first_event_ms must not exceed timeouts.total_ms")
        return self

    def provider(self, name: str) -> ProviderSettings:
        return next(p for p in self.providers if p.name == name)

    def model(self, alias: str) -> ModelSettings | None:
        return next((m for m in self.models if m.alias == alias), None)


def load_settings(path: Path | str | None = None, overrides: dict[str, Any] | None = None) -> Settings:
    """Load ``config.yaml`` (or ``LLM_GATEWAY_CONFIG``), then apply shallow overrides."""
    chosen = Path(path or os.environ.get("LLM_GATEWAY_CONFIG") or DEFAULT_CONFIG_PATH)
    data: dict[str, Any] = yaml.safe_load(chosen.read_text(encoding="utf-8")) or {}
    if overrides:
        data = {**data, **overrides}
    return Settings.model_validate(data)
