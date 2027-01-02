"""The coding agent: an approved finding in, a tested fix saved as a diff out."""

from __future__ import annotations

import asyncio
import io
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from pydantic_ai.exceptions import ModelAPIError
from pydantic_ai.models import Model
from pydantic_ai.models.function import FunctionModel

from evals.cases import APP_FILE, CASES, PLATFORM
from evals.fix import saved_finding
from evals.repo import DOCKERFILE, make_repo
from inkling import sandbox, signals
from inkling.__main__ import main
from inkling.models import Fix
from inkling.repo import AppRepo, RepoUnusable, fresh_clone, git
from inkling.sandbox import SandboxUnavailable
from inkling.store import Store, open_store
from inkling.worker import Pace, Worker, WriteFix
from tests.coder import edits, new_test, playing, right_steps, submit
from tests.conftest import Database, needs_docker

pytestmark = pytest.mark.anyio
local = pytest.mark.usefixtures("without_docker")

CASE = {case.name: case for case in CASES}
APP = APP_FILE.read_text()


@pytest.fixture
async def store(database: Database) -> AsyncIterator[Store]:
    async with open_store(database.admin_url) as store:
        await store.pool.execute("TRUNCATE signals, runs CASCADE")
        yield store
        await store.pool.execute("TRUNCATE signals, runs CASCADE")


@pytest.fixture
async def repo(tmp_path: Path) -> AppRepo:
    return await make_repo(tmp_path / "portal")


@pytest.fixture
def emptied(database: Database) -> Iterator[None]:
    """For a test of the commands, which open the store themselves."""

    async def empty() -> None:
        async with open_store(database.admin_url) as store:
            await store.pool.execute("TRUNCATE signals, runs CASCADE")

    asyncio.run(empty())
    yield
    asyncio.run(empty())


async def found(store: Store, name: str = "email", *, approve: bool = True) -> int:
    """A signal the analyst has looked into, approved or still waiting."""
    signal_id = await signals.add(store, CASE[name].signal, app="ssicsim")
    claimed = await signals.claim(store, app="ssicsim")
    assert claimed is not None
    await signals.settle(store, claimed, saved_finding(CASE[name]))
    if approve:
        await signals.approve(store, signal_id)
    return signal_id


def fixer(store: Store, repo: AppRepo, model: Model, *, max_steps: int = 10) -> Worker:
    job = WriteFix(store, repo, app="ssicsim", context=APP, model=model, max_steps=max_steps)
    pace = Pace(look=0.02, beat=0.5, outage=0.02)
    return Worker(store, [job], app="ssicsim", pace=pace, out=io.StringIO())


async def state(store: Store, signal_id: int) -> dict[str, Any]:
    row = await signals.get(store, signal_id)
    assert row is not None
    return dict(row)


@needs_docker
async def test_an_approved_finding_becomes_a_tested_diff(store: Store, repo: AppRepo, tmp_path: Path) -> None:
    signal_id = await found(store)
    model = playing(*right_steps("email"))

    await fixer(store, repo, model).run(once=True)

    done = await state(store, signal_id)
    assert (done["status"], done["claim"], done["reason"]) == ("fixed", None, None)
    fix = await signals.newest_fix(store, signal_id)
    assert fix is not None and fix["fix"]["title"] == "Fix the bug"
    assert fix["test_output"].startswith("The tests passed") and "passed" in fix["test_output"]
    run = await store.run(fix["run_id"])
    assert run is not None
    assert (run[0]["kind"], run[0]["status"], run[0]["finding"], len(run[1])) == ("fix", "finished", None, 4)
    # The prompt is the finding, and the first run of its test failed for want of the fix.
    assert "The batching loop" in run[0]["question"]
    [ran] = run[1][1]["calls"]
    assert ran["tool"] == "run_tests" and ran["result"].startswith("The tests failed (exit code 1)")
    # The diff is the whole fix, and the app itself wasn't touched.
    (tmp_path / "fix.diff").write_text(fix["diff"])
    async with fresh_clone(repo, at=fix["base_commit"]) as clone:
        await git("apply", str(tmp_path / "fix.diff"), cwd=clone.root)
        assert await clone.changed() == ["server/emailer.py", "tests/test_new.py"]
    assert (await git("status", "--porcelain", cwd=Path(repo.url))).strip() == ""


@local
async def test_a_fix_that_doesnt_hold_goes_back_with_why(store: Store, repo: AppRepo) -> None:
    signal_id = await found(store)
    proves = right_steps("email")[0]
    [(_, right)] = edits("email")
    path, wrong = right["path"], right["old_text"]
    breaks = ("edit_file", {"path": path, "old_text": wrong, "new_text": "range(0)"})
    mends = ("edit_file", {"path": path, "old_text": "range(0)", "new_text": right["new_text"]})
    weak = new_test("def test_nothing():\n    pass\n")
    strong = (
        "edit_file",
        {"path": "tests/test_new.py", "old_text": weak[1]["text"], "new_text": proves[0][1]["text"]},
    )
    model = playing(
        [submit()],
        [weak, breaks],
        [submit(tests=[], no_test="There's no way to.")],
        [submit()],
        [mends],
        [submit()],
        [strong],
        [submit()],
    )

    await fixer(store, repo, model).run(once=True)

    assert (await state(store, signal_id))["status"] == "fixed"
    fix = await signals.newest_fix(store, signal_id)
    assert fix is not None
    run = await store.run(fix["run_id"])
    assert run is not None
    said = [call["result"] for step in run[1] for call in step["calls"] if call["tool"] == "submit_fix"]
    assert "Nothing outside the tests was changed" in said[0]
    assert "`tests` has to list exactly the files you added in tests/: tests/test_new.py." in said[1]
    assert "With your change, the tests don't all pass." in said[2]
    assert "Your test also passes without your fix" in said[3]


