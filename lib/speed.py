"""Bounded HTTPS goodput tests through real OpenPPP2 SOCKS clients."""
import asyncio
from concurrent.futures import ThreadPoolExecutor, as_completed
import http.client
import json
import os
from pathlib import Path
import re
import threading
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import time
import uuid
from statistics import median, pstdev
from urllib.parse import urlsplit

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parent))
from net import check, read_json, validate, global_edge
from supervise import Bridge, PPP_GID, performance

MIB = 1024 ** 2
DEFAULT = {
    "target_mbps": 1000, "streams": 2, "sample_mib": 64, "samples": 2,
    "challengers": 3, "window": 64, "daily_mib": 4096,
    "below_minutes": 60, "above_minutes": 360, "doh": True,
    "url": "https://speed.cloudflare.com/__down?bytes={bytes}",
    "feed": "", "urls": [], "upload_url": "", "peer_url": "",
    "handshake_workers": 8, "stream_seconds": 8, "min_gain_pct": 0,
    "final_seconds": 0, "final_mib": 4096, "finalists": 2, "quick_mib": 64,
    "lanes": 0, "smart": False, "ipv6": False, "proxy_fallback": False,
    "feeds": [], "entry_hosts": [], "backup_urls": [], "network_label": "default",
    "boost": False, "peak": False, "path_groups": {}, "probe_mib": 32, "probe_minutes": 10, "peak_minutes": 5,
    "peak_start": 18, "peak_end": 24, "utc_offset": 8, "urgent_minutes": 15
}
LIMITS = {
    "probe_mib": (8, 128), "probe_minutes": (1, 60), "peak_minutes": (1, 60),
    "peak_start": (0, 23), "peak_end": (1, 24), "utc_offset": (-12, 14),
    "urgent_minutes": (5, 120),
    "target_mbps": (1, 100000), "streams": (1, 8), "sample_mib": (4, 512),
    "samples": (1, 5), "challengers": (1, 12), "window": (4, 512),
    "daily_mib": (4, 1048576), "below_minutes": (5, 10080),
    "above_minutes": (5, 10080), "handshake_workers": (1, 32),
    "stream_seconds": (2, 60), "min_gain_pct": (0, 100),
    "final_seconds": (0, 60), "final_mib": (16, 32768), "finalists": (1, 8),
    "quick_mib": (8, 512), "lanes": (0, 8)
}


TURBO = dict(streams=8, sample_mib=512, samples=3, challengers=12, window=512,
             handshake_workers=32, daily_mib=1048576, below_minutes=15, above_minutes=60,
             min_gain_pct=10, stream_seconds=30, final_seconds=30, final_mib=4096,
             finalists=2, quick_mib=64)


SMART = dict(smart=True, ipv6=True, proxy_fallback=True, daily_mib=95367, below_minutes=60,
             above_minutes=120, final_seconds=15, final_mib=2048, finalists=2, quick_mib=32,
             challengers=8, window=128, handshake_workers=16, min_gain_pct=8,
             sample_mib=256, stream_seconds=15, probe_mib=32, probe_minutes=10, peak_minutes=5)


# Explicit speed-first profile. Keep old data sources, network and time zone.
BOOST = dict(SMART, boost=True, streams=8, finalists=4, challengers=12, quick_mib=64,
             above_minutes=60, below_minutes=45, probe_mib=96, sample_mib=512)

# Only an explicit opt-in increases the rolling allowance. Keep the operator's
# station list, time zone, peak hours, target and DoH preference.
PEAK = dict(BOOST, peak=True, daily_mib=1048576, probe_minutes=5, peak_minutes=2,
            urgent_minutes=5, below_minutes=15, above_minutes=45, min_gain_pct=5,
            window=512, finalists=8, quick_mib=128, probe_mib=128)


def endpoint(url):
    check(isinstance(url, str) and re.fullmatch(
        r"https://[a-zA-Z0-9.-]+(?::[0-9]{1,5})?/[a-zA-Z0-9_./~-]*(?:\?bytes=\{bytes\})?", url)
        and len(url) <= 512, "需 HTTPS 文件地址，禁止账号、令牌或跳转")
    parts = urlsplit(url)
    check(parts.hostname and "." in parts.hostname and len(parts.hostname) <= 253
          and parts.port != 0, "测速域名或端口错误")
    return parts


def settings(d):
    path = d / "speed.json"
    extra = read_json(path) if path.exists() else {}
    return validate_settings(extra)


