"""The coding agent's tools: change a file, make a new one, and run the app's tests."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from pydantic_ai import ModelRetry, RunContext

from inkling.code import LIMITS, contained
from inkling.repo import Workspace
from inkling.sandbox import Sandbox, SuiteRun


@dataclass
class CodingDeps:
    workspace: Workspace
    sandbox: Sandbox
    last: SuiteRun | None = None
    """The tests' result on the fix as it was submitted."""

    @property
    def code(self) -> Path:
        """What list_files, search_code and read_file look at: the clone, with the changes so far."""
        return self.workspace.root


async def edit_file(ctx: RunContext[CodingDeps], path: str, old_text: str, new_text: str) -> str:
    """Replace one piece of text in a file.

    `old_text` must be in the file exactly once, character for character, spaces included, without the line
    numbers read_file adds. If it's there more than once, include more of the lines around it.

    Args:
        path: The file, relative to the root of the code.
        old_text: The text to replace.
        new_text: What to put there instead. Empty deletes it.
    """
    file = _changeable(ctx.deps, path)
    if not file.is_file():
        raise ModelRetry(f"There's no file {path}. To make a new file, use create_file.")
    if file.stat().st_size > LIMITS.file_bytes:
        raise ModelRetry(f"{path} is bigger than {LIMITS.file_bytes:,} bytes, so it can't be edited.")
    if not old_text:
        raise ModelRetry("old_text is empty. Give the text to replace.")
    if old_text == new_text:
        raise ModelRetry("old_text and new_text are the same, so nothing would change.")
    try:
        text = file.read_bytes().decode()
    except UnicodeDecodeError as error:
        raise ModelRetry(f"{path} isn't UTF-8 text, so it can't be edited.") from error
    if "\r\n" in text and "\r\n" not in old_text:  # read_file doesn't show how lines end
        old_text, new_text = old_text.replace("\n", "\r\n"), new_text.replace("\n", "\r\n")
    times = text.count(old_text)
    if times == 0:
        raise ModelRetry(
            f"old_text isn't in {path}, so nothing was changed. Read the file again and copy it exactly."
        )
    if times > 1:
        raise ModelRetry(
            f"old_text is in {path} {times} times, so nothing was changed. Include more of the lines "
            "around the one you mean."
        )
    line = text[: text.index(old_text)].count("\n") + 1
    file.write_bytes(text.replace(old_text, new_text).encode())
    return f"Changed {path} at line {line}."


async def create_file(ctx: RunContext[CodingDeps], path: str, text: str) -> str:
    """Make a new file, such as one with your test. Folders on the way are made too.

    Args:
        path: The new file, relative to the root of the code.
        text: All of its contents.
    """
    file = _changeable(ctx.deps, path)
    if file.exists():
        raise ModelRetry(f"{path} already exists. Change it with edit_file, or pick another name.")
    if len(text) > LIMITS.file_bytes:
        raise ModelRetry(f"That's more than {LIMITS.file_bytes:,} characters. Make a smaller file.")
    try:
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(text.encode())
    except (OSError, UnicodeEncodeError) as error:
        raise ModelRetry(f"{path} couldn't be made: {error}.") from error
    ctx.deps.workspace.created.add(file.relative_to(ctx.deps.code).as_posix())
    return f"Made {path}."


async def run_tests(ctx: RunContext[CodingDeps]) -> str:
    """Run all of the app's tests, with your changes, and get what they print.

    There's no network where they run, and a time limit. If the output is long, you get the end of it.
    """
    return str(await ctx.deps.sandbox.run(ctx.deps.workspace.root))


def _changeable(deps: CodingDeps, path: str) -> Path:
    """The file at `path`, or ModelRetry if the agent may not change it."""
    file = contained(deps.code, path)
    inside = PurePosixPath(file.relative_to(deps.code).as_posix())
    if any(part.lower().startswith(".git") for part in inside.parts):
        # .github holds workflows, which GitHub runs with the repository's secrets.
        raise ModelRetry(f"{path} can't be changed: git's and GitHub's own files are off limits.")
    tests = deps.sandbox.tests.folder
    if file.exists() and inside.is_relative_to(tests) and inside.as_posix() not in deps.workspace.created:
        raise ModelRetry(
            f"{path} is one of the app's own tests, which have to keep passing as they are. Put your test "
            f"in a new file in {tests}/."
        )
    return file
