"""Command line: ``uv run llm-gateway [--config config.yaml] [command]``.

Commands (``serve`` is the default):

* ``serve``: run the gateway. One Uvicorn worker on purpose: the rate limiter is
  in-process, so more workers would each enforce the full limit.
* ``migrate``: apply database migrations (as gw_owner).
* ``teams create NAME``
* ``keys create --team NAME [--expires-days N] [--out FILE]``: the raw key is shown
  once, or written to FILE instead so it never lands in terminal scrollback.
* ``keys revoke KEY_ID``: by the public key id, never the raw key.
* ``budgets set --team NAME --period month --limit-usd 5.00 [--record-only]``
* ``ledger check``: verify reserved/settled totals against the holds (research/02 §5).

Admin commands connect as gw_owner with the password from ``.env``.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

import uvicorn

from llm_gateway.auth import load_pepper
from llm_gateway.config import Settings, load_settings

MICRO = Decimal(1_000_000)


def _serve(settings: Settings) -> int:
    from llm_gateway.app import create_app

    uvicorn.run(
        create_app(settings),
        host=settings.server.host,
        port=settings.server.port,
        workers=1,
        access_log=False,  # the gateway's own access log omits query strings and headers
        timeout_graceful_shutdown=5,
    )
    return 0


def _usd_to_micro(text: str) -> int:
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise SystemExit("--limit-usd must be a number such as 5.00") from None
    if not value.is_finite() or value < 0:
        raise SystemExit("--limit-usd must be zero or more")
    micro = value * MICRO
    if micro != micro.to_integral_value():
        raise SystemExit("--limit-usd has more precision than one micro-USD")
    return int(micro)


async def _admin(settings: Settings, args: argparse.Namespace) -> int:
    from llm_gateway.store import admin
    from llm_gateway.store.migrate import migrate
    from llm_gateway.store.postgres import connect

    conn = await connect(settings.database)
    try:
        if args.command == "migrate":
            done = await migrate(conn)
            print("applied: " + (", ".join(done) if done else "nothing, already current"))
        elif args.command == "teams":
            team_id = await admin.create_team(conn, args.name)
            print(f"team {args.name} created id={team_id}")
        elif args.command == "keys" and args.action == "create":
            expires = (datetime.now(UTC) + timedelta(days=args.expires_days)
                       if args.expires_days else None)
            created = await admin.create_key(
                conn, args.team, env=settings.auth.key_env, pepper=load_pepper(settings.auth),
                pepper_version=settings.auth.pepper_version, expires_at=expires,
            )
            if args.out:
                out = Path(args.out)
                await asyncio.to_thread(out.write_text, created.raw + "\n", encoding="utf-8")
                print(f"key created key_id={created.key_id}; written to {out} (shown nowhere else)")
            else:
                print(f"key created key_id={created.key_id}. Copy it now; it is not stored:")
                print(created.raw)
        elif args.command == "keys" and args.action == "revoke":
            if await admin.revoke_key(conn, args.key_id):
                print(f"key {args.key_id} revoked")
            else:
                print(f"no active key with key_id {args.key_id}", file=sys.stderr)
                return 1
        elif args.command == "budgets":
            budget_id = await admin.set_budget(conn, args.team, period=args.period,
                                               limit_micro=_usd_to_micro(args.limit_usd),
                                               enforce=not args.record_only)
            print(f"budget set id={budget_id} team={args.team} period={args.period}")
        elif args.command == "ledger":
            problems = await admin.check_invariants(conn)
            if problems:
                for p in problems:
                    print(f"MISMATCH {p}", file=sys.stderr)
                return 1
            print("ledger invariants hold")
        return 0
    except admin.AdminError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        await conn.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="llm-gateway")
    parser.add_argument("--config", help="path to config.yaml (default: LLM_GATEWAY_CONFIG or ./config.yaml)")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("serve", help="run the gateway (default)")
    sub.add_parser("migrate", help="apply database migrations")
    teams = sub.add_parser("teams", help="manage teams").add_subparsers(dest="action", required=True)
    teams_create = teams.add_parser("create")
    teams_create.add_argument("name")
    keys = sub.add_parser("keys", help="manage API keys").add_subparsers(dest="action", required=True)
    create = keys.add_parser("create")
    create.add_argument("--team", required=True)
    create.add_argument("--expires-days", type=int, default=0)
    create.add_argument("--out", help="write the raw key to this file instead of printing it")
    revoke = keys.add_parser("revoke")
    revoke.add_argument("key_id")
    budgets = sub.add_parser("budgets", help="manage budgets").add_subparsers(dest="action", required=True)
    bset = budgets.add_parser("set")
    bset.add_argument("--team", required=True)
    bset.add_argument("--period", choices=["day", "month", "total"], default="month")
    bset.add_argument("--limit-usd", required=True)
    bset.add_argument("--record-only", action="store_true", help="record spend, never refuse")
    ledger = sub.add_parser("ledger", help="ledger checks").add_subparsers(dest="action", required=True)
    ledger.add_parser("check")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = load_settings(args.config)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    # httpx logs full upstream URLs at INFO; some providers put keys in query strings.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if args.command in (None, "serve"):
        return _serve(settings)
    return asyncio.run(_admin(settings, args))


if __name__ == "__main__":
    raise SystemExit(main())
