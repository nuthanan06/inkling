"""The worker: pending signals in, findings waiting for approval out, and no signal lost on the way."""

from __future__ import annotations

import asyncio
import io
import os
import signal
import subprocess
import sys
import textwrap
import time
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import asyncpg
import pytest
from pydantic_ai.exceptions import ModelAPIError, ModelAuthenticationError, ModelOverloadedError
from pydantic_ai.messages import ModelMessage, ModelResponse
from pydantic_ai.models import Model
from pydantic_ai.models.function import AgentInfo, FunctionModel

from inkling import outages, signals
from inkling.__main__ import main
from inkling.models import Finding
from inkling.store import Store, open_store
from inkling.tools import AnalystDeps
from inkling.worker import Investigate, Pace, Worker
from tests.conftest import Database
from tests.test_finding import APP, SIGNAL, finding, investigating

PLATFORM = Path(__file__).resolve().parents[1]
FAST = Pace(look=0.02, beat=0.02, outage=0.02)


@pytest.fixture
async def store(database: Database) -> AsyncIterator[Store]:
    async with open_store(database.admin_url) as store:
        await store.pool.execute("TRUNCATE signals, runs CASCADE")
        yield store
        await store.pool.execute("TRUNCATE signals, runs CASCADE")


def worker(store: Store, db: asyncpg.Pool, model: Model, *, max_steps: int = 10) -> Worker:
    out = io.StringIO()
    job = Investigate(store, AnalystDeps(db=db), app="ssicsim", context=APP, model=model, max_steps=max_steps)
    return Worker(store, [job], app="ssicsim", pace=FAST, out=out)


async def state(store: Store, signal_id: int) -> dict[str, Any]:
    row = await signals.get(store, signal_id)
    assert row is not None
    return dict(row)


def failing(*errors: Exception, then: FunctionModel | None = None) -> FunctionModel:
    """A model that raises each error in turn, then answers as `then`."""
    left = list(errors)

    def turn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        if left:
            raise left.pop(0)
        assert then is not None and then.function is not None
        reply = then.function(messages, info)
        assert isinstance(reply, ModelResponse)
        return reply

    return FunctionModel(turn)


def hanging(started: asyncio.Event) -> FunctionModel:
    async def turn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        started.set()
        await asyncio.sleep(60)
        raise AssertionError

    return FunctionModel(turn)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("changes", "status"),
    [
        ({}, "needs_approval"),
        ({"verdict": "not_real", "summary": "One user retried."}, "closed"),
        ({"verdict": "missing_data", "missing": "The status of a failed export."}, "closed"),
    ],
    ids=["real", "not_real", "missing_data"],
)
async def test_a_signal_becomes_a_finding(
    events: None, store: Store, analyst_db: asyncpg.Pool, changes: dict[str, Any], status: str
) -> None:
    signal_id = await signals.add(store, SIGNAL, app="ssicsim")

    await worker(store, analyst_db, investigating(finding(**changes))).run(once=True)

    done = await state(store, signal_id)
    assert (done["status"], done["finding"], done["claim"]) == (status, finding(**changes), None)
    found = await store.run(done["run_id"])
    assert found is not None
    assert (found[0]["status"], found[0]["signal_id"], len(found[1])) == ("finished", signal_id, 2)


@pytest.mark.anyio
async def test_it_takes_the_oldest_first_and_only_its_own_apps(
    events: None, store: Store, analyst_db: asyncpg.Pool
) -> None:
    other = await signals.add(store, SIGNAL, app="other")
    first, second = [await signals.add(store, SIGNAL, app="ssicsim") for _ in range(2)]

    await worker(store, analyst_db, investigating(finding())).run(once=True)

    runs = await store.pool.fetch("SELECT signal_id FROM runs ORDER BY id")
    assert [run["signal_id"] for run in runs] == [first, second]
    assert (await state(store, other))["status"] == "pending"


@pytest.mark.anyio
async def test_two_workers_never_get_the_same_signal(store: Store) -> None:
    added = {await signals.add(store, SIGNAL, app="ssicsim") for _ in range(8)}

    claims = await asyncio.gather(*(signals.claim(store, app="ssicsim") for _ in range(12)))

    assert sorted(claim.id for claim in claims if claim is not None) == sorted(added)


