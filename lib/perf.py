"""Read-only Linux counters and opt-in, bounded transfers of synthetic data."""
import http.client
import os
from pathlib import Path
import ssl
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from net import check, read_json, validate
from selector import Budget, ERRORS, save, widths_for
import stations
from speed import MIB, check_throttle, direct_connect, endpoint, measure, settings, socks


def read(path):
    try:
        return Path(path).read_text(errors="replace").strip()
    except OSError:
        return ""


def snapshot():
    cpus, threads, tcp = {}, {}, {}
    for line in read("/proc/stat").splitlines():
        parts = line.split()
        if parts and parts[0].startswith("cpu") and parts[0][3:].isdigit():
            values = list(map(int, parts[1:9]))
            cpus[parts[0]] = (sum(values), values[3] + values[4])
    lines = [s.split() for s in read("/proc/net/snmp").splitlines() if s.startswith("Tcp:")]
    if len(lines) == 2:
        tcp = dict(zip(lines[0][1:], map(int, lines[1][1:])))
    for proc in Path("/proc").glob("[0-9]*"):
        name = read(proc / "comm")
        if name == "ppp":
            group = "ppp"
        elif name.startswith("python") and "/lib/supervise.py\x00relay" in read(proc / "cmdline"):
            group = "tls"
        elif proc.name == str(os.getpid()):
            group = "test"
        else:
            continue
        for thread in (proc / "task").glob("[0-9]*"):
            info = read(thread / "stat").rpartition(") ")[-1].split()
            if len(info) > 19:
                key = (group, thread.name, info[19])
                threads[key] = (int(info[11]) + int(info[12])) / os.sysconf("SC_CLK_TCK")
    return dict(cores=cpus, tcp=tcp, threads=threads, time=time.monotonic())


def delta(a, b):
    elapsed = max(.001, b["time"]-a["time"])
    cores, busy = [], {}
    for key, (total, idle) in b["cores"].items():
        if key in a["cores"]:
            dt, di = a["cores"][key]
            if total > dt:
                cores.append(round(100*(1-(idle-di)/(total-dt)), 1))
    for key, value in b["threads"].items():
        if key in a["threads"]:
            cpu = round(100*(value-a["threads"][key])/elapsed, 1)
            busy[key[0]] = max(cpu, busy.get(key[0], 0))
    tcp = {k: b["tcp"].get(k, 0) - a["tcp"].get(k, 0) for k in ("OutSegs", "RetransSegs")}
    rate = None
    if tcp["OutSegs"] > 0 and tcp["RetransSegs"] >= 0:
        rate = round(100*tcp["RetransSegs"]/tcp["OutSegs"], 3)
    return dict(peak_core_pct=max(cores, default=None), max_thread_pct=busy,
                tcp=tcp, retrans_pct=rate)


def environment(d):
    devices = {}
    for net in Path("/sys/class/net").glob("*"):
        if net.name != "lo":
            devices[net.name] = {k: read(net / k) or None for k in ("speed", "mtu", "operstate")}
    stack = {n: read("/proc/sys/net/ipv4/" + n) for n in
             ("tcp_congestion_control", "tcp_rmem", "tcp_wmem", "tcp_window_scaling")}
    perf = d / "current/performance.json"
    return dict(cpus=len(os.sched_getaffinity(0)), cpu_max=read("/sys/fs/cgroup/cpu.max"),
                performance=read_json(perf) if perf.exists() else {}, devices=devices, tcp=stack)