def validate_settings(extra):
    check(isinstance(extra, dict) and not set(extra).difference(DEFAULT), "speed.json 含未知配置")
    cfg = dict(DEFAULT, **extra)
    for key, (low, high) in LIMITS.items():
        check(type(cfg[key]) is int and low <= cfg[key] <= high, f"{key} 应在 {low} 至 {high} 内")
    check(cfg["sample_mib"] >= cfg["streams"], "每路至少 1 MiB")
    check(type(cfg["doh"]) is bool and isinstance(cfg["feed"], str), "doh 或 feed 格式错误")
    check(cfg["lanes"] in (0, 1, 2, 4, 8), "lanes 只可为 0、1、2、4、8")
    check(cfg["final_seconds"] == 0 or cfg["final_seconds"] >= 10, "持续时间应为 0 或 10 至 60 秒")
    check(isinstance(cfg["urls"], list) and len(cfg["urls"]) <= 8, "测速目标最多 8 个")
    for url in [cfg["url"], *cfg["urls"]]:
        endpoint(url)
    for key in ("upload_url", "peer_url"):
        check(isinstance(cfg[key], str), "地址应为字符串")
        if cfg[key]:
            check(not endpoint(cfg[key]).query, "上传与两端直测地址只允许文件路径")
    for key in ("smart", "ipv6", "proxy_fallback", "boost", "peak"):
        check(type(cfg[key]) is bool, key + " 必须是布尔值")
    check(not cfg["boost"] or cfg["smart"], "速度优先需要智能模式")
    check(not cfg["peak"] or cfg["boost"], "高峰加速需要速度优先模式")
    check(cfg["peak_end"] > cfg["peak_start"], "高峰结束时间应晚于开始时间")
    for key in ("feeds", "entry_hosts", "backup_urls"):
        check(isinstance(cfg[key], list) and len(cfg[key]) <= 8 and
              all(isinstance(u, str) for u in cfg[key]), key + " 最多 8 项")
    for url in cfg["feeds"]:
        check(not endpoint(url).query, "入口清单地址格式错误")
    for url in cfg["backup_urls"]:
        endpoint(url)
    for host in cfg["entry_hosts"]:
        check(len(host) <= 253 and "." in host and host.split(".")[-1].isalpha() and
              all(re.fullmatch("[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", x)
                  for x in host.split(".")), "入口域名无效")
    def label(value):
        return isinstance(value, str) and re.fullmatch(r"[\w.-]{1,24}", value)
    check(label(cfg["network_label"]), "网络标签无效")
    groups = cfg["path_groups"]
    check(isinstance(groups, dict) and len(groups) <= 512 and
          all(global_edge(ip) and label(g) for ip, g in groups.items()), "路径分组无效")
    if cfg["feed"]:
        check(not endpoint(cfg["feed"]).query, "入口清单 URL 不应包含查询参数")
    return cfg


def exact(sock, size):
    data = bytearray()
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        check(chunk, "SOCKS 握手中断")
        data.extend(chunk)
    return bytes(data)


def socks(host, port):
    # No local DNS lookup or direct fallback for a benchmark destination.
    wire = host.encode("ascii")
    sock = socket.create_connection(("127.0.0.1", 11080), 6)
    try:
        sock.sendall(bytes([5, 1, 0]))
        check(exact(sock, 2) == bytes([5, 0]), "SOCKS5 协商失败")
        sock.sendall(bytes([5, 1, 0, 3, len(wire)]) + wire + struct.pack("!H", port))
        head = exact(sock, 4)
        check(head[:3] == bytes([5, 0, 0]), "SOCKS 出口建连失败")
        typ = head[3]
        check(typ in (1, 3, 4), "SOCKS 地址类型错误")
        size = exact(sock, 1)[0] if typ == 3 else (4 if typ == 1 else 16)
        exact(sock, size + 2)
        return sock
    except BaseException:
        sock.close()
        raise


def direct_connect(host, port):
    return socket.create_connection((host, port), 6)


def check_throttle(response):
    if response.status in (429, 503):
        from stations import retry_delay
        wait = retry_delay(response.getheader("Retry-After"), response.status)
        raise ValueError(f"HTTP {response.status} retry={wait}")


