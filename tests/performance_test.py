"""Offline policy, timing, routing and diagnostic tests."""
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))

import paths
import perf
import selector
import speed
from net import read_json


class Perf(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.d = Path(folder.name)
        (self.d / "current").mkdir()
        self.p = dict(host="vpn.example.com", edge="104.16.0.1", role="client", proto="wss")
        self.routes = [dict(ip="104.16.0.2", mbps=900), dict(ip="104.16.0.3", mbps=450)]
        self.cfg = speed.settings(self.d)

    def plan(self, routes, token="new", age=120, file="paths.json"):
        obj = paths.plan(self.d, self.p, routes, age, token)
        selector.save(self.d / file, obj)

    def test_trial_expiry_and_generation(self):
        self.plan(self.routes[:1], "old")
        self.plan(self.routes, "new", -1, "paths.pending")
        self.assertEqual(paths.active(self.d, self.p["host"], "current")["id"], "old")
        self.assertIsNone(paths.active(self.d, "other.example.com", "current"))
        self.assertIsNone(paths.active(self.d, self.p["host"], "changed"))

    def test_bad_routes_ignored(self):
        self.plan([dict(ip="127.0.0.1", mbps=10)])
        router = paths.Router(self.d, self.p, 0)
        self.assertEqual(router.choices(), [self.p["edge"]])

    def test_weighting_cooldown_and_readmission(self):
        self.plan(self.routes)
        router = paths.Router(self.d, self.p, 0)
        a, b = [r["ip"] for r in self.routes]
        sequence = [router.choices()[0] for _ in range(30)]
        self.assertEqual(sequence.count(a), 20)
        router.failed(a)
        self.assertEqual(router.choices()[0], b)
        router.hold[a] = 0
        self.assertIn(a, router.choices())
        router.sample(a, 1048576, 1)
        self.assertLess(router.live[a], 15)

    def test_switch_preserves_existing_stream_count(self):
        self.plan(self.routes)
        router = paths.Router(self.d, self.p, 0)
        ip = router.choices()[0]
        router.begin(ip)
        self.plan(self.routes[1:], "next")
        self.assertNotEqual(ip, router.choices()[0])
        self.assertEqual(router.load[ip], 1)
        router.finish(ip)
        self.assertFalse(router.load)

    def test_gain(self):
        self.assertFalse(selector.improved(100, 100, 0))
        self.assertFalse(selector.improved(109.99, 100, 10))
        self.assertTrue(selector.improved(110, 100, 10))
        self.assertTrue(selector.improved(1, 0, 10))

    def test_meter_idle_seconds_and_peak(self):
        meter = speed.Meter(3)
        meter.begin(100)
        with patch("time.monotonic", side_effect=[100.5, 103]):
            meter.add(1000000, "a")
            meter.add(2000000, "b")
        r = meter.summary()
        self.assertEqual(r["per_second"], [8, 0, 16])
        self.assertEqual((r["mbps"], r["min_mbps"], r["peak_mbps"]), (8, 0, 16))
        self.assertTrue(r["complete"])

    def test_meter_repeats_and_honours_cap(self):
        urls = ["https://lab.example.com/a", "https://lab.example.com/b"]
        cfg = dict(self.cfg, urls=urls, final_seconds=30, final_mib=16,
                   streams=2, sample_mib=4)
        seen = []
        def single(url, limit, ctx, **kw):
            meter = kw["meter"]
            meter.begin(time.monotonic()-.3)
            meter.add(limit, url)
            seen.append(url)
            return 0, 1, limit
        with patch.object(speed, "download", single):
            r = speed.measure(cfg)
        self.assertEqual(r["bytes"], 16*speed.MIB)
        self.assertEqual(len(seen), 8)
        self.assertEqual(set(seen), set(urls))
        self.assertFalse(r["complete"])

    def test_turbo_roundtrip(self):
        orig = dict(self.cfg, doh=False, url="https://files.example.com/a",
                    feed="https://files.example.com/list.json", lanes=2)
        selector.save(self.d/"speed.json", orig)
        selector.save(self.d/"current/profile.json", self.p)
        with patch.object(selector, "validate", return_value=self.p):
            selector.main(["", "turbo", str(self.d)])
            cfg = speed.settings(self.d)
            for key in ("feed", "url", "doh", "lanes"):
                self.assertEqual(cfg[key], orig[key])
            self.assertEqual(cfg["handshake_workers"], 32)
            self.assertEqual(speed.allowance(cfg), 4096)
            self.assertEqual(speed.allowance(speed.quick(cfg)), 64)
            selector.main(["", "normal", str(self.d)])
            self.assertEqual(speed.settings(self.d), orig)

    def test_quick_results_cannot_win_without_final(self):
        cfg = dict(self.cfg, **speed.TURBO)
        rows = [dict(ms=i, ip="104.16.0."+str(i)) for i in range(2, 5)]
        async def trial(d, p, ip, job):
            i = int(ip[-1])
            val = (100*i if not job["final_seconds"] else 900-i*50)
            return dict(mbps=val, bytes=4*speed.MIB)
        stats = {"pool": [r["ip"] for r in rows]}
        with patch.object(selector, "collect", return_value=(rows, stats)), \
             patch.object(selector, "trial", trial), \
             patch.object(selector, "measure", return_value=dict(mbps=500, bytes=speed.MIB)):
            selector.assess(self.d, self.p, cfg, "", "rank")
        result = read_json(self.d/"speed-report.json")
        self.assertEqual(result["winner"], "104.16.0.3")
        self.assertEqual((len(result["quick"]), len(result["tested"])), (3, 2))
        self.assertEqual(result["reserved_mib"], 4096*3+64*3)

    def test_live_reject_and_preserve_old(self):
        self.plan(self.routes[:1], "old")
        cfg = dict(self.cfg, lanes=2, min_gain_pct=10)
        report = dict(tested=self.routes, baseline=dict(mbps=800), target_mbps=1000)
        def weaker(job):
            plan = read_json(self.d / "paths.pending")
            selector.save(self.d / "bridge-0.json", dict(plan=plan["id"], assigned={self.routes[0]["ip"]: 1}))
            return dict(mbps=830, bytes=1048576)
        with patch.object(selector, "measure", weaker):
            selector.live_switch(self.d, self.p, cfg, report, selector.Budget(self.d,cfg), self.routes[0], True)
        self.assertEqual(report["status"], "rejected")
        self.assertEqual(read_json(self.d/"paths.json")["id"], "old")
        self.assertFalse((self.d/"paths.pending").exists())

    def test_diagnostics(self):
        a = dict(time=1, cores={"cpu0":(100, 30)}, tcp=dict(OutSegs=100, RetransSegs=0),
                 threads={("tls","1","0"):0})
        b = dict(time=3, cores={"cpu0":(300, 50)}, tcp=dict(OutSegs=1100, RetransSegs=20),
                 threads={("tls","1","0"):1.9})
        data = perf.delta(a,b)
        self.assertEqual(data["peak_core_pct"], 90)
        self.assertEqual(data["retrans_pct"], 2)
        msg = perf.analyse({"隧道八路":dict(mbps=900, counters=data)}, 1000)
        self.assertIn("TLS", " ".join(msg))

    def test_invalid_limits(self):
        for item in [{"lanes":3}, {"urls":["http://bad.example.com/"]}, {"handshake_workers":33},
                     {"final_seconds":6}, {"min_gain_pct":-1}, {"peer_url":"http://bad.example.com/"}]:
            with self.assertRaises(ValueError):
                speed.validate_settings(item)


unittest.main(verbosity=2)
