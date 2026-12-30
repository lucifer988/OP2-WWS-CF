"""Speed policy, data allowance and transactional post-switch checks."""
import asyncio
import http.client
import json
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from speed import settings, measure, trial, MIB, allowance, quick, TURBO, SMART, BOOST, PEAK, validate_settings
import paths
import quality
import stations
import uuid
from net import validate, read_json, check
from guard import atomic
from pool import collect, shortlist, ipv6_diagnosis

ERRORS = (ValueError, TypeError, KeyError, OSError, http.client.HTTPException, asyncio.TimeoutError)


def save(path, obj):
    atomic(path, json.dumps(obj, ensure_ascii=False, indent=2) + "\n")


class Budget:
    """Reserve before each attempt. Failed tests and interrupted requests still count."""
    def __init__(self, d, cfg):
        self.path = d / "speed-usage.json"
        self.cap = cfg["daily_mib"]
        self.cost = allowance(cfg)
        self.smart = cfg["smart"]
        self.spent = 0
        self.hour = int(time.time() // 3600)
        old = read_json(self.path) if self.path.exists() else {}
        self.used = {k: v for k, v in old.items() if int(k) >= self.hour - 24}

    def left(self):
        return self.cap - sum(self.used.values())

    def reserve(self, cost=None):
        cost = self.cost if cost is None else cost
        check(self.left() >= cost, "24 小时测速预算不足，未发起下载")
        key = str(self.hour)
        self.used[key] = self.used.get(key, 0) + cost
        save(self.path, self.used)
        self.spent += cost

    def settle(self, result, cost=None):
        # Only complete, measured attempts release unused reservations.
        if not self.smart:
            return
        cost = self.cost if cost is None else cost
        charge = max(1, (result["bytes"] + MIB - 1) // MIB)
        refund = max(0, cost - charge)
        key = str(self.hour)
        check(self.used[key] >= refund and self.spent >= refund, "测速预留记录错误")
        self.used[key] -= refund
        self.spent -= refund
        save(self.path, self.used)

    def update(self, report):
        # Spread recurring tests across the rolling window, including the
        # partial hour. Manual runs still share the same hard allowance.
        report["budget_left_mib"] = self.left()
        charged = report.get("reserved_mib", 0) + self.spent
        report["reserved_mib"] = charged
        if report["action"] in ("optimize", "failover"):
            spacing = (25 * 3600 * charged + self.cap - 1) // self.cap
            if self.smart:
                # Keep approximately 10% for short probes and a rescue comparison.
                spacing = (spacing * 10 + 8) // 9
            report["next_seconds"] = max(report["next_seconds"], spacing)
            report["budget_spacing"] = spacing


def current(d, p):
    if p["edge"]:
        return p["edge"]
    path = d / "active-peer.json"
    if path.exists():
        peer = read_json(path)
        if peer.get("host") == p["host"]:
            return peer["ip"]
    return "DNS"


def improved(rate, baseline, gain):
    return rate > baseline and rate * 100 >= baseline * (100 + gain)


def decide(baseline, tested, gain=0):
    if not tested:
        return None
    best = max(tested, key=lambda r: (r["mbps"], -r["ms"]))
    return best if improved(best["mbps"], baseline, gain) else None


def describe(label, result, target):
    speed = result["mbps"]
    print(f"{label}  {speed:.2f} Mbps  {'达到目标' if speed >= target else '低于目标'}"
          f"  {result['bytes']/MIB:.1f} MiB", flush=True)
    if "min_mbps" in result:
        print(f"  持续 {result['seconds']} 秒，最低 {result['min_mbps']}，峰值 {result['peak_mbps']}，"
              f"标准差 {result['std_mbps']} Mbps" + ("" if result["complete"] else "（已到流量上限）"),
              flush=True)


def interval(cfg, speed):
    if cfg["smart"]:
        hour = (int(time.time() // 3600) + cfg["utc_offset"]) % 24
        peak = cfg["peak_start"] <= hour < cfg["peak_end"]
        return 60 * cfg["below_minutes" if peak or speed < 150 else "above_minutes"]
    return cfg["above_minutes" if speed >= cfg["target_mbps"] else "below_minutes"] * 60


def remember(d, p, report):
    file = d / "history.json"
    old = read_json(file) if file.exists() else {}
    entries = old["rows"] if old.get("host") == p["host"] else []
    entries = [e for e in entries if e["time"] > time.time() - 7 * 86400]
    for row in report["tested"]:
        entries.append(dict(ip=row["ip"], time=report["time"], mbps=row["mbps"]))
    save(file, dict(host=p["host"], rows=entries[-384:]))


def prefer_history(d, p, rows, cfg):
    if cfg["smart"] or cfg["network_label"] != "default":
        scores = quality.priority(d, p["host"], cfg)
        return sorted(rows, key=lambda r: -scores.get(r["ip"], 0))
    path = d / "history.json"
    if not path.exists():
        return rows
    hist = read_json(path)
    if hist.get("host") != p["host"]:
        return rows
    now = time.time()
    prior = {r["ip"]: r["mbps"] for r in hist["rows"]
             if 0 <= now-r["time"] < 7*86400 and int(r["time"]//14400) % 6 == int(now//14400) % 6}
    # One seat for the best in this time slot, leaving the exploration quota intact.
    if not rows or not prior:
        return rows
    best = max(rows, key=lambda r: prior.get(r["ip"], 0))
    return [best] + [r for r in rows if r != best]


def same_split(old, new):
    # Compare normalized connection shares, not absolute speed (which changes
    # with the time of day). Total variation <= 5 percentage points is noise.
    def shares(rows):
        total = sum(row["mbps"] for row in rows)
        return {row["ip"]: row["mbps"]/total for row in rows} if total else {}
    a, b = shares(old), shares(new)
    return bool(a) and a.keys() == b.keys() and sum(abs(a[ip]-b[ip]) for ip in a) <= .10


def sustained_candidates(quick_rows, cfg, count, last):
    ranked = quality.diversify(sorted(quick_rows, key=lambda r: -r["mbps"]),
                               cfg["path_groups"], len(quick_rows))
    if not cfg["peak"] or len(ranked) <= count or count < 2:
        return ranked[:count], []
    # A long-RTT path can start slowly. Give the least recently timed entries
    # a full download too, even if they cannot win a short sprint.
    seats = min(2, max(1, count // 4))
    top = ranked[:count-seats]
    extra = sorted(ranked[len(top):], key=lambda row: last.get(row["ip"], 0))[:seats]
    return top + extra, [row["ip"] for row in extra]


def live_switch(d, p, cfg, report, budget, best, old_plan):
    rows = list(report["tested"])
    if not rows or (not best and cfg["lanes"] == 1):
        return False
    if not old_plan and report["active"] in report["passed_ips"]:
        rows.append({"ip": report["active"], "mbps": report["baseline"]["mbps"]})
    rows.sort(key=lambda r: -r["mbps"])
    eligible = [dict(ip=r["ip"], mbps=r["mbps"], ms=r.get("ms", 0)) for r in rows
                if r["mbps"] >= rows[0]["mbps"] * .5]
    stream_cap = report.get("stream_cap", cfg["streams"])
    cap = min(cfg["lanes"], stream_cap) if cfg["peak"] else cfg["lanes"]
    ranked = quality.diversify(eligible, cfg["path_groups"], len(eligible))
    routes = ranked[:cap]
    report.update(eligible=len(eligible), route_cap=cap, eligible_floor=round(rows[0]["mbps"]*.5, 3))
    if not best and len(routes) < 2:
        return False
    gain = cfg["min_gain_pct"]
    choices = [routes]
    if cfg["boost"]:
        # Include smaller groups when the additional links do not help.
        for width in (4, 2):
            if len(routes) > width:
                choices.append(routes[:width])
        if cfg["peak"] and len(routes) >= 2 and len(ranked) > 2:
            # High individual rates may share a bottleneck. Compare two
            # different pairs with a strong outsider, even with lanes=2.
            current_ips = {r["ip"] for r in old_plan.get("routes", [])} if old_plan else set()
            other = next((r for r in ranked[2:] if r["ip"] not in current_ips), ranked[2])
            choices.extend([[routes[0], other], [routes[1], other]])
        if cfg["peak"] and best and len(routes) > 1:
            choices.append(routes[:1])
        if old_plan and old_plan["until"] > time.time():
            choices = [c for c in choices if not same_split(old_plan["routes"], c)]
            if not choices and (not best or cfg["peak"]):
                report.update(status="keep", redundant=True,
                              reason="原入口和分配比例基本相同，跳过重复试用，保留当前方案")
                print(report["reason"])
                return True
        if not choices and best:
            choices.append(routes[:1])
    results = report["route_checks"] = []
    accepted = []
    # A fast single path can outperform the aggregate when two entrances share
    # a bottleneck. Test the single path only when there is headroom to gain.
    for attempt in choices:
        if budget.left() < budget.cost:
            report["limited"] = True
            break
        job = cfg
        control = report["baseline"]["mbps"]
        if cfg["peak"] and len(attempt) > cfg["streams"]:
            # A two-stream incumbent must not prevent a four-entry challenge.
            # Recheck the incumbent at that width before publishing any pending
            # plan, and require an improvement over BOTH controls.
            if budget.left() < budget.cost * (2 if attempt is choices[-1] else 3):
                report["limited"] = True
                continue
            width = next(n for n in widths_for(stream_cap) if n >= len(attempt))
            job = parallelism(cfg, width)
            budget.reserve()
            try:
                wide = measure(job)
            except ERRORS as exc:
                if stations.rate_error(exc):
                    raise stations.StationError(str(exc)) from exc
                report.setdefault("parallel_errors", []).append(dict(streams=width, reason=str(exc)[:120]))
                continue
            budget.settle(wide)
            report.setdefault("wide_controls", []).append(dict(streams=width, mbps=wide["mbps"]))
            control = max(control, wide["mbps"])
        detail, obj = check_routes(d, p, job, report, budget, attempt, control)
        results.append(detail)
        if "reason" not in detail:
            accepted.append((detail["post_switch"]["mbps"], detail, obj))
        if (cfg["smart"] and not cfg["peak"] and attempt is choices[-1] and len(attempt) > 1 and best and
                (not accepted or improved(best["mbps"], max(x[0] for x in accepted), gain))):
            choices.append(attempt[:1])
    if accepted:
        rate, selected, obj = max(accepted, key=lambda item: item[0])
        obj["until"] = int(time.time()) + 86400
        save(d / "paths.json", obj)
        report.update(selected, status="live", winner=selected["new_routes"][0]["ip"],
                      next_seconds=interval(cfg, rate))
        if selected["control_mbps"]:
            report["gain_pct"] = round(100 * (rate/selected["control_mbps"] - 1), 2)
        if cfg["peak"] and selected["trial_streams"] != cfg["streams"]:
            save(d/"concurrency.json", dict(host=p["host"], network=cfg["network_label"],
                 station=stations.token(cfg["url"]), time=int(time.time()),
                 streams=selected["trial_streams"], cap=stream_cap))
        print("新连接分配已生效，既有连接保留", flush=True)
    elif results:
        report.update(results[-1], status="retained" if cfg["boost"] else "rejected")
        print(report["reason"], flush=True)
    elif report.get("limited"):
        report.update(status="keep", reason="复测预算不足，保留当前分配")
    else:
        report.update(status="keep", reason="扩大并发后无法取得有效对照，保留当前分配")
    return True


def check_routes(d, p, cfg, report, budget, routes, control):
    pending = d / "paths.pending"
    token = uuid.uuid4().hex
    budget.reserve()
    obj = paths.plan(d, p, routes, 540, token)
    report.update(status="pending", new_routes=routes)
    save(d / "speed-report.json", report)
    save(pending, obj)
    detail = dict(new_routes=routes, trial_streams=cfg["streams"], control_mbps=control)
    try:
        try:
            measured = measure(cfg)
        except ERRORS as exc:
            if stations.rate_error(exc):
                raise stations.StationError(str(exc)) from exc
            if cfg["peak"] and isinstance(exc, (OSError, asyncio.TimeoutError, http.client.HTTPException)):
                detail["reason"] = f"试用连接未能完成下载，跳过该组合（{type(exc).__name__}）"
                return detail, None
            raise
        budget.settle(measured)
        detail["post_switch"] = measured
        describe("单入口复测" if len(routes)==1 else "新连接组合复测", measured, cfg["target_mbps"])
        check(obj["until"] > time.time(), "试用计划已超时")
        used = set()
        for file in d.glob("bridge-*.json"):
            stats = read_json(file)
            if stats["plan"] == token:
                used.update(stats.get("upgraded", []) if cfg["boost"] else stats["assigned"])
                if cfg["boost"] and not set(stats["assigned"]).issubset({r["ip"] for r in routes}):
                    detail["reason"] = "试用期间出现基础入口回退，保留先前分配"
                if set(stats.get("cooldown", [])) & set(stats["assigned"]):
                    detail["reason"] = "新入口握手失败，恢复先前分配"
        detail["observed_routes"] = sorted(used)
        if not used or not used.issubset({r["ip"] for r in routes}) or routes[0]["ip"] not in used:
            detail["reason"] = "未能确认新入口实际承载复测流量，保留先前分配"
        elif cfg["boost"] and used != {r["ip"] for r in routes}:
            detail["reason"] = "未观察到全部试用入口承载新连接，保留先前分配"
        elif not improved(measured["mbps"], control, cfg["min_gain_pct"]):
            detail["reason"] = "新连接分配未达到提升门槛，恢复先前分配"
        return detail, obj
    finally:
        pending.unlink(missing_ok=True)


def evaluate(d, p, cfg, ranges_file, action):
    # Discard a partial comparison on rate limiting. Never compare different stations.
    if not (cfg["smart"] or cfg["backup_urls"]):
        # Legacy multi-file tests keep their mix, excluding cooled origins.
        active = stations.available(d, cfg)
        if cfg["urls"]:
            cfg = dict(cfg, urls=active)
        return assess(d, p, cfg, ranges_file, action)
    for url in stations.attempts(d, cfg):
        try:
            return assess(d, p, stations.single(cfg, url), ranges_file, action)
        except stations.StationError as exc:
            stations.block(d, cfg, url, exc)
            print("测速站不可用，冷却并从新基准开始", file=sys.stderr)
    raise ValueError("没有可用测速站，本轮不作速度判断")


def widths_for(cap):
    return [n for n in (2, 4) if n < cap] + [cap]


def concurrency(d, host, cfg, url):
    if cfg["boost"] and cfg["streams"] > 2:
        try:
            saved = read_json(d/"concurrency.json")
            if (saved["host"] == host and saved["network"] == cfg["network_label"]
                    and saved["station"] == stations.token(url)
                    and saved.get("cap") == cfg["streams"]
                    and 0 <= time.time()-saved["time"] < (3600 if cfg["peak"] else 21600)
                    and saved["streams"] in widths_for(cfg["streams"])):
                return saved["streams"]
        except ERRORS:
            pass
    return None


def parallelism(cfg, streams):
    # Keep range length per worker unchanged across both tests.
    return dict(cfg, streams=streams, sample_mib=max(streams, cfg["sample_mib"]*streams//cfg["streams"]))


def baseline(d, p, cfg, report, budget):
    count = concurrency(d,p["host"],cfg,cfg["url"])
    widths = [count or cfg["streams"]]
    if cfg["boost"]:
        report["stream_cap"] = cfg["streams"]
        options = widths_for(cfg["streams"])
        if count:
            report["parallel_note"] = "沿用同站一小时内的并发对照" if cfg["peak"] else "沿用同站六小时内的并发对照"
        elif len(options) == 1:
            report["parallel_note"] = "仅按当前测速上限测试，未进行多档对照"
        elif cfg["final_seconds"] and report["action"] in ("rank", "optimize"):
            # Leave room for two candidates and one live confirmation.
            if budget.left() >= budget.cost * (len(options) + 3):
                widths = options
            else:
                report["parallel_note"] = "预算不足以进行多档对照，保留候选与复测额度"
    attempts = []
    for n in widths:
        job = parallelism(cfg,n)
        budget.reserve()
        if cfg["boost"]:
            from perf import snapshot, delta
            before = snapshot()
        try:
            result = measure(job)
        except ERRORS as exc:
            if stations.rate_error(exc) or len(widths) == 1:
                raise stations.StationError(str(exc)) from exc
            report.setdefault("parallel_errors", []).append(dict(streams=n, reason=str(exc)[:120]))
            continue
        budget.settle(result)
        metrics = delta(before,snapshot()) if cfg["boost"] else None
        attempts.append((job,result,metrics))
    if not attempts:
        raise stations.StationError("测速站未返回有效基准")
    job,result,metrics = max(attempts, key=lambda row: row[1]["mbps"])
    if len(widths) > 1:
        report["parallel"] = [dict(streams=j["streams"],mbps=r["mbps"]) for j,r,_ in attempts]
        if len(attempts) == len(widths):
            save(d/"concurrency.json", dict(host=p["host"],network=cfg["network_label"],
                 station=stations.token(cfg["url"]),time=int(time.time()),streams=job["streams"],
                 cap=cfg["streams"]))
        print("基准并发选择", job["streams"], "路，独立候选按相同并发比较",flush=True)
    report.update(baseline=result,streams=job["streams"])
    if metrics:
        report["counters"] = metrics
        report["threshold_mbps"] = round(result["mbps"]*(1+cfg["min_gain_pct"]/100), 3)
    return job


def refresh_baseline(cfg, report, budget):
    """A long selection can outlast the congestion. Renew the control sample
    without spending the last confirmation or changing station/concurrency."""
    if budget.left() < 2 * budget.cost:
        report["refresh_skipped"] = True
        return
    from perf import snapshot, delta
    budget.reserve()
    before = snapshot()
    try:
        result = measure(cfg)
    except ERRORS as exc:
        raise stations.StationError(str(exc)) from exc
    budget.settle(result)
    report.update(opening_baseline=report["baseline"], baseline=result,
                  threshold_mbps=round(result["mbps"]*(1+cfg["min_gain_pct"]/100), 3),
                  counters=delta(before, snapshot()), next_seconds=interval(cfg, result["mbps"]))
    describe("切换前重新测量当前方案", result, cfg["target_mbps"])


def assess(d, p, cfg, ranges_file, action):
    budget = Budget(d, cfg)
    active = current(d, p)
    target = cfg["target_mbps"]
    old_plan = paths.active(d, p["host"], paths.generation(d)) if cfg["lanes"] else None
    hot = cfg["lanes"] and action == "optimize"
    auto_apply = action in ("optimize", "failover")
    report = {"time": int(time.time()), "host": p["host"], "active": active,
              "action": action, "target_mbps": target, "network":cfg["network_label"], "tested": [], "errors": [],
              "next_seconds": interval(cfg, 0), "winner": "", "status": "testing"}
    report["min_gain_pct"] = cfg["min_gain_pct"]
    report["streams"] = cfg["streams"]
    report["boost"] = cfg["boost"]
    report.update(peak=cfg["peak"], lanes=cfg["lanes"])
    if cfg["smart"] or cfg["backup_urls"]:
        report["station"] = stations.token(cfg["url"])
        report["site"] = stations.urlsplit(cfg["url"]).hostname
    if old_plan:
        report["active_routes"] = old_plan["routes"]
        report["active"] = " + ".join(r["ip"] for r in old_plan["routes"])
    path = d / "speed-report.json"
    check(budget.left() >= budget.cost, "24 小时测速预算不足，保留上次结果")
    save(path, report)
    try:
        if action != "failover":
            cfg = baseline(d, p, cfg, report, budget)
            baseline_at = time.monotonic()
            describe(f"当前 {report['active']}", report["baseline"], target)
            report["next_seconds"] = interval(cfg, report["baseline"]["mbps"])
            if action == "speed":
                report["status"] = "measured"
                return
        rows, stats = collect(d, p, ranges_file, cfg, active)
        match = d / "tested-at.json"
        prev = read_json(match, 131072) if match.exists() else {}
        if prev.get("host") != p["host"] or prev.get("network", "default") != cfg["network_label"]:
            prev = {}
        ips = stats.pop("pool")
        history = {ip: prev["tested"][ip] for ip in ips if ip in prev.get("tested", {})}
        sustained = {ip: prev["sustained"][ip] for ip in ips if ip in prev.get("sustained", {})}
        report.update(stats)
        report["passed_ips"] = [r["ip"] for r in rows]
        rows = prefer_history(d, p, rows, cfg)
        omit = "" if old_plan and action != "failover" else active
        options = shortlist(rows, omit, cfg["challengers"], history)
        report.update(shortlisted=len(options), excluded_current=omit in report["passed_ips"],
                      challenger_cap=cfg["challengers"])

        def test(item, job, dest, reserve_extra=0):
            ip = item["ip"]
            cost = allowance(job)
            if budget.left() < cost + reserve_extra + (budget.cost if auto_apply else 0):
                report["limited"] = True
                print("流量预算不足，停止追加候选", flush=True)
                return False
            budget.reserve(cost)
            history[ip] = time.time_ns()
            if dest == "tested" and job["final_seconds"]:
                sustained[ip] = history[ip]
            save(match, {"host": p["host"], "network": cfg["network_label"],
                         "tested": history, "sustained": sustained})
            print(f"独立隧道测试 {ip}，WSS {item['ms']} ms", flush=True)
            try:
                result = asyncio.run(trial(d, p, ip, job))
                budget.settle(result, cost)
                report[dest].append(dict(ip=ip, ms=item["ms"], **result))
                describe(ip, result, target)
            except ERRORS as exc:
                if stations.rate_error(exc):
                    raise stations.StationError(str(exc)) from exc
                report["errors"].append({"ip": ip, "reason": str(exc)[:220]})
                print(f"{ip} 测速失败，跳过。{exc}", file=sys.stderr)
            save(path, report)
            return True

        n = max(cfg["finalists"], cfg["lanes"])
        report["final_cap"] = n if cfg["final_seconds"] else None
        if cfg["boost"] and cfg["final_seconds"] and len(options) <= n:
            # Do not pay twice for the same independent tunnel if all qualify.
            # Include incumbents first when the remaining allowance is tight.
            members = {r["ip"] for r in old_plan["routes"]} if old_plan else set()
            finals = sorted(options, key=lambda item: item["ip"] not in members)
            report.update(quick=[], direct_final=True)
            print("候选均有复测名额，直接进行持续下载比较", flush=True)
        elif cfg["final_seconds"]:
            report["quick"] = []
            for item in options:
                if not test(item, quick(cfg), "quick", budget.cost):
                    break
            finals, report["rotation"] = sustained_candidates(report["quick"], cfg, n, sustained)
            print(f"初筛完成，持续复测 {len(finals)} 个入口", flush=True)
        else:
            finals = options
        report["final_count"] = len(finals)
        for item in finals:
            if not test(item, cfg, "tested"):
                break
        report["tested"].sort(key=lambda r: (-r["mbps"], r["ms"]))
        if (cfg["peak"] and action == "optimize" and report["tested"]
                and time.monotonic() - baseline_at >= 90):
            refresh_baseline(cfg, report, budget)
        remember(d, p, report)
        quality.update(d, p["host"], cfg, report)
        if old_plan and hot and cfg["smart"]:
            # Revalidate the existing routes even if no alternative beats the gain threshold.
            members = {r["ip"] for r in old_plan["routes"]}
            good = {r["ip"] for r in report["tested"]}
            if members and members.issubset(good) and old_plan["until"] > time.time():
                old_plan["until"] = int(time.time()) + 86400
                save(d / "paths.json", old_plan)
                report["renewed"] = True
        if cfg["boost"] and report.get("baseline"):
            report["measured_count"] = len(report["tested"])
        best = decide(report.get("baseline", {}).get("mbps", 0), report["tested"], cfg["min_gain_pct"])
        if hot and live_switch(d, p, cfg, report, budget, best, old_plan):
            return
        if best:
            report["winner"] = best["ip"]
            report["status"] = "pending" if auto_apply else "recommended"
            print(f"本轮优选 {best['ip']}，{best['mbps']:.2f} Mbps", flush=True)
        elif options and not report["tested"]:
            report["status"] = "unavailable"
            raise ValueError("没有取得候选下载成绩，保留配置。请检查测速端点、预算或隔离权限")
        elif action == "failover":
            raise ValueError("无可用的替代入口")
        else:
            report["status"] = "keep"
            report["reason"] = ("本轮没有达到提升门槛的方案，保留当前配置" if options else
                                "没有其他通过双次握手的候选，保留当前配置")
            print(report["reason"], flush=True)
    except BaseException as exc:
        report["reason"] = str(exc)[:220]
        report["status"] = "incomplete"
        raise
    finally:
        budget.update(report)
        save(path, report)


def confirm(d, p, cfg):
    path = d / "speed-report.json"
    report = read_json(path, 262144)
    check(report["status"] == "pending" and report["host"] == p["host"]
          and p["edge"] and p["edge"] == report["winner"], "复测记录与新入口不匹配")
    budget = Budget(d, cfg)
    report["status"] = "rejected"
    try:
        budget.reserve()
        selected = stations.pinned(cfg, report["station"]) if "station" in report else cfg
        if cfg["boost"]:
            selected = parallelism(selected, report["streams"])
        try:
            result = measure(selected)
        except ERRORS as exc:
            if "station" in report:
                stations.block(d, cfg, selected["url"], exc)
            raise
        budget.settle(result)
        report["post_switch"] = result
        describe("切换后实测", result, cfg["target_mbps"])
        check(improved(result["mbps"], report.get("baseline", {}).get("mbps", 0), cfg["min_gain_pct"]),
              "切换后速度未达到提升门槛")
        report["next_seconds"] = interval(cfg, result["mbps"])
        report["status"] = "verified"
    except BaseException as exc:
        report["reason"] = str(exc)[:220]
        raise
    finally:
        budget.update(report)
        save(path, report)


def main(argv):
    action = argv[1]
    d = Path(argv[2])
    p = validate(read_json(d / "current/profile.json"))
    check(p["role"] == "client" and p["proto"] == "wss", "仅支持 WSS 客户端")
    cfg = settings(d)
    if action in ("optimize", "failover"):
        # The manager lock excludes other writers, including abandoned trials.
        (d / "paths.pending").unlink(missing_ok=True)
    if action == "boost-limits":
        check(cfg["boost"], "只适用于已开启速度优先的客户端")
        check(len(argv) == 5 and argv[3] in ("1", "2", "4", "8") and argv[4].isascii()
              and argv[4].isdigit(), "格式为 opp2cf boost-limits 1/2/4/8 预算MiB")
        new = validate_settings(dict(cfg, streams=int(argv[3]), daily_mib=int(argv[4])))
        budget = Budget(d, new)
        save(d / "speed.json", new)
        print(f"测速上限 {new['streams']} 路，预算 {new['daily_mib']} MiB，"
              f"剩余 {max(0, budget.left())} MiB。下次测速生效，未切换入口。")
        return
    if action in ("add-feed", "add-host", "add-site", "network"):
        key = {"add-feed":"feeds", "add-host":"entry_hosts", "add-site":"backup_urls",
               "network":"network_label"}[action]
        if key == "network_label":
            cfg[key] = argv[3]
        elif argv[3] not in cfg[key]:
            cfg[key] = cfg[key] + [argv[3]]
        save(d / "speed.json", validate_settings(cfg))
        print("参数已保存，下一轮生效", key)
        return
    if action in ("peak", "peak-off"):
        config = d / "speed.json"
        backup = d / "speed.before-peak.json"
        if action == "peak":
            if not cfg["peak"]:
                # Preserve even sparse v1.5 settings without adding new keys.
                save(backup, read_json(config) if config.exists() else {})
            cfg.update(PEAK)
            # Never start sharing traffic across different endpoints unless
            # the operator had already enabled multiple paths.
            cfg["lanes"] = max(4, cfg["lanes"]) if cfg["lanes"] >= 2 else 1
            save(config, validate_settings(cfg))
            print("高峰加速已开启，测速滚动额度 1 TiB，已用流量继续计入。"
                  f"新连接最多使用 {cfg['lanes']} 个入口。")
        else:
            check(cfg["peak"] and backup.is_file(), "找不到运行中的高峰加速及其设置备份")
            previous = read_json(backup)
            validate_settings(previous)
            save(config, previous)
            backup.unlink()
            print("已恢复高峰加速前的测速设置。已验证的分配保留到期，按需执行 opp2cf auto 恢复自动任务。")
        (d / "smart-state.json").unlink(missing_ok=True)
        (d / "concurrency.json").unlink(missing_ok=True)
        return
    if action in ("boost", "boost-off", "smart", "smart-off", "turbo", "normal"):
        check(not cfg["peak"], "请先运行 opp2cf peak-off 退出高峰加速")
    if action in ("boost", "boost-off"):
        config = d / "speed.json"
        backup = d / "speed.before-boost.json"
        if action == "boost":
            if not cfg["boost"]:
                save(backup, cfg)
            cfg.update(BOOST)
            # Preserve single-path deployments. Broaden an existing multi-path
            # deployment only for trials, after the same tunnel is verified.
            if cfg["lanes"] >= 2:
                cfg["lanes"] = max(4, cfg["lanes"])
            save(config, validate_settings(cfg))
            print("速度优先已生效，预算", cfg["daily_mib"], "MiB，保留滚动用量和原测速源")
        else:
            check(backup.exists(), "没有速度优先前的设置备份")
            previous = validate_settings(read_json(backup))
            save(config, previous)
            backup.unlink()
            print("已停止自动任务并恢复速度优先前的测速配置")
        (d / "smart-state.json").unlink(missing_ok=True)
        return
    if action in ("smart", "smart-off"):
        check(not cfg["boost"], "当前为速度优先，请先运行 opp2cf boost-off，或用 opp2cf auto 恢复当前模式")
        config = d / "speed.json"
        backup = d / "speed.before-smart.json"
        if action == "smart":
            if not cfg["smart"]:
                save(backup, cfg)
                cfg.update(SMART)
                cfg["streams"] = max(4, cfg["streams"])
                save(config, validate_settings(cfg))
            print("智能保速已配置，保留既有入口、分流数量和测速站")
        else:
            check(backup.exists(), "没有智能保速前的设置备份")
            save(config, validate_settings(read_json(backup)))
            backup.unlink()
            print("已恢复智能保速前的参数")
        (d / "smart-state.json").unlink(missing_ok=True)
        return
    if action in ("turbo", "normal", "lanes"):
        check(not cfg["smart"] or action == "lanes", "请先执行 opp2cf smart-off 再更换模式")
        config = d / "speed.json"
        backup = d / "speed.before-turbo.json"
        if action == "turbo":
            if not backup.exists():
                save(backup, cfg)
            cfg.update(TURBO)
        elif action == "normal":
            check(backup.exists(), "没有高速模式前的配置备份")
            cfg = validate_settings(read_json(backup))
        else:
            cfg["lanes"] = int(argv[3])
        save(config, validate_settings(cfg))
        if action == "normal":
            backup.unlink()
        if action in ("normal", "lanes"):
            for name in ("paths.pending", "paths.json"):
                (d / name).unlink(missing_ok=True)
        print("配置已更新，下一轮生效", config)
        return
    if action == "confirm":
        confirm(d, p, cfg)
    elif action == "discover":
        collect(d, p, argv[3], cfg, current(d, p))
        trace = read_json(d / "discovery.json", 262144)
        for src, count in trace["sources"].items():
            print(f"{src}   {count if count >= 0 else '失败'}   {trace['transport'].get(src, '')}")
        print("去重并过滤后，IPv4", trace["ipv4"], "IPv6", trace["ipv6"])
        for note in trace.get("notes", []):
            print(note)
        for row in trace["entries"]:
            print(row["ip"], row["ms"], "ms    TCP", row.get("tcp"), "TLS", row.get("tls"),
                  "WS 升级", row.get("ws"), "ms")
        for item in trace.get("failed", []):
            print("失败", item["ip"], "第", item["attempt"], "次", item["stage"], item["reason"])
        for note in ipv6_diagnosis(trace.get("failed", [])):
            print(note)
        if not any(key.startswith("feed") or "alias" in key for key in trace["sources"]):
            print("没有额外授权域名或清单，多个 DNS 可能返回相同地址。")
    elif action == "latency":
        rows, _ = collect(d, p, argv[3], cfg, current(d, p), public=False)
        check(rows, "无可用入口")
    elif action in ("optimize", "speed", "rank", "failover"):
        evaluate(d, p, cfg, argv[3], action)
    else:
        raise ValueError("未知选路命令")


if __name__ == "__main__":
    try:
        main(sys.argv)
    except ERRORS as exc:
        sys.exit("选路未完成 " + str(exc))