def consume(response, limit, seconds, meter, sensitive, parts):
    check_throttle(response)
    check(response.status in (200, 206), f"测速端点返回 HTTP {response.status}")
    check(response.getheader("Content-Encoding", "identity").lower() == "identity",
          "拒绝压缩响应")
    mime = response.getheader("Content-Type", "").lower()
    check(not any(x in mime for x in ("html", "json", "xml")), "测速地址返回了页面")
    if response.status == 206:
        span = response.getheader("Content-Range", "")
        check(re.fullmatch(rf"bytes 0-{limit-1}/(?:[0-9]+|\*)", span), "Range 回复不匹配")
    check(response.length is None or response.length >= limit, "测速文件过小")
    start = time.monotonic()
    count = 0
    if meter:
        meter.begin(start)
    while count < limit:
        if meter and meter.done():
            break
        n = len(response.read1(min(262144, limit-count)) if meter or sensitive else
                response.read(min(262144, limit-count)))
        check(n, "下载提前中止")
        count += n
        if meter:
            meter.add(n, parts.hostname)
        elif time.monotonic() - start > seconds:
            break
    check(meter or count >= min(limit, 16384 if sensitive else MIB), "未收到足够的有效数据")
    return start, time.monotonic(), count


def download(url, limit, ctx, seconds=8, meter=None, direct=False, sensitive=False,
             remaining=None):
    # Reuse only a completely drained, correctly framed response, in the
    # same worker, origin and round. Never retry a partially transferred body.
    parts = endpoint(url)
    reuse = remaining is not None and meter is not None
    left = remaining if reuse else limit
    total = 0
    first = last = None
    with (direct_connect if direct else socks)(parts.hostname, parts.port or 443) as raw:
        with ctx.wrap_socket(raw, server_hostname=parts.hostname) as tls:
            while left and not (meter and meter.done()):
                length = min(limit, left)
                path = parts.path
                extra = ""
                if parts.query:
                    path += "?bytes=" + str(length)
                else:
                    extra = f"Range: bytes=0-{length-1}\r\n"
                mode = "keep-alive" if reuse and left > length else "close"
                request = (f"GET {path} HTTP/1.1\r\nHost: {parts.netloc}\r\n"
                           "Accept-Encoding: identity\r\nCache-Control: no-cache\r\n"
                           f"{extra}Connection: {mode}\r\nUser-Agent: opp2cf-throughput/1.6\r\n\r\n")
                with http.client.HTTPResponse(tls) as response:
                    try:
                        tls.sendall(request.encode("ascii"))
                        response.begin()
                    except (BrokenPipeError, ConnectionResetError, http.client.RemoteDisconnected,
                            ssl.SSLEOFError):
                        if not total:
                            raise
                        break
                    start, last, amount = consume(response, length, seconds, meter, sensitive, parts)
                    if first is None:
                        first = start
                    total += amount
                    left -= amount
                    if (not reuse or amount != length or response.will_close
                            or not response.isclosed() or not left):
                        break
                    meter.reused()
    return first, last, total


def goodput(rows):
    # One wall clock interval for all parallel transfers, in decimal Mbit/s.
    span = max(r[1] for r in rows) - min(r[0] for r in rows)
    check(span > 0, "无效测速时间")
    size = sum(r[2] for r in rows)
    return {"mbps": round(size * 8 / span / 1e6, 3), "bytes": size, "seconds": round(span, 5)}


def allowance(cfg):
    return cfg["final_mib"] if cfg["final_seconds"] else cfg["sample_mib"] * cfg["samples"]


def quick(cfg):
    return dict(cfg, final_seconds=0, sample_mib=cfg["quick_mib"], samples=1,
                stream_seconds=min(8, cfg["stream_seconds"]))


