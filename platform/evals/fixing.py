"""Has the coding agent fix one of the evals' bugs, and grades the fix with a test the agent never saw."""

from __future__ import annotations

import asyncio
import io
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic_ai.exceptions import ModelAPIError
from pydantic_ai.models import Model
from pydantic_ai.usage import RunUsage

from evals.cases import APP_FILE, HIDDEN, Case
from inkling.coding import Patch, write_fix
from inkling.models import Finding
from inkling.outages import explain
from inkling.repo import AppRepo, RepoUnusable, fresh_clone, git
from inkling.sandbox import Sandbox, SandboxUnavailable


@dataclass
class FixRun:
    case: str
    run: int
    right: bool
    why: str
    steps: int
    input_tokens: int
    cached_tokens: int
    output_tokens: int
    cost: float | None
    error: str | None
    """The outage that ended the run, if one did. Such a run isn't scored."""
    fix: dict[str, Any] | None
    diff: str | None
    transcript: str


async def grade_fix(case: Case, patch: Patch, repo: AppRepo) -> tuple[bool, str]:
    """Whether a fix passes the bug's hidden test and all the others, and why not."""
    hidden = "tests/test_hidden.py"
    async with fresh_clone(repo, at=patch.base) as clone:
        with tempfile.TemporaryDirectory() as folder:
            diff = Path(folder) / "fix.diff"
            diff.write_text(patch.diff)
            await git("apply", str(diff), cwd=clone.root)
        # By name, so that a fix can't pass by keeping the tests from being found.
        alone = repo.tests.model_copy(update={"command": ["python", "-m", "pytest", "-q", hidden]})
        everything = await Sandbox.build(repo.tests, clone.original)
        test = {hidden: (HIDDEN / f"test_{case.name}.py").read_bytes()}
        by_hidden, by_all = await asyncio.gather(
            Sandbox(everything.image, alone).run(clone.root, add=test), everything.run(clone.root)
        )
    if not by_hidden.passed:
        return False, f"the hidden test failed: {_last_line(by_hidden.output)}"
    if not by_all.passed:
        return False, f"the other tests failed: {_last_line(by_all.output)}"
    return True, "right"


def _last_line(output: str) -> str:
    return (output.strip().splitlines() or ["no output"])[-1]


async def fix_case(
    case: Case, finding: Finding, number: int, *, model: Model, repo: AppRepo, usage: RunUsage | None = None
) -> FixRun:
    """Have the agent fix a case's bug, and grade what it submits."""
    usage = usage if usage is not None else RunUsage()
    transcript = io.StringIO()
    error = patch = None
    try:
        patch = await write_fix(
            repo,
            case.signal,
            finding,
            app=APP_FILE.read_text(),
            model=model,
            usage=usage,
            out=transcript,
        )
        right, why = (False, patch) if isinstance(patch, str) else await grade_fix(case, patch, repo)
    except (ModelAPIError, SandboxUnavailable, RepoUnusable) as outage:
        error = explain(outage) if isinstance(outage, ModelAPIError) else str(outage)
        right, why = False, error
    held = patch if isinstance(patch, Patch) else None
    return FixRun(
        case=case.name,
        run=number,
        right=right,
        why=why,
        steps=transcript.getvalue().count("── Step "),
        input_tokens=usage.input_tokens,
        cached_tokens=usage.cache_read_tokens,
        output_tokens=usage.output_tokens,
        cost=float(usage.cost) if usage.cost is not None else None,
        error=error,
        fix=held.fix.model_dump() if held else None,
        diff=held.diff if held else None,
        transcript=transcript.getvalue(),
    )
