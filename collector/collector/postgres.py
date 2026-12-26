"""The Postgres store: events go in one table, and Postgres catches duplicates.

Batches that arrive together are written together. One writer loop takes everything queued
while the previous write was running and inserts it in one transaction, so a quiet collector
writes each batch straight away and a busy one makes fewer, larger writes. Each caller still
gets back only its own new event_ids, and only after the transaction has committed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import asyncpg
from pydantic import AwareDatetime, TypeAdapter

from .store import Event, StoreUnavailable

log = logging.getLogger("collector")

MIGRATIONS = Path(__file__).parent / "migrations"
_TIME = TypeAdapter(AwareDatetime)
_MIGRATION_LOCK = 7_265_311  # any constant; every collector uses the same one

# Errors that mean the database can't be reached right now, so the sender should resend later.
# Anything else is a bug or bad data and surfaces as a 500.
_UNAVAILABLE = (
    OSError,
    asyncio.TimeoutError,
    asyncpg.PostgresConnectionError,
    asyncpg.InterfaceError,
    # asyncpg's catch-all; a connection cut at just the wrong moment raises it (1 in 20 in review).
    asyncpg.InternalClientError,
    asyncpg.CannotConnectNowError,
    asyncpg.TooManyConnectionsError,
    asyncpg.AdminShutdownError,
)

_INSERT = """
INSERT INTO events (app, event_id, name, source, user_id, session_id, target_type, target_id, page,
                    "timestamp", sent_at, received_at, occurred_at, schema_version, context, properties)
SELECT a, e, n, s, u, sess, tt, ti, p, ts, sa, ra, oa, sv, c::jsonb, pr::jsonb
FROM unnest($1::text[], $2::uuid[], $3::text[], $4::text[], $5::text[], $6::uuid[], $7::text[],
            $8::text[], $9::text[], $10::timestamptz[], $11::timestamptz[], $12::timestamptz[],
            $13::timestamptz[], $14::int[], $15::text[], $16::text[])
     AS t(a, e, n, s, u, sess, tt, ti, p, ts, sa, ra, oa, sv, c, pr)
