"""Run ppp while the installed firewall is intact. Verify TLS on every client stream."""
import asyncio
import os
from pathlib import Path
import signal
import socket
import time
import ssl
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from guard import PPP_GID, atomic
from paths import Router
import json
from net import read_json, validate, global_edge


class TLSReserve:
    """At most one spare, verified, unused TLS connection per relay worker."""
    def __init__(self, router):
        self.router = router
        self.idle = self.pending = None
        self.recent = {}

    def reset(self):
        if self.idle:
            _, _, writer, handle, _ = self.idle
            self.idle = None
            handle.cancel()
            writer.close()
        if self.pending:
            self.pending.cancel()
            self.pending = None

    def note_upgrade(self, ip, token, dial):
        # After two successful upgrades to the same high-latency path during
        # a burst, prepare one socket for a subsequent request. No idle refresh.
        if not self.router.boost or self.router.token != token or not global_edge(ip):
            return
        key = (ip, token)
        now = time.monotonic()
        self.recent = {k:v for k,v in self.recent.items() if k[1]==token and now-v <= 10}
        seen = key in self.recent
        self.recent[key] = now
        if (not seen or self.pending or self.idle
                or self.router.latency.get(ip, 0) < 150):
            return
        self.pending = asyncio.create_task(self._prepare(key, dial))

    async def _prepare(self, key, dial):
        writer = None
        try:
            reader, writer = await dial(key[0], 3)
            if self.router.boost and self.router.token == key[1] and self.pending is asyncio.current_task():
                self.router.warm_opened += 1
                handle = asyncio.get_running_loop().call_later(4, self.reset)
                self.idle = (key, reader, writer, handle, time.monotonic()+4)
                writer = None
        except (OSError, asyncio.TimeoutError):
            pass  # Speculation never counts as a real failed user connection.
        finally:
            if writer:
                writer.close()
            if self.pending is asyncio.current_task():
                self.pending = None

    async def take(self, ip):
        if not self.idle:
            return None
        key, reader, writer, handle, expires = self.idle
        if not self.router.boost or key[1] != self.router.token or time.monotonic() >= expires:
            self.reset()
            return None
        if key[0] != ip:
            return None
        self.idle = None
        handle.cancel()
        # A fresh TLS stream must have no application data before our request.
        # Never send on a socket with a queued EOF, TLS alert or unsolicited data.
        try:
            if not (reader.at_eof() or writer.is_closing() or reader.exception()):
                try:
                    await asyncio.wait_for(reader.read(1), .001)
                except asyncio.TimeoutError:
                    if not (writer.is_closing() or reader.at_eof() or reader.exception()):
                        self.router.warm_hits += 1
                        return reader, writer
        except OSError:
            pass
        except asyncio.CancelledError:
            writer.close()
            raise
        writer.close()
        return None


