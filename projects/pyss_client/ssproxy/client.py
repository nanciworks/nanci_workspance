"""Async TCP-only local Shadowsocks client."""

from __future__ import annotations

import asyncio
import contextlib
import logging

from .crypto import IV_LENGTH, StreamDecryptor, StreamEncryptor
from .socks5 import (
    REP_GENERAL_FAILURE,
    REP_SUCCEEDED,
    SocksProtocolError,
    read_request,
    send_reply,
)


LOGGER = logging.getLogger(__name__)
BUFFER_SIZE = 64 * 1024


class ShadowsocksLocal:
    def __init__(
        self,
        *,
        server_host: str,
        server_port: int,
        password: str,
        local_host: str = "127.0.0.1",
        local_port: int = 1080,
    ) -> None:
        if not server_host:
            raise ValueError("server host must not be empty")
        if not 1 <= server_port <= 65535:
            raise ValueError("server port must be between 1 and 65535")
        if not password:
            raise ValueError("password must not be empty")
        if not 0 <= local_port <= 65535:
            raise ValueError("local port must be between 0 and 65535")

        self.server_host = server_host
        self.server_port = server_port
        self.password = password
        self.local_host = local_host
        self.local_port = local_port
        self._server: asyncio.Server | None = None
        self._connections: set[asyncio.Task[None]] = set()

    @property
    def listening_port(self) -> int:
        if self._server is None or not self._server.sockets:
            raise RuntimeError("proxy has not been started")
        return int(self._server.sockets[0].getsockname()[1])

    async def start(self) -> None:
        if self._server is not None:
            raise RuntimeError("proxy is already running")
        self._server = await asyncio.start_server(
            self._handle_client,
            self.local_host,
            self.local_port,
        )

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

        current = asyncio.current_task()
        active = [task for task in self._connections if task is not current]
        for task in active:
            task.cancel()
        if active:
            await asyncio.gather(*active, return_exceptions=True)

    async def serve_forever(self) -> None:
        if self._server is None:
            raise RuntimeError("proxy has not been started")
        await self._server.serve_forever()

    async def _handle_client(
        self,
        local_reader: asyncio.StreamReader,
        local_writer: asyncio.StreamWriter,
    ) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._connections.add(task)

        remote_writer: asyncio.StreamWriter | None = None
        try:
            try:
                destination = await read_request(local_reader, local_writer)
            except SocksProtocolError as exc:
                if not exc.reply_sent:
                    await _send_reply_safely(local_writer, exc.reply_code)
                return

            try:
                remote_reader, remote_writer = await asyncio.open_connection(
                    self.server_host,
                    self.server_port,
                )
            except OSError as exc:
                LOGGER.warning(
                    "Could not connect to Shadowsocks server %s:%s: %s",
                    self.server_host,
                    self.server_port,
                    exc,
                )
                await _send_reply_safely(local_writer, REP_GENERAL_FAILURE)
                return

            encryptor = StreamEncryptor(self.password)
            remote_writer.write(
                encryptor.iv + encryptor.encrypt(destination.encoded)
            )
            await remote_writer.drain()
            await send_reply(local_writer, REP_SUCCEEDED)

            LOGGER.info("Proxying TCP connection to %s:%s", destination.host, destination.port)
            await _relay(
                local_reader,
                local_writer,
                remote_reader,
                remote_writer,
                encryptor,
                self.password,
            )
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.exception("Unexpected proxy connection error")
            await _send_reply_safely(local_writer, REP_GENERAL_FAILURE)
        finally:
            if remote_writer is not None:
                await _close_writer(remote_writer)
            await _close_writer(local_writer)
            if task is not None:
                self._connections.discard(task)


async def _relay(
    local_reader: asyncio.StreamReader,
    local_writer: asyncio.StreamWriter,
    remote_reader: asyncio.StreamReader,
    remote_writer: asyncio.StreamWriter,
    encryptor: StreamEncryptor,
    password: str,
) -> None:
    async def encrypt_upstream() -> None:
        while data := await local_reader.read(BUFFER_SIZE):
            remote_writer.write(encryptor.encrypt(data))
            await remote_writer.drain()

    async def decrypt_downstream() -> None:
        server_iv = await remote_reader.readexactly(IV_LENGTH)
        decryptor = StreamDecryptor(password, server_iv)
        while data := await remote_reader.read(BUFFER_SIZE):
            local_writer.write(decryptor.decrypt(data))
            await local_writer.drain()

    tasks = {
        asyncio.create_task(encrypt_upstream()),
        asyncio.create_task(decrypt_downstream()),
    }
    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for task in pending:
        task.cancel()
    results = await asyncio.gather(*done, *pending, return_exceptions=True)
    for result in results:
        if isinstance(result, Exception) and not isinstance(
            result,
            (asyncio.CancelledError, asyncio.IncompleteReadError, ConnectionError),
        ):
            raise result


async def _send_reply_safely(writer: asyncio.StreamWriter, reply_code: int) -> None:
    with contextlib.suppress(ConnectionError, RuntimeError):
        await send_reply(writer, reply_code)


async def _close_writer(writer: asyncio.StreamWriter) -> None:
    writer.close()
    with contextlib.suppress(ConnectionError, RuntimeError):
        await writer.wait_closed()
