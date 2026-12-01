import asyncio
import unittest

from ssproxy.socks5 import (
    REP_COMMAND_NOT_SUPPORTED,
    REP_SUCCEEDED,
    SocksProtocolError,
    encode_destination,
    read_request,
    send_reply,
)


class MemoryWriter:
    def __init__(self):
        self.data = bytearray()

    def write(self, data):
        self.data.extend(data)

    async def drain(self):
        return None


def reader_with(data: bytes) -> asyncio.StreamReader:
    reader = asyncio.StreamReader()
    reader.feed_data(data)
    reader.feed_eof()
    return reader


class DestinationEncodingTests(unittest.TestCase):
    def test_encodes_ipv4(self):
        self.assertEqual(
            encode_destination("203.0.113.7", 443),
            b"\x01\xcb\x00\x71\x07\x01\xbb",
        )

    def test_encodes_ipv6(self):
        encoded = encode_destination("2001:db8::1", 53)

        self.assertEqual(encoded[0], 4)
        self.assertEqual(len(encoded), 19)
        self.assertEqual(encoded[-2:], b"\x00\x35")

    def test_encodes_idna_domain(self):
        encoded = encode_destination("b\N{LATIN SMALL LETTER U WITH DIAERESIS}cher.example", 80)

        self.assertEqual(encoded, b"\x03\x15xn--bcher-kva.example\x00\x50")

    def test_rejects_invalid_port(self):
        with self.assertRaisesRegex(ValueError, "port must be between"):
            encode_destination("example.com", 0)


class Socks5HandshakeTests(unittest.IsolatedAsyncioTestCase):
    async def test_negotiates_no_auth_and_reads_domain_request(self):
        request = (
            b"\x05\x01\x00"
            b"\x05\x01\x00\x03\x0bexample.com\x01\xbb"
        )
        writer = MemoryWriter()

        destination = await read_request(reader_with(request), writer)

        self.assertEqual((destination.host, destination.port), ("example.com", 443))
        self.assertEqual(destination.encoded, b"\x03\x0bexample.com\x01\xbb")
        self.assertEqual(writer.data, b"\x05\x00")

    async def test_rejects_unsupported_command_with_reply_code(self):
        request = (
            b"\x05\x01\x00"
            b"\x05\x02\x00\x01\x7f\x00\x00\x01\x00\x35"
        )
        writer = MemoryWriter()

        with self.assertRaises(SocksProtocolError) as caught:
            await read_request(reader_with(request), writer)

        self.assertEqual(caught.exception.reply_code, REP_COMMAND_NOT_SUPPORTED)

    async def test_rejects_when_no_auth_method_is_unavailable(self):
        writer = MemoryWriter()

        with self.assertRaisesRegex(SocksProtocolError, "no supported authentication") as caught:
            await read_request(reader_with(b"\x05\x01\x02"), writer)

        self.assertEqual(writer.data, b"\x05\xff")
        self.assertTrue(caught.exception.reply_sent)

    async def test_sends_standard_success_reply(self):
        writer = MemoryWriter()

        await send_reply(writer, REP_SUCCEEDED)

        self.assertEqual(writer.data, b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")


if __name__ == "__main__":
    unittest.main()
