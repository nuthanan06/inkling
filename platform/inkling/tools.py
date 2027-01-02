"""The analyst's tools. For now, one: a read-only SQL query over the app's events."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

import asyncpg
from pydantic_ai import ModelRetry, RunContext

from inkling.outages import DatabaseUnavailable
from inkling.sql_check import ONLY_THE_VIEW, QueryRefused, QueryUnreadable, check_sql

QUERY_RETRIES = 3
"""Failed queries in a row the model may try to fix, before the run stops."""

# SQLSTATE classes of errors in the query itself, which the model can fix by changing it: bad data
# or casts (22), syntax, unknown names or no access (42), writing in a read-only transaction (25),
# something Postgres doesn't support (0A), a query too complex (54) and a subquery returning more
# than one row (21). Anything else, like a lost connection, is the database's trouble, not the query's.
_THE_QUERYS_FAULT = ("21", "22", "25", "42", "0A", "54")


@dataclass(frozen=True)
class QueryLimits:
    rows: int = 200
    """The most rows a query returns. The model is told when there were more."""
    timeout_ms: int = 5_000
    """How long one query may run."""
    cell_chars: int = 300
    """The longest a single value is shown, so one big context doesn't fill the reply."""


@dataclass(frozen=True)
class AnalystDeps:
    db: asyncpg.Pool
    """Connections as an analyst role, which can only read one app's events (see access.py)."""
    limits: QueryLimits = field(default_factory=QueryLimits)
    code: Path | None = None
    """The app's code, for search_code and read_file. Without it, those tools aren't offered."""


async def query_events(ctx: RunContext[AnalystDeps], sql: str) -> str:
    """Run one read-only PostgreSQL query and get the rows back as a table.

    The app's events are in the view `analyst_events`, one row per event:

    - `event_id` (uuid), `name` (text, object_action, e.g. `csv_exported`)
    - `source`: `client` (the browser) or `server`
    - `user_id` (text or null), `session_id` (uuid, null on server events)
    - `target_type`, `target_id`: what was acted on, e.g. `delegate`, `d_104`
    - `page` (text or null): the route, e.g. `/delegates`
    - `occurred_at` (timestamptz): when it happened. Use this for time. `timestamp` is the sender's
      clock and can be off; `sent_at` and `received_at` are when it was sent and stored.
    - `schema_version` (integer), `context` (jsonb: sdk_version, app_version, viewport)
    - `properties` (jsonb): the event's own fields, e.g. `properties->>'row_count'`

    Only one statement per call, and only reads. A query that runs too long is stopped. At most 200
    rows come back, so count, group or add a LIMIT rather than listing every event.

    Args:
        sql: One SELECT (or WITH ... SELECT) over analyst_events.
    """
    columns, rows = await fetch_or_retry(ctx.deps, sql)
    return format_rows(columns, rows, ctx.deps.limits)


async def fetch_or_retry(deps: AnalystDeps, sql: str) -> tuple[list[str], list[tuple[Any, ...]]]:
    """fetch_rows, with its errors sorted: ModelRetry for a mistake in the query, which the model can
    fix, and DatabaseUnavailable for anything else. The query is checked before it runs (sql_check.py)."""
    try:
        try:
            check_sql(sql)
        except QueryUnreadable:
            # Usually a syntax error. Preparing it runs nothing, and gets Postgres's own message.
            async with deps.db.acquire() as conn:
                await conn.prepare(sql)
            raise
        return await fetch_rows(deps.db, sql, deps.limits)
    except QueryRefused as error:
        raise ModelRetry(f"The query didn't run. {error}") from error
    except asyncpg.QueryCanceledError as error:
        timeout = deps.limits.timeout_ms / 1000
        raise ModelRetry(
            f"The query ran for more than {timeout:g} seconds and was stopped. Narrow the time range, "
            "filter on name, or aggregate in fewer steps."
        ) from error
    except asyncpg.PostgresError as error:
        if not (error.sqlstate or "").startswith(_THE_QUERYS_FAULT):
            raise DatabaseUnavailable(f"{type(error).__name__}: {error}") from error
        raise ModelRetry(_explain(error)) from error
    except (OSError, asyncpg.InterfaceError) as error:
        raise DatabaseUnavailable(f"{type(error).__name__}: {error}") from error


def _explain(error: asyncpg.PostgresError) -> str:
    """Postgres's own message, with its detail and hint, and a pointer for the usual mistakes."""
    parts = [f"Postgres refused the query: {error}"]
    for extra in (getattr(error, "detail", None), getattr(error, "hint", None)):
        if extra:
            parts.append(str(extra))
    if isinstance(error, asyncpg.InsufficientPrivilegeError):
        parts.append(ONLY_THE_VIEW)
    elif isinstance(error, asyncpg.ReadOnlySQLTransactionError):
        parts.append("Only reads are allowed.")
    elif error.sqlstate == "42601" and "multiple commands" in str(error):
        parts.append("Send one statement per call.")
    return " ".join(parts)


async def run_query(db: asyncpg.Pool, sql: str, limits: QueryLimits) -> str:
    """The query behind query_events, with its rows as a plain table."""
    return format_rows(*await fetch_rows(db, sql, limits), limits)


async def fetch_rows(
    db: asyncpg.Pool, sql: str, limits: QueryLimits
) -> tuple[list[str], list[tuple[Any, ...]]]:
    """One statement, in a read-only transaction, with a time limit: its columns, and at most one row
    more than the limit, so a caller can tell there were more."""
    async with db.acquire() as conn, conn.transaction(readonly=True):
        await conn.execute(f"SET LOCAL statement_timeout = {int(limits.timeout_ms)}")
        statement = await conn.prepare(sql)  # prepared, so a second statement is refused
        columns = [attribute.name for attribute in statement.get_attributes()]
        cursor = await statement.cursor()
        rows = await cursor.fetch(limits.rows + 1)
    return columns, [tuple(row.values()) for row in rows]


def format_rows(columns: Sequence[str], rows: Sequence[Sequence[Any]], limits: QueryLimits) -> str:
    """Rows as a plain table, with a line saying how many there are."""
    if not columns:
        return "The statement ran. It returns no columns."
    more = len(rows) > limits.rows
    shown = rows[: limits.rows]
    if more:
        head = f"The first {limits.rows} rows; there are more. Count, group or add a LIMIT to see the rest."
    else:
        head = f"{len(shown)} row{'' if len(shown) == 1 else 's'}."
    lines = [head, " | ".join(columns)]
    lines += [" | ".join(_cell(value, limits.cell_chars) for value in row) for row in shown]
    return "\n".join(lines)


def _cell(value: Any, limit: int) -> str:
    if value is None:
        text = "null"
    elif isinstance(value, datetime | date):
        text = value.isoformat()
    elif isinstance(value, str):
        text = value
    elif isinstance(value, bool | int | float):
        text = json.dumps(value)
    else:
        text = str(value)
    text = text.replace("\\", "\\\\").replace("\n", "\\n").replace("|", "\\|")
    return text if len(text) <= limit else text[: limit - 1] + "…"
