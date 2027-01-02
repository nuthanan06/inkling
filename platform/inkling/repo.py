"""The app's repository: where it is, how its tests run, and a fresh clone of it for each fix."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
import tempfile
import tomllib
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

GIT_SECONDS = 300
GITHUB = re.compile(r"(?:https://github\.com/|git@github\.com:)([\w.-]+/[\w.-]+?)(?:\.git)?/?")


class RepoUnusable(Exception):
    """The app's repository, or the file that describes it, can't be used, and why."""


class Suite(BaseModel):
    """How the app's tests run."""

    model_config = ConfigDict(extra="forbid")

    dockerfile: Path
    """Makes the image they run in, with everything they need: there's no network when they run. Its build
    context is the repository."""
    command: list[str] = Field(min_length=1)
    folder: str = "tests"
    """Where the tests are. The agent can add files here, but not change the ones it finds."""
    seconds: int = Field(default=300, ge=1)


class AppRepo(BaseModel):
    """One app's repository, from a file such as apps/ssicsim.toml."""

    model_config = ConfigDict(extra="forbid")

    url: str
    """https://github.com/owner/name, git@github.com:owner/name, or a folder on this computer."""
    branch: str = Field(default="main", pattern=r"^[\w][\w./-]*$")
    tests: Suite

    @field_validator("url")
    @classmethod
    def _has_no_password(cls, url: str) -> str:
        if re.match(r"\w+://[^/]*@", url):
            raise ValueError("leave the password or token out of the URL; set GITHUB_TOKEN instead")
        if url.startswith("-"):
            raise ValueError("isn't a URL or a folder")
        return url

    @property
    def github(self) -> str | None:
        """owner/name, when it's on GitHub."""
        found = GITHUB.fullmatch(self.url)
        return found[1] if found else None


def load_repo(path: Path) -> AppRepo:
    """Read an app's .toml file. Folders in it are relative to the file."""
    try:
        repo = AppRepo.model_validate(tomllib.loads(path.read_text()))
    except OSError as error:
        raise RepoUnusable(f"Can't read {path}: {error.strerror}.") from error
    except (tomllib.TOMLDecodeError, ValidationError) as error:
        raise RepoUnusable(f"{path} isn't right: {error}") from error
    repo.tests.dockerfile = path.parent / repo.tests.dockerfile
    if not repo.tests.dockerfile.is_file():
        raise RepoUnusable(f"{path} names a Dockerfile that isn't there: {repo.tests.dockerfile}.")
    if repo.github is None and "://" not in repo.url and not re.match(r"[\w.-]+@", repo.url):
        repo.url = str((path.parent / repo.url).resolve())
    return repo


@dataclass
class Workspace:
    """A clone of the app that one run may change, and how it was before."""

    root: Path
    original: Path
    """The same files, without git, that nothing changes."""
    base: str
    """The commit it was cloned at."""
    created: set[str] = field(default_factory=set)
    """Files the agent made, which it may also change."""

    async def changed(self) -> list[str]:
        """Files that differ from the clone, new ones included."""
        await git("add", "-A", cwd=self.root)
        names = await git("diff", "--cached", "--name-only", "--no-renames", "-z", cwd=self.root)
        return [name for name in names.split("\0") if name]

    async def diff(self) -> str:
        """Everything that changed, for `git apply`."""
        await git("add", "-A", cwd=self.root)
        return await git(
            "diff", "--cached", "--binary", "--no-ext-diff", "--no-textconv", "--no-renames", cwd=self.root
        )


@asynccontextmanager
async def fresh_clone(repo: AppRepo, *, at: str | None = None) -> AsyncIterator[Workspace]:
    """Clone the app's branch into a new folder, deleted afterwards. With `at`, check out that commit."""
    with tempfile.TemporaryDirectory(prefix="inkling-", ignore_cleanup_errors=True) as folder:
        root, original = Path(folder).resolve() / "app", Path(folder).resolve() / "original"
        await git(
            *("clone", "--quiet", "--no-hardlinks", "--single-branch", "--no-tags"),
            *("--branch", repo.branch, "--", repo.url, str(root)),
            remote=True,
        )
        if at is not None:
            await git("checkout", "--quiet", "--detach", at, cwd=root)
        base = (await git("rev-parse", "HEAD", cwd=root)).strip()
        await asyncio.to_thread(
            shutil.copytree, root, original, symlinks=True, ignore=shutil.ignore_patterns(".git")
        )
        yield Workspace(root, original, base)


async def git(
    *args: str, cwd: Path | None = None, remote: bool = False, env: Mapping[str, str] | None = None
) -> str:
    """Run git and return what it prints, or raise RepoUnusable with what it said.

    Nothing in a clone can make git run a program: hooks and file monitors are off. Only commands that talk
    to a remote use the person's own git settings, for their sign-in."""
    settings = {"GIT_TERMINAL_PROMPT": "0", "GIT_LFS_SKIP_SMUDGE": "1", **(env or {})}
    if not remote:
        settings |= {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    command = ("git", "-c", f"core.hooksPath={os.devnull}", "-c", "core.fsmonitor=false", *args)

    def run() -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            command,
            cwd=cwd,
            env={**os.environ, **settings},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=GIT_SECONDS,
        )

    try:
        ran = await asyncio.to_thread(run)
    except FileNotFoundError as error:
        raise RepoUnusable("git isn't installed.") from error
    except subprocess.TimeoutExpired as error:
        raise RepoUnusable(f"git {args[0]} took more than {GIT_SECONDS} seconds.") from error
    if ran.returncode != 0:
        raise RepoUnusable(f"git {args[0]} failed: {ran.stderr.decode(errors='replace').strip()}")
    return ran.stdout.decode("utf-8", errors="surrogateescape")
