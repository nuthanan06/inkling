"""recent_changes over a small git repository made for each test."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import cast

import asyncpg
import pytest
from pydantic_ai import ModelRetry
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from evals.cases import CODE
from inkling.analyst import build_analyst
from inkling.history import recent_changes
from inkling.tools import AnalystDeps
from tests.test_code import context
from tests.test_finding import APP

pytestmark = pytest.mark.anyio


def git(root: Path, *args: str, at: str = "2026-12-20T12:00:00-05:00") -> str:
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    env |= {"GIT_AUTHOR_DATE": at, "GIT_COMMITTER_DATE": at, "GIT_CONFIG_GLOBAL": os.devnull}
    identity = ("-c", "user.name=Dev", "-c", "user.email=dev@example.com")
    return subprocess.run(
        ["git", *identity, *args], cwd=root, env=env, check=True, capture_output=True, text=True
    ).stdout.strip()


def commit(root: Path, message: str, at: str, **files: str) -> str:
    """Write `files` (`__` for `/`, a leading `_` for `.`), commit them, and return the short hash."""
    for name, text in files.items():
        path = root / (f".{name[1:]}" if name.startswith("_") else name.replace("__", "/"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    git(root, "add", "--all", at=at)
    git(root, "commit", "-m", message, at=at)
    return git(root, "rev-parse", "--short", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "app"
    root.mkdir()
    git(root, "init", "--initial-branch=main")
    return root


async def test_changes_are_listed_newest_first_with_their_files(repo: Path) -> None:
    first = commit(repo, "First version", "2026-12-20T12:00:00-05:00", server__export="1", web__api="1")
    second = commit(repo, "Look committees up by id", "2026-12-26T14:00:00-05:00", server__export="2")

    assert await recent_changes(context(repo)) == (
        "2 changes, newest first.\n"
        f"2026-12-26T14:00:00-05:00 {second} Look committees up by id\n"
        "  server/export\n"
        f"2026-12-20T12:00:00-05:00 {first} First version\n"
        "  server/export\n"
        "  web/api"
    )


async def test_path_and_since_narrow_it_down(repo: Path) -> None:
    commit(repo, "First version", "2026-12-20T12:00:00+00:00", server__export="1", web__api="1")
    commit(repo, "Start of the day", "2026-12-26T00:00:00+00:00", web__api="2")
    commit(repo, "Export fix", "2026-12-27T12:00:00+00:00", server__export="2")

    since = await recent_changes(context(repo), since="2026-12-26")
    assert "Export fix" in since and "Start of the day" in since and "First version" not in since
    server = await recent_changes(context(repo), "server/")
    assert "Export fix" in server and "First version" in server and "Start of the day" not in server
    assert await recent_changes(context(repo), "web", since="2026-12-27") == (
        "No changes to web since 2026-12-27."
    )


async def test_a_merge_is_one_change_dated_when_it_landed(repo: Path) -> None:
    commit(repo, "First version", "2026-12-01T12:00:00+00:00", server__export="1")
    git(repo, "switch", "-c", "fix")
    commit(repo, "Work in progress", "2026-12-02T12:00:00+00:00", server__export="2")
    git(repo, "switch", "main")
    title = "Merge pull request #7 from dev/fix\n\nLook committees up by id"
    git(repo, "merge", "--no-ff", "-m", title, "fix", at="2026-12-26T12:00:00+00:00")

    changes = await recent_changes(context(repo), "server/export", since="2026-12-20")

    assert changes.startswith("1 change, newest first.\n2026-12-26T12:00:00")
    assert changes.endswith(" Merge pull request #7 from dev/fix: Look committees up by id\n  server/export")


async def test_control_characters_in_a_message_are_just_text(repo: Path) -> None:
    commit(repo, "Odd \x1e subject \x1f here\n\nand \x1f body", "2026-12-20T12:00:00+00:00", app="1")
    commit(repo, "Next", "2026-12-21T12:00:00+00:00", app="2")

    changes = await recent_changes(context(repo))

    assert changes.startswith("2 changes, newest first.\n")
    assert "Odd \x1e subject \x1f here\n  app" in changes


async def test_long_histories_and_changes_are_cut_and_say_so(repo: Path) -> None:
    commit(repo, "Many files", "2026-12-01T12:00:00+00:00", **{f"f{n}": "1" for n in range(25)})
    assert (await recent_changes(context(repo))).endswith("\n  and 5 more files")

    for number in range(30):
        commit(repo, f"Change {number}", "2026-12-02T12:00:00+00:00", f0=f"v{number}")
    changes = await recent_changes(context(repo))
    assert changes.startswith("The newest 30 changes; there are more.")
    assert "Many files" not in changes


async def test_secret_files_arent_named(repo: Path) -> None:
    commit(repo, "Set up", "2026-12-01T12:00:00+00:00", _env="KEY=1", app="1")

    assert ".env" not in await recent_changes(context(repo))
    with pytest.raises(ModelRetry, match="may hold secrets"):
        await recent_changes(context(repo), ".env")


@pytest.mark.parametrize("path", ["..", "../other", "src/../../other", "/etc"])
async def test_paths_outside_the_code_are_refused(repo: Path, path: str) -> None:
    with pytest.raises(ModelRetry, match="is outside the app's code"):
        await recent_changes(context(repo), path)


async def test_arguments_cant_become_git_options(repo: Path, tmp_path: Path) -> None:
    commit(repo, "First version", "2026-12-01T12:00:00+00:00", app="1")
    written = tmp_path / "written"

    assert (await recent_changes(context(repo), f"--output={written}")).startswith("No changes to --output=")
    with pytest.raises(ModelRetry, match="since must be a day"):
        await recent_changes(context(repo), since="last week")
    assert not written.exists()


async def test_a_repository_without_commits_says_so(repo: Path) -> None:
    assert (await recent_changes(context(repo))).startswith("The history can't be read. Git said: ")


def test_its_offered_only_at_the_top_of_a_repository(repo: Path) -> None:
    offered: list[bool] = []

    def answer(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        offered.append("recent_changes" in [tool.name for tool in info.function_tools])
        return ModelResponse(parts=[TextPart("ok")])

    (repo / "server").mkdir()
    agent = build_analyst(APP, FunctionModel(answer))
    # The evals' portal is a folder in inkling's own repository, whose log gives the planted bugs away.
    for code in (None, repo, repo / "server", CODE):
        agent.run_sync("?", deps=AnalystDeps(db=cast(asyncpg.Pool, None), code=code))

    assert offered == [False, True, False, False]
