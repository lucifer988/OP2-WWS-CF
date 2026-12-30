"""Offline policy and integration checks, with no external requests."""
import io
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import net
import paths
import pool
import quality
import selector
import smart
import speed
import stations


def row(rate, size=1048576):
    return {"mbps": rate, "bytes": size}


class Smart(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = Path(tmp.name)
        (self.d/"current").mkdir()
        self.cfg = dict(speed.DEFAULT, **speed.SMART)
        self.p = dict(host="vpn.example.com", role="client", port=443, proto="wss",
                      edge="104.16.0.1", mode="direct")
        self.urls = ["https://a.example.com/file", "https://b.example.com/file"]
        self.cfg.update(url=self.urls[0], backup_urls=[self.urls[1]])
        self.now = 20000*86400+5*3600
        self.state = self.d/"smart-state.json"

    def poll(self, values, until=None):
        with patch.object(time, "time", return_value=self.now), \
             patch.object(smart, "measure", side_effect=values) as action:
            decision = smart.poll(self.d, self.p, self.cfg, self.now+3600 if until is None else until)
            result = net.read_json(self.state)
            self.assertEqual(result["decision"], decision)
            self.calls = [c.args[0]["url"] for c in action.call_args_list]
            return result

    def test_bands_and_time_zone(self):
        self.assertEqual([smart.band(v) for v in (250, 150, 100, 50, 49.99)],
                         ["优秀", "正常", "观察", "低速", "严重降速"])
        self.assertFalse(smart.peak(self.now, self.cfg))
        self.assertTrue(smart.peak(self.now+5*3600, self.cfg))
        self.assertFalse(smart.peak(self.now+11*3600, self.cfg))
        self.assertEqual(smart.delay(200, self.cfg, True), 300)
        self.assertEqual(smart.delay(149, self.cfg, True), 180)

    def test_double_low_needs_two_samples(self):
        r = self.poll([row(90)])
        self.assertEqual(r["decision"], "hold")
        self.now += 60
        self.poll([])
        self.assertEqual(self.calls, [])
        self.now += 60
        r = self.poll([row(80)])
        self.assertEqual(r["decision"], "optimize")
        self.assertEqual(self.calls, [self.urls[1]])
        self.now += 180
        r = self.poll([row(25), row(20)])
        self.assertEqual(r["decision"], "hold")

    def test_severe_fast_confirmation(self):
        r = self.poll([row(40), row(46)])
        self.assertEqual(self.calls, self.urls)
        self.assertEqual(r["decision"], "optimize")
        self.assertEqual(r["probe_charge_mib"], 2)

    def test_rebound_does_not_switch(self):
        r = self.poll([row(25), row(295)])
        self.assertEqual((r["decision"], r["low"]), ("hold", 0))
        self.assertEqual(r["next_probe"], self.now+600)

    def test_no_measurement_is_not_low(self):
        r = self.poll([row(30), ValueError("HTTP 429 retry=600"), OSError("timeout")])
        self.assertEqual((r["decision"], r["band"], r["low"]), ("hold", "未知", 0))
        self.assertEqual(len(stations.state(self.d)), 2)

    def test_successful_activity_skips_probe(self):
        selector.save(self.state, dict(host=self.p["host"], network="default", low=1,
                                       checked=self.now-60, counters={"333":0}))
        selector.save(self.d/"bridge-0.json", dict(pid=333,time=self.now,down_bytes=2_000_000_000))
        r = self.poll([])
        self.assertEqual((self.calls, r["low"]), ([], 0))
        self.assertGreater(r["traffic_mbps"], 250)

    def test_no_traffic_still_probes(self):
        self.poll([row(120)])
        self.assertEqual(self.calls, [self.urls[0]])

    def test_periodic_budget_protects_reserve(self):
        self.cfg["daily_mib"] = 6600
        r = self.poll([], 0)
        self.assertEqual(r["decision"], "hold")
        self.assertGreater(net.read_json(self.d/"speed.next"), self.now)
        r = self.poll([row(32), row(33)])
        self.assertEqual(r["decision"], "optimize")

    def test_throttle_cooling(self):
        r = self.poll([ValueError("HTTP 429 retry=1800"), row(281)])
        self.assertEqual(r["low"], 0)
        self.assertEqual(r["probe_charge_mib"], 33)
        with patch.object(time, "time", return_value=self.now+100):
            self.assertEqual(stations.available(self.d, self.cfg), self.urls[1:])
        with patch.object(time, "time", return_value=self.now+1801):
            self.assertEqual(stations.available(self.d, self.cfg), self.urls)
        self.assertEqual(stations.retry_delay("3600", 429), 3600)
        self.assertEqual(stations.retry_delay("invalid", 503), 180)

    def test_station_rebases_on_rate_limit_in_trial(self):
        attempts = []
        rows = [{"ip": "104.16.0.2", "ms": 22}]
        async def trial(d, p, ip, cfg):
            attempts.append(cfg["url"])
            if cfg["url"] == self.urls[0]:
                raise ValueError("HTTP 429 retry=900")
            return row(250)
        def collect(*args):
            return rows, {"pool": ["104.16.0.2"]}
        with patch.object(selector, "measure", side_effect=[row(70), row(245)]), \
             patch.object(selector, "trial", trial), patch.object(selector, "collect", collect):
            selector.evaluate(self.d, self.p, self.cfg, "", "rank")
        r = net.read_json(self.d/"speed-report.json")
        self.assertEqual(attempts, [self.urls[0], self.urls[1], self.urls[1]])
        self.assertEqual((r["baseline"]["mbps"], r["status"]), (245, "keep"))

    def test_reuse_failures_never_overbudget(self):
        self.cfg["daily_mib"] = 16
        self.poll([])
        self.assertFalse(self.calls)

    def test_v6(self):
        ip = "2606:4700::6"
        self.assertEqual(net.candidates(self.p, [], ["2606:4700:0::6", ip, "::1",
                         "::ffff:8.8.8.8", "fc00::1", "fe80::1%en0", "ff02::1"], [], True),
                         [self.p["edge"], ip])
        self.assertEqual(net.candidates(self.p, [], [ip], []), [self.p["edge"]])
        cf = dict(self.p,mode="cf")
        ranges = pool.networks(dict(ipv4_cidrs=["104.16.0.0/13"],ipv6_cidrs=["2606:4700::/32"]))
        self.assertEqual(net.candidates(cf, ranges, [ip,"2001:4860::1"], [], True),
                         [self.p["edge"], ip])
        self.assertEqual(pool.dns_answer({"Status":0, "Answer":[{"type":28,
                         "name":"vpn.example.com.", "data":ip}]},self.p["host"],28), [ip])

    def test_dual_stack_bindings(self):
        ip = "2606:4700::6"
        r = paths.plan(self.d,self.p,[dict(ip=ip,mbps=10)],120,"v6")
        selector.save(self.d/"paths.json",r)
        self.assertEqual(paths.Router(self.d,self.p,0).choices()[0],ip)

    def test_socks_doh_fallback(self):
        reply = dict(Status=0,Answer=[dict(type=1,name=self.p["host"],data="104.16.0.7")])
        with patch.object(pool, "get_json", side_effect=[OSError("bad"),reply]) as mock:
            value, via = pool.fetch("https://resolver.example.com/query",True,
                                    lambda obj: pool.dns_answer(obj,self.p["host"]))
        self.assertEqual((value,via), (["104.16.0.7"],"socks"))
        self.assertEqual(mock.call_args.kwargs, dict(via_proxy=True))

    def test_multiple_sources_with_cached_feed(self):
        self.cfg.update(doh=False, feeds=self.urls, entry_hosts=["other.example.com"])
        def query(url):
            return dict(host=self.p["host"], expires=int(time.time())+120,
                        ipv4=["104.16.0.7"] if url == self.urls[0] else ["104.16.0.8"])
        def dns(host,*unused):
            return [(None,)*4+(("104.16.0.9" if host.startswith("other") else "104.16.0.1",443),)]
        with patch.object(pool.socket, "getaddrinfo", dns), patch.object(pool, "get_json", query):
            ips,_ = pool.discover(self.d,self.p,"",self.cfg)
        self.assertEqual(len(ips),4)
        with patch.object(pool, "get_json", side_effect=OSError("no route")):
            self.assertEqual(pool.load_feed(self.d,self.p["host"],self.urls[0],False)[1],"cache")
            with patch.object(time,"time",return_value=time.time()+121), self.assertRaises(ValueError):
                pool.load_feed(self.d,self.p["host"],self.urls[0],False)

    def test_expired_feed_is_removed(self):
        with patch.object(pool,"get_json",return_value={"host":self.p["host"],"expires":0,"ipv4":[]}):
            with self.assertRaises(ValueError):
                pool.load_feed(self.d,self.p["host"],self.urls[0],False)

    def test_quality_partition_and_diversity(self):
        rows=[dict(ip="104.16.0."+str(i), mbps=200-i,ms=i) for i in range(2,5)]
        groups={r["ip"]:("a" if i<2 else "b") for i,r in enumerate(rows)}
        self.assertEqual(quality.diversify(rows,groups,2),[rows[0],rows[2]])
        quality.update(self.d,self.p["host"],self.cfg,dict(tested=rows,errors=[]))
        self.assertEqual(len(quality.priority(self.d,self.p["host"],self.cfg)),3)
        cfg2 = dict(self.cfg,network_label="TELCO2")
        self.assertFalse(quality.priority(self.d,self.p["host"],cfg2))

    def test_entry_into_peak_shortens_probe_delay(self):
        self.now += 5*3600-360
        self.poll([row(270)])
        self.now += 360
        r = self.poll([row(200)])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(r["next_probe"], self.now + 300)

    def test_slow_response_and_early_disconnect(self):
        ctx = MagicMock()
        tls = ctx.wrap_socket.return_value.__enter__.return_value
        msg = b"HTTP/1.1 200 OK\r\nContent-Length: 1048576\r\n\r\n" + b"x"*16384
        with patch.object(speed, "socks"):
            tls.makefile.return_value = io.BytesIO(msg)
            with patch.object(time, "monotonic", side_effect=[0, 5.1, 5.1]):
                r = speed.download(self.urls[0],speed.MIB,ctx,seconds=5,sensitive=True)
                self.assertEqual(r[2], 16384)
            tls.makefile.return_value = io.BytesIO(msg)
            with self.assertRaisesRegex(ValueError, "提前中止"):
                speed.download(self.urls[0],speed.MIB,ctx,seconds=5,sensitive=True)

    def test_best_live_plan_selected(self):
        cfg = dict(self.cfg,lanes=2)
        routes = [dict(ip="104.16.0.2",mbps=500),dict(ip="104.16.0.3",mbps=300)]
        for combo, single, count in [(280,440,1),(340,335,2),(340,450,1),(295,299,0)]:
            with self.subTest(combo=combo,single=single):
                report = dict(tested=routes,baseline=row(300),target_mbps=1000)
                selector.save(self.d/"paths.json",dict(id="old"))
                def bench(job):
                    p = net.read_json(self.d/"paths.pending")
                    used = {r["ip"]:1 for r in p["routes"]}
                    selector.save(self.d/"bridge-0.json",dict(plan=p["id"],assigned=used))
                    return row(combo if len(used)>1 else single)
                with patch.object(selector,"measure",bench):
                    selector.live_switch(self.d,self.p,cfg,report,selector.Budget(self.d,cfg),
                                         routes[0],True)
                self.assertEqual(len(report["route_checks"]),2)
                self.assertFalse((self.d/"paths.pending").exists())
                live = net.read_json(self.d/"paths.json")
                if count:
                    self.assertEqual(len(live["routes"]),count)
                    self.assertEqual(report["post_switch"]["mbps"],max(combo,single))
                else:
                    self.assertEqual(live["id"],"old")
                    self.assertEqual(report["status"],"rejected")

    def test_insufficient_budget_skips_second_trial(self):
        cfg = dict(self.cfg,lanes=2,daily_mib=2048)
        budget = selector.Budget(self.d,cfg)
        routes = [dict(ip="104.16.0.2",mbps=500),dict(ip="104.16.0.3",mbps=300)]
        report = dict(tested=routes,baseline=row(300),target_mbps=1000)
        def bench(job):
            p = net.read_json(self.d/"paths.pending")
            selector.save(self.d/"bridge-0.json",dict(plan=p["id"],assigned={routes[0]["ip"]:1}))
            return row(340)
        with patch.object(selector,"measure",bench):
            selector.live_switch(self.d,self.p,cfg,report,budget,routes[0],True)
        self.assertEqual((len(report["route_checks"]), report["status"]), (1, "live"))
        self.assertTrue(report["limited"])
        self.assertEqual(budget.left(),2047)

    def test_invalid_settings(self):
        for item in (dict(ipv6="yes"),dict(feeds=["http://x.example.com/a"]),
                     dict(entry_hosts=["127.0.0.1"]),dict(backup_urls=["https://a:b@bad.com/"]),
                     dict(path_groups={"::1":"test"}),dict(peak_start=19,peak_end=18)):
            with self.assertRaises(ValueError):
                speed.validate_settings(item)


unittest.main(verbosity=2)
