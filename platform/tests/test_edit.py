"""The coding agent's tools on a real clone. What the sandbox does is in test_sandbox.py."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic_ai import ModelRetry

from evals.repo import DOCKERFILE, make_repo
from inkling.code import read_file, search_code
from inkling.edit import CodingDeps, create_file, edit_file
from inkling.repo import Suite, fresh_clone
from inkling.sandbox import Sandbox

pytestmark = pytest.mark.anyio


@pytest.fixture
async def ctx(tmp_path: Path) -> AsyncIterator[Any]:
    repo = await make_repo(tmp_path / "portal")
    async with fresh_clone(repo) as workspace:
        suite = Suite(dockerfile=DOCKERFILE, command=["true"])
        yield SimpleNamespace(deps=CodingDeps(workspace, Sandbox("none", suite)))


async def test_an_edit_replaces_the_text_and_nothing_else(ctx: Any) -> None:
    file = ctx.deps.code / "server/emailer.py"
    before = file.read_text()

    said = await edit_file(ctx, "server/emailer.py", "len(recipients) - BATCH_SIZE + 1", "len(recipients)")

    assert said == "Changed server/emailer.py at line 13."
    assert file.read_text() == before.replace("len(recipients) - BATCH_SIZE + 1", "len(recipients)")
    assert await ctx.deps.workspace.changed() == ["server/emailer.py"]
    # The tools that read see the change.
    assert "range(0, len(recipients), BATCH_SIZE)" in await read_file(ctx, "server/emailer.py")
    assert "No matches" in await search_code(ctx, r"BATCH_SIZE \+ 1")


@pytest.mark.parametrize(
    ("path", "old", "said"),
    [
        ("server/emailer.py", "no such text", "isn't in server/emailer.py"),
        ("server/emailer.py", "BATCH_SIZE", "4 times"),
        ("server/emailer.py", "", "old_text is empty"),
        ("server/nowhere.py", "a", "There's no file"),
        ("../portal/server/auth.py", "a", "outside the app's code"),
        (".git/config", "a", "can't be"),
        (".GIT/config", "a", "can't be"),
        ("tests/test_auth.py", "sign_in", "one of the app's own tests"),
        ("tests/conftest.py", "STAFF", "one of the app's own tests"),
    ],
)
async def test_an_edit_that_cant_be_made_says_why_and_changes_nothing(
    ctx: Any, path: str, old: str, said: str
) -> None:
    with pytest.raises(ModelRetry) as refused:
        await edit_file(ctx, path, old, "new")

    assert said in str(refused.value)
    assert await ctx.deps.workspace.changed() == []


async def test_lines_that_end_the_windows_way_stay_so(ctx: Any) -> None:
    file = ctx.deps.code / "server/windows.py"
    file.write_bytes(b"a = 1\r\nb = 2\r\n")

    await edit_file(ctx, "server/windows.py", "a = 1\nb = 2", "a = 1\nb = 3\nc = 4")

    assert file.read_bytes() == b"a = 1\r\nb = 3\r\nc = 4\r\n"


async def test_a_new_test_can_be_made_and_then_changed(ctx: Any) -> None:
    await create_file(ctx, "tests/new/test_it.py", "assert 1\n")
    await edit_file(ctx, "tests/new/test_it.py", "1", "2")

    assert (ctx.deps.code / "tests/new/test_it.py").read_text() == "assert 2\n"
    with pytest.raises(ModelRetry, match="already exists"):
        await create_file(ctx, "server/auth.py", "")
    for path in (".github/workflows/steal.yml", ".gitattributes", "../out.py", ".env"):
        with pytest.raises(ModelRetry):
            await create_file(ctx, path, "")


async def test_a_link_out_of_the_clone_isnt_followed(ctx: Any, tmp_path: Path) -> None:
    (tmp_path / "private.txt").write_text("private")
    (ctx.deps.code / "link.txt").symlink_to(tmp_path / "private.txt")

    with pytest.raises(ModelRetry, match="outside"):
        await edit_file(ctx, "link.txt", "private", "changed")
    assert (tmp_path / "private.txt").read_text() == "private"
