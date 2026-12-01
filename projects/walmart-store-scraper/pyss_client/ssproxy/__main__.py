"""Command-line entry point for the local proxy."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import logging
import os
from collections.abc import Callable, Mapping, Sequence

from . import __version__
from .client import ShadowsocksLocal


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m ssproxy",
        description="TCP-only local Shadowsocks client for legacy AES-256-CFB servers.",
    )
    parser.add_argument("--server", required=True, help="Shadowsocks server hostname or IP")
    parser.add_argument("--server-port", type=int, default=8388)
    parser.add_argument("--local-host", default="127.0.0.1")
    parser.add_argument("--local-port", type=int, default=1080)
    parser.add_argument(
        "--method",
        choices=("aes-256-cfb",),
        default="aes-256-cfb",
        help="Encryption method (only aes-256-cfb is supported)",
    )
    parser.add_argument(
        "--password-env",
        default="SS_PASSWORD",
        help="Environment variable containing the password (default: SS_PASSWORD)",
    )
    parser.add_argument(
        "--log-level",
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        default="INFO",
    )
    parser.add_argument("--version", action="version", version=__version__)
    return parser


def resolve_password(
    variable_name: str,
    environ: Mapping[str, str] = os.environ,
    prompt: Callable[[str], str] = getpass.getpass,
) -> str:
    password = environ.get(variable_name)
    if password is None:
        password = prompt("Shadowsocks password: ")
    if not password:
        raise ValueError("password must not be empty")
    return password


async def run_proxy(args: argparse.Namespace, password: str) -> None:
    proxy = ShadowsocksLocal(
        server_host=args.server,
        server_port=args.server_port,
        password=password,
        local_host=args.local_host,
        local_port=args.local_port,
    )
    await proxy.start()
    logging.getLogger(__name__).info(
        "SOCKS5 listening on %s:%s; remote server %s:%s",
        args.local_host,
        proxy.listening_port,
        args.server,
        args.server_port,
    )
    try:
        await proxy.serve_forever()
    finally:
        await proxy.close()


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        password = resolve_password(args.password_env)
    except ValueError as exc:
        parser.error(str(exc))

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    try:
        asyncio.run(run_proxy(args, password))
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
