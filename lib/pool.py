"""Discover only configured destinations. No address generation or subnet scans."""
from concurrent.futures import ThreadPoolExecutor
import errno
import http.client
import re
import hashlib
import ipaddress
from pathlib import Path
import json
import socket
import ssl
import statistics
import subprocess
import sys
import time
from collections import Counter
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from net import candidates, check, probe, read_json, unique
from speed import socks, settings
from guard import atomic, ranges as validated_ranges


SOURCE_ERRORS = (OSError, ValueError, TypeError, KeyError, http.client.HTTPException, RecursionError)


def get_json(url, via_proxy=False):
    parts = urlsplit(url)
    check(parts.scheme == "https" and parts.hostname, "需要 HTTPS")
    client = http.client.HTTPSConnection(parts.hostname, parts.port, timeout=5)
    try:
        if via_proxy:
            with socks(parts.hostname, parts.port or 443) as raw:
                client.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=parts.hostname)
        path = parts.path + (("?" + parts.query) if parts.query else "")
        client.request("GET", path, headers={"Accept": "application/dns-json" if parts.query
                                             else "application/json"})
        with client.getresponse() as reply:
            check(reply.status == 200, "无效的发现服务响应")
            buf = reply.read(65537)
            check(len(buf) <= 65536, "地址清单过大")
            return json.loads(buf.decode(), object_pairs_hook=unique)
    finally:
        client.close()


def dns_answer(data, host, qtype=1):
    check(isinstance(data, dict) and data.get("Status") == 0 and not data.get("TC"), "DNS 查询失败")
    answers = [a for a in data.get("Answer", []) if isinstance(a, dict)
               and isinstance(a.get("data"), str)]
    aliases = {str(a.get("name", "")).rstrip(".").lower(): a["data"].rstrip(".").lower()
               for a in answers if a.get("type") == 5}
    for _ in range(12):
        if host not in aliases:
            break
        host = aliases[host]
    check(host not in aliases, "DNS 别名链过长")
    return [a["data"] for a in answers if a.get("type") == qtype
            and str(a.get("name", "")).rstrip(".").lower() == host]


def https_hints(data, host, port):
    # Only ServiceMode for the configured HTTPS hostname and port. Never
    # delegate authorization to a TargetName or to a published IP prefix.
    if port != 443:
        return []
    result = []
    for record in dns_answer(data, host, 65):
        words = record.split()
        if len(words) < 3 or not re.fullmatch(r"[1-9][0-9]{0,4}", words[0]):
            continue
        if words[1] != "." and words[1].lower().rstrip(".") != host:
            continue
        fields = {}
        for word in words[2:]:
            key, _, value = word.partition("=")
            fields[key] = value.strip('"')
        if fields.get("port", "443") != "443":
            continue
        if "alpn" in fields and "http/1.1" not in fields["alpn"].split(",") and "no-default-alpn" in fields:
            continue
        for version, key in ((4, "ipv4hint"), (6, "ipv6hint")):
            for raw in fields.get(key, "").split(","):
                try:
                    parsed = ipaddress.ip_address(raw)
                    if parsed.version == version:
                        result.append(str(parsed))
                except ValueError:
                    continue
    return result


def feed_answer(data, host):
    check(isinstance(data, dict) and data.get("host") == host and
          type(data.get("expires")) is int and time.time() < data["expires"] and
          ("ipv4" in data or "ipv6" in data), "清单域名或有效期不符")
    items = []
    for family in (4, 6):
        addresses = data.get(f"ipv{family}", [])
        check(isinstance(addresses, list) and all(isinstance(ip, str) and
              ipaddress.ip_address(ip).version == family for ip in addresses), "清单地址格式不符")
        items.extend(addresses)
    check(len(items) <= 512, "清单超过 512 个入口")
    return items


def fetch(url, proxy, parse):
    try:
        return parse(get_json(url)), "direct"
    except SOURCE_ERRORS:
        if not proxy:
            raise
    return parse(get_json(url, via_proxy=True)), "socks"


