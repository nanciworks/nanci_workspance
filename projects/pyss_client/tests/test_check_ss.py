import asyncio
import ipaddress
import unittest

from check_ss import EndpointCheckError, parse_exit_ip, probe_tcp


class ExitIpParsingTests(unittest.TestCase):
    def test_accepts_ipv4_with_surrounding_whitespace(self):
        self.assertEqual(
            parse_exit_ip(b" 203.0.113.9\r\n"),
            ipaddress.ip_address("203.0.113.9"),
        )

    def test_accepts_ipv6(self):
        self.assertEqual(
            parse_exit_ip(b"2001:db8::7"),
            ipaddress.ip_address("2001:db8::7"),
        )

    def test_rejects_non_ip_response(self):
        with self.assertRaisesRegex(EndpointCheckError, "valid IP address"):
            parse_exit_ip(b"proxy error")


class TcpProbeTests(unittest.IsolatedAsyncioTestCase):
    async def test_connects_to_reachable_tcp_endpoint(self):
        server = await asyncio.start_server(lambda reader, writer: writer.close(), "127.0.0.1", 0)
        self.addAsyncCleanup(self._close_server, server)
        port = server.sockets[0].getsockname()[1]

        latency_ms = await probe_tcp("127.0.0.1", port, timeout=1.0)

        self.assertGreaterEqual(latency_ms, 0)

    async def test_reports_unreachable_tcp_endpoint(self):
        server = await asyncio.start_server(lambda reader, writer: writer.close(), "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        server.close()
        await server.wait_closed()

        with self.assertRaisesRegex(EndpointCheckError, "TCP connection failed"):
            await probe_tcp("127.0.0.1", port, timeout=0.2)

    async def _close_server(self, server):
        server.close()
        await server.wait_closed()


if __name__ == "__main__":
    unittest.main()
