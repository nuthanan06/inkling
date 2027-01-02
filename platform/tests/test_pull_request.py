"""From an approved finding to a draft pull request, with a stand-in for GitHub: a git repository to push to,
and an API that keeps the pull requests it's sent."""

from __future__ import annotations

import io
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx2
import pytest

from evals.repo import make_repo
from inkling import pull_request, signals
from inkling.pull_request import GitHub
from inkling.repo import AppRepo, git
from inkling.store import Store, open_store
from inkling.worker import OpenPr, Pace, Worker, WriteFix
from tests.coder import playing, right_steps, submit
from tests.conftest import Database
from tests.test_coding import APP, found, state

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("without_docker")]
TOKEN = "ghp_a-secret"


@pytest.fixture
async def store(database: Database) -> AsyncIterator[Store]:
    async with open_store(database.admin_url) as store:
        await store.pool.execute("TRUNCATE signals, runs CASCADE")
        yield store
        await store.pool.execute("TRUNCATE signals, runs CASCADE")


@dataclass
class FakeGitHub:
    folder: Path
    repo: AppRepo
    pulls: list[dict[str, Any]] = field(default_factory=list)
    requests: list[httpx2.Request] = field(default_factory=list)
    failing: list[httpx2.Response | Exception] = field(default_factory=list)
    """What to answer first, before going back to working."""

    def reply(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        if self.failing:
            failure = self.failing.pop(0)
            if isinstance(failure, Exception):
                raise failure
            return failure
        assert request.url.path == "/repos/me/portal/pulls"
        if request.method == "GET":
            head = request.url.params["head"].removeprefix("me:")
            return httpx2.Response(200, json=[pull for pull in self.pulls if pull["head"] == head])
        pull = json.loads(request.content)
        pull["html_url"] = f"https://github.com/me/portal/pull/{len(self.pulls) + 1}"
        self.pulls.append(pull)
        return httpx2.Response(201, json=pull)

    @property
    def client(self) -> GitHub:
        return GitHub("me/portal", TOKEN, httpx2.MockTransport(self.reply))

    async def branches(self) -> dict[str, str]:
        listed = await git("for-each-ref", "--format=%(refname:short) %(objectname)", cwd=self.folder)
        return dict(line.split() for line in listed.splitlines())


@pytest.fixture
async def github(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    local = await make_repo(tmp_path / "portal")
    settings = tmp_path / "gitconfig"
    settings.write_text(f'[url "{tmp_path}/portal"]\n\tinsteadOf = https://github.com/me/portal\n')
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(settings))  # for cloning
    monkeypatch.setattr(GitHub, "remote", str(tmp_path / "portal"))  # for pushing
    monkeypatch.setattr(pull_request, "WAITS", (0, 0, 0))
    repo = local.model_copy(update={"url": "https://github.com/me/portal"})
    return FakeGitHub(tmp_path / "portal", repo)


def worker(store: Store, github: FakeGitHub, *steps: Any) -> Worker:
    fixing = WriteFix(store, github.repo, app="ssicsim", context=APP, model=playing(*steps), max_steps=10)
    jobs = [OpenPr(store, github.repo, github.client), fixing]
    return Worker(store, jobs, app="ssicsim", pace=Pace(0.02, 0.5, 0.02), out=io.StringIO())


async def test_approving_is_the_only_step_from_a_finding_to_a_draft_pr(
    store: Store, github: FakeGitHub
) -> None:
    signal_id = await found(store, approve=False)
    before = await github.branches()
    await worker(store, github).run(once=True)
    assert github.requests == []

    await signals.approve(store, signal_id)
    await worker(store, github, *right_steps("email")).run(once=True)

    done = await state(store, signal_id)
    assert (done["status"], done["pr_url"]) == ("pr_open", "https://github.com/me/portal/pull/1")
    [pull] = github.pulls
    assert (pull["draft"], pull["base"], pull["title"]) == (True, "main", "Fix the bug")
    after = await github.branches()
    assert after["main"] == before["main"] and set(after) == {"main", pull["head"]}
    assert pull["head"].startswith(f"inkling/signal-{signal_id}-")
    changed = await git("diff", "--name-only", "main", pull["head"], cwd=github.folder)
    assert changed.split() == ["server/emailer.py", "tests/test_new.py"]
    finding = done["finding"]
    for part in (finding["summary"], finding["evidence"][0]["sql"], "It's right now.", "passed"):
        assert part in pull["body"]
    for heading in ("Problem", "Cause", "Evidence", "Fix", "Tests"):
        assert f"## {heading}\n" in pull["body"]


@pytest.mark.parametrize("ending", ["rejected", "not_fixed", "tests_fail"])
async def test_no_pr_without_approval_and_passing_tests(
    store: Store, github: FakeGitHub, ending: str
) -> None:
    signal_id = await found(store, approve=False)
    steps: list[Any] = []
    if ending == "rejected":
        await signals.reject(store, signal_id, "We know.")
    else:
        await signals.approve(store, signal_id)
        broken = (
            "edit_file",
            {"path": "server/emailer.py", "old_text": "BATCH_SIZE = 50", "new_text": "x = 1"},
        )
        steps = [[broken], *[[submit(tests=[], no_test="No way to.")]] * 9]
        if ending == "not_fixed":
            steps = [[submit(outcome="not_fixed", tests=[])]]

    await worker(store, github, *steps).run(once=True)

    assert (await state(store, signal_id))["status"] == ("rejected" if ending == "rejected" else "fix_failed")
    assert github.requests == [] and set(await github.branches()) == {"main"}


async def test_a_second_try_finds_the_first_pr(store: Store, github: FakeGitHub) -> None:
    signal_id = await found(store)
    await worker(store, github, *right_steps("email")).run(once=True)
    branches = await github.branches()

    # As if the worker had died just before saving the link.
    await store.pool.execute("UPDATE signals SET status = 'fixed', pr_url = NULL")
    await worker(store, github).run(once=True)

    assert (await state(store, signal_id))["pr_url"] == "https://github.com/me/portal/pull/1"
    assert len(github.pulls) == 1 and await github.branches() == branches

    # Or after pushing, and before the pull request.
    github.pulls.clear()
    await store.pool.execute("UPDATE signals SET status = 'fixed', pr_url = NULL")
    await worker(store, github).run(once=True)
    assert len(github.pulls) == 1 and await github.branches() == branches


async def test_github_failing_is_tried_again_and_a_bad_token_isnt(store: Store, github: FakeGitHub) -> None:
    signal_id = await found(store)
    github.failing = [httpx2.ConnectError("no route"), httpx2.Response(502, text="Bad gateway")]
    await worker(store, github, *right_steps("email")).run(once=True)
    assert (await state(store, signal_id))["status"] == "pr_open"

    await store.pool.execute("UPDATE signals SET status = 'fixed', pr_url = NULL")
    github.requests.clear()
    github.failing = [httpx2.Response(401, json={"message": "Bad credentials"})]
    await worker(store, github).run(once=True)

    done = await state(store, signal_id)
    assert done["status"] == "pr_failed" and len(github.requests) == 1
    assert done["reason"] == (
        "GitHub said 401: Bad credentials. Check GITHUB_TOKEN: it's wrong or has expired."
    )
    assert await signals.retry(store, signal_id) == "fixed"


async def test_the_token_only_goes_to_github(
    store: Store, github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[tuple[str, ...], dict[str, Any]]] = []
    real = git

    async def watched(*args: str, **kwargs: Any) -> str:
        calls.append((args, kwargs))
        return await real(*args, **kwargs)

    monkeypatch.setattr(pull_request, "git", watched)
    signal_id = await found(store)
    await worker(store, github, *right_steps("email")).run(once=True)

    assert all(request.headers["Authorization"] == f"Bearer {TOKEN}" for request in github.requests)
    assert not any(TOKEN in arg for args, _ in calls for arg in args)
    assert [args[0] for args, kwargs in calls if "GIT_CONFIG_VALUE_0" in (kwargs.get("env") or {})] == [
        "push"
    ]
    fix = await signals.newest_fix(store, signal_id)
    assert fix is not None
    assert TOKEN not in str(await store.run(fix["run_id"])) and TOKEN not in repr(github.client)
    assert TOKEN not in github.pulls[0]["body"]


def test_a_models_text_cant_notify_people_or_close_issues() -> None:
    said = pull_request._plain("Fixes #12, as @octocat said. a@b #tag")
    assert "#12" not in said and "@octocat" not in said and "#tag" in said
    block = pull_request._details("Query", "SELECT 1 -- ```\n</details>", "sql")
    assert "````sql\nSELECT 1 -- ```" in block