@pytest.mark.anyio
async def test_a_crash_puts_the_signal_back(store: Store, analyst_db: asyncpg.Pool) -> None:
    signal_id = await signals.add(store, SIGNAL, app="ssicsim")

    with pytest.raises(RuntimeError, match="a bug"):
        await worker(store, analyst_db, failing(RuntimeError("a bug"))).run(once=True)

    left = await state(store, signal_id)
    assert (left["status"], left["attempts"], left["reason"]) == ("pending", 1, "RuntimeError: a bug")


@pytest.mark.anyio
async def test_a_signal_that_keeps_crashing_is_given_up_on_and_can_be_retried(
    store: Store, analyst_db: asyncpg.Pool
) -> None:
    signal_id = await signals.add(store, SIGNAL, app="ssicsim")
    for _ in range(signals.MAX_ATTEMPTS):
        with pytest.raises(RuntimeError):
            await worker(store, analyst_db, failing(RuntimeError("a bug"))).run(once=True)

    assert (await state(store, signal_id))["status"] == "failed"
    assert await signals.claim(store, app="ssicsim") is None
    await signals.retry(store, signal_id)
    assert (await state(store, signal_id))["status"] == "pending"
    with pytest.raises(signals.NotWaiting, match="is pending"):
        await signals.retry(store, signal_id)


