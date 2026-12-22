from __future__ import annotations

from collections.abc import Iterator

import httpx
import pytest
from _servers import ServerThread, gateway_settings

from llm_gateway.app import create_app
from mockllm.app import create_mock_app


@pytest.fixture(scope="session")
def mock() -> Iterator[ServerThread]:
    server = ServerThread(create_mock_app(seed="mock-a")).start()
    yield server
    server.stop()


@pytest.fixture(scope="session")
def gateway(mock: ServerThread) -> Iterator[ServerThread]:
    server = ServerThread(create_app(gateway_settings(mock.url))).start()
    yield server
    server.stop()


@pytest.fixture(autouse=True)
def _reset_mock(request: pytest.FixtureRequest) -> None:
    if "mock" in request.fixturenames:
        httpx.post(request.getfixturevalue("mock").url + "/__mock/reset").raise_for_status()
