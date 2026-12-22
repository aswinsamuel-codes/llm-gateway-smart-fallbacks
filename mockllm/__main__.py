"""Run one mock provider: ``uv run mockllm --port 8190 --seed mock-a``."""

from __future__ import annotations

import argparse

import uvicorn

from mockllm.app import create_mock_app


def main() -> None:
    parser = argparse.ArgumentParser(prog="mockllm")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8190)
    parser.add_argument("--seed", default="mock", help="changes every generated text")
    args = parser.parse_args()
    uvicorn.run(create_mock_app(args.seed), host=args.host, port=args.port,
                log_level="warning", timeout_graceful_shutdown=2)


if __name__ == "__main__":
    main()
