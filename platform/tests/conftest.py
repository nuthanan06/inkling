from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from asyncio.subprocess import PIPE, STDOUT
from collections.abc import AsyncIterator, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import pytest
from pydantic_ai import models

from inkling.access import setup_analyst
from inkling.repo import Suite
from inkling.sandbox import Sandbox, SuiteRun

# Tests use scripted models. A test that reaches Claude by mistake fails instead of spending money.
models.ALLOW_MODEL_REQUESTS = False

MIGRATIONS = Path(__file__).resolve().parents[2] / "collector" / "collector" / "migrations"


def _docker_runs() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        return subprocess.run(["docker", "version"], capture_output=True, timeout=20).returncode == 0
    except subprocess.TimeoutExpired:  # as it does while Docker is starting or stopping
        return False


DOCKER_RUNS = _docker_runs()
if os.environ.get("CI") and not DOCKER_RUNS:
    raise RuntimeError("Docker isn't running: CI must run the sandbox's tests")
needs_docker = pytest.mark.skipif(not DOCKER_RUNS, reason="start Docker to run the sandbox's tests")


@pytest.fixture
def without_docker(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the app's tests as an ordinary process, for tests about what's done with the result. Containers
    are slow, and test_sandbox.py and one whole fix in test_coding.py use real ones."""

    async def build(tests: Suite, root: Path) -> Sandbox:
        return Sandbox("none", tests)

    async def run(self: Sandbox, root: Path, *, add: Mapping[str, bytes] | None = None) -> SuiteRun:
        with tempfile.TemporaryDirectory() as folder:
            app = Path(folder) / "app"
            shutil.copytree(root, app, ignore=shutil.ignore_patterns(".git"))
            for name, content in (add or {}).items():
                (app / name).parent.mkdir(parents=True, exist_ok=True)
                (app / name).write_bytes(content)
            assert self.tests.command[0] == "python"
            process = await asyncio.create_subprocess_exec(
                *(sys.executable, *self.tests.command[1:]), cwd=app, stdout=PIPE, stderr=STDOUT
            )
            out, _ = await process.communicate()
        return SuiteRun(process.returncode == 0, out.decode(), 0.1, f"exit code {process.returncode}")

    monkeypatch.setattr(Sandbox, "build", build)
    monkeypatch.setattr(Sandbox, "run", run)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def nowhere_to_save(monkeypatch: pytest.MonkeyPatch) -> None:
    """Runs in tests aren't saved unless the test says where, whatever the shell has set."""
    monkeypatch.delenv("DATABASE_URL", raising=False)


@dataclass(frozen=True)
class Database:
    admin_url: str
    """The test database, as the user that made it."""
    analyst_url: str
    """As the analyst role for ssicsim."""
    other_url: str
    """As the analyst role for a second app, other."""


def _with(url: str, *, user: str | None = None, database: str | None = None) -> str:
    parts = urlsplit(url)
    netloc = parts.netloc
    if user is not None:
        netloc = f"{user}@{netloc.rsplit('@', 1)[-1]}"
    path = f"/{database}" if database is not None else parts.path
    return urlunsplit((parts.scheme, netloc, path, parts.query, parts.fragment))


@pytest.fixture(scope="session")
def database() -> Iterator[Database]:
    """A database of its own, with the collector's real migrations and two analyst roles.

    Roles belong to the whole server, so theirs have names no other run uses, and are dropped after.
    """
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        if os.environ.get("CI"):
            raise RuntimeError("TEST_DATABASE_URL isn't set: CI must run the database tests")
        pytest.skip("set TEST_DATABASE_URL to run the database tests")
    run = uuid.uuid4().hex[:8]
    name, ssicsim_role, other_role = (
        f"platform_test_{run}",
        f"analyst_test_{run}",
        f"analyst_test_{run}_other",
    )
    admin_url = _with(url, database=name)

    async def create() -> None:
        server = await asyncpg.connect(url)
        await server.execute(f'CREATE DATABASE "{name}"')
        await server.close()
        conn = await asyncpg.connect(admin_url)
        for migration in sorted(MIGRATIONS.glob("*.sql")):
            await conn.execute(migration.read_text())
        await setup_analyst(conn, app="ssicsim", role=ssicsim_role)
        await setup_analyst(conn, app="other", role=other_role)
        await conn.close()

    async def drop() -> None:
        server = await asyncpg.connect(url)
        await server.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        for role in (ssicsim_role, other_role):
            await server.execute(f'DROP ROLE IF EXISTS "{role}"')
        await server.close()

    asyncio.run(create())
    try:
        yield Database(admin_url, _with(admin_url, user=ssicsim_role), _with(admin_url, user=other_role))
    finally:
        asyncio.run(drop())


@pytest.fixture
async def analyst_db(database: Database) -> AsyncIterator[asyncpg.Pool]:
    pool = await asyncpg.create_pool(database.analyst_url, min_size=1, max_size=2)
    yield pool
    await pool.close()


async def insert_event(conn: asyncpg.Connection, app: str, name: str, **properties: object) -> None:
    now = datetime(2026, 12, 28, 19, 30, tzinfo=UTC)
    await conn.execute(
        """
        INSERT INTO events (app, event_id, name, source, user_id, session_id, target_type, target_id,
                            page, "timestamp", sent_at, received_at, occurred_at, schema_version,
                            context, properties)
        VALUES ($1, $2, $3, 'server', 'sec_01', NULL, NULL, NULL, NULL, $4, $4, $4, $4, 1,
                '{"sdk_version": "1.0.0"}', $5)
        """,
        app,
        uuid.uuid4(),
        name,
        now,
        json.dumps(properties),
    )


@pytest.fixture
def events(database: Database) -> Iterator[None]:
    """Three ssicsim events and one from another app, which ssicsim's analyst must never see.

    A plain fixture, so tests that call main(), which runs its own event loop, can use it too."""

    async def insert() -> None:
        conn = await asyncpg.connect(database.admin_url)
        try:
            await conn.execute("TRUNCATE events")
            await insert_event(conn, "ssicsim", "csv_exported", export_type="delegates", row_count=241)
            await insert_event(conn, "ssicsim", "csv_exported", export_type="financial", row_count=241)
            await insert_event(conn, "ssicsim", "login_succeeded", method="google")
            await insert_event(conn, "other", "secret_viewed", note="another app's data")
        finally:
            await conn.close()

    async def clear() -> None:
        conn = await asyncpg.connect(database.admin_url)
        try:
            await conn.execute("TRUNCATE events")
        finally:
            await conn.close()

    asyncio.run(insert())
    yield
    asyncio.run(clear())
