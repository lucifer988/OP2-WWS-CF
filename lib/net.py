"""Small, stdlib-only helpers for profile validation and WebSocket probes."""
import base64
import hashlib
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import stat
import sys
import time
from pathlib import Path


def unique(pairs):
    obj = dict(pairs)
    check(len(obj) == len(pairs), "JSON 含重复字段")
    return obj


def read_json(filename, limit=65536):
    with open(filename, "rb") as f:
        data = f.read(limit + 1)
    check(len(data) <= limit, "输入文件过大")
    return json.loads(data.decode("utf8"), object_pairs_hook=unique)


def check_routes(routes):
    subnet = ipaddress.IPv4Network("10.0.0.0/30")
    for row in routes:
        dest = row.get("dst", "default")
        if dest not in ("default", "0.0.0.0/0"):
            net = ipaddress.IPv4Network(dest, strict=False)
            check(not net.overlaps(subnet), "已有路由与 10.0.0.0/30 冲突")


def global_v4(addr):
    ip = ipaddress.IPv4Address(addr)
    return str(ip) == addr and ip.is_global and not ip.is_multicast and not ip.is_reserved


def global_edge(addr):
    if not isinstance(addr, str) or "%" in addr:
        return False
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    if ip.version == 4:
        return global_v4(addr)
    return (str(ip) == addr and ip.is_global and not ip.is_multicast
            and not ip.is_reserved and ip.ipv4_mapped is None and ip.sixtofour is None
            and ip.teredo is None and ip in ipaddress.IPv6Network("2000::/3"))


def check(test, message):
    if not test:
        raise ValueError(message)


def validate(p):
    keys = "schema role version host origin proto port edge guid protocolKey transportKey"
    direct = isinstance(p, dict) and p.get("mode") == "direct"
    if direct:
        keys += " mode"
    check(isinstance(p, dict) and set(p) == set(keys.split()), "导入字段不符")
    check(all(isinstance(p[k], str) for k in p if k not in ("schema", "port")), "参数类型错误")
    check(type(p["schema"]) is int and p["schema"] == (2 if direct else 1) and p["role"] in ("server", "client"), "角色或版本错误")
    check(re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,10}){3}", p["version"]), "上游版本错误")
    host = p["host"]
    check(len(host) <= 64 and "." in host and host.split(".")[-1].isalpha()
          and all(re.fullmatch("[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", s)
                  for s in host.split(".")), "请输入小写 ASCII 完整域名，最多 64 字符")
    check(p["proto"] in ("wss", "ws", "tcp"), "协议错误")
    port = p["port"]
    check(type(port) is int and 1 <= port <= 65535 and port != 20080, "端口错误或占用辅助端口")
    if direct:
        check(p["proto"] == "wss" and port == 443, "直连部署仅支持 WSS 443")
    if p["proto"] == "wss":
        check(port in (443, 8443, 2053, 2083, 2087, 2096), "不支持的 CF HTTPS 端口")
    if p["role"] == "server":
        check(p["edge"] == "" and isinstance(p["origin"], str)
              and global_v4(p["origin"]), "请填 VPS 公网 IPv4")
    else:
        check(p["origin"] == "", "客户端不应包含源站地址")
        if p["edge"] != "":
            check(p["proto"] == "wss" and isinstance(p["edge"], str)
                  and global_edge(p["edge"]), "入口 IP 无效")
    for name, n in (("protocolKey", 48), ("transportKey", 64)):
        check(re.fullmatch("[a-f0-9]{%d}" % n, p[name]), "共享密钥格式无效")
    check(re.fullmatch(r"\{[A-Fa-f0-9]{8}(?:-[A-Fa-f0-9]{4}){3}-[A-Fa-f0-9]{12}\}", p["guid"]), "GUID 错误")
    return p


def direct_dns(p):
    check(p["role"] == "server" and p.get("mode") == "direct", "需要直连服务端配置")
    rows = socket.getaddrinfo(p["host"], p["port"], socket.AF_UNSPEC, socket.SOCK_STREAM)
    addresses = {row[4][0] for row in rows}
    check(p["origin"] in addresses and all(row[0] == socket.AF_INET and global_v4(row[4][0]) for row in rows),
          "直连 A 记录必须包含源站，且全部为已授权的公网 IPv4，请检查 AAAA 和 hosts")
    print("直连域名解析与源站 IPv4 一致")


