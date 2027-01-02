"""Runs saved to Postgres: every step as it happens, rejected findings included."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import textwrap
from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import asyncpg
import pytest
from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelAPIError
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ThinkingPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import RequestUsage

from inkling import harness, show
from inkling.__main__ import main
from inkling.analyst import build_investigator
from inkling.outages import DatabaseUnavailable
from inkling.store import RunRecord, Store, open_store
from inkling.tools import AnalystDeps
from tests.conftest import Database
from tests.test_finding import APP, COUNT, SIGNAL, finding, investigating

PLATFORM = Path(__file__).resolve().parents[1]


@pytest.fixture
async def store(database: Database) -> AsyncIterator[Store]:
    async with open_store(database.admin_url) as store:
        yield store
        await store.pool.execute("TRUNCATE runs CASCADE")


async def start(store: Store) -> RunRecord:
    return await store.start_run(app="ssicsim", model="claude", question="<now>x</now> Why?", signal=SIGNAL)


async def saved(store: Store, record: RunRecord) -> tuple[Any, Any]:
    found = await store.run(record.id)
    assert found is not None
    return found


@pytest.mark.anyio
async def test_a_run_is_saved_with_every_step_and_the_rejected_finding(
    events: None, analyst_db: asyncpg.Pool, store: Store
) -> None:
    wrong = finding(evidence=[{"claim": "There are 5 events.", "sql": COUNT, "numbers": [5]}])
    record = await start(store)

    result = await harness.run(
        build_investigator(APP, investigating(wrong, finding())),
        SIGNAL.prompt(),
        AnalystDeps(db=analyst_db),
        record=record,
    )

    assert result is not None
    run, steps = await saved(store, record)
    assert (run["kind"], run["app"], run["status"], run["reason"]) == (
        "investigate",
        "ssicsim",
        "finished",
        None,
    )
    assert run["signal"] == SIGNAL.model_dump()
    assert run["finding"] == result.output.model_dump()
    assert run["ended_at"] is not None
    assert [step["number"] for step in steps] == [1, 2, 3]
    assert all(step["done_at"] for step in steps)
    [query], [rejected], [accepted] = (step["calls"] for step in steps)
    assert (query["tool"], query["args"], query["outcome"]) == ("query_events", {"sql": COUNT}, "returned")
    assert query["result"] == "1 row.\nevents\n3"
    assert (rejected["outcome"], rejected["args"]) == ("rejected", wrong)
    assert "5 is not in its query's result" in rejected["result"]
    assert (accepted["outcome"], accepted["args"]) == ("accepted", finding())
    assert run["input_tokens"] == sum(step["input_tokens"] for step in steps) == result.usage.input_tokens


@pytest.mark.anyio
async def test_the_finding_that_used_up_its_tries_is_saved_and_printed(
    events: None, analyst_db: asyncpg.Pool, store: Store, capsys: pytest.CaptureFixture[str]
) -> None:
    empty = finding(evidence=[])
    record = await start(store)
    agent = build_investigator(APP, investigating(*[empty] * 5))

    assert await harness.run(agent, "?", AnalystDeps(db=analyst_db), record=record) is None

    run, steps = await saved(store, record)
    assert (run["status"], run["finding"]) == ("stopped", None)
    assert run["reason"] == "Exceeded maximum output retries (3)."
    outcomes = [call["outcome"] for step in steps for call in step["calls"]]
    assert outcomes == ["returned", *["rejected"] * 4]
    # In words, whether it went back to the model or ended the run.
    for step in steps[1:]:
        assert step["calls"][0]["result"].startswith('the finding: Value error, A "real" finding needs')
    printed = capsys.readouterr().out
    assert printed.count("submit_finding was sent:\n    {\n") == 4
    assert "  submit_finding was rejected:\n" in printed


def costly(*replies: ModelResponse | Exception) -> Agent[None, str]:
    """An agent that gives each reply in turn, at 25 cents a reply."""
    left = list(replies)

    def turn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        reply = left.pop(0)
        if isinstance(reply, Exception):
            raise reply
        reply.usage = RequestUsage(
            input_tokens=100, cache_read_tokens=80, output_tokens=10, cost=Decimal("0.25")
        )
        return reply

    agent = Agent(FunctionModel(turn))

    @agent.tool_plain
    def look(where: str) -> str:
        return f"nothing in \x00{where}"  # Postgres can't store the NUL

    return agent


@pytest.mark.anyio
async def test_costs_and_words_are_saved_when_the_api_fails(store: Store) -> None:
    record = await start(store)
    look = ToolCallPart("look", {"where": "here"})
    agent = costly(
        ModelResponse(parts=[ThinkingPart("Look first."), TextPart("Looking."), look]),
        ModelResponse(parts=[look]),
        ModelAPIError("claude", "gone"),
    )

    assert await harness.run(agent, "?", None, record=record) is None

    run, steps = await saved(store, record)
    assert (run["status"], run["reason"]) == ("failed", "Couldn't get a reply from the model: gone")
    assert (run["cost"], run["input_tokens"], run["cached_tokens"], run["output_tokens"]) == (
        Decimal("0.5"),
        200,
        160,
        20,
    )
    assert [(s["thinking"], s["said"], s["cost"]) for s in steps] == [
        ("Look first.", "Looking.", Decimal("0.25")),
        (None, None, Decimal("0.25")),
    ]
    assert steps[0]["calls"][0]["result"] == "nothing in here"


@pytest.mark.anyio
async def test_an_interrupted_run_says_so(store: Store) -> None:
    record = await start(store)
    started = asyncio.Event()

    async def hang(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        started.set()
        await asyncio.sleep(60)
        raise AssertionError

    task = asyncio.create_task(harness.run(Agent(FunctionModel(hang)), "?", None, record=record))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    run, _ = await saved(store, record)
    assert run["status"] == "interrupted"


@pytest.mark.anyio
async def test_a_run_that_cant_be_saved_stops_before_its_next_reply(database: Database) -> None:
    async with open_store(database.admin_url) as store:
        record = await start(store)
    replies = 0

    def turn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        nonlocal replies
        replies += 1
        return ModelResponse(parts=[TextPart("hi")])

    with pytest.raises(DatabaseUnavailable, match=f"couldn't save run {record.id}"):
        await harness.run(Agent(FunctionModel(turn)), "?", None, record=record, raise_outages=True)
    assert replies == 1


@pytest.mark.anyio
async def test_the_analyst_cant_read_runs(store: Store, analyst_db: asyncpg.Pool) -> None:
    for table in ("runs", "steps", "signals"):
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await analyst_db.fetch(f"SELECT * FROM {table}")


@pytest.mark.anyio
async def test_opening_the_store_twice_at_once_makes_the_tables_once(database: Database) -> None:
    async def opened() -> None:
        async with open_store(database.admin_url) as store:
            await store.runs()

    await asyncio.gather(*(opened() for _ in range(4)))


KILLED = """
    import sys, time
    from pydantic_ai.messages import ModelResponse, ToolCallPart
    from pydantic_ai.models.function import FunctionModel
    from inkling.__main__ import main

    def turn(messages, info):
        if len(messages) > 4:  # the third reply never comes
            time.sleep(60)
        call = ToolCallPart("query_events", {"sql": "SELECT count(*) FROM analyst_events"})
        return ModelResponse(parts=[call])

    main(["investigate", sys.argv[1]], model=FunctionModel(turn))
