"""Peak-hour selection tests. No public connection or installed manager required."""
import errno
import io
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "lib"))
import net
import paths
import pool
import selector
import smart
import speed
import stations

ROOT = Path(sys.argv.pop(1))
A, B, C, D = ["104.16.0." + str(i) for i in range(1, 5)]
V6 = "2606:4700::6"
URL = "https://bench.example.com/file"
ALT = "https://backup.example.com/file"


def rate(n, size=1):
    return dict(mbps=n, bytes=size*speed.MIB, seconds=15)


class Peak(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.d = Path(folder.name)
        (self.d/"current").mkdir()
        self.p = net.read_json(ROOT/"client/profile.json")
        self.p.update(edge=A)
        selector.save(self.d/"current/profile.json", self.p)
        self.cfg = dict(speed.DEFAULT, **speed.PEAK, lanes=4, url=URL)
        self.now = 20000*86400 + 11*3600  # UTC+8 19:00
        self.state = self.d/"smart-state.json"
        self.report = self.d/"speed-report.json"
        self.config = self.d/"speed.json"
        self.plan = self.d/"paths.json"

    def command(self, name, *args):
        selector.main(["selector", name, str(self.d), *args])

    def test_settings_and_quick_worker(self):
        self.assertFalse(speed.settings(self.d)["peak"])
        for invalid in (dict(peak=True), dict(peak="yes"), dict(peak=True, boost=True)):
            with self.assertRaises(ValueError):
                speed.validate_settings(invalid)
        cfg = speed.validate_settings(self.cfg)
        self.assertEqual(speed.validate_settings(speed.quick(cfg))["final_seconds"], 0)
        self.assertEqual((cfg["finalists"], cfg["streams"], cfg["daily_mib"]), (8, 8, 1048576))

    def test_existing_boost_roundtrip(self):
        old = dict(smart=True, boost=True, lanes=2, daily_mib=40960, url=URL, doh=False,
                   network_label="home", entry_hosts=["edge.example.com"], utc_offset=7,
                   peak_start=17, backup_urls=[ALT], target_mbps=750)
        selector.save(self.config, old)
        selector.save(self.d/"speed.before-boost.json", {"streams": 2})
        selector.Budget(self.d, speed.settings(self.d)).reserve(19449)
        self.command("peak")
        self.command("boost-limits", "4", "90000")
        self.command("peak")
        cfg = speed.settings(self.d)
        self.assertEqual((cfg["lanes"], cfg["streams"]), (4,8))
        self.assertEqual(selector.Budget(self.d, cfg).left(), 1048576-19449)
        for key in ("entry_hosts", "utc_offset", "peak_start", "network_label", "target_mbps",
                    "doh", "backup_urls", "url"):
            self.assertEqual(cfg[key], old[key])
        for mode in ("boost-off", "boost", "smart-off", "normal"):
            with self.assertRaisesRegex(ValueError, "peak-off"):
                self.command(mode)
        self.command("peak-off")
        self.assertEqual(net.read_json(self.config), old)
        self.assertEqual(selector.Budget(self.d, speed.settings(self.d)).left(), 40960-19449)
        self.assertEqual(net.read_json(self.d/"speed.before-boost.json"), {"streams":2})

    def test_single_path_and_status(self):
        self.command("peak")
        self.assertEqual(speed.settings(self.d)["lanes"], 1)
        out = io.StringIO()
        with redirect_stdout(out):
            smart.status(self.d, False)
        self.assertIn("高峰加速已开启", out.getvalue())
        self.assertNotIn("与预设不同", out.getvalue())
        self.command("peak-off")
        self.assertEqual(speed.settings(self.d), speed.DEFAULT)

    def test_two_dns_views_and_no_out_of_range(self):
        checks = []
        def query(url, via_proxy=False):
            checks.append((url, via_proxy))
            answer = []
            if url.endswith("=A"):
                ip = C if via_proxy else B
                answer = [dict(type=1, name=self.p["host"], data=x) for x in (ip, A, "8.8.8.8")]
            return {"Status":0, "Answer":answer}
        scope = self.d/"scope.json"
        selector.save(scope, dict(ipv4_cidrs=["104.16.0.0/13"]))
        with patch.object(pool, "get_json", query), patch.object(socket, "getaddrinfo", return_value=[]):
            ips, counts = pool.discover(self.d, self.p, scope, self.cfg)
            self.assertEqual(set(ips), {A,B,C})
            self.assertEqual(len(checks), 12)
            self.assertIn("google-socks", counts)
            trace = net.read_json(self.d/"discovery.json")
            self.assertEqual((trace["supplied"], trace["duplicates"], trace["filtered"]), (13,6,4))
            checks.clear()
            ips, _ = pool.discover(self.d, self.p, scope, dict(self.cfg, doh=False))
            self.assertEqual((ips, checks), ([A], []))
            ips, _ = pool.discover(self.d, self.p, scope, dict(self.cfg, proxy_fallback=False))
            self.assertEqual(set(ips), {A,B})
            self.assertFalse(any(via for _,via in checks))

    def test_four_to_two_explained(self):
        def fake(p, ip, tls_context, timing):
            timing.update(stage="TCP")
            if ":" in ip:
                raise OSError(errno.ENETUNREACH, "no route")
            return 30
        dns = [(0,0,0,0,(ip,443)) for ip in (A,B,V6,"2606:4700::7")]
        with patch.object(pool, "probe", fake), patch.object(socket, "getaddrinfo", return_value=dns):
            rows, stats = pool.collect(self.d, dict(self.p,mode="direct"), "", dict(self.cfg,doh=False), A)
        self.assertEqual([r["ip"] for r in rows], [A,B])
        self.assertEqual((stats["discovered"], stats["passed_wss"]), (4,2))
        notes = " ".join(stats["notes"])
        self.assertIn("TCP 2 个", notes)
        self.assertIn("2 个报告不可达", notes)
        self.assertNotIn("只有 2 个有效地址", notes)

    def test_repeated_sources_explained(self):
        dns = [(0,0,0,0,(ip,443)) for ip in (A,B,B,A)]
        with patch.object(pool, "probe", return_value=20), patch.object(socket, "getaddrinfo", return_value=dns):
            rows, stats = pool.collect(self.d, dict(self.p,mode="direct"), "", dict(self.cfg,doh=False), A)
        self.assertEqual([r["ip"] for r in rows], [A,B])
        self.assertIn("重复 3 条", stats["notes"][0])
        self.assertIn("只有 2 个有效地址", stats["notes"][1])

    def poll(self, *readings):
        with patch.object(time, "time", return_value=self.now), \
             patch.object(smart, "measure", side_effect=readings) as measure:
            action = smart.poll(self.d, self.p, self.cfg, self.now+3600)
            self.jobs = [call.args[0] for call in measure.call_args_list]
            return action, net.read_json(self.state)

    def reference(self, load=0):
        selector.save(self.report, dict(host=self.p["host"], station=stations.token(URL),
                      network="default", streams=8, status="keep", time=self.now-90, baseline=rate(800)))
        selector.save(self.state, dict(host=self.p["host"], network="default", low=0,
                                      checked=self.now-60, counters={"44":0}))
        selector.save(self.d/"bridge-0.json", dict(pid=44, time=self.now, down_bytes=load*7500000))

    def test_early_trigger_while_downloading_and_cooldown(self):
        self.reference(300)
        action, state = self.poll(rate(540), rate(575))
        self.assertEqual((action, state["traffic_mbps"]), ("optimize",300))
        self.assertEqual([job["final_seconds"] for job in self.jobs], [0,7])
        self.assertEqual([speed.allowance(job) for job in self.jobs], [128,512])
        self.assertEqual(state["urgent_after"], self.now+300)
        self.now += 120
        action, state = self.poll(rate(545), rate(532))
        self.assertEqual(action, "hold")
        self.assertIn("冷却", state["reason"])

    def test_rebound_and_threshold(self):
        self.reference()
        action, state = self.poll(rate(450), rate(780))
        self.assertEqual((action, state["low"], state["next_probe"]), ("hold",0,self.now+120))
        self.now += 120
        action, state = self.poll(rate(600))
        self.assertEqual((action, len(self.jobs)), ("hold",1))

    def test_near_target_passive_load(self):
        self.reference(900)
        action, state = self.poll()
        self.assertEqual((action, len(self.jobs)), ("hold",0))
        self.assertIn("850 Mbps", state["reason"])

    def test_different_station_cannot_confirm_relative_drop(self):
        self.reference()
        self.cfg["backup_urls"] = [ALT]
        action, state = self.poll(rate(480), ValueError("HTTP 429 retry=300"), rate(510))
        self.assertEqual(action, "hold")
        self.assertNotEqual(state["probe"]["token"], state["confirmation"]["token"])
        self.assertEqual(state["probe_charge_mib"], 514)

    def test_confirmation_budget(self):
        self.reference()
        self.cfg["daily_mib"] = 600
        action, state = self.poll(rate(400,128))
        self.assertEqual((action, len(self.jobs), state["budget_left_mib"]), ("hold",1,472))
        self.assertIn("预算不足", state["reason"])

    def test_intervals(self):
        for hr, light, full in [(9,300,2700), (10,120,900), (15,120,900), (16,300,2700)]:
            now = self.now-11*3600+hr*3600
            with patch.object(time, "time", return_value=now):
                self.assertEqual(smart.delay(600, self.cfg, smart.peak(now,self.cfg)), light)
                self.assertEqual(selector.interval(self.cfg, 600), full)
        budget = selector.Budget(self.d, self.cfg)
        budget.reserve(22000)
        report = dict(action="optimize", next_seconds=900)
        budget.update(report)
        self.assertGreater(report["next_seconds"], 2000)

    def compare(self, rates, baseline=800, action="rank", elapsed=2, measure=None):
        rows = [dict(ip=ip, ms=i) for i,ip in enumerate(rates)]
        async def trial(d, p, ip, cfg):
            speed.validate_settings(cfg)
            return rate(rates[ip])
        def bench(cfg):
            return rate(baseline)
        with patch.object(selector, "collect", return_value=(rows, {"pool":list(rates)})), \
             patch.object(selector, "trial", trial), patch.object(selector, "measure", measure or bench), \
             patch.object(selector, "time", wraps=time) as clock:
            clock.monotonic.side_effect = [0,elapsed]
            selector.assess(self.d, self.p, self.cfg, "", action)
        return net.read_json(self.report, 262144)

    def test_slow_starters_reach_sustained_test(self):
        rates = {"104.16.0."+str(i): 600-i for i in range(2,14)}
        all_tested = set()
        for _ in range(3):
            report = self.compare(rates)
            self.assertEqual((report["shortlisted"],len(report["quick"]),len(report["tested"])),(12,12,8))
            self.assertEqual(len(report["rotation"]), 2)
            all_tested.update(r["ip"] for r in report["tested"])
        self.assertEqual(all_tested, set(rates))
        self.assertFalse(self.plan.exists())

    def install_dual(self):
        routes = [dict(ip=A, mbps=310),dict(ip=B, mbps=300)]
        selector.save(self.plan, paths.plan(self.d, self.p, routes, 3600, "old"))

    def route_test(self, scores, partial=False):
        def bench(cfg):
            pending = self.d/"paths.pending"
            if not pending.exists():
                return rate(400)
            obj = net.read_json(pending)
            ips = tuple(r["ip"] for r in obj["routes"])
            selector.save(self.d/"bridge-0.json", dict(plan=obj["id"], assigned={ip:1 for ip in ips},
                          upgraded=list(ips[:1] if partial else ips)))
            return rate(scores[ips])
        return bench

    def test_alternative_pair_can_beat_both_leaders_and_full_group(self):
        self.install_dual()
        scores = {(A,B,C):410, (A,C):580, (B,C):445}
        r = self.compare({A:310,B:300,C:280}, action="optimize", measure=self.route_test(scores))
        self.assertEqual((r["status"], r["gain_pct"]), ("live",45))
        self.assertEqual([x["ip"] for x in net.read_json(self.plan)["routes"]],[A,C])
        self.assertFalse((self.d/"paths.pending").exists())
        self.assertEqual(len(r["route_checks"]), 3)
        out = subprocess.check_output(["bash", "-ec",
            'source lib/edge.sh; D=$1; value() { echo example; }; show_results', "test", str(self.d)],
            cwd=BASE, text=True)
        self.assertIn(A+" + "+C, out)
        self.assertIn("提升 45", out)

    def test_partial_coverage_never_commits(self):
        self.install_dual()
        self.cfg["lanes"] = 2
        r = self.compare({A:310,B:300,C:280}, action="optimize",
                         measure=self.route_test({(A,C):650, (B,C):670}, partial=True))
        self.assertEqual((r["status"], net.read_json(self.plan)["id"]), ("retained","old"))
        self.assertFalse((self.d/"paths.pending").exists())
        self.assertIn("未观察到全部",r["reason"])

    def test_wider_plan_survives_two_stream_incumbent(self):
        self.install_dual()
        pairs = {(A,B,C,D):640, (A,C):405, (B,C):410}
        bench = self.route_test(pairs)
        def measure(job):
            if not (self.d/"paths.pending").exists():
                return rate({2:400,4:380,8:350}[job["streams"]])
            return bench(job)
        r = self.compare({A:310,B:300,C:280,D:270}, action="optimize", measure=measure)
        self.assertEqual((r["streams"],r["trial_streams"],r["control_mbps"]),(2,4,400))
        self.assertEqual((r["status"],len(r["new_routes"])), ("live",4))
        self.assertEqual(selector.concurrency(self.d,self.p["host"],self.cfg,URL),4)
        self.assertEqual(smart.reference(self.d,self.p,self.cfg,time.time(),stations.token(URL),4),640)
        self.assertIsNone(smart.reference(self.d,self.p,self.cfg,time.time(),stations.token(URL),2))

    def test_wider_plan_must_also_beat_same_width(self):
        self.install_dual()
        bench = self.route_test({(A,B,C,D):550, (A,C):405, (B,C):410})
        controls = iter([400,380,350,600])
        def measure(job):
            if not (self.d/"paths.pending").exists():
                return rate(next(controls))
            return bench(job)
        r = self.compare({A:310,B:300,C:280,D:270}, action="optimize", measure=measure)
        self.assertEqual(r["route_checks"][0]["control_mbps"],600)
        self.assertEqual((r["status"],net.read_json(self.plan)["id"]), ("retained","old"))

    def test_only_two_kept_when_still_fastest(self):
        self.install_dual()
        r = self.compare({A:310,B:300}, action="optimize", measure=self.route_test({}))
        self.assertTrue(r["redundant"] and r["renewed"])
        self.assertEqual(net.read_json(self.plan)["id"], "old")

    def test_timed_out_pair_releases_pending_and_next_pair_wins(self):
        self.install_dual()
        self.cfg["lanes"] = 2
        bench = self.route_test({(B,C):550})
        def measure(job):
            pending = self.d/"paths.pending"
            if pending.exists() and net.read_json(pending)["routes"][0]["ip"] == A:
                raise TimeoutError()
            return bench(job)
        r = self.compare({A:310,B:300,C:280}, action="optimize", measure=measure)
        self.assertIn("跳过", r["route_checks"][0]["reason"])
        self.assertEqual((r["status"], r["winner"]), ("live",B))
        self.assertGreaterEqual(r["reserved_mib"], 2048)
        self.assertFalse((self.d/"paths.pending").exists())

    def test_refused_trial_does_not_submit_earlier_success(self):
        self.install_dual()
        self.cfg["lanes"] = 2
        bench = self.route_test({(A,C):550})
        def measure(job):
            pending = self.d/"paths.pending"
            if pending.exists() and net.read_json(pending)["routes"][0]["ip"] == B:
                raise ValueError("HTTP 429 retry=1200")
            return bench(job)
        with self.assertRaises(stations.StationError):
            self.compare({A:310,B:300,C:280}, action="optimize", measure=measure)
        self.assertEqual(net.read_json(self.plan)["id"], "old")
        self.assertFalse((self.d/"paths.pending").exists())

    def test_single_route_five_percent_floor(self):
        self.cfg.update(lanes=1, streams=2)
        for final, expected in [(419.99,"retained"), (420,"live")]:
            r = self.compare({A:400,B:540}, action="optimize", measure=self.route_test({(B,):final}))
            self.assertEqual((r["status"],r["excluded_current"]), (expected,True))
        self.assertEqual(net.read_json(self.plan)["routes"][0]["ip"], B)

    def test_recovered_baseline_prevents_false_switch(self):
        self.cfg.update(streams=2, lanes=1)
        samples = iter([rate(200), rate(500)])
        r = self.compare({B:440}, action="optimize", elapsed=95, measure=lambda cfg: next(samples))
        self.assertEqual((r["status"], r["threshold_mbps"], r["opening_baseline"]["mbps"]), ("keep",525,200))
        self.assertFalse(self.plan.exists())

    def test_peak_concurrency_cache_expires(self):
        selector.save(self.d/"concurrency.json", dict(host=self.p["host"], network="default",
            station=stations.token(URL), cap=8, streams=4, time=int(time.time())-3700))
        self.assertIsNone(selector.concurrency(self.d,self.p["host"],self.cfg,URL))
        self.assertEqual(selector.concurrency(self.d,self.p["host"],dict(self.cfg,peak=False),URL),4)


unittest.main(verbosity=2)
