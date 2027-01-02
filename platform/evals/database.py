"""A database of its own for each eval case: the collector's migrations, the case's events, and an
analyst role that can read only them. Dropped afterwards, role and all."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import asyncpg

from inkling.access import setup_analyst
from inkling.outages import CANT_CONNECT, DatabaseUnavailable, cant_connect

MIGRATIONS = Path(__file__).resolve().parents[2] / "collector" / "collector" / "migrations"
APP = "ssicsim"
COLUMNS = (
    "app",
    "event_id",
    "name",
    "source",
    "user_id",
    "session_id",
    "target_type",
    "target_id",
    "page",
    "timestamp",
    "sent_at",
    "received_at",
    "occurred_at",
    "schema_version",
    "context",
    "properties",
)


@asynccontextmanager
async def case_database(admin_url: str, events: Sequence[dict[str, Any]]) -> AsyncIterator[str]:
    """Yields the analyst role's URL for a new database holding `events`."""
    suffix = uuid.uuid4().hex[:10]
    # The analyst can ask Postgres for both names, so neither says that this is an eval.
    name, role = f"inkling_{suffix}", f"inkling_analyst_{suffix}"
    try:
        admin = await asyncpg.connect(admin_url)
    except CANT_CONNECT as error:
        raise DatabaseUnavailable(cant_connect("EVAL_DATABASE_URL", error)) from error
    try:
        await admin.execute(f'CREATE DATABASE "{name}"')
        try:
            conn = await asyncpg.connect(with_parts(admin_url, database=name))
            try:
                await fill(conn, events, role=role)
            finally:
                await conn.close()
            yield with_parts(admin_url, user=role, database=name)
        finally:
            await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
            await admin.execute(f'DROP ROLE IF EXISTS "{role}"')
    finally:
        await admin.close()


async def fill(conn: asyncpg.Connection, events: Sequence[dict[str, Any]], *, role: str) -> None:
    """Give a new database the collector's tables, these events, and an analyst role."""
    for migration in sorted(MIGRATIONS.glob("*.sql")):
        await conn.execute(migration.read_text())
    await conn.copy_records_to_table("events", records=[row(event) for event in events], columns=COLUMNS)
    await setup_analyst(conn, app=APP, role=role)


def row(event: dict[str, Any]) -> tuple[Any, ...]:
    """An event as the collector would store it, with no clock skew: it happened when it says."""
    at = datetime.fromisoformat(event["timestamp"].replace("Z", "+00:00"))
    return (
        APP,
        uuid.UUID(event["event_id"]),
        event["name"],
        event["source"],
        event["user_id"],
        uuid.UUID(event["session_id"]) if event["session_id"] else None,
        event["target_type"],
        event["target_id"],
        event["page"],
        at,
        at,
        at,
        at,
        event["schema_version"],
        json.dumps(event["context"]),
        json.dumps(event["properties"]),
    )


def with_parts(url: str, *, user: str | None = None, database: str | None = None) -> str:
    """`url` with another user (and no password) or database."""
    parts = urlsplit(url)
    netloc = parts.netloc
    if user is not None:
        host = netloc.rpartition("@")[2]
        netloc = f"{user}@{host}"
    path = f"/{database}" if database is not None else parts.path
    return urlunsplit((parts.scheme, netloc, path, parts.query, parts.fragment))
