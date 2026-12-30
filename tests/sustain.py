"""Optional 30-second TLS fixture. Binds only to loopback, no outbound requests."""
import http.server
import json
from pathlib import Path
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import speed


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        size = int(self.headers["Range"].split("-")[1]) + 1
        self.send_response(200)
        self.send_header("Content-Length", str(size))
        self.send_header("Content-Type", "application/octet-stream")
        self.end_headers()
        try:
            body = b"x" * 32768
            while size:
                self.wfile.write(body)
                size -= len(body)
                time.sleep(.02)
        except OSError:
            pass


with tempfile.TemporaryDirectory() as folder:
    pem, key = str(Path(folder)/"local.pem"), str(Path(folder)/"local.key")
    subprocess.run(["openssl", "req", "-newkey", "rsa:2048", "-nodes", "-x509",
                    "-subj", "/CN=loopback", "-addext", "subjectAltName=IP:127.0.0.1",
                    "-out", pem, "-keyout", key, "-days", "1"], stderr=subprocess.DEVNULL, check=True)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(pem, key)
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as srv:
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        cfg = dict(speed.DEFAULT, url=f"https://127.0.0.1:{srv.server_port}/file",
                   final_seconds=30, final_mib=128, sample_mib=8, streams=2)
        with patch.object(ssl, "create_default_context", return_value=ssl.create_default_context(cafile=pem)):
            r = speed.measure(cfg, direct=True)
        srv.shutdown()
        assert r["complete"] and 30 <= r["seconds"] < 35 and len(r["per_second"]) == 30, r
        assert 10 * speed.MIB < r["bytes"] <= 128 * speed.MIB
        print(json.dumps(r))