def load_feed(d, host, url, proxy):
    tag = hashlib.sha256((host + "|" + url).encode()).hexdigest()[:24]
    cache = d / ("feed-" + tag + ".json")
    try:
        data, channel = fetch(url, proxy, lambda obj: obj)
    except SOURCE_ERRORS:
        # A cached list may only bridge a transport failure within its original lease.
        if not cache.exists() or time.time() - cache.stat().st_mtime > 86400:
            raise
        return feed_answer(read_json(cache), host), "cache"
    try:
        values = feed_answer(data, host)
    except SOURCE_ERRORS:
        cache.unlink(missing_ok=True)
        raise
    atomic(cache, json.dumps({"host": host, "expires": data["expires"],
                              "ipv4": data.get("ipv4", []), "ipv6": data.get("ipv6", [])}))
    return values, channel


def networks(data):
    v4 = validated_ranges(data)
    v6 = data.get("ipv6_cidrs", [])
    check(isinstance(v6, list) and len(v6) <= 128, "IPv6 地址范围错误")
    ipv6 = [ipaddress.IPv6Network(x) for x in v6 if isinstance(x, str)]
    check(len(ipv6) == len(v6) and all(n.prefixlen >= 16 and n.is_global and
          not n.is_multicast and not n.is_reserved for n in ipv6), "IPv6 地址范围错误")
    return v4 + [str(x) for x in ipv6]


def client_ranges(d, path, cfg):
    def parse(data):
        check(data["success"] is True, "CF 地址范围不可用")
        networks(data["result"])
        return {key: data["result"].get(key, []) for key in ("ipv4_cidrs", "ipv6_cidrs")}
    cache = d / "client-ranges.json"
    try:
        obj, channel = fetch("https://api.cloudflare.com/client/v4/ips", cfg["proxy_fallback"], parse)
        atomic(cache, json.dumps(obj))
    except SOURCE_ERRORS:
        if not cache.exists() or not 0 <= time.time() - cache.stat().st_mtime <= 86400:
            raise
        obj = read_json(cache)
        networks(obj)
        channel = "cache"
    atomic(path, json.dumps(obj))
    print("CF 客户端地址范围", channel, flush=True)


