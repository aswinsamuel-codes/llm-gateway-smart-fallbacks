"""Run ASGI apps on real sockets in background threads, on free 127.0.0.1 ports."""

from __future__ import annotations

import socket
import threading
import time
from typing import Any

import uvicorn

from llm_gateway.config import Settings


class ServerThread:
    def __init__(self, app: Any) -> None:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.bind(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        config = uvicorn.Config(app, log_level="warning", timeout_graceful_shutdown=1,
                                lifespan="on")
        self.server = uvicorn.Server(config)
        self._thread = threading.Thread(
            target=self.server.run, kwargs={"sockets": [self._sock]}, daemon=True
        )

    def start(self) -> ServerThread:
        self._thread.start()
        deadline = time.monotonic() + 10
        while not self.server.started:
            if time.monotonic() > deadline or not self._thread.is_alive():
                raise RuntimeError("server did not start")
            time.sleep(0.01)
        return self

    def stop(self) -> None:
        self.server.should_exit = True
        self._thread.join(timeout=5)


def gateway_settings(mock_url: str, **overrides: Any) -> Settings:
    """Test settings: the real config shape, short timeouts, one mock as target."""
    data: dict[str, Any] = {
        "env": "dev",
        "server": {"host": "127.0.0.1", "port": 0, "max_inflight": 100},
        "timeouts": {"connect_ms": 500, "first_event_ms": 1500, "stream_idle_ms": 1500,
                     "total_ms": 10000},
        "limits": {"backend": "memory", "default_rpm": 6000, "burst": 1000},
        "providers": [{"name": "mock-a", "base_url": mock_url + "/v1"}],
        "models": [{"alias": "demo-chat", "default_max_output": 256,
                    "targets": [{"provider": "mock-a", "model": "mock-small"}]}],
    }
    data.update(overrides)
    return Settings.model_validate(data)
