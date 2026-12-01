"""Check TCP reachability and end-to-end Shadowsocks usability."""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import shutil
import sys
import time
from collections.abc import Sequence

from ssproxy.__main__ import resolve_password
from ssproxy.client import ShadowsocksLocal


DEFAULT_CHECK_URL = "https://api.ipify.org"


class EndpointCheckError(RuntimeError):
    pass


async def probe_tcp(host: str, port: int, *, timeout: float) -> float:
    started = time.perf_counter()
    writer: asyncio.StreamWriter | None = None
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port),
            timeout=timeout,
        )
    except (OSError, asyncio.TimeoutError) as exc:
        raise EndpointCheckError(
            f"TCP connection failed for {host}:{port}: {exc}"
        ) from exc
    finally:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionError:
                pass
    return (time.perf_counter() - started) * 1000


def parse_exit_ip(output: bytes) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    value = output.decode("ascii", errors="replace").strip()
    try:
        return ipaddress.ip_address(value)
    except ValueError as exc:
        raise EndpointCheckError(
            f"check service did not return a valid IP address: {value!r}"
        ) from exc


async def probe_shadowsocks(
    host: str,
    port: int,
    password: str,
    *,
    timeout: float,
    check_url: str,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    curl = shutil.which("curl.exe") or shutil.which("curl")
    if curl is None:
        raise EndpointCheckError("curl was not found on PATH")

    proxy = ShadowsocksLocal(
        server_host=host,
        server_port=port,
        password=password,
        local_host="127.0.0.1",
        local_port=0,
    )
    await proxy.start()
    try:
        process = await asyncio.create_subprocess_exec(
            curl,
            "--socks5-hostname",
            f"127.0.0.1:{proxy.listening_port}",
            "--connect-timeout",
            f"{timeout:g}",
            "--max-time",
            f"{timeout:g}",
            "--fail-with-body",
            "--silent",
            "--show-error",
            check_url,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(),
                timeout=timeout + 2,
            )
        except asyncio.TimeoutError as exc:
            process.kill()
            await process.wait()
            raise EndpointCheckError("Shadowsocks end-to-end check timed out") from exc

        if process.returncode != 0:
            detail = stderr.decode("utf-8", errors="replace").strip()
            raise EndpointCheckError(
                f"Shadowsocks end-to-end check failed: {detail or 'curl failed'}"
            )
        return parse_exit_ip(stdout)
    finally:
        await proxy.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Check a legacy aes-256-cfb Shadowsocks endpoint.",
    )
    parser.add_argument("--server", required=True, help="Shadowsocks server IP or hostname")
    parser.add_argument("--server-port", type=int, default=8388)
    parser.add_argument(
        "--method",
        choices=("aes-256-cfb",),
        default="aes-256-cfb",
    )
    parser.add_argument("--timeout", type=float, default=10.0)
    parser.add_argument("--check-url", default=DEFAULT_CHECK_URL)
    parser.add_argument("--password-env", default="SS_PASSWORD")
    parser.add_argument(
        "--expect-exit-ip",
        help="Return a failure if the observed exit IP differs from this value",
    )
    return parser


async def run_check(args: argparse.Namespace, password: str) -> int:
    if not 1 <= args.server_port <= 65535:
        raise ValueError("server port must be between 1 and 65535")
    if args.timeout <= 0:
        raise ValueError("timeout must be greater than zero")

    print(f"[1/2] Checking TCP {args.server}:{args.server_port} ...")
    try:
        latency_ms = await probe_tcp(
            args.server,
            args.server_port,
            timeout=args.timeout,
        )
    except EndpointCheckError as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        return 2
    print(f"      TCP reachable ({latency_ms:.1f} ms)")

    print(f"[2/2] Checking Shadowsocks {args.method} end to end ...")
    try:
        exit_ip = await probe_shadowsocks(
            args.server,
            args.server_port,
            password,
            timeout=args.timeout,
            check_url=args.check_url,
        )
    except EndpointCheckError as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        return 3

    print("      Shadowsocks usable")
    print(f"      Exit IP: {exit_ip}")
    if args.expect_exit_ip is not None:
        expected = ipaddress.ip_address(args.expect_exit_ip)
        if exit_ip != expected:
            print(f"FAILED: expected exit IP {expected}, got {exit_ip}", file=sys.stderr)
            return 4
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        password = resolve_password(args.password_env)
        return asyncio.run(run_check(args, password))
    except ValueError as exc:
        parser.error(str(exc))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
