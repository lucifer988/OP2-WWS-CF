"""Speed-first profile and reproducible offline fixtures. No public sockets."""
import asyncio
import errno
import http.server
from pathlib import Path
import socket
import ssl
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch, MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import net
import paths
import pool
import selector
import smart
import speed
import stations
from supervise import TLSReserve, Bridge

ROOT = Path(sys.argv.pop(1))
HOST = "vpn.example.com"
A, B = "104.16.0.6", "104.16.0.7"
V6 = "2606:4700::6"


def result(rate, size=speed.MIB):
    return dict(mbps=rate, bytes=size, seconds=15)


class Boost(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.d = Path(folder.name)
        (self.d/"current").mkdir()
        self.cfg = dict(speed.DEFAULT, **speed.BOOST, lanes=4)
        self.p = dict(role="client", host=HOST, proto="wss", port=443, edge=B, mode="direct")
        self.old = [dict(ip=A,mbps=283.08),dict(ip=B,mbps=223.503)]
        self.now = 1798507740

    def test_same_split_uses_measured_baseline(self):
        plan = paths.plan(self.d, self.p, self.old, 4000, "original")
        selector.save(self.d/"paths.json", plan)
        rows = [dict(ip=A, ms=1428.7),dict(ip=B, ms=1354.35)]
        jobs = []
        async def trial(d,p,ip,cfg):
            jobs.append((ip,cfg["final_seconds"]))
            return result({A:259.293,B:197.371}[ip])
        with patch.object(selector, "collect", return_value=(rows, {"pool":[A,B]})), \
             patch.object(selector, "trial", trial), \
             patch.object(selector, "measure", return_value=result(295.667)) as measure:
            selector.assess(self.d,self.p,self.cfg,"","optimize")
        r = net.read_json(self.d/"speed-report.json")
        self.assertEqual(r["threshold_mbps"],319.32)
        self.assertTrue(r["direct_final"] and r["renewed"] and r["redundant"])
        self.assertEqual((r["status"], len(jobs), measure.call_count), ("keep",2,3))
        self.assertEqual({v for _,v in jobs},{15})
        self.assertEqual(net.read_json(self.d/"paths.json")["id"],"original")
        self.assertFalse((self.d/"paths.pending").exists())

    def test_four_vs_two_routes(self):
        rows = [dict(ip="104.16.0."+str(i),mbps=310-i) for i in range(1,5)]
        report = dict(tested=rows, baseline=result(295.667), target_mbps=1000)
        def compare(cfg):
            plan = net.read_json(self.d/"paths.pending")
            used = {r["ip"]:1 for r in plan["routes"]}
            selector.save(self.d/"bridge-0.json",dict(plan=plan["id"],assigned=used,upgraded=list(used)))
            return result(399 if len(used)==2 else 333)
        with patch.object(selector, "measure", compare):
            selector.live_switch(self.d,self.p,self.cfg,report,selector.Budget(self.d,self.cfg),None,{"until":0})
        self.assertEqual(report["post_switch"]["mbps"],399)
        self.assertEqual(len(net.read_json(self.d/"paths.json")["routes"]),2)
        self.assertEqual(len(report["route_checks"]),2)

    def test_partial_coverage_is_not_a_multi_path_proof(self):
        old = paths.plan(self.d, self.p, self.old, 3600, "original")
        selector.save(self.d/"paths.json", old)
        r = dict(tested=[dict(ip=A,mbps=299),dict(ip=B,mbps=170)],baseline=result(295.667),target_mbps=1000)
        def compare(cfg):
            plan = net.read_json(self.d/"paths.pending")
            selector.save(self.d/"bridge-0.json",dict(plan=plan["id"],assigned={A:2},upgraded=[A]))
            return result(500)
        with patch.object(selector,"measure",compare):
            selector.live_switch(self.d,self.p,self.cfg,r,selector.Budget(self.d,self.cfg),None,old)
        self.assertEqual(r["status"],"retained")
        self.assertEqual(net.read_json(self.d/"paths.json")["id"], "original")

    def test_short_probe_rechecked(self):
        ref = dict(host=HOST,station=stations.token(self.cfg["url"]),network="default",streams=8,
                   status="keep",time=self.now-900,baseline=result(295.667))
        selector.save(self.d/"speed-report.json",ref)
        for rate, decision in [(283,"hold"),(111.8,"optimize")]:
            (self.d/"smart-state.json").unlink(missing_ok=True)
            with patch.object(time,"time",return_value=self.now), \
                 patch.object(smart,"measure",side_effect=[result(111.69), result(rate)]) as call:
                self.assertEqual(smart.poll(self.d,self.p,self.cfg,self.now+3600),decision)
            self.assertEqual([c.args[0]["streams"] for c in call.call_args_list],[8,8])
            self.assertEqual([c.args[0]["final_seconds"] for c in call.call_args_list],[0,7])
            self.assertEqual(net.read_json(self.d/"smart-state.json")["rate"], rate)

    def test_parallel_cache_and_site_change(self):
        report = {"action":"optimize"}
        budget = selector.Budget(self.d,self.cfg)
        with patch.object(selector,"measure",side_effect=[result(142),result(181),result(345),result(322)]) as bench:
            first = selector.baseline(self.d,self.p,self.cfg,report,budget)
            retry = selector.baseline(self.d,self.p,self.cfg,report,budget)
        self.assertEqual([c.args[0]["streams"] for c in bench.call_args_list],[2,4,8,8])
        self.assertEqual((first["streams"],retry["streams"]),(8,8))
        self.assertEqual(budget.spent,4)
        self.assertIsNone(selector.concurrency(self.d,HOST,self.cfg,"https://other.example.com/download"))
        with patch.object(time,"time",return_value=time.time()+21601):
            self.assertIsNone(selector.concurrency(self.d,HOST,self.cfg,self.cfg["url"]))

    def test_prefer_four_if_eight_fail(self):
        report = {"action":"optimize"}
        budget = selector.Budget(self.d,self.cfg)
        with patch.object(selector,"measure",side_effect=[result(223),result(301),TimeoutError()]):
            cfg = selector.baseline(self.d,self.p,self.cfg,report,budget)
        self.assertEqual((cfg["streams"],cfg["sample_mib"]),(4,256))
        self.assertEqual(budget.spent,2050)
        self.assertEqual(report["parallel_errors"][0]["streams"],8)

    def test_throttle_during_calibration_drops_partial_result(self):
        report = {"action":"optimize"}
        budget = selector.Budget(self.d,self.cfg)
        with patch.object(selector,"measure",side_effect=[result(190),result(301),ValueError("HTTP 429 retry=600")]), \
             self.assertRaises(stations.StationError):
            selector.baseline(self.d,self.p,self.cfg,report,budget)
        self.assertFalse((self.d/"concurrency.json").exists())

    def test_unrelated_baseline_ignored(self):
        ref = dict(host=HOST,station="station",network="default",streams=8,status="live",
                   time=self.now-900,baseline=result(800),post_switch=result(900))
        selector.save(self.d/"speed-report.json",ref)
        self.assertIsNone(smart.reference(self.d,self.p,self.cfg,self.now,"elsewhere"))
        self.assertIsNone(smart.reference(self.d,self.p,self.cfg,self.now+22000,"station"))
        self.assertEqual(smart.reference(self.d,self.p,self.cfg,self.now,"station"),900)
        self.cfg["network_label"]="road"
        self.assertIsNone(smart.reference(self.d,self.p,self.cfg,self.now,"station"))

    def test_recheck_never_exceeds_budget(self):
        self.cfg["daily_mib"]=96
        with patch.object(smart,"measure",side_effect=[result(46,96*speed.MIB)]) as call:
            self.assertEqual(smart.poll(self.d,self.p,self.cfg,time.time()+3600),"hold")
        self.assertEqual(call.call_count,1)
        self.assertEqual(selector.Budget(self.d,self.cfg).left(),0)
        self.assertIsNone(net.read_json(self.d/"smart-state.json")["rate"])

    def test_legacy_budget_round_trip(self):
        cfg = dict(speed.DEFAULT, **speed.SMART, streams=4, lanes=2,
                   network_label="local", urls=["https://files.example.com/test"],doh=False)
        cfg["daily_mib"]=32768
        selector.save(self.d/"current/profile.json", self.p)
        selector.save(self.d/"speed.json",cfg)
        selector.Budget(self.d,cfg).reserve(11921)
        with patch.object(selector,"validate",return_value=self.p):
            for action in ("boost","boost"):
                selector.main(["",action,str(self.d)])
                new = speed.settings(self.d)
                self.assertEqual((new["daily_mib"],new["lanes"],new["streams"]),(95367,4,8))
                self.assertEqual(selector.Budget(self.d,new).left(),83446)
                for key in ("urls","doh","network_label"):
                    self.assertEqual(new[key],cfg[key])
            selector.main(["","boost-off",str(self.d)])
        self.assertEqual(speed.settings(self.d),cfg)

    def test_https_hint_identity(self):
        reply = {"Status":0,"Answer":[dict(name=HOST+".",type=65,data=s) for s in
            ["1 . alpn=h2 ipv4hint="+A+","+B+" ipv6hint="+V6,
             "1 other.example.com. ipv4hint=104.16.0.5",
             "1 . port=8443 ipv4hint=104.16.0.8","0 . ipv4hint=104.16.0.9"]]}
        self.assertEqual(pool.https_hints(reply,HOST,443),[A,B,V6])
        self.assertEqual(pool.https_hints(reply,HOST,8443),[])
        self.assertEqual(pool.https_hints(reply,"unrelated.example.com",443),[])

    def test_two_v6_failures_and_two_v4_passes(self):
        def fake(p,ip,tls_context,timing):
            timing.update(stage="TCP")
            if ip==V6:
                raise OSError(errno.ENETUNREACH, "no network")
            if ip.endswith("::7"):
                timing.update(stage="TLS")
                raise ssl.SSLCertVerificationError()
            timing.update(tcp=240,tls=300,ws=880)
            return 1420
        with patch.object(pool,"probe",fake),patch.object(pool.socket,"getaddrinfo",
                return_value=[(0,0,0,0,(i,443)) for i in [A,B,V6,"2606:4700::7"]]):
            rows,stats=pool.collect(self.d,self.p,"",dict(self.cfg,doh=False),B)
        self.assertEqual((stats["discovered"],stats["passed_v4"],stats["passed_v6"]),(4,2,0))
        self.assertEqual(rows[0]["ws"],880)
        failures=net.read_json(self.d/"discovery.json")["failed"]
        self.assertEqual({r["stage"] for r in failures},{"TCP","TLS"})

    def test_late_finish_counts_idle(self):
        m = speed.Meter(15)
        m.begin(100)
        with patch.object(time,"monotonic",return_value=114.526):
            m.add(2*speed.MIB,"test")
        m.expired = True
        data=m.summary()
        self.assertTrue(data["complete"])
        self.assertEqual(data["seconds"],15)
        self.assertLess(data["mbps"],2*speed.MIB*8/14.526/1e6)

    def test_legacy_workers_independent_and_balanced(self):
        selector.save(self.d/"paths.json",paths.plan(self.d,self.p,self.old,4000,"dual"))
        first=[]
        for i in range(2):
            router=paths.Router(self.d,self.p,i)
            router.boost=True
            first.append(router.choices()[0])
        self.assertEqual(first,[A,B])


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version="HTTP/1.1"

    def log_message(self,*unused):
        pass

    def do_GET(self):
        amount=int(self.headers["Range"].split("-")[-1])+1
        self.server.ports.add(self.client_address[1])
        self.send_response(206)
        self.send_header("Content-Length",str(amount))
        self.send_header("Content-Range",f"bytes 0-{amount-1}/16777216")
        if self.server.force_close:
            self.send_header("Connection","close")
        self.end_headers()
        self.wfile.write(b"z"*amount)


class LocalHTTPS(unittest.TestCase):
    def test_keepalive_and_remote_close(self):
        root=ROOT/"server"
        server=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server.load_cert_chain(str(root/"origin.pem"),str(root/"origin.key"))
        ctx=ssl.create_default_context(cafile=str(root/"origin-ca.pem"))
        with http.server.ThreadingHTTPServer(("127.0.0.1",0),Handler) as srv:
            srv.socket=server.wrap_socket(srv.socket,server_side=True)
            threading.Thread(target=srv.serve_forever,daemon=True).start()
            try:
                cfg=dict(speed.DEFAULT,**speed.BOOST)
                cfg.update(streams=1,final_mib=16,sample_mib=4,url="https://vpn.example.com/data")
                for close in (False,True):
                    srv.force_close=close
                    srv.ports=set()
                    with patch.object(ssl,"create_default_context",return_value=ctx), \
                         patch.object(speed,"socks",lambda *_:socket.create_connection(srv.server_address,2)):
                        row=speed.measure(cfg)
                    self.assertEqual(row["bytes"],16*speed.MIB)
                    self.assertEqual((len(srv.ports),row["reused"]), (4,0) if close else (1,3))
            finally:
                srv.shutdown()


class Reserve(unittest.IsolatedAsyncioTestCase):
    async def test_preconnect_only_on_demand_and_take_once(self):
        router=MagicMock(boost=True,token="live",latency={A:310},warm_hits=0,warm_opened=0)
        reserve=TLSReserve(router)
        reader,writer=asyncio.StreamReader(),MagicMock()
        writer.is_closing.return_value=False
        async def dial(ip,seconds):
            return reader,writer
        reserve.note_upgrade(A,"live",dial)
        self.assertIsNone(reserve.pending)
        reserve.note_upgrade(A,"live",dial)
        await reserve.pending
        self.assertIsNone(await reserve.take(B))
        self.assertEqual(await reserve.take(A),(reader,writer))
        self.assertIsNone(await reserve.take(A))
        self.assertEqual((router.warm_opened,router.warm_hits),(1,1))

    async def test_real_spare_tls_is_silent_and_one_shot(self):
        seen = []
        done = asyncio.Event()
        async def ping(reader,writer):
            try:
                data = await reader.read(20)
                seen.append(data)
                writer.write(data)
                await writer.drain()
            finally:
                writer.close()
                done.set()
        root=ROOT/"server"
        server=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server.load_cert_chain(str(root/"origin.pem"),str(root/"origin.key"))
        ctx=ssl.create_default_context(cafile=str(root/"origin-ca.pem"))
        srv=await asyncio.start_server(ping,"127.0.0.1",0,ssl=server)
        async with srv:
            bridge=Bridge(dict(port=srv.sockets[0].getsockname()[1],host=HOST,edge=A),context=ctx)
            reserve=TLSReserve(MagicMock(boost=True,token="current",latency={A:240},
                                         warm_hits=0,warm_opened=0))
            async def dial(ip,timeout):
                return await bridge.dial("127.0.0.1",timeout)
            reserve.note_upgrade(A,"current",dial)
            reserve.note_upgrade(A,"current",dial)
            await reserve.pending
            self.assertFalse(seen)
            reader,writer=await reserve.take(A)
            try:
                writer.write(b"client-data")
                await writer.drain()
                self.assertEqual(await asyncio.wait_for(reader.read(20),2),b"client-data")
                await asyncio.wait_for(done.wait(),2)
                self.assertEqual(seen,[b"client-data"])
                self.assertIsNone(await reserve.take(A))
            finally:
                writer.close()
                await writer.wait_closed()

    async def test_reject_unexpected_data_or_plan_change(self):
        for newplan in (False,True):
            router=MagicMock(boost=True,token="live",latency={A:310},warm_hits=0,warm_opened=0)
            reserve=TLSReserve(router)
            reader,writer=asyncio.StreamReader(),MagicMock()
            writer.is_closing.return_value=False
            async def dial(ip,seconds):
                return reader,writer
            reserve.note_upgrade(A,"live",dial)
            reserve.note_upgrade(A,"live",dial)
            await reserve.pending
            if newplan:
                router.token="different"
            else:
                reader.feed_data(b"not a new socket")
            self.assertIsNone(await reserve.take(A))
            writer.close.assert_called_once()


unittest.main(verbosity=2)
