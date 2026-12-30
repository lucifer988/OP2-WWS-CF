"""Benchmark origin selection. A comparison always stays on one origin."""
from email.utils import parsedate_to_datetime
import hashlib
import json
import re
import time
from urllib.parse import urlsplit

from guard import atomic
from net import check, read_json


class StationError(ValueError):
    """No valid baseline, or a station explicitly refused the probe."""


def retry_delay(value, status):
    default = 900 if status == 429 else 180
    try:
        if value and value.strip().isdecimal():
            seconds = int(value)
        else:
            seconds = int(parsedate_to_datetime(value).timestamp() - time.time())
    except (TypeError, AttributeError, ValueError, OverflowError, OSError):
        return default
    return max(60, min(86400, seconds))


def urls(cfg):
    return list(dict.fromkeys((cfg["urls"] or [cfg["url"]]) + cfg["backup_urls"]))


def token(url):
    return hashlib.sha256(url.encode()).hexdigest()[:24]


def state(d):
    path = d / "stations.json"
    return read_json(path) if path.exists() else {}


def hostname(url):
    return urlsplit(url).hostname.rstrip(".").lower()


def cooling(old, url):
    # A 429/503 applies to the host even when two configured file paths
    # differ. A bad Range response, by contrast, affects just that file.
    host = hostname(url)
    now = time.time()
    return any(row["until"] > now and (key == token(url) or
               (row["reason"] in (429, 503) and row["host"].lower().rstrip(".") == host))
               for key, row in old.items())


def available(d, cfg, avoid=None):
    old = state(d)
    active = [url for url in urls(cfg) if not cooling(old, url)]
    check(active, "测速站均在冷却中，暂停带宽判断，保留当前入口")
    return sorted(active, key=lambda url: token(url) == avoid)


def attempts(d, cfg, avoid=None, preferred=None, limit=3):
    active = available(d, cfg, avoid)
    if preferred:
        active.sort(key=lambda url: token(url) != preferred)
    for url in active:
        # A previous attempt in this loop may just have cooled this host.
        if not cooling(state(d), url):
            yield url
            limit -= 1
            if not limit:
                return


def rate_error(error):
    return re.search(r"HTTP (429|503) retry=(\d+)", str(error))


def block(d, cfg, url, exc):
    failed = rate_error(exc)
    seconds = min(int(failed[2]), 86400) if failed else 120
    status = int(failed[1]) if failed else "unavailable"
    valid = {token(u) for u in urls(cfg) + [cfg["peer_url"], cfg["upload_url"]] if u}
    hosts = {hostname(u) for u in urls(cfg)}
    old = {key: row for key, row in state(d).items()
           if (key in valid or row["host"] in hosts) and row["until"] > time.time()}
    old[token(url)] = dict(host=hostname(url), reason=status, until=int(time.time()) + seconds)
    atomic(d / "stations.json", json.dumps(old))


def single(cfg, url):
    return dict(cfg, url=url, urls=[])


def pinned(cfg, key):
    match = next((url for url in urls(cfg) if token(url) == key), None)
    check(match, "原测速站已从配置移除，不能与原基准比较")
    return single(cfg, match)

