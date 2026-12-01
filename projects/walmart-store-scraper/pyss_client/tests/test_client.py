import asyncio
import contextlib
import ipaddress
import struct
import unittest

from ssproxy.client import ShadowsocksLocal
from ssproxy.crypto import IV_LENGTH, StreamDecryptor, StreamEncryptor


PASSWORD = "integration-test-password"


async def close_writer(writer: asyncio.StreamWriter) -> None:
    writer.close()
    with contextlib.suppress(ConnectionError):
        await writer.wait_closed()


async def pump_plain(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
) -> None:
    while data := await reader.read(65536):
        writer.write(data)
        await writer.drain()


class ClientIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.handler_errors = []
        self.echo_server = await asyncio.start_server(
            self._handle_echo,
            "127.0.0.1",
            0,
        )
        self.echo_port = self.echo_server.sockets[0].getsockname()[1]
        self.ss_server = await asyncio.start_server(
            self._handle_fake_ss,
            "127.0.0.1",
            0,
        )
        self.ss_port = self.ss_server.sockets[0].getsockname()[1]
        self.proxy = ShadowsocksLocal(
            server_host="127.0.0.1",
            server_port=self.ss_port,
            password=PASSWORD,
            local_host="127.0.0.1",
            local_port=0,
        )
        await self.proxy.start()

    async def asyncTearDown(self):
        await self.proxy.close()
        self.ss_server.close()
        self.echo_server.close()
        await self.ss_server.wait_closed()
        await self.echo_server.wait_closed()

    async def test_relays_payload_through_socks5_and_encrypted_tunnel(self):
        reader, writer = await asyncio.open_connection(
            "127.0.0.1",
            self.proxy.listening_port,
        )
        self.addAsyncCleanup(close_writer, writer)

        writer.write(b"\x05\x01\x00")
        await writer.drain()
        self.assertEqual(await reader.readexactly(2), b"\x05\x00")

        writer.write(
            b"\x05\x01\x00\x01"
            + ipaddress.IPv4Address("127.0.0.1").packed
            + struct.pack("!H", self.echo_port)
        )
        await writer.drain()
        self.assertEqual(
            await reader.readexactly(10),
            b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00",
        )

        payload = b"python shadowsocks integration\x00\xff"
        writer.write(payload)
        await writer.drain()

        self.assertEqual(await reader.readexactly(len(payload)), payload)
        await close_writer(writer)
        await asyncio.sleep(0)
        self.assertEqual(self.handler_errors, [])

    async def _handle_echo(self, reader, writer):
        try:
            await pump_plain(reader, writer)
        finally:
            await close_writer(writer)

    async def _handle_fake_ss(self, reader, writer):
        target_writer = None
        try:
            client_iv = await reader.readexactly(IV_LENGTH)
            decryptor = StreamDecryptor(PASSWORD, client_iv)
            address_type = decryptor.decrypt(await reader.readexactly(1))[0]
            self.assertEqual(address_type, 1)
            address = decryptor.decrypt(await reader.readexactly(4))
            port_bytes = decryptor.decrypt(await reader.readexactly(2))
            host = str(ipaddress.IPv4Address(address))
            port = struct.unpack("!H", port_bytes)[0]

            target_reader, target_writer = await asyncio.open_connection(host, port)
            encryptor = StreamEncryptor(PASSWORD)
            writer.write(encryptor.iv)
            await writer.drain()

            async def decrypt_upstream():
                while data := await reader.read(65536):
                    target_writer.write(decryptor.decrypt(data))
                    await target_writer.drain()

            async def encrypt_downstream():
                while data := await target_reader.read(65536):
                    writer.write(encryptor.encrypt(data))
                    await writer.drain()

            tasks = {
                asyncio.create_task(decrypt_upstream()),
                asyncio.create_task(encrypt_downstream()),
            }
            done, pending = await asyncio.wait(
                tasks,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            await asyncio.gather(*done, *pending, return_exceptions=True)
        except (asyncio.CancelledError, asyncio.IncompleteReadError, ConnectionError):
            pass
        except Exception as exc:
            self.handler_errors.append(exc)
        finally:
            if target_writer is not None:
                await close_writer(target_writer)
            await close_writer(writer)


if __name__ == "__main__":
    unittest.main()