def upload(url, direct):
    # Never read user files. Only send a fixed-size synthetic body to an explicitly configured sink.
    parts = endpoint(url)
    size = 16 * MIB
    request = (f"POST {parts.path} HTTP/1.1\r\nHost: {parts.netloc}\r\n"
               f"Content-Length: {size}\r\nContent-Type: application/octet-stream\r\n"
               "Connection: close\r\n\r\n")
    ctx = ssl.create_default_context()
    with (direct_connect if direct else socks)(parts.hostname, parts.port or 443) as raw:
        with ctx.wrap_socket(raw, server_hostname=parts.hostname) as tls:
            tls.sendall(request.encode("ascii"))
            block = os.urandom(262144)
            start = time.monotonic()
            for _ in range(size // len(block)):
                tls.sendall(block)
            with http.client.HTTPResponse(tls) as reply:
                reply.begin()
                check_throttle(reply)
                check(200 <= reply.status < 300, "上传目标未确认成功")
            elapsed = time.monotonic()-start
            return dict(mbps=round(size*8/elapsed/1e6, 3), bytes=size, seconds=round(elapsed, 4))


def tunnel(n):
    return "隧道" + "一二三四五六七八"[n-1] + "路" if n > 1 else "隧道单路"


def analyse(tests, target, cap=8):
    hints = []
    def rate(name):
        return tests.get(name, {}).get("mbps", 0)
    base = rate("客户端直连")
    one, many = rate("隧道单路"), rate(tunnel(cap))
    if base and base < target:
        hints.append("客户端直连也低于目标，先复核本地接入与测速站容量。")
    if rate("VPS 出口") and rate("VPS 出口") < target:
        hints.append("服务端到测速站低于目标，请换独立站点复测并检查 VPS 出口。")
    if rate("两端直连") and rate("两端直连") < target:
        hints.append("两端 HTTPS 直连也低于目标，检查两端之间的基础线路。")
    if one and many > one * 1.5:
        hints.append("多连接明显较快，单流可能受时延、窗口或单线程处理能力影响。")
    if many and one > many * 1.2:
        hints.append("上限并发慢于单路，请复测较低并发，核对两端 CPU 和站点并发限制。")
    if many and base > many * 1.3:
        hints.append("客户端直连明显较快，请在服务端运行相同诊断对照出口和 CPU。")
    results = [(n, rate(tunnel(n))) for n in range(1, cap+1) if rate(tunnel(n))]
    if len(results) >= 2:
        width, value = max(results, key=lambda pair: pair[1])
        hints.append(f"本组隧道下载最高为 {width} 路 {value} Mbps。仅作诊断，未修改业务分配。")
    if any((v.get("counters", {}).get("peak_core_pct") or 0) >= 90 for v in tests.values()):
        hints.append("系统至少一个核心繁忙，请结合进程单线程占用核对是否存在计算瓶颈。")
    for name, row in tests.items():
        if "error" in row:
            hints.append(f"{name}没有有效结果，先核对端点、响应和流量预算。")
        stats = row.get("counters", {})
        for group, load in stats.get("max_thread_pct", {}).items():
            if load >= 85:
                label = {"ppp": "OpenPPP2", "tls": "TLS 转发", "test": "测速程序"}[group]
                hints.append(f"{name}期间{label}单线程接近满载（{load}%），建议复测确认。")
        if (stats.get("retrans_pct") or 0) > 1 and stats["tcp"]["OutSegs"] > 100:
            hints.append(f"{name}期间系统 TCP 重传占比较高，检查拥塞及丢包。")
    return hints or ["本次未定位明显瓶颈。建议按同一目标分时复测，比较两端报告。"]


def recent_station(d, profile, cfg):
    """Use the last comparable station if still configured and available."""
    try:
        r = read_json(d / "speed-report.json", 262144)
        if (r["host"] == profile["host"] and r["network"] == cfg["network_label"]
                and 0 <= time.time() - r["time"] < 21600 and r.get("baseline", {}).get("mbps")
                and r["status"] in ("keep", "live", "verified", "measured", "retained", "recommended")):
            return r.get("station")
    except ERRORS:
        pass
    return None


def diagnostic_group(client, cap, sustained):
    group = [("客户端直连" if client else "VPS 出口", cap, True)]
    if client:
        counts = widths_for(cap) if sustained else [cap]
        for n in sorted(set([1] + counts)):
            group.append((tunnel(n), n, False))
    return group


def run(d, sustained=False):
    profile = validate(read_json(d / "current/profile.json"))
    client = profile["role"] == "client"
    cfg = settings(d)
    budget = Budget(d, cfg)
    cap = cfg["streams"]
    group = diagnostic_group(client, cap, sustained)
    extras = []
    if client and cfg["peer_url"]:
        extras.append(("两端直连", cfg["peer_url"], cap, True, False))
    if cfg["upload_url"]:
        extras.append(("隧道上传" if client else "VPS 上传", cfg["upload_url"], 1, not client, True))
    size = min(cfg["final_mib"], 512) if sustained else 64
    duration = min(cfg["final_seconds"] or 15, 15) if sustained else 0
    report = dict(host=profile["host"], role=profile["role"], time=int(time.time()),
                  system=environment(d), target_mbps=cfg["target_mbps"], tests={},
                  sustained=sustained, streams=cap, attempts=[], skipped=[], complete=False,
                  network=cfg["network_label"], per_test_mib=size, seconds_limit=duration)
    file = d / "performance-report.json"
    print("本机参数", report["system"], flush=True)
    old = stations.state(d)
    for url in stations.urls(cfg):
        if stations.cooling(old, url):
            site = stations.hostname(url)
            report["skipped"].append(site)
            print("跳过冷却中的测速站", site, flush=True)
    groups = min(2, sum(not stations.cooling(old, u) for u in stations.urls(cfg)))
    max_cost = size * len(group) * groups + sum(16 if item[-1] else 64 for item in extras)
    print("持续诊断" if sustained else "快速诊断", "并发上限", cap,
          "路，本次含备用站最多预留", max_cost, "MiB，预算剩余", max(0, budget.left()), "MiB", flush=True)
    if not sustained:
        print("短测包含连接启动阶段的影响。持续比较可用 opp2cf diagnose --sustain。", flush=True)

    def test(label, url, streams, direct, post=False, extra=False):
        cost = 16 if post else (64 if extra else size)
        seconds = 0 if extra else duration
        row = dict(site=stations.hostname(url), station=stations.token(url),
                   streams=streams, direct=direct)
        if stations.cooling(stations.state(d), url):
            row["error"] = "测速站仍在冷却中"
        elif budget.left() < cost:
            row["error"] = "剩余预算不足，未发起传输"
            row["budget_limited"] = True
        else:
            # The same 64 MiB Range size per connection at each sustained
            # width allows a file that works at 8 streams to work at 1.
            chunk = min(cost, 64 * streams) if seconds else cost
            job = dict(stations.single(cfg, url), streams=streams, samples=1,
                       sample_mib=chunk, final_mib=cost, final_seconds=seconds, stream_seconds=20)
            budget.reserve(cost)
            before = snapshot()
            try:
                result = upload(url, direct) if post else measure(job, direct=direct)
            except ERRORS as exc:
                row["error"] = str(exc)[:180]
                if stations.rate_error(exc):
                    stations.block(d, cfg, url, exc)
                    row["throttled"] = True
            else:
                row.update(result, counters=delta(before, snapshot()))
                budget.settle(result, cost)
        if "error" in row:
            print(label, row["site"], row["error"], flush=True)
        else:
            count = row["counters"]
            timing = ""
            if seconds:
                timing = f"    {row['seconds']} 秒"
                if not row.get("complete"):
                    timing += "（先到流量上限）"
                if row.get("steady_mbps") is not None:
                    timing += f"    去掉前两秒 {row['steady_mbps']} Mbps"
                if "first_headers_ms" in row:
                    timing += (f"    首个有效响应头 {row['first_headers_ms']} ms"
                               f"    含建连 {row['wall_mbps']} Mbps")
            print(f"{label}  {streams} 连接  {row['mbps']} Mbps{timing}    "
                  f"最高单核 {count['peak_core_pct']}%    单线程 {count['max_thread_pct']}    "
                  f"系统 TCP 重传 {count['retrans_pct']}%", flush=True)
        return row

    def persist():
        report.update(reserved_mib=budget.spent, budget_left_mib=budget.left())
        save(file, report)

    best = -1
    if groups:
        preferred = recent_station(d, profile, cfg) if client else None
        for url in stations.attempts(d, cfg, preferred=preferred, limit=groups):
            if report["attempts"] and budget.left() < len(group)*size:
                print("额度不足以完整重测备用站，保留上一组的诊断记录。")
                break
            site = stations.hostname(url)
            print("本组测速站", site, flush=True)
            rows = {}
            attempt = dict(site=site, station=stations.token(url), tests=rows)
            report["attempts"].append(attempt)
            for label, streams, direct in group:
                row = rows[label] = test(label, url, streams, direct)
                persist()
                if "error" in row:
                    # Do not send another request after a refusal. A local
                    # direct-connect error alone need not prevent a SOCKS test.
                    if row.get("throttled") or row.get("budget_limited") or not direct:
                        break
            valid = sum("mbps" in row for row in rows.values())
            attempt["complete"] = valid == len(group)
            if valid > best:
                best = valid
                report.update(site=site, station=attempt["station"], tests=dict(rows))
            if attempt["complete"]:
                report["complete"] = True
                break
            print("本组未完成，换站时将重测整组。", flush=True)
    else:
        print("测速站均在冷却中，未发起常规下载。")
    for args in extras:
        label = args[0]
        report["tests"][label] = test(*args, extra=True)
        persist()
    if report["complete"]:
        report["hints"] = analyse(report["tests"], cfg["target_mbps"], cap)
    else:
        report["hints"] = ["没有完整的同站对照。保留分站记录，无法据此判断线路瓶颈。"]
    report["complete"] = report["complete"] and not any(
        "error" in row for row in report["tests"].values())
    persist()
    print(*report["hints"], sep="\n")
    print("本次计入", budget.spent, "MiB    详细报告", file)
    check(report["complete"], "部分诊断未完成，请查看分站记录及冷却状态。")


if __name__ == "__main__":
    try:
        run(Path(sys.argv[1]), "--sustain" in sys.argv[2:])
    except ERRORS as exc:
        sys.exit(str(exc))
