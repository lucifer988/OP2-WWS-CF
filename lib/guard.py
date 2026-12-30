"""Dedicated, atomic nftables rules. Never flush or claim an existing foreign table."""
import grp
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile

TABLE = "inet opp2cf_local"
PPP_GID = 64182
LOCAL4 = ("0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16, "
          "172.16.0.0/12, 192.0.0.0/24, 192.168.0.0/16, 198.18.0.0/15, "
          "224.0.0.0/4, 240.0.0.0/4")
LOCAL6 = "::/128, ::1/128, ::ffff:0:0/96, 64:ff9b::/96, fc00::/7, fe80::/10, ff00::/8"


def ranges(data):
    nets = data["ipv4_cidrs"]
    if not isinstance(nets, list) or not 1 <= len(nets) <= 128:
        raise ValueError("CF IPv4 列表无效")
    items = [ipaddress.IPv4Network(n) for n in nets if isinstance(n, str)]
    if len(items) != len(nets) or any(n.prefixlen < 8 or not n.is_global or n.is_multicast
                                      for n in items):
        raise ValueError("CF IPv4 网段错误")
    return sorted(set(str(n) for n in items))


def rules(p, key, networks=None, resolv="/etc/resolv.conf"):
    role, port = p["role"], p["port"]
    if not re.fullmatch("[0-9a-f]{24}", key) or type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("规则参数错误")
    lines = [f"create table {TABLE}", f"add chain {TABLE} owner_{key}"]
    for name in ("input", "output"):
        lines.append(f"add chain {TABLE} {name} {{ type filter hook {name} priority -10; policy accept; }}")

    def add(chain, rule):
        lines.append(f"add rule {TABLE} {chain} {rule}")

    if role == "client":
        add("input", 'iifname != "lo" tcp dport 11080 drop')
        if p["proto"] == "wss":
            # The upstream client also creates an ephemeral wildcard listener.
            # Its only WAN connection is through the supervisor's TLS socket.
            add("output", f'meta skgid {PPP_GID} oifname != "lo" oifname != "opp2tun" drop')
            add("input", 'iifname != "lo" tcp dport 11081 drop')
            add("output", 'oifname "lo" tcp dport 11081 meta skuid != 0 drop')
    elif role == "server":
        if p["proto"] == "wss":
            # Both modes require a single IPv4 origin.
            add("input", "tcp dport 20080 drop")
            add("input", f'iifname != "lo" tcp dport {port} meta nfproto ipv6 drop')
            if p.get("mode") != "direct":
                allowed = ", ".join(ranges(networks))
                add("input", f'iifname != "lo" tcp dport {port} ip saddr != {{ {allowed} }} drop')
        # Only the child runs with this reserved GID. DNS to system resolvers and
        # replies to the loopback health check must remain possible.
        lines.append(f"add chain {TABLE} egress")
        add("output", f"meta skgid {PPP_GID} ct direction original jump egress")
        for line in Path(resolv).read_text().splitlines():
            words = line.split()
            if len(words) >= 2 and words[0] == "nameserver":
                ip = ipaddress.ip_address(words[1].split("%")[0])
                family = "ip" if ip.version == 4 else "ip6"
                for proto in ("tcp", "udp"):
                    add("egress", f"{family} daddr {ip} {proto} dport 53 return")
        add("egress", "fib daddr type local drop")
        add("egress", f"ip daddr {{ {LOCAL4} }} drop")
        add("egress", f"ip6 daddr {{ {LOCAL6} }} drop")
    else:
        raise ValueError("未知角色")
    return "\n".join(lines) + "\n"


def nft(*args, script=None):
    return subprocess.run(["nft", "-n", *args], input=script, stdout=subprocess.PIPE,
                          check=True, timeout=4, text=True).stdout


def snapshot():
    return nft("list", "table", "inet", "opp2cf_local")


def present():
    return f"table {TABLE}" in nft("list", "tables").splitlines()


def atomic(path, value, durable=True):
    with tempfile.NamedTemporaryFile("w", dir=str(path.parent), delete=False) as fp:
        fp.write(value)
        fp.flush()
        if durable:
            os.fsync(fp.fileno())
    os.replace(fp.name, path)


def manage(op, d, profile=None, networks=None):
    owner, saved = d / "guard.owner", d / "guard.active"
    key = owner.read_text().strip() if owner.exists() else ""
    if op == "status":
        if not saved.is_file() or snapshot() != saved.read_text():
            raise ValueError("防火墙规则与启动时不符")
        return
    exists = present()
    if exists and (not re.fullmatch("[0-9a-f]{24}", key) or f"chain owner_{key} {{" not in snapshot()):
        raise ValueError("同名 nft 表不属于此次安装，拒绝修改")
    if op == "clear":
        if exists:
            nft("delete", "table", "inet", "opp2cf_local")
        if saved.exists():
            saved.unlink()
        return
    if op not in ("install", "check"):
        raise ValueError("未知操作")
    if not key:
        key = secrets.token_hex(12)
        atomic(owner, key)
    p = json.loads(profile.read_text())
    nets = None
    try:
        grp.getgrgid(PPP_GID)
    except KeyError:
        pass
    else:
        raise ValueError("保留 GID 64182 已占用，拒绝影响其它进程")
    if p["role"] == "server":
        if p["proto"] == "wss" and p.get("mode") != "direct":
            nets = json.loads(networks.read_text())
    script = (f"delete table {TABLE}\n" if exists else "") + rules(p, key, nets)
    if op == "check":
        nft("-c", "-f", "-", script=script)
    else:
        nft("-f", "-", script=script)
        current = snapshot()
        if f"chain owner_{key} {{" not in current or " drop" not in current:
            raise ValueError("未确认规则已生效")
        atomic(saved, current)


if __name__ == "__main__":
    try:
        if sys.argv[1] == "ranges":
            print(json.dumps({"ipv4_cidrs": ranges(json.loads(Path(sys.argv[2]).read_text()))}))
        else:
            manage(sys.argv[1], *map(Path, sys.argv[2:]))
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        sys.exit("端口保护失败 " + str(exc))
