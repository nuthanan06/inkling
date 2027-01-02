"""The evals' portal as a git repository, the way a real app would be: something to clone, fix and test."""

from __future__ import annotations

import shutil
from pathlib import Path

from evals.cases import CODE, DEPLOY, VERSION
from inkling.repo import AppRepo, Suite, git

DOCKERFILE = Path(__file__).resolve().parent / "tests.Dockerfile"


async def make_repo(folder: Path) -> AppRepo:
    """Put the portal in `folder` and commit it there, dated when it shipped."""
    shutil.copytree(CODE, folder, ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache"))
    when = {"GIT_AUTHOR_DATE": DEPLOY.isoformat(), "GIT_COMMITTER_DATE": DEPLOY.isoformat()}
    who = ("-c", "user.name=SSICSIM", "-c", "user.email=portal@example.com")
    await git("init", "--quiet", "--initial-branch", "main", cwd=folder)
    await git("add", "-A", cwd=folder)
    await git(*who, "commit", "--quiet", "-m", f"Release {VERSION}", cwd=folder, env=when)
    suite = Suite(dockerfile=DOCKERFILE, command=["python", "-m", "pytest", "-q"], seconds=60)
    return AppRepo(url=str(folder), tests=suite)
