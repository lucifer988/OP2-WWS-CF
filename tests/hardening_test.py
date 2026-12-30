import asyncio
from pathlib import Path
import ssl
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import guard
import net
from supervise import Bridge

root = Path(sys.argv.pop(1))
profile = net.read_json(root / "client/profile.json")
identity = "a" * 24


class Inputs(unittest.TestCase):
    def test_routes(self):
        net.check_routes([{"dst": "default"}, {"dst": "10.0.0.4/30"}])
        for dest in ["10.0.0.2", "10.0.0.0/30", "10.0.0.0/8"]:
            with self.assertRaises(ValueError):
                net.check_routes([{"dst": dest}])

    def test_types(self):
        for k, v in [("schema", True), ("edge", "224.1.1.1"), ("role", []),
                     ("port", True), ("version", "1.0.0." + "4"*90)]:
            with self.assertRaises(ValueError):
                net.validate(dict(profile, **{k: v}))

    def test_json(self):
        path = root / "invalid"
        for s in ('{"role":"server","role":"client"}', " " * 65537):
            path.write_text(s)
            with self.assertRaises(ValueError):
                net.read_json(path)

    def test_direct(self):
        direct = dict(profile, schema=2, mode="direct")
        self.assertEqual(net.validate(direct), direct)
        for update in (dict(schema=1), dict(mode="other"), dict(edge="127.0.0.1"),
                       dict(proto="ws"), dict(port=8443)):
            with self.assertRaises(ValueError):
                net.validate(dict(direct, **update))
        text = guard.rules(dict(direct, role="server"), identity)
        self.assertIn("dport 20080 drop", text)
        self.assertNotIn("ip saddr !=", text)
        self.assertIn("169.254.0.0/16", text)
        self.assertIn("skgid 64182", guard.rules(direct, identity))

    def test_dns_consistency(self):
        direct = dict(profile, schema=2, mode="direct", role="server", origin="1.2.3.4")
        with patch("socket.getaddrinfo", return_value=[(2, None, None, None)+(("1.2.3.4",443),)]):
            net.direct_dns(direct)
        with patch("socket.getaddrinfo", return_value=[(2, None, None, None)+(("1.2.3.5",443),)]):
            with self.assertRaises(ValueError):
                net.direct_dns(direct)

    def test_source_path(self):
        with self.assertRaises(ValueError):
            net.import_cert({"chain": str(root / "server/origin.pem")}, root)

    def test_cf_network(self):
        for cidr in ["0.0.0.0/0", "127.0.0.0/8", "192.168.0.0/16", "224.0.0.0/8", "10.0.0.1;"]:
            with self.assertRaises(ValueError):
                guard.ranges({"ipv4_cidrs": [cidr]})

    def test_rules(self):
        text = guard.rules(profile, identity)
        self.assertIn('iifname != "lo" tcp dport 11080 drop', text)
        self.assertIn('11081 meta skuid != 0 drop', text)
        text = guard.rules(dict(profile, role="server"), identity, {"ipv4_cidrs": ["104.16.0.0/13"]})
        for item in ["dport 20080 drop", "nfproto ipv6 drop", "ip saddr !=", "169.254.0.0/16",
                     "fib daddr type local", "ct direction original"]:
            self.assertIn(item, text)

    def test_foreign_table_is_untouched(self):
        with tempfile.TemporaryDirectory() as d, patch.object(guard, "present", return_value=True), \
             patch.object(guard, "nft") as nft:
            with self.assertRaises(ValueError):
                guard.manage("clear", Path(d))
            nft.assert_not_called()

    def test_rule_loss(self):
        with tempfile.TemporaryDirectory() as d, patch.object(guard, "snapshot", return_value="changed"):
            (Path(d) / "guard.active").write_text("original")
            with self.assertRaises(ValueError):
                guard.manage("status", Path(d))


class Streams(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.seen = []
        server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server.load_cert_chain(str(root / "server/origin.pem"), str(root / "server/origin.key"))
        self.target = await asyncio.start_server(self.echo, "127.0.0.1", 0, ssl=server)
        self.context = ssl.create_default_context(cafile=str(root / "server/origin-ca.pem"))
        self.p = dict(profile, port=self.target.sockets[0].getsockname()[1], edge="127.0.0.1")
        self.bridge = Bridge(self.p, self.context)
        self.server = await asyncio.start_server(self.bridge.connect, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def asyncTearDown(self):
        for server in [self.server, self.target]:
            server.close()
            await server.wait_closed()

    async def echo(self, reader, writer):
        msg = await reader.read(32)
        self.seen.append(msg)
        writer.write(msg)
        await writer.drain()
        writer.close()

    async def stream(self, data):
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        try:
            writer.write(data)
            await writer.drain()
            return await asyncio.wait_for(reader.read(32), 4)
        finally:
            writer.close()

    async def test_hostname_each_connection(self):
        loop = asyncio.get_running_loop()
        previous = loop.get_exception_handler()
        # The fixture sees a TLS alert when the peer rejects its certificate.
        def tls_alert(loop, detail):
            if not isinstance(detail.get("exception"), (ConnectionResetError, ssl.SSLError)):
                loop.default_exception_handler(detail)
        loop.set_exception_handler(tls_alert)
        try:
            self.assertEqual(await self.stream(b"first"), b"first")
            self.bridge.host = "wrong.example.com"
            self.assertEqual(await self.stream(b"second"), b"")
            self.assertEqual(self.seen, [b"first"])
        finally:
            loop.set_exception_handler(previous)


unittest.main(verbosity=2)
