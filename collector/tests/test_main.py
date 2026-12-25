"""The real process: refusing bad configuration, and stopping cleanly on SIGTERM."""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from collections.abc import Iterator
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def start(**env: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-m", "collector"],
        cwd=ROOT,
        env={"PATH": os.environ["PATH"], **env},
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
