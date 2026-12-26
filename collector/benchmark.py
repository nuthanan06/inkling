"""How fast the collector stores events in Postgres, and whether it stores every one it confirmed.

    DATABASE_URL=postgresql://... uv run --locked python benchmark.py [--events 100000]

It starts the collector as its own process, as it runs in production, and sends it batches of
20 events (the SDKs' batch size) from many connections at once. Then it counts the rows in the
database. Its rows are under an app of their own, bench_<time>, and are deleted at the end unless
--keep is given, so it can run against a database with real events in it.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import socket
import subprocess
import sys
import time
import uuid
from typing import Any

import asyncpg
import httpx

WRITE_KEY = "wk_bench"


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--events", type=int, default=100_000, help="events to send (default 100,000)")
    parser.add_argument("--batch-size", type=int, default=20, help="events per batch (default 20)")
    parser.add_argument("--concurrency", type=int, default=50, help="requests in flight at once (default 50)")
    parser.add_argument("--keep", action="store_true", help="keep the rows instead of deleting them")
    args = parser.parse_args()
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        sys.exit("benchmark: set DATABASE_URL to the Postgres database to store events in")
    asyncio.run(run(database_url, args.events, args.batch_size, args.concurrency, keep=args.keep))


async def run(database_url: str, total: int, batch_size: int, concurrency: int, *, keep: bool) -> None:
    app = f"bench_{int(time.time())}"
    port = _free_port()
    collector = subprocess.Popen(
        [sys.executable, "-m", "collector"],
        env={
            **os.environ,
            "STORE": "postgres",
            "DATABASE_URL": database_url,
            "WRITE_KEYS": f"{WRITE_KEY}={app}",
            "HOST": "127.0.0.1",
            "PORT": str(port),
        },
        stderr=subprocess.DEVNULL,
    )
    url = f"http://127.0.0.1:{port}"
    try:
        await _wait_ready(url, collector)
        # Built before the clock starts, so only the collector's time is measured.
        bodies = [_batch(min(batch_size, total - start)) for start in range(0, total, batch_size)]
        result = await _send(port, bodies, concurrency)
    finally:
        collector.terminate()
        collector.wait(timeout=60)

    connection = await asyncpg.connect(database_url)
    try:
        stored = await connection.fetchval("SELECT count(*) FROM events WHERE app = $1", app)
        if not keep:
            await connection.execute("DELETE FROM events WHERE app = $1", app)
    finally:
        await connection.close()

    latencies = sorted(result["latencies"])
    print(f"sent        {total:,} events in {len(bodies):,} batches of {batch_size}, {concurrency} at a time")
    print(f"took        {result['seconds']:.1f} s: {total / result['seconds']:,.0f} events/s")
    spread = "  ".join(f"p{p} {_ms(latencies, p)}" for p in (50, 95, 99))
    print(f"latency     {spread}  max {latencies[-1] * 1000:.0f} ms")
    print(f"answers     {dict(sorted(result['statuses'].items()))}")
    print(f"confirmed   {result['accepted']:,} events accepted")
    print(f"stored      {stored:,} rows" + ("" if keep else " (now deleted)"))
    # Both checks: if every batch were refused, confirmed and stored would both be 0, and match.
    if stored < result["accepted"]:
        sys.exit(f"benchmark: {result['accepted']:,} events were confirmed but only {stored:,} were stored")
    if result["accepted"] < total:
        sys.exit(f"benchmark: only {result['accepted']:,} of {total:,} events were confirmed")


async def _send(port: int, bodies: list[bytes], concurrency: int) -> dict[str, Any]:
    statuses: dict[int, int] = {}
    latencies: list[float] = []
    accepted = 0
    pending = iter(bodies)

    async def worker() -> None:
        nonlocal accepted
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            for body in pending:  # one shared iterator: each body is sent once
                started = time.perf_counter()
                status, answer = await _post(reader, writer, body)
                latencies.append(time.perf_counter() - started)
                statuses[status] = statuses.get(status, 0) + 1
                if status == 200:
                    accepted += json.loads(answer)["accepted"]
        finally:
            writer.close()

    started = time.perf_counter()
    await asyncio.gather(*(worker() for _ in range(concurrency)))
    return {
        "statuses": statuses,
        "latencies": latencies,
        "accepted": accepted,
        "seconds": time.perf_counter() - started,
    }


async def _post(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, body: bytes) -> tuple[int, bytes]:
    """One POST /v1/batch on a kept-alive connection. Plain asyncio, not httpx: on this laptop
    httpx's async client topped out near 250 requests a second, so it measured itself."""
    writer.write(
        (
            "POST /v1/batch HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n"
            f"X-Write-Key: {WRITE_KEY}\r\nContent-Length: {len(body)}\r\n\r\n"
        ).encode()
        + body
    )
    head = await reader.readuntil(b"\r\n\r\n")
    length = 0
    for line in head.split(b"\r\n")[1:]:
        name, _, value = line.partition(b":")
        if name.strip().lower() == b"content-length":
            length = int(value)
    return int(head.split(b" ", 2)[1]), await reader.readexactly(length)


def _batch(size: int) -> bytes:
    session = str(uuid.uuid4())
    events = [
        {
            "event_id": str(uuid.uuid4()),
            "name": "csv_exported",
            "source": "client",
            "user_id": "u_123",
            "session_id": session,
            "target_type": "delegate",
            "target_id": f"d_{i}",
            "page": "/delegates",
            "timestamp": "2026-12-22T14:02:11.120Z",
            "schema_version": 1,
            "context": {
                "sdk_version": "1.0.0",
                "app_version": "1.4.2",
                "viewport": {"width": 1440, "height": 900},
            },
            "properties": {"row_count": i, "format": "csv", "filtered": i % 2 == 0},
        }
        for i in range(size)
    ]
    return json.dumps({"sent_at": "2026-12-22T14:02:15Z", "events_dropped": 0, "events": events}).encode()


async def _wait_ready(url: str, collector: subprocess.Popen[bytes]) -> None:
    async with httpx.AsyncClient() as client:
        for _ in range(300):
            if collector.poll() is not None:
                sys.exit(f"benchmark: the collector exited with code {collector.returncode}")
            try:
                if (await client.get(f"{url}/readyz", timeout=1)).status_code == 200:
                    return
            except httpx.TransportError:
                pass
            await asyncio.sleep(0.1)
    sys.exit("benchmark: the collector wasn't ready in 30 seconds")


def _ms(sorted_seconds: list[float], percentile: int) -> str:
    index = min(len(sorted_seconds) - 1, round(len(sorted_seconds) * percentile / 100))
    return f"{sorted_seconds[index] * 1000:.0f} ms"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
        return port


if __name__ == "__main__":
    main()
