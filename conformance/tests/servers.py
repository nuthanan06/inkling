"""Starts the stub collector and the production collector as real processes, on ports of their
own, each run with uv from its own project, as a developer or a deploy would run it."""

from __future__ import annotations

import os
import socket
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

import httpx

REPO = Path(__file__).resolve().parents[2]
WRITE_KEY = "wk_conformance"
KNOWN_EVENTS = (
    # Every name the SDK batches and the tests use; anything else is an unknown_event.
    "csv_exported",
    "report_viewed",
    "search_ran",
    "delegate_updated",
    "login_succeeded",
    "report_generation_failed",
    "import_finished",
)


@dataclass
class Server:
    name: str
    url: str
    process: subprocess.Popen[bytes]
    log: Path

    def stop(self) -> None:
        self.process.terminate()
        try:
            self.process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()


def start_stub(log_dir: Path) -> Server:
    port = _free_port()
    return _start(
        "stub",
        REPO / "web-analytics-sdk" / "stub-collector",
        ["python", "-m", "stub_collector"],
        {
            "STUB_HOST": "127.0.0.1",
            "STUB_PORT": str(port),
            "STUB_WRITE_KEYS": WRITE_KEY,
            "STUB_KNOWN_EVENTS": ",".join(KNOWN_EVENTS),
        },
        port,
        log_dir,
    )


def start_collector(log_dir: Path, *, database_url: str | None) -> Server:
    """The collector with Postgres when database_url is given, else with its memory store."""
    port = _free_port()
    store = {"STORE": "postgres", "DATABASE_URL": database_url} if database_url else {"STORE": "memory"}
    return _start(
        "collector-postgres" if database_url else "collector-memory",
        REPO / "collector",
        ["python", "-m", "collector"],
        {
            "HOST": "127.0.0.1",
            "PORT": str(port),
            "WRITE_KEYS": f"{WRITE_KEY}=conformance",
            "KNOWN_EVENTS": ",".join(KNOWN_EVENTS),
            **store,
        },
        port,
        log_dir,
    )


def _start(
    name: str, project: Path, command: list[str], env: dict[str, str], port: int, log_dir: Path
) -> Server:
    log = log_dir / f"{name}.log"
    # This suite's own virtualenv would otherwise make uv warn that it doesn't match the project's.
    base = {key: value for key, value in os.environ.items() if key != "VIRTUAL_ENV"}
    with log.open("wb") as out:
        process = subprocess.Popen(
            ["uv", "run", "--locked", "--quiet", *command],
            cwd=project,
            env={**base, **env},
            stdout=out,
            stderr=subprocess.STDOUT,
        )
    server = Server(name, f"http://127.0.0.1:{port}", process, log)
    # The first run also installs the project's dependencies, so allow time for that.
    ready = "/readyz" if name.startswith("collector") else "/healthz"
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"{name} exited with code {process.returncode}:\n{log.read_text()}")
        try:
            if httpx.get(server.url + ready, timeout=1).status_code == 200:
                return server
        except httpx.TransportError:
            pass
        time.sleep(0.2)
    server.stop()
    raise RuntimeError(f"{name} didn't become ready in 120 seconds:\n{log.read_text()}")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
        return port
