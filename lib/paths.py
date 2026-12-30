"""Connection-level scheduling. A stream is never replayed or moved mid-flight."""
import json
import math
import os
import time
from guard import atomic
from net import check, global_edge, read_json


def generation(d):
    return (d / "current").resolve(strict=True).name


def plan(d, profile, routes, seconds, nonce):
    return {"generation": generation(d), "host": profile["host"],
            "until": int(time.time()) + seconds, "routes": routes, "id": nonce}


def active(d, host, gen):
    # A crashed performance check cannot leave a trial plan enabled.
    for name in ("paths.pending", "paths.json"):
        try:
            obj = read_json(d / name)
            if obj["generation"] != gen or obj["host"] != host or obj["until"] <= time.time():
                continue
            check(isinstance(obj["id"], str) and obj["id"], "invalid plan id")
            rows = obj["routes"]
            check(1 <= len(rows) <= 8, "invalid route count")
            for r in rows:
                check(global_edge(r["ip"]) and 0 < r["mbps"] < 1000000, "invalid route")
            return obj
        except (OSError, KeyError, TypeError, ValueError):
            continue
    return None


class Router:
    def __init__(self, d, profile, index):
        self.d, self.host, self.gen = d, profile["host"], generation(d)
        self.fallback = profile["edge"] or self.host
        self.stats = d / f"bridge-{index}.json"
        self.credit, self.live, self.hold, self.load, self.served = {}, {}, {}, {}, {}
        self.latency, self.failures = {}, {}
        self.token = None
        self.routes = []
        self.total = 0
        self.last = time.monotonic()
        self.retries = 0
        self.boost = False
        self.warm_hits = 0
        self.warm_opened = 0
        self.worker = index
        self.upgrades = {}

    def choices(self):
        obj = active(self.d, self.host, self.gen)
        token = obj["id"] if obj else "base"
        if token != self.token:
            self.token = token
            self.credit.clear()
            self.served.clear()
            self.upgrades.clear()
            self.live.clear()
            self.routes = obj["routes"] if obj else [{"ip": self.fallback, "mbps": 1}]
        # Smooth weighted round-robin with a load penalty and bounded feedback.
        weights = {}
        for row in self.routes:
            ip, rate = row["ip"], row["mbps"]
            if self.hold.get(ip, 0) > time.monotonic():
                continue
            recent = max(rate * .25, min(rate * 2, self.live.get(ip, rate)))
            latency = self.latency.get(ip, row.get("ms", 0))
            penalty = 1 + min(.30, latency / 1500) + min(.45, self.failures.get(ip, 0) * .15)
            weights[ip] = (.55 * rate + .45 * recent) / (math.sqrt(1 + self.load.get(ip, 0)) * penalty)
            self.credit[ip] = self.credit.get(ip, 0) + weights[ip]
        # Offset a fresh worker's first equal-weight choice. Smooth weighted
        # round-robin continues independently on subsequent connections.
        if self.boost and not self.served and len(weights) > 1 and self.worker:
            first = list(weights)[self.worker % len(weights)]
            if weights[first] >= max(weights.values())*.65:
                self.credit[first] += max(weights.values()) - weights[first] + 1e-6
        order = sorted(weights, key=self.credit.get, reverse=True)
        if order:
            self.credit[order[0]] -= sum(weights.values())
        if self.fallback not in order:
            order.append(self.fallback)
        return order

    def failed(self, ip):
        self.retries += 1
        self.failures[ip] = min(4, self.failures.get(ip, 0) + 1)
        self.hold[ip] = time.monotonic() + 60
        self.credit.pop(ip, None)
        self.publish()

    def connected(self, ip, ms):
        self.latency[ip] = round(.7 * self.latency.get(ip, ms) + .3 * ms, 2)
        self.failures[ip] = max(0, self.failures.get(ip, 0) - .25)

    def begin(self, ip, token=None):
        self.load[ip] = self.load.get(ip, 0) + 1
        if token is not None and token != self.token:
            return
        self.served[ip] = self.served.get(ip, 0) + 1
        if self.served[ip] == 1:
            self.publish()

    def upgraded(self, ip, token):
        if token == self.token and ip not in self.upgrades:
            self.upgrades[ip] = True
            self.publish()

    def sample(self, ip, size, elapsed):
        if size >= 1024 ** 2 and elapsed > 0:
            mbps = size * 8 / elapsed / 1e6
            self.live[ip] = round(.6 * self.live.get(ip, mbps) + .4 * mbps, 2)

    def finish(self, ip):
        self.load[ip] -= 1
        if self.load[ip] == 0:
            del self.load[ip]

    def publish(self):
        now = time.monotonic()
        atomic(self.stats, json.dumps({"pid": os.getpid(), "time": int(time.time()),
               "generation": self.gen, "plan": self.token, "down_bytes": self.total,
               "streams": self.load, "assigned": self.served, "rates": self.live, "upgraded": list(self.upgrades),
               "warm_hits":self.warm_hits, "warm_opened":self.warm_opened,
               "tls_ms": self.latency, "retry": self.retries, "cooldown": [ip for ip in self.hold if self.hold[ip] > now]}), durable=False)
