"""Regression fixtures for the 2-stream, 40 GiB client. Loopback only."""
from concurrent.futures import Future
from contextlib import redirect_stdout
import errno
import http.server
import io
import json
from pathlib import Path
import socket
import socketserver
import ssl
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import net
import paths
import perf
import pool
import selector
import smart
import speed
import stations

ROOT = Path(sys.argv.pop(1))
A = "https://vpn.example.com/file"
B = "https://backup.example.com/file"


def sample(mbps):
    return dict(mbps=mbps, bytes=speed.MIB, seconds=15, complete=True)


class Diagnostics(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.d = Path(folder.name)
        (self.d/"current").mkdir()
        self.p = net.read_json(ROOT/"client/profile.json")
        selector.save(self.d/"current/profile.json", self.p)
        self.cfg = dict(speed.DEFAULT, **speed.BOOST)
        self.cfg.update(streams=2, daily_mib=40960, lanes=4, url=A, backup_urls=[B],
                        network_label="LAN105-GW1")
        self.config()
        self.report = self.d/"performance-report.json"

    def config(self, **changes):
        self.cfg.update(changes)
        selector.save(self.d/"speed.json", self.cfg)

    def simulate(self, answers, sustained=False, failure=False):
        with patch.object(perf, "measure", side_effect=answers) as call, \
             patch.object(perf, "environment", return_value={}), \
             patch.object(perf, "snapshot", return_value=dict(cores={}, threads={}, tcp={}, time=1)), \
             redirect_stdout(io.StringIO()):
            if failure:
                with self.assertRaisesRegex(ValueError, "部分诊断"):
                    perf.run(self.d, sustained)
            else:
                perf.run(self.d, sustained)
        return net.read_json(self.report), [(c.args[0]["url"], c.args[0]["streams"],
                                            c.kwargs["direct"]) for c in call.call_args_list]

    def test_status_and_explicit_limits_keep_usage_and_paths(self):
        selector.Budget(self.d, self.cfg).reserve(19449)
        selector.save(self.d/"paths.json", {})
        before = (self.d/"speed-usage.json").read_bytes()
        out = io.StringIO()
        with redirect_stdout(out):
            smart.status(self.d, False)
        self.assertIn("21511 / 40960", out.getvalue())
        self.assertIn("实际 2 路", out.getvalue())
        selector.main(["", "boost-limits", str(self.d), "8", "95367"])
        changed = speed.settings(self.d)
        self.assertEqual(changed, dict(self.cfg, streams=8, daily_mib=95367))
        self.assertEqual(selector.Budget(self.d, changed).left(), 75918)
        self.assertEqual((self.d/"speed-usage.json").read_bytes(), before)
        self.assertEqual(net.read_json(self.d/"paths.json"), {})
        selector.main(["", "boost-limits", str(self.d), "2", "40960"])
        self.assertEqual(speed.settings(self.d), self.cfg)

    def test_limits_reject_invalid_and_disabled(self):
        for args in (["3", "40960"], ["8", "0"], ["4", "none"], ["2"]):
            with self.assertRaises(ValueError):
                selector.main(["", "boost-limits", str(self.d), *args])
            self.assertEqual(speed.settings(self.d), self.cfg)
        self.config(boost=False)
        with self.assertRaises(ValueError):
            selector.main(["", "boost-limits", str(self.d), "8", "95367"])

    def test_dual_group_stays_and_renews(self):
        ip1, ip2 = "104.16.0.7", "104.16.0.8"
        routes = [dict(ip=ip1, mbps=283.08), dict(ip=ip2, mbps=223.503)]
        plan = paths.plan(self.d, self.p, routes, 3600, "active")
        selector.save(self.d/"paths.json", plan)
        async def trial(d, p, ip, cfg):
            self.assertEqual(cfg["streams"], 2)
            return sample(180.372 if ip == ip1 else 138.124)
        rows = [dict(ip=ip1, ms=1387.03), dict(ip=ip2, ms=1376.57)]
        with patch.object(selector, "collect", return_value=(rows, dict(pool=[ip1, ip2]))), \
             patch.object(selector, "trial", trial), \
             patch.object(selector, "measure", return_value=sample(249.371)) as bench:
            selector.evaluate(self.d, self.p, self.cfg, "", "optimize")
        r = net.read_json(self.d/"speed-report.json")
        self.assertEqual((r["status"], r["threshold_mbps"]), ("keep", 269.321))
        self.assertTrue(r["renewed"] and r["redundant"])
        self.assertEqual(bench.call_count, 1)
        self.assertEqual(net.read_json(self.d/"paths.json")["routes"], routes)

    def test_dual_calibration_and_cap_change(self):
        self.config(streams=8)
        report = dict(action="rank")
        with patch.object(selector, "measure", side_effect=[sample(290),sample(230),sample(220)]) as m:
            selected = selector.baseline(self.d, self.p, self.cfg, report, selector.Budget(self.d,self.cfg))
        self.assertEqual([c.args[0]["streams"] for c in m.call_args_list], [2,4,8])
        self.assertEqual(selected["streams"], 2)
        self.assertEqual(selector.concurrency(self.d, self.p["host"], self.cfg, A), 2)
        self.config(streams=4)
        self.assertIsNone(selector.concurrency(self.d, self.p["host"], self.cfg, A))
        with patch.object(selector, "measure", side_effect=[sample(210),sample(310)]) as m:
            selected = selector.baseline(self.d, self.p, self.cfg, report, selector.Budget(self.d,self.cfg))
        self.assertEqual([c.args[0]["streams"] for c in m.call_args_list], [2,4])
        self.assertEqual(selected["streams"], 4)

    def test_low_budget_skips_calibration(self):
        self.config(streams=8, daily_mib=10000)
        report = dict(action="rank")
        with patch.object(selector, "measure", return_value=sample(250)) as m:
            selector.baseline(self.d, self.p, self.cfg, report, selector.Budget(self.d,self.cfg))
        self.assertEqual(m.call_count, 1)
        self.assertIn("预算", report["parallel_note"])

    def test_recheck_same_site_rate(self):
        now = int(time.time())
        with patch.object(smart, "measure", side_effect=[sample(108.059), sample(240.297)]):
            self.assertEqual(smart.poll(self.d, self.p, self.cfg, now+3600), "hold")
        r = net.read_json(self.d/"smart-state.json")
        self.assertEqual((r["low"], r["rate"]), (0, 240.297))

    def test_already_cooling_skips_and_preserves_report(self):
        stations.block(self.d, self.cfg, A, ValueError("HTTP 429 retry=900"))
        selector.save(self.d/"speed-report.json", {"foo":"bar"})
        r, calls = self.simulate([sample(500), sample(80), sample(249)])
        self.assertEqual(calls, [(B,2,True), (B,1,False), (B,2,False)])
        self.assertEqual(r["skipped"], ["vpn.example.com"])
        self.assertEqual(r["reserved_mib"], 3)
        self.assertEqual(net.read_json(self.d/"speed-report.json"), {"foo":"bar"})

    def test_rebase_after_partial_429(self):
        self.config(backup_urls=["https://VPN.example.com/extra", B])
        r, calls = self.simulate([sample(981), ValueError("HTTP 429 retry=900"),
                                  sample(301), sample(90), sample(257)])
        self.assertEqual(calls, [(A,2,True),(A,1,False),(B,2,True),(B,1,False),(B,2,False)])
        self.assertEqual(r["tests"]["客户端直连"]["mbps"], 301)
        self.assertEqual(r["attempts"][0]["tests"]["客户端直连"]["mbps"], 981)
        self.assertEqual({x["station"] for x in r["tests"].values()}, {stations.token(B)})
        self.assertEqual(r["reserved_mib"], 68)
        self.assertTrue(r["complete"])
        self.assertEqual(stations.available(self.d, self.cfg), [B])

    def test_all_cooling_no_download_or_charge(self):
        for url in (A,B):
            stations.block(self.d, self.cfg, url, ValueError("HTTP 503 retry=600"))
        r, calls = self.simulate([], failure=True)
        self.assertFalse(calls)
        self.assertEqual(r["reserved_mib"], 0)
        self.assertFalse(r["complete"])
        self.assertFalse((self.d/"speed-usage.json").exists())

    def test_no_valid_group_no_inference(self):
        r, _ = self.simulate([sample(950), sample(90), ValueError("HTTP 503 retry=600"),
                              TimeoutError(), sample(123), sample(900)], failure=True)
        self.assertFalse(r["complete"])
        self.assertIn("没有完整", r["hints"][0])
        self.assertEqual(len(r["attempts"]), 2)

    def test_budget_before_retry(self):
        self.config(daily_mib=180)
        r, calls = self.simulate([ValueError("HTTP 429 retry=900")], failure=True)
        self.assertEqual(calls, [(A,2,True)])
        self.assertEqual(r["budget_left_mib"], 116)
        self.assertEqual(r["reserved_mib"], 64)

    def test_stay_on_recent_valid_station(self):
        self.config(streams=8)
        selector.save(self.d/"speed-report.json", dict(host=self.p["host"], time=int(time.time()),
                      baseline=sample(222), station=stations.token(B), status="keep",
                      network=self.cfg["network_label"]))
        r, calls = self.simulate(list(map(sample, [510, 103, 230, 300, 271])), sustained=True)
        self.assertEqual(calls, [(B,8,True),(B,1,False),(B,2,False),(B,4,False),(B,8,False)])
        self.assertIn("4 路 300 Mbps", " ".join(r["hints"]))
        self.assertEqual(r["per_test_mib"], 512)
        self.assertFalse((self.d/"concurrency.json").exists())

    def test_optional_same_host_skipped_after_refusal(self):
        self.config(upload_url="https://vpn.example.com/up", peer_url="https://vpn.example.com/peer")
        with patch.object(perf, "upload") as up:
            r, calls = self.simulate([ValueError("HTTP 429 retry=900"), sample(300), sample(90),
                                      sample(210)], failure=True)
            up.assert_not_called()
        self.assertEqual(len(calls), 4)
        self.assertIn("冷却", r["tests"]["两端直连"]["error"])

    def test_server_direct_only(self):
        server = net.read_json(ROOT/"server/profile.json")
        selector.save(self.d/"current/profile.json", server)
        r, calls = self.simulate([sample(480)], sustained=True)
        self.assertEqual(calls, [(A,2,True)])
        self.assertEqual(set(r["tests"]), {"VPS 出口"})

    def test_throttle_precedence(self):
        futures = [Future() for _ in range(3)]
        for f, err in zip(futures, [TimeoutError(), ValueError("HTTP 503 retry=60"),
                                    ValueError("HTTP 429 retry=900")]):
            f.set_exception(err)
        meter = speed.Meter(15)
        with self.assertRaisesRegex(ValueError, "HTTP 429 retry=900"):
            speed.gather(futures, meter)
        self.assertTrue(meter.cancelled)

    def test_ipv6_query_is_local_only(self):
        failed = [dict(ip="2606:4700::6", stage="TCP", errno=errno.ENETUNREACH)]
        with patch.object(pool.subprocess, "run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = json.dumps([])
            msg = pool.ipv6_diagnosis(failed)
            self.assertEqual(run.call_args.args[0], ["ip", "-6", "-j", "route", "get", "2606:4700::6"])
            self.assertIn("地址数 0", msg[0])
            self.assertIn("查询成功", msg[1])
            run.return_value.returncode = 2
            self.assertIn("查询失败", pool.ipv6_diagnosis(failed)[0])
            self.assertEqual(pool.ipv6_diagnosis([dict(failed[0], stage="TLS")]), [])

    def test_real_tls_refusal_then_socks_download(self):
        # Only redirect TCP dialing. The SOCKS negotiation, TLS, HTTP, Range,
        # station cooling, reservations and report generation run unchanged.
        self.config(streams=2, final_mib=16)
        cert = ROOT/"server"
        server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server.load_cert_chain(str(cert/"origin.pem"), str(cert/"origin.key"))
        ctx = ssl.create_default_context(cafile=str(cert/"origin-ca.pem"))
        seen = []
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *unused):
                pass
            def do_GET(self):
                host = self.headers["Host"]
                seen.append((host, self.client_address[0]))
                if host == "vpn.example.com":
                    self.send_response(429)
                    self.send_header("Retry-After", "1200")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                size = int(self.headers["Range"].split("-")[1])+1
                self.send_response(206)
                self.send_header("Content-Length", str(size))
                self.send_header("Content-Range", f"bytes 0-{size-1}/16777216")
                self.end_headers()
                self.wfile.write(b"a"*size)
        class Accept(socketserver.BaseRequestHandler):
            def handle(self):
                raw = self.request
                if raw.recv(1, socket.MSG_PEEK) == b"\x05":
                    if speed.exact(raw, 3) != bytes([5,1,0]):
                        return
                    raw.sendall(bytes([5,0]))
                    header = speed.exact(raw, 5)
                    if header[:4] != bytes([5,1,0,3]):
                        return
                    host = speed.exact(raw, header[4]+2)[:-2].decode()
                    raw.sendall(bytes([5,0,0,1])+b"\x00"*6)
                else:
                    host = "direct"
                with server.wrap_socket(raw, server_side=True) as tls:
                    try:
                        Handler(tls, (host,0), self.server)
                    except (BrokenPipeError, ConnectionResetError):
                        # A concurrent 429 cancels its sibling request. The
                        # success and payload assertions below still apply.
                        if host != "direct":
                            raise
        dial = socket.create_connection
        with socketserver.ThreadingTCPServer(("127.0.0.1",0), Accept) as srv:
            task = threading.Thread(target=srv.serve_forever,daemon=True)
            task.start()
            try:
                with patch.object(ssl, "create_default_context", return_value=ctx), \
                     patch.object(socket, "create_connection", side_effect=lambda *a: dial(srv.server_address,5)):
                    perf.run(self.d, sustained=True)
            finally:
                srv.shutdown()
                task.join()
        report = net.read_json(self.report)
        self.assertTrue(report["complete"])
        self.assertEqual(report["site"], "backup.example.com")
        self.assertEqual(report["reserved_mib"], 64)
        for result in report["tests"].values():
            self.assertGreater(result["first_headers_ms"], 0)
            self.assertGreater(result["wall_mbps"], 0)
            self.assertLessEqual(result["wall_mbps"], result["mbps"])
        self.assertEqual(seen.count(("backup.example.com","backup.example.com")),3)
        hold = stations.state(self.d)[stations.token(A)]
        self.assertEqual(hold["reason"], 429)
        self.assertGreater(hold["until"] - time.time(), 1180)


unittest.main(verbosity=2)