ON CONFLICT (app, event_id) DO NOTHING
RETURNING app, event_id
"""

Row = tuple[Any, ...]


@dataclass(eq=False)  # compared by identity, so removing one from the queue removes that one
class _Waiting:
    """One insert() call waiting for the writer: its rows, and the future its caller awaits."""

    rows: list[Row]
    done: asyncio.Future[set[str]] = field(default_factory=lambda: asyncio.get_running_loop().create_future())


class PostgresStore:
    def __init__(
        self,
        dsn: str,
        *,
        pool_size: int = 10,
        timeout: float = 10.0,
        max_rows: int = 2000,
        wait_timeout: float = 5.0,
        max_queued_rows: int = 20_000,
    ) -> None:
        self._dsn = dsn
        self._pool_size = pool_size
        self._timeout = timeout
        self._max_rows = max_rows
        # A database that's up but stuck would otherwise hold every request for `timeout` per
        # write round, longer than the SDKs wait (10s), and the queue would grow without limit.
        self._wait_timeout = wait_timeout
        self._max_queued_rows = max_queued_rows
        self._pool: asyncpg.Pool | None = None
        self._migrated = False
        self._migrate_lock = asyncio.Lock()
        self._queue: list[_Waiting] = []
        self._writer: asyncio.Task[None] | None = None
        self.writes = 0
        """How many transactions the writer has committed, so tests can see batches combined."""

    async def open(self) -> None:
        # min_size=0 opens no connection yet: the collector starts even if the database is down,
        # and /readyz says so until it's back.
        self._pool = await asyncpg.create_pool(
            self._dsn,
            min_size=0,
            max_size=self._pool_size,
            timeout=self._timeout,
            command_timeout=self._timeout,
        )

    async def insert(self, app: str, events: Sequence[Event]) -> set[str]:
        if not events:
            return set()
        if sum(len(queued.rows) for queued in self._queue) >= self._max_queued_rows:
            raise StoreUnavailable  # the database is falling behind: ask senders to come back later
        waiting = _Waiting([_row(app, event) for event in events])
        self._queue.append(waiting)
        if self._writer is None or self._writer.done():
            self._writer = asyncio.create_task(self._write_queued())
        try:
            return await asyncio.wait_for(waiting.done, self._wait_timeout)
        except TimeoutError:
            # Still queued: it won't be written. Already being written: it may still commit, and
            # the resend then counts its events as duplicates. Either way nothing is lost.
            if waiting in self._queue:
                self._queue.remove(waiting)
            raise StoreUnavailable from None

    async def ready(self) -> bool:
        try:
            await self._ensure_migrated()
            async with self._acquire() as conn:
                await conn.fetchval("SELECT 1")
        except _UNAVAILABLE:
            return False
        return True

    async def close(self) -> None:
        # Runs after the last request has finished: let the writer commit what it holds.
        if self._writer is not None:
            await asyncio.gather(self._writer, return_exceptions=True)
        if self._pool is not None:
            await asyncio.wait_for(self._pool.close(), self._timeout)

    def _acquire(self) -> Any:
        assert self._pool is not None, "open() first"
        return self._pool.acquire(timeout=self._timeout)

    async def _ensure_migrated(self) -> None:
        if self._migrated:
            return
        async with self._migrate_lock:
            if not self._migrated:
                async with self._acquire() as conn:
                    await migrate(conn)
                self._migrated = True

    async def _write_queued(self) -> None:
        """Write everything queued, in rounds, until the queue is empty."""
        while self._queue:
            await asyncio.sleep(0)  # let batches arriving in the same instant join this round
            round_: list[_Waiting] = []
            rows = 0
            while self._queue and (not round_ or rows + len(self._queue[0].rows) <= self._max_rows):
                rows += len(self._queue[0].rows)
                round_.append(self._queue.pop(0))
            try:
                await self._write_round(round_)
            finally:
                # Whatever happened above, every caller gets an answer: none waits forever.
                for waiting in round_:
                    _settle(waiting, error=RuntimeError("the write ended without an answer"))

    async def _write_round(self, round_: list[_Waiting]) -> None:
        """Write one round, settling each caller with its new ids or an error."""
        try:
            results = await self._write(round_)
        except _UNAVAILABLE as error:
            log.warning("database unavailable: %s", type(error).__name__)
            for waiting in round_:
                _settle(waiting, error=StoreUnavailable())
        except Exception as error:
            # Not a connection problem, so possibly one batch's data. Write each batch on its
            # own, so the others still succeed and only the bad one gets a 500.
            if len(round_) == 1:
                log.error("storing a batch failed: %s", type(error).__name__)
                _settle(round_[0], error=RuntimeError("couldn't store the batch"))
                return
            for waiting in round_:
                await self._write_alone(waiting)
        else:
            for waiting, new in zip(round_, results, strict=True):
                _settle(waiting, result=new)

    async def _write_alone(self, waiting: _Waiting) -> None:
        try:
            [new] = await self._write([waiting])
        except _UNAVAILABLE:
            _settle(waiting, error=StoreUnavailable())
        except Exception as error:
            log.error("storing a batch failed: %s", type(error).__name__)
            _settle(waiting, error=RuntimeError("couldn't store the batch"))
        else:
            _settle(waiting, result=new)

    async def _write(self, round_: list[_Waiting]) -> list[set[str]]:
        """Insert every waiting caller's rows in one transaction; return each caller's new ids.

        An event two callers both sent goes in once, and only the first caller counts it as new.
        Rows are sorted by (app, event_id), so two collectors writing at once take row locks in
        the same order and can't deadlock.
        """
        owner: dict[tuple[str, uuid.UUID], int] = {}
        rows: list[Row] = []
        for index, waiting in enumerate(round_):
            for row in waiting.rows:
                key = (row[0], row[1])
                if key not in owner:
                    owner[key] = index
                    rows.append(row)
        rows.sort(key=lambda row: (row[0], row[1]))
        await self._ensure_migrated()
        async with self._acquire() as conn, conn.transaction():
            inserted = await conn.fetch(_INSERT, *(list(column) for column in zip(*rows, strict=True)))
        self.writes += 1
        results: list[set[str]] = [set() for _ in round_]
        for record in inserted:
            results[owner[(record["app"], record["event_id"])]].add(str(record["event_id"]))
        return results


def _settle(waiting: _Waiting, *, result: set[str] | None = None, error: Exception | None = None) -> None:
    if waiting.done.done():  # the caller went away (its request was cancelled)
        return
    if error is not None:
        waiting.done.set_exception(error)
    else:
        waiting.done.set_result(result or set())


def _row(app: str, event: Event) -> Row:
    """One accepted event as the INSERT's columns. judge() has already checked every field."""
    timestamp = _time(event["timestamp"])
    sent_at = _time(event["sent_at"])
    received_at = _time(event["received_at"])
    session_id = event["session_id"]
    return (
        app,
        uuid.UUID(event["event_id"]),
        event["name"],
        event["source"],
        event["user_id"],
        uuid.UUID(session_id) if session_id is not None else None,
        event["target_type"],
        event["target_id"],
        event["page"],
        timestamp,
        sent_at,
        received_at,
        received_at - (sent_at - timestamp),
        event["schema_version"],
        json.dumps(event["context"], ensure_ascii=False, separators=(",", ":")),
        json.dumps(event["properties"], ensure_ascii=False, separators=(",", ":")),
    )


def _time(value: str) -> datetime:
    # The same parser judge() validated with, so anything it accepted parses here.
    return _TIME.validate_python(value)


async def migrate(conn: asyncpg.Connection) -> None:
    """Apply the SQL files in migrations/ that haven't been applied, in name order.

    One transaction, under an advisory lock, so collectors starting together don't both run a
    migration, and a failed one leaves nothing half done.
    """
    async with conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock($1)", _MIGRATION_LOCK)
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations"
            " (name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        applied = {record["name"] for record in await conn.fetch("SELECT name FROM schema_migrations")}
        for path in sorted(MIGRATIONS.glob("*.sql")):
            if path.name not in applied:
                await conn.execute(path.read_text(encoding="utf-8"))
                await conn.execute("INSERT INTO schema_migrations (name) VALUES ($1)", path.name)
                log.info("applied migration %s", path.name)
