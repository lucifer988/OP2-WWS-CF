"""One scheduled decision under the manager's lock. All timestamps are Unix seconds."""
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from net import read_json, validate, check
from selector import Budget, ERRORS, save, concurrency
import quality
from datetime import datetime, timedelta, timezone
from speed import settings, measure, allowance, quick, BOOST, PEAK
import stations


def peak(now, cfg):
    hour = (int(now//3600) + cfg["utc_offset"]) % 24
    return cfg["peak_start"] <= hour < cfg["peak_end"]


def band(rate):
    for threshold, name in ((250, "优秀"), (150, "正常"), (100, "观察"), (50, "低速")):
        if rate >= threshold:
            return name
    return "严重降速"


def delay(rate, cfg, high):
    minutes = cfg["peak_minutes"] if high else cfg["probe_minutes"]
    if rate < 100:
        minutes = min(1 if high else 2, minutes)
    elif rate < 150:
        minutes = min(3 if high else 5, minutes)
    return minutes * 60


def reference(d, p, cfg, now, token, streams=None):
    # A fresh measured aggregate on the same station is comparable. Stored
    # weights are historical per-entry rates and must never be summed.
    try:
        row = read_json(d/"speed-report.json", 262144)
        width = row.get("trial_streams", row.get("streams")) if row["status"] == "live" else row.get("streams")
        if (row["host"] != p["host"] or row.get("network") != cfg["network_label"]
                or row.get("station") != token or not 0 <= now-row["time"] <= 6*3600
                or row["status"] not in ("keep", "retained", "live", "verified", "measured")
                or width != (streams or cfg["streams"])):
            return None
        key = "post_switch" if row["status"] in ("live", "verified") else "baseline"
        result = row[key]
        if result.get("seconds", 0) >= 5:
            return result["mbps"]
    except ERRORS:
        pass
    return None


def probe(d, cfg, budget, avoid=None, verify=False, host=None):
    for url in stations.attempts(d, cfg, avoid):
        cap = min(512 if cfg["peak"] else 256, cfg["final_mib"]) if verify else cfg["probe_mib"]
        if budget.left() < cap:
            raise ValueError("复核预算不足" if verify else "轻测预算不足")
        count = cfg["streams"] if cfg["boost"] else min(4, cfg["streams"])
        count = concurrency(d,host,cfg,url) or count
        chunk = min(cap, 64 * count) if cfg["peak"] and verify else cap
        job = dict(stations.single(cfg, url), final_seconds=7 if verify else 0,
                   final_mib=cap, sample_mib=chunk, streams=count, samples=1, stream_seconds=5)
        budget.reserve(cap)
        try:
            result = measure(job)
        except ERRORS as exc:
            stations.block(d, cfg, url, exc)
            continue
        budget.settle(result, cap)
        return dict(rate=result["mbps"], streams=count, site=urlsplit(url).hostname,
                    token=stations.token(url), bytes=result["bytes"], at=int(time.time()))
    raise ValueError("测速站无有效读数，不判为降速")


def recent_load(d, previous, now):
    # No demand is not a slow link. Count only observed downstream bytes.
    readings = {}
    for f in d.glob("bridge-*.json"):
        try:
            row = read_json(f)
            if 0 <= now - row["time"] <= 20:
                readings[str(row["pid"])] = row["down_bytes"]
        except ERRORS:
            continue
    old = previous.get("counters", {})
    elapsed = now - previous.get("checked", now)
    if not 20 <= elapsed <= 150:
        return readings, 0
    delta = sum(max(0, value - old.get(k, value)) for k, value in readings.items())
    return readings, round(delta*8/elapsed/1e6, 2)


def poll(d, p, cfg, due):
    now = int(time.time())
    high = peak(now, cfg)
    path = d / "smart-state.json"
    state = read_json(path) if path.exists() else {}
    if state.get("host") != p["host"] or state.get("network") != cfg["network_label"]:
        state = dict(host=p["host"], network=cfg["network_label"], low=0)
    budget = Budget(d, cfg)
    readings, load = recent_load(d, state, now)
    if high and not state.get("peak") and "next_probe" in state:
        state["next_probe"] = min(state["next_probe"],
                                  state.get("measured", now)+cfg["peak_minutes"]*60)
    state.update(checked=now, peak=high, counters=readings, traffic_mbps=load)
    full = now >= due
    reason = "定期完整优选" if full else "等待下一次轻测"
    emergency = False
    try:
        if now >= state.get("next_probe", 0) and not full:
            # A 300 Mbps transfer is no evidence of a healthy gigabit link.
            skip_at = max(250, cfg["target_mbps"] * .85) if cfg["peak"] else 250
            if load >= skip_at:
                state.update(low=0, next_probe=now+delay(load, cfg, high),
                             band="业务流量充足", rate=load, measured=now)
                reason = f"实际下载已达 {skip_at:g} Mbps，跳过本轮轻测"
            else:
                previous = state.get("probe", {})
                if now - previous.get("at", 0) > 900:
                    state["low"] = 0
                try:
                    first = probe(d, cfg, budget, previous.get("token") if state["low"] else None, host=p["host"])
                    state["probe"] = first
                    rate = first["rate"]
                    state.pop("confirmation", None)
                    slow_drop = False
                    state.pop("reference", None)
                    if cfg["boost"]:
                        ref = reference(d, p, cfg, now, first["token"], first["streams"])
                        state["reference"] = ref
                        ratio = .75 if cfg["peak"] else .5
                        if rate < 150 or (ref and rate < ref*ratio):
                            if rate < 50:
                                avoid = first["token"]
                            else:
                                avoid = None
                            confirm = probe(d, cfg, budget, avoid, verify=True,host=p["host"])
                            state["confirmation"] = confirm
                            rate = confirm["rate"]
                            slow_drop = bool(ref and first["token"] == confirm["token"]
                                             and first["streams"] == confirm["streams"]
                                             and max(first["rate"],rate) < ref*ratio)
                            if slow_drop or (first["rate"] < 100 and rate < 100):
                                state["low"] = 1
                    elif rate < 50:
                        confirm = probe(d, cfg, budget, first["token"])
                        state["confirmation"] = confirm
                        rate = confirm["rate"]
                        if rate < 100:
                            state["low"] = 1
                    state["low"] = min(2, state["low"]+1) if rate < 100 or slow_drop else 0
                    state.update(band=band(rate), rate=rate, measured=now,
                                 next_probe=now+delay(rate, cfg, high))
                    label = "复核" if state.get("confirmation") else "轻测"
                    reason = f"{label} {rate} Mbps，{state['band']}"
                    if state["low"] == 2:
                        if now >= state.get("urgent_after", 0):
                            full, emergency = True, True
                            reason = "已连续确认降速，提前优选"
                        else:
                            reason = "仍在降速重试冷却期"
                except ERRORS as exc:
                    state.update(low=0, next_probe=now+180, band="未知", rate=None)
                    reason = str(exc)
        if full:
            # Protect enough data for the current path, one finalist and a live
            # confirmation. Scheduled rounds additionally leave a reserve.
            minimum = 3 * allowance(cfg) + (allowance(quick(cfg)) if cfg["final_seconds"] else 0)
            floor = 0 if emergency else int(cfg["daily_mib"] * .10)
            if budget.left() < minimum + floor:
                reason = "剩余额度只用于轻测及应急" if not emergency else "应急复测预算不足"
                full = False
                # Defer only this scheduled run. Low-speed checks must continue.
                if now >= due:
                    save(d / "speed.next", now+900)
            elif now < state.get("urgent_after", 0):
                full, reason = False, "完整优选冷却中"
            else:
                state.update(low=0, next_probe=now+delay(250, cfg, high),
                             urgent_after=now+cfg["urgent_minutes"]*60, last_trigger=now)
        state.update(reason=reason, decision="optimize" if full else "hold")
        print(reason, flush=True)
        return state["decision"]
    finally:
        if budget.spent or full:
            # Keep managed downloads out of the next passive-traffic sample.
            state["counters"] = {} if full else recent_load(d, {}, int(time.time()))[0]
        state.update(budget_left_mib=budget.left(), probe_charge_mib=budget.spent)
        save(path, state)


def status(d, show_quality):
    cfg = settings(d)
    p = validate(read_json(d / "current/profile.json"))
    tz = timezone(timedelta(hours=cfg["utc_offset"]))
    def clock(ts):
        return datetime.fromtimestamp(ts, tz).strftime("%m-%d %H:%M") if ts else "未安排"
    if show_quality:
        rows = quality.load(d, p["host"])
        print("网络    起始小时（4 小时段）   入口    平滑 Mbps    WSS ms    成功/失败")
        for row in sorted(rows, key=lambda x: -x["at"]):
            print(row["net"], row["slot"]*4, row["ip"], row.get("mbps", "-"), row.get("ms", "-"),
                  f"{row['ok']}/{row['fail']}")
        if not rows:
            print("暂无入口质量记录")
        return
    budget = Budget(d, cfg)
    print("智能保速", "开启" if cfg["smart"] else "未开启", "网络", cfg["network_label"],
          "UTC 偏移", cfg["utc_offset"], "高峰" if peak(time.time(), cfg) else "平峰")
    print("速度优先", "开启" if cfg["boost"] else "未开启",
          "测速并发上限", cfg["streams"], "持续复测名额", max(cfg["finalists"], cfg["lanes"]),
          "分流上限", cfg["lanes"])
    if cfg["peak"]:
        print(f"高峰加速已开启，UTC{cfg['utc_offset']:+d} 的 {cfg['peak_start']:02d}:00 至 "
              f"{cfg['peak_end']:02d}:00 每 {cfg['peak_minutes']} 分钟轻测，"
              f"平峰每 {cfg['probe_minutes']} 分钟。切换至少提升 {cfg['min_gain_pct']}%。")
        print("完整比较基础间隔", cfg["below_minutes"], "或", cfg["above_minutes"],
              "分钟，按用量和耗时延后。降速复核后可提前比较。")
    if cfg["boost"]:
        preset = PEAK if cfg["peak"] else BOOST
        if any(cfg[k] != preset[k] for k in ("streams", "daily_mib")):
            print(f"当前限额与预设不同。预设 {preset['streams']} 路、"
                  f"{preset['daily_mib']} MiB，实际 {cfg['streams']} 路、{cfg['daily_mib']} MiB。")
            print("只调整这两项可用 opp2cf boost-limits 并发数 预算MiB，已用流量继续计入。")
        if cfg["streams"] <= 2:
            print("测速上限为 1 或 2 路，未启用多档并发对照。此上限不限制应用连接数。")
        for url in stations.urls(cfg):
            n = concurrency(d,p["host"],cfg,url)
            if n:
                print("当前测速并发", n, "路", urlsplit(url).hostname)
        opened = hits = 0
        for f in d.glob("bridge-*.json"):
            try:
                row = read_json(f)
                if 0 <= time.time()-row["time"] < 20:
                    opened += row.get("warm_opened",0)
                    hits += row.get("warm_hits",0)
            except ERRORS:
                continue
        print("本次服务启动以来，TLS 预连接命中", hits, "次，准备", opened, "次")
    if cfg["smart"] and not cfg["boost"] and cfg["daily_mib"] < 95367:
        print("当前沿用较小的测速预算。运行 opp2cf boost 可启用约 100 GB 的速度优先配置。")
    print(f"测速预算剩余 {max(0,budget.left())} / {budget.cap} MiB")
    if (d/"smart-state.json").exists():
        r = read_json(d/"smart-state.json")
        if r.get("host") == p["host"] and r.get("network") == cfg["network_label"]:
            print("最近判断", clock(r["checked"]), r["reason"])
            if r.get("rate") is not None:
                print("轻测或业务参考", clock(r.get("measured")), r["rate"], "Mbps",
                      r.get("band", ""), "连续低速", r["low"])
            else:
                print("暂无有效轻测读数")
            if r.get("confirmation") and r.get("probe") and r.get("rate") == r["confirmation"]["rate"]:
                print("短样本", r["probe"]["rate"], "Mbps    复核", r["confirmation"]["rate"], "Mbps")
            if r.get("reference"):
                print("同站持续下载参考", r["reference"], "Mbps")
            print("下次轻测", clock(r.get("next_probe")))
    if (d/"speed.next").exists():
        print("完整比较计划", clock(int((d/"speed.next").read_text())))
    for item in stations.state(d).values():
        if item["until"] > time.time():
            print("冷却中", item["host"], item["reason"], "到", clock(item["until"]))
    if (d/"discovery.json").exists():
        data = read_json(d/"discovery.json", 262144)
        if data.get("host") == p["host"]:
            print("最近发现", data.get("ipv4", 0), "个 IPv4，", data.get("ipv6", 0),
                  "个 IPv6，握手通过", data.get("passed", 0))
            for note in data.get("notes", []):
                print(note)
            if data.get("error"):
                print("发现未完成", data["error"])
            if data.get("failed"):
                for row in data["failed"][:4]:
                    print("未通过", row["ip"], row["stage"], row["reason"])
            if data.get("ipv6") and data.get("passed_v6") == 0:
                print("本轮仅 IPv4 进入可用池" if data.get("passed_v4") else "本轮双栈均无可用入口")
    paths_file = d / "paths.json"
    if paths_file.exists():
        plan = read_json(paths_file)
        if (plan.get("host") == p["host"] and plan.get("until",0) > time.time()
                and plan.get("generation") == (d/"current").resolve().name):
            total = sum(item["mbps"] for item in plan["routes"])
            print("已提交分配", len(plan["routes"]), "路，有效至", clock(plan["until"]))
            for item in plan["routes"]:
                print(item["ip"], "基础权重", round(100*item["mbps"]/total,1), "%")


def main(d, due, output):
    p = validate(read_json(d / "current/profile.json"))
    cfg = settings(d)
    check(cfg["smart"] and p["role"] == "client", "智能模式未开启")
    output.write_text(poll(d, p, cfg, due))


if __name__ == "__main__":
    try:
        if sys.argv[1] in ("status", "quality"):
            status(Path(sys.argv[2]), sys.argv[1] == "quality")
        else:
            main(Path(sys.argv[1]), int(sys.argv[2]), Path(sys.argv[3]))
    except ERRORS as exc:
        sys.exit("智能判断未完成 " + str(exc))