@local
async def test_a_finding_the_agent_cant_fix_says_why_and_can_be_retried(store: Store, repo: AppRepo) -> None:
    signal_id = await found(store)
    gives_up = submit(outcome="not_fixed", tests=[], explanation="The mail provider drops them.")

    await fixer(store, repo, playing([gives_up])).run(once=True)

    done = await state(store, signal_id)
    assert done["status"] == "fix_failed"
    assert "couldn't fix it: The mail provider drops them." in done["reason"]
    assert await signals.newest_fix(store, signal_id) is None
    assert await signals.retry(store, signal_id) == "approved"


@local
async def test_nothing_is_paid_for_when_the_apps_tests_already_fail(store: Store, repo: AppRepo) -> None:
    signal_id = await found(store)
    test = Path(repo.url) / "tests/test_auth.py"
    test.write_text(test.read_text() + "\n\ndef test_broken() -> None:\n    raise AssertionError\n")
    who = ("-c", "user.name=a", "-c", "user.email=a@example.com")
    await git(*who, "commit", "-qam", "Break a test", cwd=Path(repo.url))

    with pytest.raises(RepoUnusable, match="have to pass before anything is fixed"):
        await fixer(store, repo, playing()).run(once=True)

    done = await state(store, signal_id)
    assert (done["status"], done["attempts"], done["run_id"]) == ("approved", 0, None)


async def test_without_docker_the_finding_keeps_waiting(
    store: Store, repo: AppRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(*args: object, **kwargs: object) -> None:
        raise SandboxUnavailable("Docker isn't running. Start it and try again.")

    monkeypatch.setattr(sandbox, "_docker", down)
    signal_id = await found(store)

    with pytest.raises(SandboxUnavailable):
        await fixer(store, repo, playing()).run(once=True)

    done = await state(store, signal_id)
    assert (done["status"], done["attempts"]) == ("approved", 0)


@local
async def test_an_api_outage_puts_it_back_as_approved(
    store: Store, repo: AppRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    def down(*args: object) -> Any:
        raise ModelAPIError("claude", "bad key")

    signal_id = await found(store)
    with pytest.raises(ModelAPIError):
        await fixer(store, repo, FunctionModel(down)).run(once=True)

    assert (await state(store, signal_id))["status"] == "approved"


async def test_only_an_approved_finding_is_taken(store: Store, repo: AppRepo) -> None:
    waiting = await found(store, approve=False)
    rejected = await found(store, "slow", approve=False)
    await signals.reject(store, rejected, "We know.")

    await fixer(store, repo, playing()).run(once=True)

    assert (await state(store, waiting))["status"] == "needs_approval"
    assert (await state(store, rejected))["status"] == "rejected"


async def test_a_dead_workers_fix_goes_back_to_approved(store: Store) -> None:
    signal_id = await found(store)
    await signals.claim(store, app="ssicsim", stage=signals.FIX)
    await store.pool.execute("UPDATE signals SET heartbeat_at = now() - interval '2 minutes'")

    assert await signals.put_back_abandoned(store) == [signal_id]

    assert (await state(store, signal_id))["status"] == "approved"


def test_a_fix_says_how_its_tested() -> None:
    _, fix = submit(tests=[])
    with pytest.raises(ValidationError, match="A fix needs a test that fails without it"):
        Fix.model_validate(fix)
    Fix.model_validate(fix | {"no_test": "It's only slow with a million rows."})
    with pytest.raises(ValidationError, match="only a placeholder"):
        Fix.model_validate(fix | {"no_test": "placeholder"})


@local
def test_the_commands(
    database: Database,
    emptied: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("DATABASE_URL", database.admin_url)

    async def set_up() -> tuple[int, int]:
        await make_repo(tmp_path / "portal")
        async with open_store(database.admin_url) as store:
            return await found(store), await found(store, "slow", approve=False)

    approved, waiting = asyncio.run(set_up())
    repo = tmp_path / "app.toml"
    repo.write_text(
        f'url = "portal"\n[tests]\ndockerfile = "{DOCKERFILE}"\ncommand = ["python", "-m", "pytest", "-q"]\n'
    )
    args = ["--repo", str(repo), "--context", str(PLATFORM / "apps/ssicsim.md")]

    assert main(["fix", str(waiting), *args], model=playing()) == 1
    assert f"Signal {waiting}: it's ssicsim's, and needs_approval." in capsys.readouterr().err
    assert main(["fix", "999999", *args], model=playing()) == 1
    assert "there's no such signal" in capsys.readouterr().err
    assert main(["diff", str(approved)]) == 1
    assert "has no fix" in capsys.readouterr().err

    assert main(["fix", str(approved), *args], model=playing(*right_steps("email"))) == 0
    assert f"Signal {approved}: fixed." in capsys.readouterr().out
    assert main(["diff", str(approved)]) == 0
    assert capsys.readouterr().out.startswith("diff --git a/server/emailer.py b/server/emailer.py")
    assert main(["findings", str(approved)]) == 0
    printed = capsys.readouterr().out
    assert "FIXED: Fix the bug" in printed and f"inkling diff {approved}" in printed
    assert main(["runs"]) == 0
    assert "fixed: Fix the bug" in capsys.readouterr().out