"""


def test_a_killed_run_keeps_every_step_it_finished(
    events: None,
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("DATABASE_URL", database.admin_url)
    path = tmp_path / "signal.json"
    path.write_text(SIGNAL.model_dump_json())

    async def finished_steps() -> tuple[int, int]:
        async with open_store(database.admin_url) as store:
            runs = await store.runs(1)
            if not runs:
                return 0, 0
            run = runs[0]
            done = await store.pool.fetchval(
                "SELECT count(*) FROM steps WHERE run_id = $1 AND done_at IS NOT NULL", run["id"]
            )
            return run["id"], done

    before, _ = asyncio.run(finished_steps())
    process = subprocess.Popen(
        [sys.executable, "-c", textwrap.dedent(KILLED), str(path)],
        cwd=PLATFORM,
        env={**os.environ, "ANALYST_DATABASE_URL": database.analyst_url},
        stdout=subprocess.DEVNULL,
    )
    try:
        for _ in range(100):
            run_id, done = asyncio.run(finished_steps())
            if run_id > before and done == 2:
                break
            assert process.poll() is None, "it ended by itself"
            asyncio.run(asyncio.sleep(0.2))
        else:
            raise AssertionError("it never finished two steps")
    finally:
        process.send_signal(signal.SIGKILL)
        process.wait()

    assert main(["runs", str(run_id)]) == 0
    printed = capsys.readouterr().out
    assert printed.count("── Step ") == 2
    assert printed.count("  query_events returned:\n    1 row.\n    count\n    3\n") == 2
    assert "── No answer after 2 steps: running" in printed
    assert main(["runs"]) == 0
    assert f"\n{run_id}" in capsys.readouterr().out


def test_investigate_saves_its_run_and_runs_shows_it(
    events: None,
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("DATABASE_URL", database.admin_url)
    monkeypatch.setenv("ANALYST_DATABASE_URL", database.analyst_url)
    path = tmp_path / "signal.json"
    path.write_text(json.dumps(SIGNAL.model_dump()))

    assert main(["investigate", str(path)], model=investigating(finding(evidence=[]), finding())) == 0
    last = capsys.readouterr().out.splitlines()[-1]
    run_id = last.rpartition(" ")[2]
    assert last == f"── Saved as run {run_id}. To see it again: inkling runs {run_id}"

    assert main(["runs", run_id]) == 0
    shown = capsys.readouterr().out
    assert "  submit_finding was rejected:\n" in shown
    assert "── Finding\n  REAL: Exports fail.\n" in shown
    assert main(["runs", "999999"]) == 1
    assert "There's no run 999999." in capsys.readouterr().err


def test_runs_without_a_database_says_what_to_set(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)

    assert main(["runs"]) == 2
    assert "DATABASE_URL isn't set" in capsys.readouterr().err
    assert show.runs([]) == "No runs yet."