class Meter:
    """Synchronize on the first body byte. Idle seconds count as zero."""
    def __init__(self, duration, minimum=MIB):
        self.minimum = minimum
        self.duration = duration
        self.bins = [0] * duration
        self.sites = {}
        self.start = None
        self.lock = threading.Lock()
        self.last = None
        self.reuses = 0
        self.expired = False
        self.cancelled = False

    def reused(self):
        with self.lock:
            self.reuses += 1

    def begin(self, now):
        with self.lock:
            if self.start is None:
                self.start = now

    def done(self):
        return self.cancelled or (self.start is not None and time.monotonic() - self.start >= self.duration)

    def add(self, size, host):
        with self.lock:
            self.last = time.monotonic()
            index = min(int(self.last - self.start), self.duration - 1)
            self.bins[index] += size
            self.sites[host] = self.sites.get(host, 0) + size

    def summary(self):
        size = sum(self.bins)
        check(self.last and size >= self.minimum, "持续测速有效负载不足")
        # Include trailing idle time when the clock ended the test. A data
        # cap, in contrast, can legitimately finish before the deadline.
        elapsed = max(self.last - self.start, self.duration if self.expired else 0)
        check(elapsed > 0, "无效测速时间")
        bins = self.bins[:min(self.duration, int(elapsed))]
        rates = [x*8/1e6 for x in bins] or [size * 8 / elapsed / 1e6]
        steady = round(sum(rates[2:])/len(rates[2:]), 3) if len(rates) >= 5 else None
        return dict(mbps=round(size * 8 / elapsed / 1e6, 3), bytes=size,
                    steady_mbps=steady, reused=self.reuses,
                    seconds=round(elapsed, 3), complete=elapsed >= self.duration,
                    min_mbps=round(min(rates), 2), peak_mbps=round(max(rates), 2),
                    std_mbps=round(pstdev(rates), 2), sites=self.sites,
                    per_second=[round(x, 2) for x in rates])


def gather(futures, meter=None):
    # A concurrent timeout must not hide a Retry-After from another worker.
    from stations import rate_error
    results, failure, longest = [], None, -1
    for future in as_completed(futures):
        try:
            results.append(future.result())
        except (ValueError, OSError, http.client.HTTPException) as exc:
            if meter:
                meter.cancelled = True
            refusal = rate_error(exc)
            if refusal and int(refusal[2]) > longest:
                failure, longest = exc, int(refusal[2])
            elif failure is None:
                failure = exc
    if failure is not None:
        raise failure
    return results


def measure(cfg, direct=False):
    ctx = ssl.create_default_context()
    streams = cfg["streams"]
    urls = cfg["urls"] or [cfg["url"]]
    limit = cfg["sample_mib"] * MIB // streams
    samples = []
    with ThreadPoolExecutor(max_workers=streams) as pool:
        if cfg["final_seconds"]:
            meter = Meter(cfg["final_seconds"], 65536 if cfg["smart"] else MIB)

            def run(i):
                remaining = cfg["final_mib"] * MIB // streams
                index = i
                while remaining and not meter.done():
                    chunk = min(remaining, limit)
                    opts = {"remaining": remaining} if cfg["boost"] and len(urls) == 1 else {}
                    _, _, amount = download(urls[index % len(urls)], chunk, ctx,
                                             meter=meter, direct=direct, **opts)
                    remaining -= amount
                    index += 1
                    if amount < chunk:
                        break
            started = time.monotonic()
            futures = [pool.submit(run, i) for i in range(streams)]
            gather(futures, meter)
            meter.expired = meter.done()
            ended = time.monotonic()
            result = meter.summary()
            # Keep the selection metric unchanged. Report time to the first
            # usable HTTP headers and the cost of a fresh group separately.
            elapsed = max(ended - started, result["seconds"])
            if elapsed > 0:
                result.update(first_headers_ms=round(1000*max(0, meter.start-started), 1),
                              wall_seconds=round(elapsed, 3),
                              wall_mbps=round(result["bytes"]*8/elapsed/1e6, 3))
            return result

        for j in range(cfg["samples"]):
            futures = [pool.submit(download, urls[(i+j) % len(urls)], limit, ctx,
                                   cfg["stream_seconds"], None, direct, cfg["smart"]) for i in range(streams)]
            samples.append(goodput(gather(futures)))
    return {"mbps": round(median(s["mbps"] for s in samples), 3), "samples": samples,
            "bytes": sum(s["bytes"] for s in samples)}