class Bridge:
    """Choose only before connecting. Keep each established stream on its own TLS session."""
    def __init__(self, profile, context=None, state=None, router=None, kib=256):
        self.chunk = kib * 1024
        self.router = router
        self.reserve = TLSReserve(router) if router else None
        self.state = state
        self.peer = None
        self.host = profile["host"]
        self.address = profile["edge"] or self.host
        self.port = profile["port"]
        self.context = context or ssl.create_default_context()
        self.context.minimum_version = ssl.TLSVersion.TLSv1_3
        self.context.check_hostname = True
        self.context.verify_mode = ssl.CERT_REQUIRED
        self.busy = 0

    async def dial(self, ip, seconds):
        return await asyncio.wait_for(asyncio.open_connection(
            ip, self.port, ssl=self.context, server_hostname=self.host, limit=self.chunk), seconds)

    async def copy(self, reader, writer, ip=None, token=None):
        writer.transport.set_write_buffer_limits(high=self.chunk * 2, low=self.chunk // 2)
        start, size = time.monotonic(), 0
        if self.router and ip:
            # The supervisor handles only WSS. A valid certificate may still
            # front a dead origin. Never replay a partly sent WebSocket request.
            try:
                status = await asyncio.wait_for(reader.readline(), 15)
                if status.split()[1:2] != [b"101"]:
                    self.router.failed(ip)
                else:
                    self.router.upgraded(ip, token)
                    self.reserve.note_upgrade(ip, token, self.dial)
                if not status:
                    return
                writer.write(status)
                await writer.drain()
            except (ValueError, OSError, asyncio.TimeoutError):
                self.router.failed(ip)
                raise
        while True:
            data = await reader.read(self.chunk)
            if not data:
                return
            writer.write(data)
            await writer.drain()
            if self.router and ip:
                self.router.total += len(data)
                size += len(data)
                if size >= 1048576:
                    now = time.monotonic()
                    if now - start >= 1:
                        self.router.sample(ip, size, now - start)
                        start, size = now, 0

    async def connect(self, reader, writer):
        if self.busy >= 512:
            writer.close()
            return
        self.busy += 1
        upstream = None
        tasks = []
        chosen = None
        try:
            addresses = self.router.choices() if self.router else [self.address]
            for ip in addresses:
                try:
                    dial = time.monotonic()
                    token = self.router.token if self.router else None
                    warm = await self.reserve.take(ip) if self.reserve else None
                    remote, upstream = warm or await self.dial(ip, 3 if len(addresses) > 1 else 12)
                    chosen = ip
                    if self.router:
                        if not warm:
                            self.router.connected(ip, 1000 * (time.monotonic()-dial))
                        self.router.begin(ip, token)
                    break
                except (OSError, asyncio.TimeoutError):
                    if self.router:
                        self.router.failed(ip)
                    if ip == addresses[-1]:
                        raise
            if self.state:
                peer = upstream.get_extra_info("peername")[0]
                if peer != self.peer:
                    atomic(self.state, json.dumps({"host": self.host, "ip": peer}), durable=False)
                    self.peer = peer
            tasks = [asyncio.create_task(self.copy(reader, upstream)),
                     asyncio.create_task(self.copy(remote, writer, chosen, token))]
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        except ssl.SSLCertVerificationError:
            print("拒绝上游连接，证书链或域名校验失败", file=sys.stderr, flush=True)
        except (OSError, asyncio.TimeoutError):
            pass
        finally:
            for task in tasks:
                task.cancel()
            if upstream:
                upstream.close()
            writer.close()
            if self.router and chosen:
                self.router.finish(chosen)
            self.busy -= 1
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)


def performance(loc):
    path = loc / "performance.json"
    conf = read_json(path) if path.exists() else {}
    kib = conf.get("buffer_kib", 256)
    workers = conf.get("tls_workers", 1)
    if kib not in (64, 128, 256, 512) or type(workers) is not int or not 1 <= workers <= 8:
        raise ValueError("转发参数无效")
    return kib, workers


async def relay(d, fd, index):
    p = validate(read_json(d / "current/profile.json"))
    kib, _ = performance(d / "current")
    router = Router(d, p, index)
    bridge = Bridge(p, state=d / "active-peer.json", router=router, kib=kib)
    listener = socket.socket(fileno=fd)
    server = await asyncio.start_server(bridge.connect, sock=listener, limit=kib * 1024, backlog=512)
    async with server:
        try:
            while True:
                try:
                    router.boost = read_json(d / "speed.json").get("boost") is True
                except (OSError, ValueError, AttributeError):
                    router.boost = False
                if not router.boost:
                    bridge.reserve.reset()
                router.publish()
                await asyncio.sleep(3)
        finally:
            bridge.reserve.reset()


async def firewall_ok(expected):
    proc = await asyncio.create_subprocess_exec(
        "nft", "-n", "list", "table", "inet", "opp2cf_local",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), 4)
    except asyncio.TimeoutError:
        if proc.returncode is None:
            proc.kill()
        await proc.wait()
        return False
    return proc.returncode == 0 and out == expected


