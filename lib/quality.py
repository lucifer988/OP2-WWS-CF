"""Bounded, per-network and time-of-day history, separate from last-round results."""
import json
import time
from guard import atomic
from net import read_json


def slot(now, cfg):
    return int(now // 3600 + cfg["utc_offset"]) % 24 // 4


def load(d, host):
    path = d / "quality.json"
    obj = read_json(path) if path.exists() else {}
    rows = obj.get("rows", []) if obj.get("host") == host else []
    return [row for row in rows if 0 <= time.time() - row["at"] < 30*86400]


def update(d, host, cfg, report):
    now = int(time.time())
    network, hour = cfg["network_label"], slot(now, cfg)
    rows = {(r["net"], r["slot"], r["ip"]): r for r in load(d, host)}
    ok = {r["ip"]: r for r in report["tested"]}
    failed = {r["ip"] for r in report["errors"]}
    for ip in sorted(set(ok) | failed):
        key = network, hour, ip
        old = rows.pop(key, dict(net=network, slot=hour, ip=ip, ok=0, fail=0))
        old["at"] = now
        if ip in ok:
            data = ok[ip]
            old["ok"] += 1
            for name in ("mbps", "ms", "std_mbps"):
                val = data.get(name, 0)
                old[name] = round(.7 * old.get(name, val) + .3 * val, 2)
        else:
            old["fail"] += 1
        rows[key] = old
    atomic(d / "quality.json", json.dumps({"host": host, "rows": list(rows.values())[-224:]},
                                         ensure_ascii=False, separators=(",", ":")))


def priority(d, host, cfg):
    scores = {}
    for r in load(d, host):
        if r["net"] == cfg["network_label"] and r["slot"] == slot(time.time(), cfg) and r["ok"]:
            reliable = (r["ok"]+1)/(r["ok"]+r["fail"]+1)
            scores[r["ip"]] = max(0, r["mbps"] - .25*r["std_mbps"]) * reliable / (1+r["ms"]/2000)
    return scores


def diversify(rows, groups, n):
    # No path is inferred from an IP prefix, ASN, or DNS provider.
    if not groups or not rows:
        return rows[:n]
    chosen, same, seen = [], [], set()
    for row in rows:
        group = groups.get(row["ip"])
        if group and group in seen:
            same.append(row)
        else:
            if group:
                seen.add(group)
            chosen.append(row)
    return (chosen + same)[:n]