def worker(fd, d, app):
    # Runs as PID 1 in a private PID/net/mount namespace. No external NIC or route.
    control = socket.socket(fileno=fd)
    check(os.getpid() == 1, "隔离环境不可用")
    check([i[1] for i in socket.if_nameindex()] == ["lo"], "测试命名空间必须为空")
    cfg = validate_settings(read_json(Path(app).parent / "job.json"))
    for command in (
        "mount -t tmpfs -o mode=0755,nosuid,nodev,noexec tmpfs /run",
        "ip link set lo up", "ip link add sample0 type veth peer name sample1",
        "ip addr add 192.0.2.2/30 dev sample0", "ip link set sample1 up",
        "ip link set sample0 up", "ip route add default via 192.0.2.1 dev sample0"
    ):
        subprocess.run(command.split(), check=True)
    with socket.create_server(("127.0.0.1", 11081)) as listener:
        # Pass the private listener to the host TLS bridge. No forwarding/NAT rules.
        socket.send_fds(control, [b"L"], [listener.fileno()])
    check(control.recv(1) == b"G", "上游桥接未就绪")
    cmd = ["setpriv", "--no-new-privs", "--pdeathsig", "KILL", "--clear-groups",
           "--regid", str(PPP_GID), "--bounding-set=-all,+net_raw,+net_bind_service,+net_admin",
           "./ppp", "--mode=client", f"--config={app}", "--rt=no", "--tun=opp2tun",
           "--tun-host=no", "--tun-static=no", "--tun-protect=no", "--vbgp=no"]
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 20
        while proc.poll() is None:
            try:
                with socket.create_connection(("127.0.0.1", 11080), 1) as sock:
                    sock.sendall(bytes([5, 1, 0]))
                    if exact(sock, 2) == bytes([5, 0]):
                        break
            except (OSError, ValueError):
                pass
            check(time.monotonic() < deadline, "独立 SOCKS 启动超时")
            time.sleep(.25)
        check(proc.poll() is None, "独立客户端启动失败")
        parts = endpoint((cfg["urls"] or [cfg["url"]])[0])
        # Warm up and check that DNS/egress through this candidate works.
        while True:
            try:
                with socks(parts.hostname, parts.port or 443):
                    break
            except (OSError, ValueError):
                if time.monotonic() > deadline:
                    raise
                time.sleep(.5)
        print(json.dumps(measure(cfg)), flush=True)
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


async def trial(d, profile, ip, cfg):
    release = d / "releases" / profile["version"]
    app = read_json(d / "current/appsettings.json")
    check(app["client"]["server"] == f'ws://{profile["host"]}[127.0.0.1]:11081/tun', "现有桥接配置不符")
    app["client"]["guid"] = "{" + str(uuid.uuid4()).upper() + "}"
    with tempfile.TemporaryDirectory(dir=d, prefix=".trial-") as td:
        path = Path(td) / "app.json"
        path.write_text(json.dumps(app))
        (path.parent / "job.json").write_text(json.dumps(cfg))
        channel, child = socket.socketpair()
        with channel, child:
            proc = await asyncio.create_subprocess_exec(
                "setpriv", "--pdeathsig", "KILL", "unshare", "--net", "--mount",
                "--pid", "--fork", "--kill-child=KILL", "--propagation", "private",
                sys.executable, "-IB", str(HERE), "worker", str(child.fileno()), str(d), str(path),
                cwd=str(release), pass_fds=(child.fileno(),), stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            child.close()
            channel.settimeout(15)
            try:
                marker, fds, _, _ = await asyncio.to_thread(socket.recv_fds, channel, 1, 1)
                if marker != b"L" or len(fds) != 1:
                    _, err = await proc.communicate()
                    raise ValueError("无法创建测速隔离环境，检查 unshare、挂载、veth 和权限 " +
                                     err.decode(errors="replace")[-180:].strip())
                listener = socket.socket(fileno=fds[0])
                kib, _ = performance(d / "current")
                bridge = Bridge(dict(profile, edge=ip), kib=kib)
                server = await asyncio.start_server(bridge.connect, sock=listener, limit=kib * 1024)
                async with server:
                    channel.sendall(b"G")
                    out, err = await asyncio.wait_for(proc.communicate(), 70 + (cfg["final_seconds"] or (cfg["stream_seconds"]+24)*cfg["samples"]))
                    if proc.returncode != 0:
                        raise ValueError("独立测速失败 " + err.decode(errors="replace")[-180:].strip())
                    return json.loads(out)
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()


if __name__ == "__main__":
    try:
        if sys.argv[1] == "worker":
            worker(int(sys.argv[2]), Path(sys.argv[3]), sys.argv[4])
        else:
            d = Path(sys.argv[2])
            p = validate(read_json(d / "current/profile.json"))
            check(p["proto"] == "wss" and (p["role"] == "client" or sys.argv[1] == "defaults"), "仅支持 WSS")
            cfg = settings(d)
            if sys.argv[1] == "live":
                print(json.dumps(measure(cfg)))
            elif sys.argv[1] == "defaults":
                print(json.dumps(cfg, indent=2))
            else:
                raise ValueError("未知测速命令")
    except (ValueError, KeyError, TypeError, OSError, http.client.HTTPException,
            subprocess.SubprocessError, asyncio.TimeoutError) as exc:
        sys.exit("测速失败 " + str(exc))
