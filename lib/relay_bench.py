"""Local TLS 1.3 loopback benchmark. No DNS or Internet traffic."""
import asyncio
import json
from pathlib import Path
import ssl
import statistics
import subprocess
import sys
import tempfile
import time
sys.path.insert(0, str(Path(__file__).resolve().parent))
from supervise import Bridge


async def send(reader, writer):
    data = b"_" * 262144
    for _ in range(512):
        writer.write(data)
        await writer.drain()
    writer.close()


async def bench(context, target):
    results = {}
    for kib in (64, 128, 256, 512):
        p = dict(edge="127.0.0.1", host="test.example.com", port=target)
        bridge = Bridge(p, context, kib=kib)
        server = await asyncio.start_server(bridge.connect, "127.0.0.1", 0, limit=kib*1024)
        times = []
        async with server:
            for _ in range(3):
                before = time.monotonic()
                reader, writer = await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1],
                                                                limit=kib*1024)
                total = 0
                while True:
                    data = await reader.read(524288)
                    if not data:
                        break
                    total += len(data)
                assert total == 128*1024**2
                times.append(total * 8 / 1e6 / (time.monotonic() - before))
                writer.close()
                await writer.wait_closed()
        results[kib] = round(statistics.median(times), 2)
    return results


async def run():
    with tempfile.TemporaryDirectory() as d:
        pem, key = str(Path(d)/"test.pem"), str(Path(d)/"test.key")
        subprocess.run(["openssl", "req", "-newkey", "rsa:2048", "-x509", "-nodes",
                        "-keyout", key, "-out", pem, "-days", "1", "-subj", "/CN=test.example.com",
                        "-addext", "subjectAltName=DNS:test.example.com"], check=True, stderr=subprocess.DEVNULL)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(pem, key)
        target = await asyncio.start_server(send, "127.0.0.1", 0, ssl=ctx)
        async with target:
            results = await bench(ssl.create_default_context(cafile=pem), target.sockets[0].getsockname()[1])
            print("TLS 回环测试，缓冲区 KiB 与吞吐量 Mbps，仅代表本机")
            print(json.dumps(results))


if __name__ == "__main__":
    asyncio.run(run())
