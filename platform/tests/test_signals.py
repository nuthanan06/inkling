"""Signals waiting their turn, and approving or rejecting what was found."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path

import pytest

from inkling import signals
from inkling.__main__ import main
from inkling.store import open_store
from tests.conftest import Database
from tests.test_finding import SIGNAL, finding


@pytest.fixture(autouse=True)
def queue(database: Database, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """DATABASE_URL set, and the tables empty after."""
    monkeypatch.setenv("DATABASE_URL", database.admin_url)
    yield
    execute(database, "TRUNCATE signals, runs CASCADE")


def execute(database: Database, sql: str, *args: object) -> None:
    async def run() -> None:
        async with open_store(database.admin_url) as store:
            await store.pool.execute(sql, *args)

    asyncio.run(run())


def add(status: str, database: Database, **changes: object) -> int:
    """A signal at `status`, with a finding if it would have one by then."""

    async def run() -> int:
        async with open_store(database.admin_url) as store:
            signal_id = await signals.add(store, SIGNAL, app="ssicsim")
            found = finding(**changes) if status in signals.WITH_FINDINGS else None
            await store.pool.execute(
                "UPDATE signals SET status = $2, finding = $3 WHERE id = $1", signal_id, status, found
            )
            return signal_id

    return asyncio.run(run())


def test_a_signal_is_added_as_pending(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "signal.json"
    path.write_text(SIGNAL.model_dump_json())

    assert main(["signals"]) == 0
    assert "No signals yet." in capsys.readouterr().out
    assert main(["add-signal", str(path)]) == 0
    added = capsys.readouterr().out
    assert added.startswith("Added signal ")
    assert main(["signals"]) == 0
    [_, line] = capsys.readouterr().out.splitlines()
    assert line.split()[0] == added.removeprefix("Added signal ").strip(".\n")
    assert "ssicsim  pending  Delegate exports failed all week." in line


def test_a_file_that_isnt_a_signal_isnt_added(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "signal.json"
    path.write_text('{"summary": "no query"}')

    assert main(["add-signal", str(path)]) == 2
    assert "isn't a signal" in capsys.readouterr().err


def test_findings_lists_whats_waiting_and_shows_one_in_full(
    database: Database, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["findings"]) == 0
    assert capsys.readouterr().out == "Nothing is waiting for approval.\n"
    waiting = add("needs_approval", database)
    closed = add("closed", database, verdict="not_real", summary="One user retried.")
    add("pending", database)

    assert main(["findings"]) == 0
    [_, line] = capsys.readouterr().out.splitlines()
    assert line.startswith(str(waiting))
    assert line.endswith("needs_approval  real     Exports fail.")
    assert main(["findings", "--all"]) == 0
    listed = [line.split()[0] for line in capsys.readouterr().out.splitlines()]
    assert listed == ["Signal", str(closed), str(waiting)]
    assert main(["findings", str(waiting)]) == 0
    shown = capsys.readouterr().out
    assert "  REAL: Exports fail.\n" in shown
    assert f"inkling approve {waiting}, or inkling reject {waiting} --reason" in shown


def test_a_finding_is_approved_once(database: Database, capsys: pytest.CaptureFixture[str]) -> None:
    signal_id = add("needs_approval", database)

    assert main(["approve", str(signal_id)]) == 0
    assert capsys.readouterr().out == f"Approved signal {signal_id}: Exports fail.\n"
    assert main(["reject", str(signal_id), "--reason", "changed my mind"]) == 1
    assert f"Signal {signal_id} isn't waiting for approval: it's approved." in capsys.readouterr().err
    assert main(["findings"]) == 0
    assert capsys.readouterr().out == "Nothing is waiting for approval.\n"


def test_a_rejection_keeps_its_reason(database: Database, capsys: pytest.CaptureFixture[str]) -> None:
    signal_id = add("needs_approval", database)

    assert main(["reject", str(signal_id), "--reason", "That was our load test."]) == 0
    assert main(["findings", str(signal_id)]) == 0
    assert "── Rejected: That was our load test." in capsys.readouterr().out


def test_a_rejection_needs_a_reason(capsys: pytest.CaptureFixture[str]) -> None:
    for argv in (["reject", "1"], ["reject", "1", "--reason", " "]):
        with pytest.raises(SystemExit):
            main(argv)
        assert "--reason" in capsys.readouterr().err


@pytest.mark.parametrize("status", ["pending", "running", "closed", "failed"])
def test_only_a_waiting_finding_can_be_approved(
    database: Database, capsys: pytest.CaptureFixture[str], status: str
) -> None:
    signal_id = add(status, database)

    assert main(["approve", str(signal_id)]) == 1
    assert f"it's {status}." in capsys.readouterr().err
    assert main(["approve", "999999"]) == 1
    assert "There's no signal 999999." in capsys.readouterr().err