async def supervise(d, args):
    p = validate(read_json(d / "current/profile.json"))
    expected = (d / "guard.active").read_bytes()
    if not expected or not await firewall_ok(expected):
        raise RuntimeError("防火墙规则不完整")
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        loop.add_signal_handler(sig, stop.set)
    helpers = []
    cmd = ["setpriv", "--no-new-privs", "--pdeathsig", "KILL", "--clear-groups"]
    caps = "-all,+net_raw,+net_bind_service"
    cmd += ["--regid", str(PPP_GID)]
    if p["role"] == "client":
        caps += ",+net_admin"
        if p["proto"] == "wss":
            state = d / "active-peer.json"
            state.unlink(missing_ok=True)
            _, count = performance(d / "current")
            for old in d.glob("bridge-*.json"):
                old.unlink(missing_ok=True)
            # Bind once as root. Workers inherit only this loopback listener.
            with socket.create_server(("127.0.0.1", 11081), backlog=512) as listener:
                fd = listener.fileno()
                for index in range(count):
                    helpers.append(await asyncio.create_subprocess_exec(
                        "setpriv", "--no-new-privs", "--pdeathsig", "KILL", "--clear-groups",
                        "--bounding-set=-all", sys.executable, "-IB", str(Path(__file__).resolve()),
                        "relay", str(fd), str(index), pass_fds=(fd,)))
    cmd += ["--bounding-set=" + caps, "./ppp", "--mode=" + p["role"],
            "--config=" + str((d / "current").resolve(strict=True) / "appsettings.json"), "--rt=no"]
    # ppp refreshes its terminal UI every second, including interface addresses.
    # Keep only startup diagnostics from stdout and let stderr reach the journal.
    proc = await asyncio.create_subprocess_exec(*cmd, *args, stdin=asyncio.subprocess.DEVNULL,
                                                stdout=asyncio.subprocess.PIPE)
    async def diagnostics():
        while True:
            line = await proc.stdout.readline()
            if not line:
                break
            if any(err in line.lower() for err in (b"failed", b"failure", b"not allowed", b"error:")):
                print("ppp", "".join(chr(c) for c in line if 32 <= c < 127)[:256], file=sys.stderr)
    output = asyncio.create_task(diagnostics())
    print("启动 OPENPPP2", p["version"], p["role"], flush=True)
    exited = asyncio.create_task(proc.wait())
    stopping = asyncio.create_task(stop.wait())
    workers = [asyncio.create_task(h.wait()) for h in helpers]
    try:
        while True:
            done, _ = await asyncio.wait([exited, stopping, *workers], timeout=5,
                                         return_when=asyncio.FIRST_COMPLETED)
            if stop.is_set():
                return
            if any(w in done for w in workers):
                raise RuntimeError("TLS 转发进程退出，正在重启")
            if done:
                raise RuntimeError(f"ppp 提前退出，状态 {proc.returncode}")
            if not await firewall_ok(expected):
                raise RuntimeError("防火墙已变更或不可用，停止实例")
    finally:
        # Keep the local bind until all possible ppp reconnects have stopped.
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(asyncio.shield(exited), 10)
            except asyncio.TimeoutError:
                proc.kill()
                await exited
        for helper in helpers:
            if helper.returncode is None:
                helper.terminate()
        await asyncio.gather(*workers)
        stopping.cancel()
        await output


if __name__ == "__main__":
    try:
        root = Path("/var/lib/opp2cf")
        if sys.argv[1:2] == ["relay"]:
            asyncio.run(relay(root, int(sys.argv[2]), int(sys.argv[3])))
        else:
            asyncio.run(supervise(root, sys.argv[1:]))
    except (OSError, RuntimeError, ValueError) as exc:
        sys.exit("服务停止 " + str(exc))
