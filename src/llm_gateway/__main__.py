"""Run the gateway: ``uv run llm-gateway [--config config.yaml]``.

One Uvicorn worker on purpose: the Milestone 1 rate limiter is in-process, so more
workers would each enforce the full limit.
"""

from __future__ import annotations

import argparse
import logging

import uvicorn

from llm_gateway.app import create_app
from llm_gateway.config import load_settings


def main() -> None:
    parser = argparse.ArgumentParser(prog="llm-gateway")
    parser.add_argument("--config", help="path to config.yaml (default: LLM_GATEWAY_CONFIG or ./config.yaml)")
    args = parser.parse_args()
    settings = load_settings(args.config)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    # httpx logs full upstream URLs at INFO; some providers put keys in query strings.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    uvicorn.run(
        create_app(settings),
        host=settings.server.host,
        port=settings.server.port,
        workers=1,
        access_log=False,  # the gateway's own access log omits query strings and headers
        timeout_graceful_shutdown=5,
    )


if __name__ == "__main__":
    main()