def import_cert(settings, directory):
    for field, dest in (("chain", "origin.pem"), ("key", "origin.key")):
        src = Path(settings[field]).resolve(strict=True)
        check(Path("/etc") in src.parents, "证书和私钥的实际路径必须在 /etc 下")
        for parent in src.parents:
            info = parent.stat()
            check(info.st_uid == 0 and not info.st_mode & 0o022, "证书目录可被非 root 写入")
        with os.fdopen(os.open(str(src), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
            info = os.fstat(f.fileno())
            mask = 0o077 if field == "key" else 0o022
            check(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & mask,
                  "需 root 持有证书文件，私钥仅限 root 读写")
            data = f.read(1048577)
            check(0 < len(data) <= 1048576, "证书或密钥文件大小错误")
        if field == "chain":
            check(data.lstrip().startswith(b"-----BEGIN CERTIFICATE-----") and b"PRIVATE KEY" not in data,
                  "完整链文件需以叶证书开头，不得包含私钥")
        else:
            check(b"PRIVATE KEY-----" in data and b"ENCRYPTED" not in data, "需无口令 PEM 私钥")
        (directory / dest).write_bytes(data)
        (directory / dest).chmod(0o600)


def probe(p, address="", cafile=None, tls_context=None, timing=None):
    if timing is None:
        timing = {}
    timing["stage"] = "TCP"
    host, port = p["host"], p["port"]
    ctx = tls_context
    if p["proto"] == "wss" and ctx is None:
        ctx = ssl.create_default_context(cafile=cafile)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    start = time.monotonic()
    with socket.create_connection((address or host, port), timeout=4) as raw:
        connected = time.monotonic()
        timing.update(tcp=round((connected-start)*1000, 2), stage="TLS")
        if p["proto"] == "tcp":
            return 1000 * (connected - start)
        with (ctx.wrap_socket(raw, server_hostname=host) if ctx else raw) as conn:
            ready = time.monotonic()
            timing.update(tls=round((ready-connected)*1000, 2), stage="WS")
            nonce = base64.b64encode(os.urandom(16)).decode()
            request = (f"GET /tun HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\n"
                       f"Connection: Upgrade\r\nSec-WebSocket-Key: {nonce}\r\n"
                       "Sec-WebSocket-Version: 13\r\n\r\n")
            conn.sendall(request.encode("ascii"))
            with http.client.HTTPResponse(conn) as reply:
                reply.begin()
                check(reply.status == 101, f"HTTP {reply.status}，预期 101")
                check(reply.getheader("Upgrade", "").lower() == "websocket"
                      and "upgrade" in [s.strip().lower() for s in reply.getheader("Connection", "").split(",")], "Upgrade 响应错误")
                # RFC 6455 section 4.2.2 handshake token.
                expected = base64.b64encode(hashlib.sha1(
                    (nonce + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
                check(reply.getheader("Sec-WebSocket-Accept") == expected, "握手校验失败")
                done = time.monotonic()
                timing.update(ws=round((done-ready)*1000, 2), stage="OK")
                return 1000 * (done - start)


def candidates(p, ranges, extra, dns, ipv6=False, counts=None):
    check(p["proto"] == "wss" and p["role"] == "client", "仅客户端 WSS 支持优选")
    direct = p.get("mode") == "direct"
    networks = [] if direct else [ipaddress.ip_network(c) for c in ranges]
    check(direct or (networks and min(n.prefixlen for n in networks) >= 8), "无效 CF 网段")
    result = []
    seen = set()
    supplied = ([p["edge"]] if p["edge"] else []) + dns + extra
    duplicates = 0
    for addr in supplied:
        if not isinstance(addr, str) or not addr or "%" in addr:
            continue
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            continue
        if ip.version == 6 and not ipv6:
            continue
        key = str(ip)
        if key in seen:
            duplicates += 1
            continue
        if not global_edge(key):
            continue
        if direct or any(ip in n for n in networks):
            seen.add(key)
            result.append(key)
    if counts is not None:
        counts.update(supplied=len(supplied), duplicates=duplicates,
                      filtered=len(supplied)-len(result)-duplicates)
    check(0 < len(result) <= 512, "需要 1 至 512 个有效的已授权入口（含 DNS 和当前地址）")
    return result


def main(argv):
    if argv[1] == "import-cert":
        import_cert(read_json(argv[2]), Path(argv[3]))
        return
    if argv[1] == "routes":
        check_routes(json.load(sys.stdin))
        return
    p = validate(read_json(argv[2]))
    if argv[1] == "dns":
        direct_dns(p)
    elif argv[1] == "probe":
        print("%.2f ms" % probe(p, *argv[3:]))
    elif argv[1] != "validate":
        raise ValueError("子命令错误")


if __name__ == "__main__":
    try:
        main(sys.argv)
    except (RecursionError, ValueError, TypeError, KeyError, OSError, http.client.HTTPException) as exc:
        sys.exit("检查失败：" + str(exc))