def discover(d, p, ranges_file, cfg, public=True):
    host = p["host"]
    ranges = [] if p.get("mode") == "direct" else networks(read_json(ranges_file))
    jobs = {}
    proxy = cfg["proxy_fallback"]

    def add_dns(key, url, parse):
        # Compare two views of the same name. A failure on one path never
        # discards the valid answers on the other. No new resolver or suffix.
        if cfg["peak"] and proxy:
            jobs[key] = lambda: (parse(get_json(url)), "direct")
            jobs[key+"-socks"] = lambda: (parse(get_json(url, via_proxy=True)), "socks")
        else:
            jobs[key] = lambda: fetch(url, proxy, parse)

    hosts = list(dict.fromkeys([host] + (cfg["entry_hosts"] if public else [])))
    for i, name in enumerate(hosts):
        suffix = f"-alias{i}" if i else ""
        jobs["system"+suffix] = lambda h=name: ([r[4][0] for r in socket.getaddrinfo(
            h, p["port"], socket.AF_UNSPEC if cfg["ipv6"] else socket.AF_INET,
            socket.SOCK_STREAM)], "system")
        if public and cfg["doh"]:
            for service, prefix in (("cloudflare", "https://cloudflare-dns.com/dns-query"),
                                    ("google", "https://dns.google/resolve")):
                if cfg.get("boost") and p["port"] == 443:
                    url = prefix + "?name=" + name + "&type=65"
                    add_dns(service+suffix+"-HTTPS", url,
                            lambda result, h=name: https_hints(result, h, p["port"]))
                for rec, num in (("A", 1), ("AAAA", 28)):
                    if num == 28 and not cfg["ipv6"]:
                        continue
                    url = prefix + "?name=" + name + "&type=" + rec
                    key = service+suffix+("-AAAA" if num == 28 else "")
                    add_dns(key, url, lambda result, h=name, n=num: dns_answer(result, h, n))
    if public:
        urls = [url for url in dict.fromkeys([cfg["feed"]] + cfg["feeds"]) if url]
        for i, url in enumerate(urls):
            jobs["feed" + (str(i+1) if i else "")] = lambda u=url: load_feed(d, host, u, proxy)
    counts, results, transport = {}, [], {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {name: pool.submit(fn) for name, fn in jobs.items()}
        for name, future in futures.items():
            try:
                found, channel = future.result()
                results.extend(found)
                counts[name] = len(set(found))
                transport[name] = channel
            except SOURCE_ERRORS as exc:
                counts[name] = -1
                transport[name] = type(exc).__name__
                print(f"跳过不可用入口来源 {name}，{type(exc).__name__}", file=sys.stderr)
    extra = d / "candidates.txt"
    static = []
    if extra.is_file():
        check(extra.stat().st_size <= 65536, "入口文件超过 64 KiB")
        for line in extra.read_text().splitlines():
            static.extend(line.partition("#")[0].split())
    counts["file"] = len(set(static))
    counts["pinned"] = int(bool(p["edge"]))
    trace = dict(host=host, time=int(time.time()), sources=counts, transport=transport)
    try:
        ips = candidates(p, ranges, static, results, ipv6=cfg["ipv6"], counts=trace)
    except ValueError as exc:
        atomic(d / "discovery.json", json.dumps(dict(trace, error=str(exc))))
        raise
    trace.update(ipv4=sum(":" not in ip for ip in ips), ipv6=sum(":" in ip for ip in ips))
    atomic(d / "discovery.json", json.dumps(trace))
    return sorted(ips), counts


def rotate(ips, active, n, offset):
    rest = [ip for ip in ips if ip != active]
    front = [active] if active in ips else []
    slots = min(len(rest), n - len(front))
    if not rest:
        return front, 0
    i = offset % len(rest)
    return front + (rest[i:] + rest[:i])[:slots], (i+slots) % len(rest)


def probe_error(exc):
    if isinstance(exc, ssl.SSLCertVerificationError):
        return "证书验证失败"
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "等待超时"
    if isinstance(exc, ssl.SSLError):
        return "TLS 协商失败"
    if isinstance(exc, OSError):
        return {errno.ENETUNREACH:"网络不可达，检查本机路由",
                errno.EHOSTUNREACH:"主机不可达", errno.EADDRNOTAVAIL:"缺少可用源地址",
                errno.ECONNREFUSED:"连接被拒绝", errno.ECONNRESET:"连接被重置",
                errno.EAFNOSUPPORT:"本机不支持该地址族",
                errno.EACCES:"本机访问受限"}.get(exc.errno, f"连接错误 {exc.errno}")
    if isinstance(exc, ValueError):
        return str(exc)[:60]
    return "HTTP 响应无效"


def ipv6_diagnosis(failed):
    """Consult only the local kernel. Never record the selected source or gateway."""
    targets = [r["ip"] for r in failed if ":" in r["ip"] and r["stage"] == "TCP"
               and r.get("errno") in (errno.ENETUNREACH, errno.EHOSTUNREACH, errno.EADDRNOTAVAIL)]
    if not targets:
        return []
    notes = []
    def query(*args):
        return subprocess.run(["ip", "-6", "-j", *args], timeout=2, capture_output=True,
                              text=True, check=False)
    try:
        addresses = query("addr", "show", "scope", "global")
        if addresses.returncode == 0:
            count = sum(1 for dev in json.loads(addresses.stdout) for info in dev.get("addr_info", [])
                        if info.get("family") == "inet6" and info.get("scope") == "global"
                        and not (info.get("tentative") or info.get("dadfailed")))
            notes.append(f"本机 scope global IPv6 地址数 {count}，不含地址检测中或冲突的地址。")
        for dest in targets[:4]:
            route = query("route", "get", dest)
            if route.returncode:
                notes.append(f"{dest} 本机 IPv6 路由查询失败，检查客户端和上游网关的 IPv6 配置。")
            else:
                notes.append(f"{dest} 本机路由查询成功，仍需核对出接口、源地址和上游可达性。")
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        notes.append("本机 IPv6 查询未完成，可用 ip -6 route get 加目标地址复查。")
    return notes


def screen(p, ips, workers=8, failed=None):
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3

    def test(ip):
        values, samples = [], []
        for attempt in (1, 2):
            timing = {}
            try:
                values.append(probe(p, ip, tls_context=ctx, timing=timing))
                samples.append(timing)
            except (OSError, ValueError, http.client.HTTPException) as exc:
                return dict(ip=ip, stage=timing.get("stage","TCP"), attempt=attempt,
                            errno=getattr(exc, "errno", None),
                            reason=probe_error(exc))
        row = {"ip": ip, "ms": round(statistics.median(values), 2)}
        for key in ("tcp","tls","ws"):
            if all(key in sample for sample in samples):
                row[key] = round(statistics.median(item[key] for item in samples), 2)
        return row

    rows = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for result in pool.map(test, ips):
            if "reason" not in result:
                rows.append(result)
            elif failed is not None:
                failed.append(result)
    return sorted(rows, key=lambda r: (r["ms"], r["ip"]))


def shortlist(rows, active, maximum, history):
    options = [r for r in rows if r["ip"] != active]
    # Every round includes a previously unmeasured or least recently tested address.
    # Even a high-RTT path thus gets a chance to win on goodput.
    fresh = sorted(options, key=lambda r: (history.get(r["ip"], 0), r["ms"]))
    n = min(maximum, len(options))
    if not n:
        return []
    seats = max(1, n // 2)
    selected = options[:n-seats]
    return selected + [r for r in fresh if r not in selected][:seats]


def explain(trace):
    """Describe this discovery only, independently of any previous speed test."""
    total = trace["ipv4"] + trace["ipv6"]
    notes = [f"来源合计 {trace['supplied']} 条，重复 {trace['duplicates']} 条，"
             f"格式、地址族或范围过滤 {trace['filtered']} 条，得到 {total} 个不同地址。"]
    bad = sum(n < 0 for n in trace["sources"].values())
    if bad:
        notes.append(f"{bad} 个查询或清单未成功，opp2cf discover 可查看各来源。")
    if total <= 2:
        notes.append(f"本轮来源合并后只有 {total} 个有效地址。若有同一服务的其他授权入口，"
                     "用 opp2cf add-host 或 add-feed 添加。提高下载并发不会增加地址。")
    if trace["checked"] < total:
        notes.append(f"本轮轮换检查 {trace['checked']} 个，其余留待后续检查。")
    stages = Counter(row["stage"] for row in trace["failed"])
    if stages:
        notes.append("双次握手未通过，按失败阶段统计 " +
                     "，".join(f"{name} {n} 个" for name, n in sorted(stages.items())) + "。")
    if trace["ipv6"] and trace["passed_v6"] == 0:
        failed = [r for r in trace["failed"] if ":" in r["ip"]]
        if failed:
            unreachable = sum(r["stage"] == "TCP" and r.get("errno") in (
                errno.ENETUNREACH, errno.EHOSTUNREACH, errno.EADDRNOTAVAIL) for r in failed)
            notes.append(f"本轮检查的 {len(failed)} 个 IPv6 均未通过，"
                         f"其中 {unreachable} 个报告不可达或缺少源地址。请用 opp2cf discover 看详情。")
    return notes


def collect(d, p, ranges_file, cfg, active, public=True):
    ips, counts = discover(d, p, ranges_file, cfg, public)
    cursor = d / "scan-offset.json"
    previous = read_json(cursor) if cursor.exists() else {}
    index = previous.get("offset", 0) if previous.get("host") == p["host"] else 0
    window, following = rotate(ips, active, cfg["window"], index)
    failed = []
    rows = screen(p, window, cfg["handshake_workers"], failed)
    atomic(cursor, json.dumps({"host": p["host"], "offset": following}))
    atomic(d / "ranked.json", json.dumps(rows))
    trace = read_json(d / "discovery.json")
    passed_v6 = sum(":" in row["ip"] for row in rows)
    trace.update(checked=len(window), passed=len(rows), entries=rows, failed=failed,
                 passed_v4=len(rows)-passed_v6, passed_v6=passed_v6)
    trace["notes"] = explain(trace)
    atomic(d / "discovery.json", json.dumps(trace))
    print(f"发现 {len(ips)} 个有效候选，本轮检查 {len(window)} 个，WSS 通过 {len(rows)} 个", flush=True)
    return rows, {"discovered": len(ips), "tested_wss": len(window), "passed_wss": len(rows),
                  "passed_v4": len(rows)-passed_v6, "passed_v6": passed_v6,
                  "sources": counts, "pool": ips, "ipv4": trace["ipv4"],
                  "ipv6": trace["ipv6"], "transport": trace["transport"], "notes": trace["notes"]}


if __name__ == "__main__":
    try:
        root = Path(sys.argv[1])
        client_ranges(root, Path(sys.argv[2]), settings(root))
    except SOURCE_ERRORS as error:
        sys.exit("入口范围检查失败 " + str(error))
