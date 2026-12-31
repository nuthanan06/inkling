"""The analyst's view of when the app's code changed: recent_changes, from git's log, read-only.

It's offered only when the --code folder is itself the top of a git repository. In a folder further
down, the log would tell of things outside it: the evals' stand-in portal is one, and inkling's own
commit messages say which bugs are planted in it.
"""

from __future__ import annotations

import asyncio
import os
import posixpath
import subprocess
from dataclasses import dataclass
from datetime import date
from pathlib import Path, PurePosixPath

from pydantic_ai import ModelRetry, RunContext
from pydantic_ai.tools import ToolDefinition

from inkling.code import hidden
from inkling.tools import AnalystDeps


@dataclass(frozen=True)
class HistoryLimits:
    changes: int = 30
    """Changes recent_changes returns; it says when there were more."""
    files: int = 20
    """Files named for each change."""
    seconds: float = 10.0


LIMITS = HistoryLimits()

_GIT = (
    "git",
    "--no-pager",
    # A repository's own config can name programs for git to run. None are needed to read the log.
    *("-c", "core.fsmonitor=false"),
    *("-c", "log.showSignature=false"),
    *("-c", "core.quotePath=false"),
)
_FORMAT = "%x00%cI%x00%h%x00%s%x00%b%x00"
"""When, hash, subject and body, then git adds the files. Split on NUL, which a message can't contain."""


async def only_with_history(ctx: RunContext[AnalystDeps], tool: ToolDefinition) -> ToolDefinition | None:
    """Offer recent_changes only when the code is the top of a git repository."""
    code = ctx.deps.code
    return tool if code is not None and (code / ".git").exists() else None  # a file, in a worktree


async def recent_changes(ctx: RunContext[AnalystDeps], path: str = ".", since: str | None = None) -> str:
    """List recent changes to the app's code from git, newest first: when, what and which files.

    Use it to see what changed just before a problem started. The time is when a change was committed
    or merged, which can be before it was deployed. A change at the right time is a lead, not proof:
    read the code to see whether it could cause what the events show.

    Args:
        path: Only changes to this file or folder, relative to the root of the code. All of it by default.
        since: Only changes from this day on (UTC), as YYYY-MM-DD.
    """
    root = ctx.deps.code
    if root is None or not (root / ".git").exists():
        raise ModelRetry("This run has no git history to look at.")
    inside = posixpath.normpath(path)
    if inside.startswith(("/", "../")) or inside == "..":
        raise ModelRetry(f"{path} is outside the app's code. Paths are relative to its root.")
    if hidden(PurePosixPath(inside)):
        raise ModelRetry(
            f"{path} can't be looked at: it may hold secrets, or it's in a folder that's skipped."
        )
    day = None
    if since is not None:
        try:
            day = date.fromisoformat(since)
        except ValueError as error:
            raise ModelRetry(f"since must be a day as YYYY-MM-DD, not {since}.") from error
    try:
        log = await asyncio.to_thread(_log, root, inside, day)
    except subprocess.TimeoutExpired as error:
        raise ModelRetry(
            f"Reading the history took more than {LIMITS.seconds:g} seconds. Give a path or a later since."
        ) from error
    except OSError as error:
        return f"The history can't be read: git didn't start ({error.strerror})."
    if log.returncode != 0:
        return f"The history can't be read. Git said: {log.stderr.strip()}"
    fields = log.stdout.split("\0")[1:]
    changes = [_change(*fields[at : at + 5]) for at in range(0, len(fields), 5)]
    if not changes:
        where = "" if inside == "." else f" to {inside}"
        return f"No changes{where}{f' since {day}' if day else ''}."
    head = (
        f"The newest {LIMITS.changes} changes; there are more. Give a path or since to see fewer."
        if len(changes) > LIMITS.changes
        else f"{len(changes)} change{'' if len(changes) == 1 else 's'}, newest first."
    )
    return "\n".join([head, *changes[: LIMITS.changes]])


def _log(root: Path, path: str, since: date | None) -> subprocess.CompletedProcess[str]:
    command = [
        *_GIT,
        "log",
        # What landed on this branch, and when: a merge counts as one change, with the files it brought.
        "--first-parent",
        "-m",
        "--name-only",
        "--no-renames",
        "--no-ext-diff",
        f"--max-count={LIMITS.changes + 1}",
        f"--format={_FORMAT}",
    ]
    if since is not None:
        command.append(f"--since={since.isoformat()}T00:00:00+00:00")
    if path != ".":
        command += ["--", path]
    # Without this process's GIT_* variables, which could point git at another repository.
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    env |= {"GIT_LITERAL_PATHSPECS": "1", "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1"}
    return subprocess.run(
        command,
        cwd=root,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=LIMITS.seconds,
        check=False,
    )


def _change(when: str, commit: str, subject: str, body: str, names: str) -> str:
    if subject.startswith("Merge pull request") and body.strip():
        subject = f"{subject}: {body.strip().splitlines()[0]}"  # GitHub puts the PR's title there
    files = [name for name in names.split("\n") if name and not hidden(PurePosixPath(name))]
    lines = [f"{when} {commit} {subject}", *(f"  {name}" for name in files[: LIMITS.files])]
    if len(files) > LIMITS.files:
        lines.append(f"  and {len(files) - LIMITS.files} more files")
    return "\n".join(lines)
