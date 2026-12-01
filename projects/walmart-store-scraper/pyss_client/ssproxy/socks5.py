"""Minimal SOCKS5 negotiation and Shadowsocks destination encoding."""

from __future__ import annotations

import asyncio
import ipaddress
import struct
from dataclasses import dataclass
from typing import Final, Protocol


SOCKS_VERSION: Final = 5
AUTH_NO_AUTH: Final = 0
AUTH_NO_ACCEPTABLE: Final = 0xFF
CMD_CONNECT: Final = 1

ATYP_IPV4: Final = 1
ATYP_DOMAIN: Final = 3
ATYP_IPV6: Final = 4

REP_SUCCEEDED: Final = 0
REP_GENERAL_FAILURE: Final = 1
REP_COMMAND_NOT_SUPPORTED: Final = 7
REP_ADDRESS_TYPE_NOT_SUPPORTED: Final = 8


class AsyncWriter(Protocol):
    def write(self, data: bytes) -> None: ...

    async def drain(self) -> None: ...


@dataclass(frozen=True, slots=True)
class Destination:
    host: str
    port: int
    encoded: bytes


class SocksProtocolError(Exception):
    def __init__(
        self,
        reply_code: int,
        message: str,
        *,
        reply_sent: bool = False,
    ) -> None:
        super().__init__(message)
        self.reply_code = reply_code
        self.reply_sent = reply_sent


def encode_destination(host: str, port: int) -> bytes:
    if not 1 <= port <= 65535:
        raise ValueError("port must be between 1 and 65535")

    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        domain = host.encode("idna")
        if not domain or len(domain) > 255:
            raise ValueError("domain must encode to between 1 and 255 bytes")
        address_part = bytes((ATYP_DOMAIN, len(domain))) + domain
    else:
        address_type = ATYP_IPV4 if address.version == 4 else ATYP_IPV6
        address_part = bytes((address_type,)) + address.packed

    return address_part + struct.pack("!H", port)


async def read_request(
    reader: asyncio.StreamReader,
    writer: AsyncWriter,
) -> Destination:
    version, method_count = await _read_pair(reader)
    if version != SOCKS_VERSION:
        raise SocksProtocolError(REP_GENERAL_FAILURE, "unsupported SOCKS version")

    methods = await reader.readexactly(method_count)
    if AUTH_NO_AUTH not in methods:
        writer.write(bytes((SOCKS_VERSION, AUTH_NO_ACCEPTABLE)))
        await writer.drain()
        raise SocksProtocolError(
            REP_GENERAL_FAILURE,
            "no supported authentication method",
            reply_sent=True,
        )

    writer.write(bytes((SOCKS_VERSION, AUTH_NO_AUTH)))
    await writer.drain()

    version, command, reserved, address_type = await reader.readexactly(4)
    if version != SOCKS_VERSION or reserved != 0:
        raise SocksProtocolError(REP_GENERAL_FAILURE, "malformed SOCKS5 request")
    if command != CMD_CONNECT:
        raise SocksProtocolError(
            REP_COMMAND_NOT_SUPPORTED,
            "only the CONNECT command is supported",
        )

    host, encoded_address = await _read_address(reader, address_type)
    port_bytes = await reader.readexactly(2)
    port = struct.unpack("!H", port_bytes)[0]
    if port == 0:
        raise SocksProtocolError(REP_GENERAL_FAILURE, "destination port must not be zero")

    return Destination(host, port, encoded_address + port_bytes)


async def send_reply(writer: AsyncWriter, reply_code: int) -> None:
    writer.write(
        bytes(
            (
                SOCKS_VERSION,
                reply_code,
                0,
                ATYP_IPV4,
                0,
                0,
                0,
                0,
                0,
                0,
            )
        )
    )
    await writer.drain()


async def _read_pair(reader: asyncio.StreamReader) -> tuple[int, int]:
    first, second = await reader.readexactly(2)
    return first, second


async def _read_address(
    reader: asyncio.StreamReader,
    address_type: int,
) -> tuple[str, bytes]:
    if address_type == ATYP_IPV4:
        packed = await reader.readexactly(4)
        return str(ipaddress.IPv4Address(packed)), bytes((ATYP_IPV4,)) + packed

    if address_type == ATYP_IPV6:
        packed = await reader.readexactly(16)
        return str(ipaddress.IPv6Address(packed)), bytes((ATYP_IPV6,)) + packed

    if address_type == ATYP_DOMAIN:
        length = (await reader.readexactly(1))[0]
        if length == 0:
            raise SocksProtocolError(REP_ADDRESS_TYPE_NOT_SUPPORTED, "empty domain")
        domain = await reader.readexactly(length)
        try:
            host = domain.decode("idna")
        except UnicodeError as exc:
            raise SocksProtocolError(
                REP_ADDRESS_TYPE_NOT_SUPPORTED,
                "invalid IDNA domain",
            ) from exc
        return host, bytes((ATYP_DOMAIN, length)) + domain

    raise SocksProtocolError(
        REP_ADDRESS_TYPE_NOT_SUPPORTED,
        "unsupported address type",
    )
