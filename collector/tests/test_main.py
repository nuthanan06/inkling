"""The real process: refusing bad configuration, and stopping cleanly on SIGTERM."""

from __future__ import annotations

import json
import os
import select
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from collections.abc import Iterator
from pathlib import Path

import pytest

from .conftest import make_batch, make_event

ROOT = Path(__file__).resolve().parents[1]


def start(**env: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-m", "collector"],
        cwd=ROOT,
        env={"PATH": os.environ["PATH"], "STORE": "memory", **env},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
        return port


@pytest.fixture
def running() -> Iterator[tuple[subprocess.Popen[str], str]]:
    port = free_port()
    process = start(WRITE_KEYS="wk_secret=demo", HOST="127.0.0.1", PORT=str(port), SHUTDOWN_TIMEOUT="5")
    url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 20
    while True:
        try:
            urllib.request.urlopen(f"{url}/healthz", timeout=1)
            break
        except OSError:
            if process.poll() is not None or time.monotonic() > deadline:
                process.kill()
                pytest.fail(f"the collector didn't start: {process.communicate()[1]}")
            time.sleep(0.1)
    process.port = port  # type: ignore[attr-defined]
    yield process, url
    if process.poll() is None:
        process.kill()
        process.wait()


def test_bad_configuration_stops_it_with_every_problem_named() -> None:
    process = start(WRITE_KEYS="wk_secret", PORT="x")
    _, stderr = process.communicate(timeout=20)
    assert process.returncode == 2
    assert stderr.splitlines() == [
        "collector: can't start, the configuration has problems:",
        "  - WRITE_KEYS: entry 1 isn't key=app",
        "  - PORT: 'x' isn't a number",
    ]


def test_sigterm_stops_it_cleanly(running: tuple[subprocess.Popen[str], str]) -> None:
    process, url = running
    assert urllib.request.urlopen(f"{url}/readyz", timeout=2).status == 200

    process.send_signal(signal.SIGTERM)
    _, stderr = process.communicate(timeout=10)

    # uvicorn shuts down gracefully, then re-raises the signal so the exit status says SIGTERM
    # stopped it (143 in a shell), as process supervisors expect.
    assert process.returncode == -signal.SIGTERM
    assert "collector stopped" in stderr
    assert "wk_secret" not in stderr


def raw_request(port: int, head: str) -> socket.socket:
    sock = socket.create_connection(("127.0.0.1", port), timeout=10)
    sock.sendall(head.encode())
    return sock


def read_response(sock: socket.socket) -> str:
    data = b""
    while chunk := sock.recv(65536):
        data += chunk
    return data.decode()


def batch_head(port: int, extra: str) -> str:
    return (
        f"POST /v1/batch HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nX-Write-Key: wk_secret\r\n"
        f"Content-Type: application/json\r\nConnection: close\r\n{extra}\r\n"
    )


def test_a_declared_length_far_over_the_limit_is_refused_unread(
    running: tuple[subprocess.Popen[str], str],
) -> None:
    process, _ = running
    port: int = process.port  # type: ignore[attr-defined]
    sock = raw_request(port, batch_head(port, "Content-Length: 50000000\r\n"))
    assert read_response(sock).startswith("HTTP/1.1 413")


def chunked(size: int) -> bytes:
    return f"{size:x}\r\n".encode() + b" " * size + b"\r\n"


def test_a_body_somewhat_over_the_limit_gets_its_413(running: tuple[subprocess.Popen[str], str]) -> None:
    """Sent in full, with no Content-Length, so the collector only learns the size by reading."""
    process, _ = running
    port: int = process.port  # type: ignore[attr-defined]
    sock = raw_request(port, batch_head(port, "Transfer-Encoding: chunked\r\n"))
    sock.sendall(chunked(0x10000) * 20 + b"0\r\n\r\n")  # 1.3 MB
    assert read_response(sock).startswith("HTTP/1.1 413")


def test_a_huge_body_is_abandoned(running: tuple[subprocess.Popen[str], str]) -> None:
    """It stops reading a few MB in instead of taking all 50 MB."""
    process, _ = running
    port: int = process.port  # type: ignore[attr-defined]
    sock = raw_request(port, batch_head(port, "Transfer-Encoding: chunked\r\n"))
    sent = 0
    try:
        while sent < 50_000_000 and not select.select([sock], [], [], 0)[0]:
            sock.sendall(chunked(0x10000))
            sent += 0x10000
        response = read_response(sock)
    except (BrokenPipeError, ConnectionResetError):
        response = ""  # it may reset the connection instead: it stopped reading either way
    assert response == "" or response.startswith("HTTP/1.1 413")
    # The limit is 2 MB; the rest is what the two sockets' buffers can hold.
    assert sent < 16_000_000, f"sent {sent} bytes before the collector stopped reading"


def test_sigterm_lets_an_in_flight_request_finish(running: tuple[subprocess.Popen[str], str]) -> None:
    process, _ = running
    port: int = process.port  # type: ignore[attr-defined]
    body = json.dumps(make_batch([make_event(), make_event()])).encode()
    sock = raw_request(port, batch_head(port, f"Content-Length: {len(body)}\r\n"))
    sock.sendall(body[:100])  # the request has started, but its body is still arriving
    time.sleep(0.3)

    process.send_signal(signal.SIGTERM)
    time.sleep(0.5)
    assert process.poll() is None, "it exited with a request still in flight"
    sock.sendall(body[100:])

    response = read_response(sock)
    assert response.startswith("HTTP/1.1 200")
    assert json.loads(response.split("\r\n\r\n", 1)[1]) == {"accepted": 2, "duplicates": 0, "rejected": []}
    _, stderr = process.communicate(timeout=10)
    assert "collector stopped" in stderr


def test_a_dropped_connection_is_one_log_line(running: tuple[subprocess.Popen[str], str]) -> None:
    """A closed tab mid-send is normal for browsers; it mustn't fill the logs with tracebacks."""
    process, url = running
    port: int = process.port  # type: ignore[attr-defined]
    for _ in range(3):
        sock = raw_request(port, batch_head(port, "Content-Length: 5000\r\n"))
        sock.sendall(b'{"sent_at":')
        time.sleep(0.2)
        sock.close()
    time.sleep(0.3)
    assert urllib.request.urlopen(f"{url}/healthz", timeout=2).status == 200

    process.send_signal(signal.SIGTERM)
    _, stderr = process.communicate(timeout=10)
    assert stderr.count("the sender disconnected before its batch arrived") == 3
    assert "Traceback" not in stderr
