from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import pytest
from pydantic_ai import models

from inkling.access import setup_analyst

# Tests use scripted models. A test that reaches Claude by mistake fails instead of spending money.
models.ALLOW_MODEL_REQUESTS = False

MIGRATIONS = Path(__file__).resolve().parents[2] / "collector" / "collector" / "migrations"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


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
