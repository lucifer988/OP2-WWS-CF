"""No public DNS or benchmark requests during these tests."""
import io
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import net
import pool
import selector
import speed


def result(mbps):
    return {"mbps": mbps, "bytes": 4 * speed.MIB, "samples": []}


class TestSpeed(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = Path(tmp.name)
        self.p = dict(host="vpn.example.com", port=443, edge="104.16.0.1",
                      proto="wss", role="client", mode="direct")
        self.cfg = speed.settings(self.d)
        self.rows = [{"ip": f"104.16.0.{i}", "ms": i} for i in range(1, 5)]
        self.report = self.d / "speed-report.json"

    def run_round(self, baseline, speeds, action="optimize"):
        def collect(*args):
            return self.rows, {"pool": [r["ip"] for r in self.rows]}

        async def trial(d, p, ip, cfg):
            val = speeds[ip]
            if val is None:
                raise OSError("timeout")
            return result(val)

        with patch.object(selector, "collect", collect), patch.object(selector, "trial", trial), \
             patch.object(selector, "measure", return_value=result(baseline)) as current:
            selector.assess(self.d, self.p, self.cfg, "", action)
            self.assertEqual(current.call_count, int(action != "failover"))
        return net.read_json(self.report)

    def compare(self, baseline=502, action="optimize"):
        return self.run_round(baseline, {"104.16.0.2": 600, "104.16.0.3": None,
                                         "104.16.0.4": 925}, action)

    def test_best_below_target_and_failed_candidate(self):
        r = self.compare()
        self.assertEqual((r["winner"], r["status"]), ("104.16.0.4", "pending"))
        self.assertEqual(len(r["errors"]), 1)
        self.assertEqual(r["budget_left_mib"], 4096 - 4 * 128)
        with patch.object(selector, "measure", return_value=result(915)):
            selector.confirm(self.d, dict(self.p, edge=r["winner"]), self.cfg)
        r = net.read_json(self.report)
        self.assertEqual((r["status"], r["next_seconds"]), ("verified", 14063))

    def test_rank_only(self):
        self.assertEqual(self.compare(action="rank")["status"], "recommended")

    def test_target_is_not_an_upper_bound(self):
        r = self.run_round(1050, {"104.16.0.2": 1120, "104.16.0.3": 1200, "104.16.0.4": 1080})
        self.assertEqual(r["winner"], "104.16.0.3")
        self.assertEqual(r["next_seconds"], 21600)

    def test_keep_current_when_equal_or_slower(self):
        self.assertEqual(self.compare(925)["status"], "keep")
        self.assertEqual(self.compare(1300)["winner"], "")

    def test_post_switch_rejection(self):
        r = self.compare()
        with patch.object(selector, "measure", return_value=result(501)):
            with self.assertRaises(ValueError):
                selector.confirm(self.d, dict(self.p, edge=r["winner"]), self.cfg)
        self.assertEqual(net.read_json(self.report)["status"], "rejected")

    def test_no_scores_no_switch(self):
        with self.assertRaises(ValueError):
            self.run_round(130, {row["ip"]: None for row in self.rows})
        self.assertEqual(net.read_json(self.report)["winner"], "")

    def test_failover_omits_failed_baseline(self):
        self.assertEqual(self.compare(action="failover")["winner"], "104.16.0.4")

    def test_budget_reserves_confirmation(self):
        self.cfg["daily_mib"] = 384
        r = self.compare()
        self.assertTrue(r["limited"])
        self.assertEqual(len(r["tested"]), 1)
        b = selector.Budget(self.d, self.cfg)
        b.reserve()
        with self.assertRaises(ValueError):
            b.reserve()
        with patch.object(time, "time", return_value=time.time()+25*3600):
            self.assertEqual(selector.Budget(self.d, self.cfg).left(), 384)

    def test_parallel_measurements_use_wall_time_and_decimal_mbps(self):
        r = speed.goodput([(0, 0.75, 60_000_000), (0.2, 1, 65_000_000)])
        self.assertEqual(r["mbps"], 1000)
        self.assertEqual(r["bytes"], 125_000_000)

    def test_more_than_32_and_rotation(self):
        ips = [f"104.16.{i//256}.{i%256}" for i in range(512)]
        self.assertEqual(len(net.candidates(self.p, [], ips, [])), 512)
        seen, pos = set(), 0
        for _ in range(9):
            window, pos = pool.rotate(ips, self.p["edge"], 64, pos)
            self.assertEqual(len(set(window)), 64)
            self.assertEqual(window[0], self.p["edge"])
            seen.update(window)
        self.assertEqual(seen, set(ips))
        with self.assertRaises(ValueError):
            net.candidates(self.p, [], ips + ["104.16.2.1"], [])

    def test_exploration_includes_high_latency(self):
        history = {"104.16.0.2": 50, "104.16.0.3": 30}
        items = pool.shortlist(self.rows, self.p["edge"], 2, history)
        self.assertEqual(items, [self.rows[1], self.rows[3]])

    def test_discovery_merges_and_filters(self):
        host = self.p["host"]
        feed = dict(host=host, expires=int(time.time())+60, ipv4=["104.16.0.2", "127.0.0.1"])
        self.cfg["feed"] = "https://list.example.com/edges.json"
        (self.d / "candidates.txt").write_text("104.16.0.2 # ok\n104.16.0.4 192.168.0.1\n")
        def source(url):
            if url == self.cfg["feed"]:
                return feed
            return {"Status": 0, "Answer": [
                {"type": 1, "name": host+".", "data": "104.16.0.3"},
                {"type": 1, "name": "other.", "data": "104.16.0.5"}]}
        with patch.object(pool, "get_json", source), patch.object(pool.socket, "getaddrinfo", return_value=[]):
            ips, counts = pool.discover(self.d, self.p, "", self.cfg)
        self.assertEqual(ips, [r["ip"] for r in self.rows])
        self.assertEqual(counts["google"], 1)
        for invalid in (dict(feed, expires=0), dict(feed, host="other.example.com")):
            with self.assertRaises(ValueError):
                pool.feed_answer(invalid, host)

    def test_dns_follows_only_the_alias_chain(self):
        answers = [{"name": self.p["host"], "type": 5, "data": "edge.example.com."},
                   {"name": "edge.example.com.", "type": 1, "data": "104.16.0.9"},
                   {"name": "another.example.com.", "type": 1, "data": "104.16.0.8"}]
        self.assertEqual(pool.dns_answer({"Status": 0, "Answer": answers}, self.p["host"]),
                         ["104.16.0.9"])
        answers[0]["data"] = self.p["host"]
        with self.assertRaises(ValueError):
            pool.dns_answer({"Status": 0, "Answer": answers}, self.p["host"])

    def test_download_over_socks_and_invalid_responses(self):
        ctx = MagicMock()
        tls = ctx.wrap_socket.return_value.__enter__.return_value
        def download(response):
            tls.makefile.return_value = io.BytesIO(b"HTTP/1.1 " + response + b"\r\n\r\n0123456789")
            return speed.download("https://speed.example.com/file", 10, ctx)

        with patch.object(speed, "socks") as socks:
            self.assertEqual(download(b"206 OK\r\nContent-Range: bytes 0-9/512")[2], 10)
            socks.assert_called_once_with("speed.example.com", 443)
            self.assertIn(b"Range: bytes=0-9", tls.sendall.call_args.args[0])
            for response in [b"302 Redirect", b"403 Denied", b"200 OK\r\nContent-Length: 5",
                             b"200 OK\r\nContent-Encoding: gzip", b"200 OK\r\nContent-Type: text/html",
                             b"206 OK\r\nContent-Range: bytes 5-14/100"]:
                with self.assertRaises(ValueError):
                    download(response)

    def test_exhausted_budget_preserves_last_report(self):
        self.cfg["daily_mib"] = 128
        self.run_round(900, {}, action="speed")
        before = self.report.read_bytes()
        with self.assertRaises(ValueError):
            self.compare()
        self.assertEqual(before, self.report.read_bytes())

    def test_config_errors(self):
        for cfg in ({"samples": True}, {"streams": 0}, {"url": "http://vpn.example.com/"},
                    {"feed": "https://a:b@vpn.example.com/"}, {"daily_mib": 0}, {"unknown": 100}):
            (self.d / "speed.json").write_text(json.dumps(cfg))
            with self.assertRaises(ValueError):
                speed.settings(self.d)


unittest.main(verbosity=2)
