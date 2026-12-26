"""The Postgres store, against a real database (TEST_DATABASE_URL).

Locally these skip without one; in CI a missing database fails instead, so they can't be
skipped by accident.
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any, TypeVar

import asyncpg
import pytest
from fastapi.testclient import TestClient

from collector import Config, MemoryStore, Store, StoreUnavailable, create_app
from collector.postgres import PostgresStore, migrate
from collector.store import Event

from .conftest import WRITE_KEY, make_batch, make_event

URL = os.environ.get("TEST_DATABASE_URL")
if URL is None:
    if os.environ.get("CI"):
        raise RuntimeError("TEST_DATABASE_URL isn't set: CI must run the Postgres tests")
    pytest.skip("set TEST_DATABASE_URL to run the Postgres tests", allow_module_level=True)
DOWN = "postgresql://postgres@127.0.0.1:1/nothing"  # nothing listens on port 1

T = TypeVar("T")


def run(make: Callable[[], Awaitable[T]]) -> T:
    return asyncio.run(make())  # type: ignore[arg-type]


async def sql(query: str, *args: Any) -> list[asyncpg.Record]:
    conn = await asyncpg.connect(URL)
    try:
        return await conn.fetch(query, *args)
    finally:
        await conn.close()


@pytest.fixture(autouse=True)
def empty_database() -> Iterator[None]:
    run(lambda: sql("DROP TABLE IF EXISTS events, schema_migrations"))
    yield


def stored(event: dict[str, Any], *, sent_at: str = "2026-12-22T14:02:15+00:00") -> Event:
    """An event as the endpoint hands it to the store."""
    return {**event, "sent_at": sent_at, "received_at": "2026-12-22T14:02:16.000Z"}


def postgres() -> PostgresStore:
    assert URL is not None
    return PostgresStore(URL)


# The same behaviour from both stores: the endpoint can't tell them apart.


@pytest.mark.parametrize("make", [MemoryStore, postgres], ids=["memory", "postgres"])
def test_both_stores_keep_each_event_once_per_app(make: Callable[[], Store]) -> None:
    a, b = stored(make_event()), stored(make_event())

    async def scenario() -> list[set[str]]:
        store = make()
        await store.open()
        try:
            return [
                await store.insert("demo", [a]),
                await store.insert("demo", [a, b]),  # a is a duplicate now
                await store.insert("ssicsim", [a]),  # but not for another app
                await store.insert("demo", []),
            ]
        finally:
            await store.close()

    assert run(scenario) == [{a["event_id"]}, {b["event_id"]}, {a["event_id"]}, set()]


# What lands in the table.


def test_every_field_lands_in_its_column_and_clock_skew_is_corrected() -> None:
    # The sender's clock is an hour fast: it says it sent the batch 4s after the event.
    event = make_event(
        timestamp="2026-12-22T15:02:11Z",
        user_id=None,
        session_id=None,
        target_type=None,
        target_id=None,
        page=None,
        properties={"émoji": "🎉", "n": 1.5, "nested": {"ok": [True, None]}},
    )

    async def scenario() -> list[asyncpg.Record]:
        store = postgres()
        await store.open()
        await store.insert("demo", [stored(event, sent_at="2026-12-22T15:02:15+00:00")])
        await store.close()
        return await sql("SELECT * FROM events")

    [row] = run(scenario)
    assert (row["app"], str(row["event_id"]), row["name"], row["source"]) == (
        "demo",
        event["event_id"],
        "csv_exported",
        "client",
    )
    assert [row[c] for c in ("user_id", "session_id", "target_type", "target_id", "page")] == [None] * 5
    assert row["received_at"] == datetime(2026, 12, 22, 14, 2, 16, tzinfo=UTC)
    # received_at - (sent_at - timestamp): 4 seconds before it arrived, by the collector's clock
    assert row["occurred_at"] == row["received_at"] - timedelta(seconds=4)
    assert json.loads(row["properties"]) == event["properties"]
    assert json.loads(row["context"]) == event["context"]
    assert row["schema_version"] == 1


def test_migrations_run_once_even_when_collectors_start_together() -> None:
    async def scenario() -> list[asyncpg.Record]:
        async def one() -> None:
            conn = await asyncpg.connect(URL)
            try:
                await migrate(conn)
            finally:
                await conn.close()

        await asyncio.gather(*(one() for _ in range(5)))
        await one()  # and again later: nothing left to apply
        return await sql("SELECT name FROM schema_migrations")

    assert [r["name"] for r in run(scenario)] == ["001_events.sql"]


# Writing.


def test_a_returned_insert_is_already_committed() -> None:
    event = stored(make_event())

    async def scenario() -> int:
        store = postgres()
        await store.open()
        await store.insert("demo", [event])
        # A separate connection, as the platform would read: it already sees the row.
        [row] = await sql(
            "SELECT count(*) AS n FROM events WHERE event_id = $1", uuid.UUID(event["event_id"])
        )
        await store.close()
        n: int = row["n"]
        return n

    assert run(scenario) == 1


def test_batches_that_arrive_together_share_writes_but_keep_their_own_counts() -> None:
    shared = stored(make_event())  # sent in every batch: only the first caller counts it as new
    batches = [[stored(make_event()) for _ in range(5)] + [shared] for _ in range(30)]

    async def scenario() -> tuple[list[set[str]], int, int]:
        store = postgres()
        await store.open()
        results = await asyncio.gather(*(store.insert("demo", batch) for batch in batches))
        await store.close()
        [row] = await sql("SELECT count(*) AS n FROM events")
        return list(results), store.writes, row["n"]

    results, writes, rows = run(scenario)
    assert writes < len(batches)
    assert rows == 30 * 5 + 1
    for batch, new in zip(batches, results, strict=True):
        assert {e["event_id"] for e in batch[:5]} <= new
    assert [shared["event_id"] in new for new in results] == [True] + [False] * 29  # the first caller


def test_two_collectors_writing_the_same_events_dont_deadlock() -> None:
    # Two stores (two pools, like two collector processes) insert the same events, in opposite
    # orders, at the same time. Sorting before inserting keeps Postgres from deadlocking them.
    rounds = [[stored(make_event()) for _ in range(50)] for _ in range(20)]

    async def scenario() -> list[int]:
        one, two = postgres(), postgres()
        await one.open()
        await two.open()
        counts = []
        for events in rounds:
            got = await asyncio.gather(one.insert("demo", events), two.insert("demo", events[::-1]))
            counts.append(len(got[0]) + len(got[1]))
        await one.close()
        await two.close()
        return counts

    assert run(scenario) == [50] * len(rounds)  # each event new exactly once, never an error


def test_one_bad_batch_doesnt_fail_the_others_written_with_it() -> None:
    # Postgres refuses \u0000 in jsonb. judge() rejects it first; here it reaches the store
    # directly, to stand in for any data error.
    good = [stored(make_event()) for _ in range(3)]
    bad = stored(make_event(properties={"x": "a\x00b"}))

    async def scenario() -> list[set[str] | BaseException]:
        store = postgres()
        await store.open()
        results = await asyncio.gather(
            store.insert("demo", [good[0]]),
            store.insert("demo", [bad]),
            store.insert("demo", good[1:]),
            return_exceptions=True,
        )
        await store.close()
        return list(results)

    first, failed, rest = run(scenario)
    assert first == {good[0]["event_id"]}
    assert isinstance(failed, RuntimeError) and not isinstance(failed, StoreUnavailable)
    assert rest == {e["event_id"] for e in good[1:]}


def test_close_finishes_writes_already_queued() -> None:
    event = stored(make_event())

    async def scenario() -> tuple[set[str], int]:
        store = postgres()
        await store.open()
        pending = asyncio.ensure_future(store.insert("demo", [event]))
        await asyncio.sleep(0)  # queued, not yet written
        await store.close()
        [row] = await sql("SELECT count(*) AS n FROM events")
        return await pending, row["n"]

    assert run(scenario) == ({event["event_id"]}, 1)


# The database being down.


def test_an_unreachable_database_is_unavailable_not_an_error() -> None:
    async def scenario() -> tuple[bool, BaseException | set[str]]:
        store = PostgresStore(DOWN, timeout=2)
        await store.open()  # starts anyway
        ready = await store.ready()
        [result] = await asyncio.gather(store.insert("demo", [stored(make_event())]), return_exceptions=True)
        await store.close()
        return ready, result

    ready, result = run(scenario)
    assert ready is False
    assert isinstance(result, StoreUnavailable)


def http(store: PostgresStore) -> TestClient:
    return TestClient(create_app(Config(write_keys={WRITE_KEY: "demo"}), store))


def post(client: TestClient, body: Any) -> Any:
    return client.post("/v1/batch", json=body, headers={"X-Write-Key": WRITE_KEY})


def test_over_http_a_down_database_is_503_and_not_ready() -> None:
    with http(PostgresStore(DOWN, timeout=1)) as client:
        response = post(client, make_batch([make_event()]))
        assert (response.status_code, response.json()["error"]) == (503, "unavailable")
        assert client.get("/readyz").status_code == 503
        assert client.get("/healthz").status_code == 200  # the process itself is fine


def test_over_http_dropped_connections_give_503_then_it_recovers() -> None:
    first, second = make_event(), make_event()
    with http(postgres()) as client:
        assert client.get("/readyz").status_code == 200
        assert post(client, make_batch([first])).json()["accepted"] == 1
        # The database restarts: every connection the pool holds is cut.
        run(
            lambda: sql(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE pid <> pg_backend_pid()"
            )
        )
        statuses = [post(client, make_batch([second])).status_code for _ in range(3)]
        # At most one batch sees the cut connection; the resend then works and isn't a duplicate.
        assert statuses[-1] == 200 and set(statuses) <= {200, 503}
    [row] = run(lambda: sql("SELECT count(*) AS n FROM events"))
    assert row["n"] == 2


# A database that's up but stuck (found in review: requests waited 10 to 45+ seconds).


async def _lock_events() -> tuple[asyncpg.Connection, Any]:
    """Another connection holds an exclusive lock on events, so every insert hangs."""
    conn = await asyncpg.connect(URL)
    transaction = conn.transaction()
    await transaction.start()
    await conn.execute("LOCK TABLE events IN ACCESS EXCLUSIVE MODE")
    return conn, transaction


def test_a_stuck_database_answers_unavailable_within_the_wait_limit() -> None:
    late = stored(make_event())

    async def scenario() -> tuple[list[tuple[str, float]], set[str], int]:
        store = PostgresStore(URL or "", timeout=3, wait_timeout=1)
        await store.open()
        await store.insert("demo", [stored(make_event())])  # creates the table
        conn, transaction = await _lock_events()
        loop = asyncio.get_running_loop()

        async def one(delay: float) -> tuple[str, float]:
            await asyncio.sleep(delay)  # arriving at different times, behind one stuck write
            started = loop.time()
            try:
                await store.insert("demo", [stored(make_event())])
                outcome = "stored"
            except StoreUnavailable:
                outcome = "unavailable"
            return outcome, loop.time() - started

        results = await asyncio.gather(*(one(delay) for delay in (0, 0.4, 0.8, 1.6, 2.4)))
        await transaction.rollback()
        await conn.close()
        new = await store.insert("demo", [late])  # the database is back
        await store.close()
        [row] = await sql("SELECT count(*) AS n FROM events WHERE event_id = $1", uuid.UUID(late["event_id"]))
        return list(results), new, row["n"]

    results, new, rows = run(scenario)
    assert all(outcome == "unavailable" and waited < 1.5 for outcome, waited in results), results
    assert (new, rows) == ({late["event_id"]}, 1)


def test_a_full_queue_is_unavailable_straight_away() -> None:
    async def scenario() -> tuple[BaseException | set[str], float]:
        store = PostgresStore(URL or "", timeout=3, wait_timeout=2, max_queued_rows=5)
        await store.open()
        await store.insert("demo", [stored(make_event())])
        conn, transaction = await _lock_events()
        background = [asyncio.create_task(store.insert("demo", [stored(make_event()) for _ in range(5)]))]
        await asyncio.sleep(0.2)  # being written, then a second batch fills the queue
        background.append(asyncio.create_task(store.insert("demo", [stored(make_event()) for _ in range(5)])))
        await asyncio.sleep(0.1)
        started = asyncio.get_running_loop().time()
        [result] = await asyncio.gather(store.insert("demo", [stored(make_event())]), return_exceptions=True)
        waited = asyncio.get_running_loop().time() - started
        await asyncio.gather(*background, return_exceptions=True)
        await transaction.rollback()
        await conn.close()
        await store.close()
        return result, waited

    result, waited = run(scenario)
    assert isinstance(result, StoreUnavailable)
    assert waited < 0.1


def test_a_failed_write_logs_why(caplog: pytest.LogCaptureFixture) -> None:
    # Found in review: a wrong database name only logged "storing a batch failed".
    assert URL is not None
    wrong = URL.rsplit("/", 1)[0] + "/no_such_database"

    async def scenario() -> BaseException | set[str]:
        store = PostgresStore(wrong, timeout=2)
        await store.open()
        [result] = await asyncio.gather(store.insert("demo", [stored(make_event())]), return_exceptions=True)
        await store.close()
        return result

    result = run(scenario)
    assert isinstance(result, RuntimeError)
    assert "storing a batch failed: InvalidCatalogNameError" in caplog.text
