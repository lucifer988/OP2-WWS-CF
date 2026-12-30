import base64
import hashlib
import http.server
import socket
import ssl
import sys
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import net
import pool

root = Path(sys.argv.pop(1))
profile = net.read_json(root / "client/profile.json")


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.server.bad == "status":
            self.send_error(404)
            return
        self.server.seen = (self.path, self.headers["Host"])
        self.send_response(101)
        self.send_header("Connection", "Upgrade")
        self.send_header("Upgrade", "websocket")
        key = self.headers["Sec-WebSocket-Key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
        digest = base64.b64encode(hashlib.sha1(key.encode()).digest()).decode()
        self.send_header("Sec-WebSocket-Accept", "invalid" if self.server.bad else digest)
        self.end_headers()


class NetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(str(root / "server/origin.pem"), str(root / "server/origin.key"))
        ctx.set_servername_callback(lambda sock, name, ctx: setattr(cls.httpd, "sni", name))
        cls.httpd.socket = ctx.wrap_socket(cls.httpd.socket, server_side=True)
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.p = dict(profile, port=cls.httpd.server_port)

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join()

    def handshake(self, mode="", **kwargs):
        self.httpd.bad = mode
        return net.probe(dict(self.p, **kwargs), "127.0.0.1", str(root / "server/origin-ca.pem"))

    def test_wss(self):
        self.assertGreater(self.handshake(), 0)
        self.assertEqual(self.httpd.sni, "vpn.example.com")
        self.assertEqual(self.httpd.seen, ("/tun", "vpn.example.com"))

    def test_hostname(self):
        with self.assertRaises(ssl.SSLCertVerificationError):
            self.handshake(host="wrong.example.com")

    def test_untrusted(self):
        with self.assertRaises(ssl.SSLCertVerificationError):
            net.probe(self.p, "127.0.0.1")

    def test_bad_accept(self):
        with self.assertRaises(ValueError):
            self.handshake("accept")

    def test_404(self):
        with self.assertRaises(ValueError):
            self.handshake("status")

    def test_invalid_profile(self):
        for key, bad in (("host", "x/../../foo"), ("host", "evil\n.com"), ("port", 0),
                         ("version", "../ppp"), ("origin", "1.1.1.1"), ("edge", "127.0.0.1"),
                         ("port", 20080), ("token", "x"), ("guid", "x"), ("proto", "ppp")):
            with self.subTest(key=key), self.assertRaises(ValueError):
                net.validate(dict(profile, **{key: bad}))

    def test_allowed_candidates(self):
        self.assertEqual(net.candidates(profile, ["104.16.0.0/13"],
                         ["127.0.0.1", "104.16.0.3", "8.8.8.8"], ["104.16.0.3"]), ["104.16.0.3"])
        self.assertEqual(len(net.candidates(profile, ["104.16.0.0/13"],
                             ["104.16.0.%d" % i for i in range(1, 101)], [])), 100)

    def test_screen(self):
        data = {"104.16.0.1": iter([21, 19]), "104.16.0.2": iter([60, 30])}

        def fake_probe(p, addr, **kwargs):
            if addr not in data:
                raise socket.timeout()
            return next(data[addr])

        from unittest.mock import patch
        with patch.object(pool, "probe", fake_probe):
            rows = pool.screen(profile, ["104.16.0.3", "104.16.0.2", "104.16.0.1"])
        self.assertEqual([r["ms"] for r in rows], [20, 45])


unittest.main(verbosity=2)