@pytest.mark.anyio
async def test_an_outage_is_waited_out(
    events: None, store: Store, analyst_db: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(outages, "WAITS", ())  # the request's own retries, tested in test_outages.py
    signal_id = await signals.add(store, SIGNAL, app="ssicsim")
    down = [ModelOverloadedError("claude", "overloaded") for _ in range(signals.MAX_ATTEMPTS + 1)]

    await worker(store, analyst_db, failing(*down, then=investigating(finding()))).run(once=True)

    done = await state(store, signal_id)
    assert (done["status"], done["attempts"], done["reason"]) == ("needs_approval", 1, None)


@pytest.mark.anyio
async def test_a_bad_key_stops_the_worker_and_costs_the_signal_nothing(
    store: Store, analyst_db: asyncpg.Pool
) -> None:
    signal_id = await signals.add(store, SIGNAL, app="ssicsim")

    with pytest.raises(ModelAPIError):
        await worker(store, analyst_db, failing(ModelAuthenticationError("claude", "bad key"))).run()

    left = await state(store, signal_id)
    assert (left["status"], left["attempts"]) == ("pending", 0)


@pytest.mark.anyio
async def test_a_run_that_gives_up_fails_the_signal(
    events: None, store: Store, analyst_db: asyncpg.Pool
) -> None:
    signal_id = await signals.add(store, SIGNAL, app="ssicsim")

    await worker(store, analyst_db, investigating(finding()), max_steps=1).run(once=True)

    left = await state(store, signal_id)
    assert left["status"] == "failed"
    assert left["reason"].startswith(f"Run {left['run_id']} stopped without a finding")


@pytest.mark.anyio
async def test_a_worker_that_went_quiet_loses_its_signal(store: Store, analyst_db: asyncpg.Pool) -> None:
    signal_id = await signals.add(store, SIGNAL, app="ssicsim")
    dead = await signals.claim(store, app="ssicsim")
    assert dead is not None
    assert await signals.put_back_abandoned(store) == []  # it was heard from just now

    await _go_quiet(store)
    assert await signals.put_back_abandoned(store) == [signal_id]

    # If it wasn't dead after all, it can't save over the worker that takes over.
    assert await signals.claim(store, app="ssicsim") is not None
    assert not await signals.beat(store, dead)
    assert await signals.settle(store, dead, Finding.model_validate(finding())) is None
    assert (await state(store, signal_id))["status"] == "running"


@pytest.mark.anyio
async def test_a_worker_drops_its_run_when_its_signal_is_taken_over(
    store: Store, analyst_db: asyncpg.Pool
) -> None:
    signal_id = await signals.add(store, SIGNAL, app="ssicsim")
    started = asyncio.Event()
    slow = worker(store, analyst_db, hanging(started))
    working = asyncio.create_task(slow.run(once=True))
    await started.wait()

    await store.pool.execute("UPDATE signals SET claim = gen_random_uuid() WHERE id = $1", signal_id)

    await asyncio.wait_for(working, 10)
    assert isinstance(slow.out, io.StringIO)
    assert f"Another worker took over signal {signal_id}" in slow.out.getvalue()
    assert (await state(store, signal_id))["status"] == "running"


@pytest.mark.anyio
async def test_heartbeats_keep_a_long_run(store: Store, analyst_db: asyncpg.Pool) -> None:
    signal_id = await signals.add(store, SIGNAL, app="ssicsim")
    started = asyncio.Event()
    working = asyncio.create_task(worker(store, analyst_db, hanging(started)).run())
    await started.wait()

    await _go_quiet(store)
    await asyncio.sleep(0.5)
    assert await signals.put_back_abandoned(store) == []

    working.cancel()
    with pytest.raises(asyncio.CancelledError):
        await working
    left = await state(store, signal_id)
    assert (left["status"], left["attempts"], left["reason"]) == ("pending", 0, "The worker was stopped.")


async def _go_quiet(store: Store) -> None:
    quiet = signals.GONE_AFTER + timedelta(seconds=1)
    await store.pool.execute("UPDATE signals SET heartbeat_at = now() - $1::interval", quiet)


HANGS = """
    import asyncio, signal, sys
    from pydantic_ai.models.function import FunctionModel
    from inkling.__main__ import main

    async def turn(messages, info):
        await asyncio.sleep(60)

    # Ctrl-C is ignored in a process started from a background job, as these tests may be.
    signal.signal(signal.SIGINT, signal.default_int_handler)
    sys.exit(main(["worker"], model=FunctionModel(turn)))
"""


@pytest.mark.parametrize("how", [signal.SIGKILL, signal.SIGTERM, signal.SIGINT])
def test_a_worker_thats_killed_leaves_the_signal_for_the_next(
    events: None,
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    how: signal.Signals,
) -> None:
    monkeypatch.setenv("DATABASE_URL", database.admin_url)
    monkeypatch.setenv("ANALYST_DATABASE_URL", database.analyst_url)
    path = tmp_path / "signal.json"
    path.write_text(SIGNAL.model_dump_json())
    asyncio.run(_execute(database, "TRUNCATE signals, runs CASCADE"))
    assert main(["add-signal", str(path)]) == 0
    signal_id = capsys.readouterr().out.split()[-1].strip(".")
    running = "SELECT count(*) FROM runs WHERE status = 'running'"
    process = subprocess.Popen(
        [sys.executable, "-c", textwrap.dedent(HANGS)],
        cwd=PLATFORM,
        env=os.environ.copy(),
        stdout=subprocess.DEVNULL,
    )
    try:
        for _ in range(100):
            if asyncio.run(_execute(database, running)):
                break
            assert process.poll() is None, "it ended by itself"
            time.sleep(0.1)
        process.send_signal(how)
        code = process.wait(10)
    finally:
        process.kill()

    status = asyncio.run(_execute(database, "SELECT status FROM signals"))
    if how == signal.SIGKILL:
        assert status == "running"
        # A minute later:
        asyncio.run(_execute(database, "UPDATE signals SET heartbeat_at = now() - interval '61 seconds'"))
    else:
        assert (code, status) == (130, "pending")

    assert main(["worker", "--once"], model=investigating(finding())) == 0
    assert asyncio.run(_execute(database, running)) == 0  # the killed run no longer claims to be going
    capsys.readouterr()
    assert main(["findings"]) == 0
    assert "needs_approval  real     Exports fail." in capsys.readouterr().out
    assert main(["approve", signal_id]) == 0


async def _execute(database: Database, sql: str) -> Any:
    async with open_store(database.admin_url) as store:
        return await store.pool.fetchval(sql)


def test_a_worker_with_a_bad_key_says_so(
    database: Database, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.setenv("DATABASE_URL", database.admin_url)
    monkeypatch.setenv("ANALYST_DATABASE_URL", database.analyst_url)
    path = tmp_path / "signal.json"
    path.write_text(SIGNAL.model_dump_json())
    assert main(["add-signal", str(path)]) == 0

    assert main(["worker"], model=failing(ModelAuthenticationError("claude", "bad key"))) == 1
    assert "The API refused the credentials for claude." in capsys.readouterr().err
