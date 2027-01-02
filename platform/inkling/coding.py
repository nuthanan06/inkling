"""The coding agent: takes an approved finding, and ends with a tested fix as a diff.

The agent only changes its own clone. Plain code here decides whether the fix counts: the app's tests have
to pass with it, and the agent's own test has to fail without it.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TextIO

from pydantic_ai import Agent, ModelRetry, RunContext, Tool, ToolOutput
from pydantic_ai.models import Model
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.usage import RunUsage

from inkling import harness
from inkling.analyst import OTHER_SETTINGS, SETTINGS, instructions_for
from inkling.code import list_files, read_file, search_code
from inkling.edit import CodingDeps, create_file, edit_file, run_tests
from inkling.models import Finding, Fix, Signal
from inkling.outages import PatientModel
from inkling.repo import AppRepo, RepoUnusable, fresh_clone
from inkling.sandbox import Sandbox
from inkling.store import RunRecord

INSTRUCTIONS = Path(__file__).with_name("coding.md").read_text().strip()

MAX_STEPS = 40
TOOL_RETRIES = 5
FIX_RETRIES = 5
"""Tries in a row to submit a fix that holds."""


@dataclass(frozen=True)
class Patch:
    """A fix that held: what the agent said about it, and what it changed."""

    fix: Fix
    base: str
    """The commit it was made on."""
    diff: str
    test_output: str


def build_coder(app: str, model: Model) -> Agent[CodingDeps, Fix]:
    """The coding agent. `app` is the app's file, such as apps/ssicsim.md."""
    agent = Agent(
        PatientModel(model),
        name="coding",
        deps_type=CodingDeps,
        output_type=ToolOutput(
            Fix, name="submit_fix", description="Submit your fix. Call it once, at the end.", strict=True
        ),
        retries={"output": FIX_RETRIES},
        instructions=instructions_for(app, INSTRUCTIONS),
        model_settings=SETTINGS if isinstance(model, AnthropicModel) else OTHER_SETTINGS,
        tools=[
            Tool(list_files, max_retries=TOOL_RETRIES),
            Tool(search_code, max_retries=TOOL_RETRIES),
            Tool(read_file, max_retries=TOOL_RETRIES),
            # One at a time and in order, when a reply asks for several: the tests must see the edits.
            Tool(edit_file, max_retries=TOOL_RETRIES, sequential=True),
            Tool(create_file, max_retries=TOOL_RETRIES, sequential=True),
            Tool(run_tests, max_retries=TOOL_RETRIES, sequential=True),
        ],
    )
    agent.output_validator(check_fix)
    return agent


async def check_fix(ctx: RunContext[CodingDeps], fix: Fix) -> Fix:
    """Output validator: the fix changes the app, the app's tests pass with it, and its own test fails
    without it."""
    deps = ctx.deps
    deps.last = None
    if fix.outcome == "not_fixed":
        return fix
    folder = deps.sandbox.tests.folder
    changed = await deps.workspace.changed()
    tests = [path for path in changed if PurePosixPath(path).is_relative_to(folder)]
    if len(tests) == len(changed):
        raise ModelRetry("Nothing outside the tests was changed, so nothing is fixed yet.")
    if set(fix.tests) != set(tests):
        raise ModelRetry(
            f"`tests` has to list exactly the files you added in {folder}/: {', '.join(tests) or 'none'}."
        )
    after = await deps.sandbox.run(deps.workspace.root)
    if not after.passed:
        raise ModelRetry(f"With your change, the tests don't all pass. {after}")
    if tests:
        added = {path: (deps.workspace.root / path).read_bytes() for path in tests}
        before = await deps.sandbox.run(deps.workspace.original, add=added)
        if before.passed:
            raise ModelRetry(
                "Your test also passes without your fix, so it doesn't show the bug. Make it fail on the "
                "code as it was."
            )
    deps.last = after
    return fix


async def write_fix(
    repo: AppRepo,
    signal: Signal,
    finding: Finding,
    *,
    app: str,
    model: Model,
    max_steps: int = MAX_STEPS,
    usage: RunUsage | None = None,
    start: Callable[[str], Awaitable[RunRecord]] | None = None,
    out: TextIO | None = None,
    heading: str = "Finding",
) -> Patch | str:
    """Have the agent fix a finding in a fresh clone. Returns the fix, or why there isn't one.

    `start` is called with the agent's prompt just before its first step, and returns where to save the run.
    Raises RepoUnusable or SandboxUnavailable when the tests can't tell a good fix from a bad one, and
    ModelAPIError or DatabaseUnavailable for an outage."""
    async with fresh_clone(repo) as workspace:
        sandbox = await Sandbox.build(repo.tests, workspace.original)
        # Before paying for anything: if they fail already, they can't say whether a fix is right.
        already = await sandbox.run(workspace.original)
        if not already.passed:
            raise RepoUnusable(f"The app's tests have to pass before anything is fixed. {already}")
        deps = CodingDeps(workspace, sandbox)
        prompt = (
            f"<finding>\nThe signal: {signal.summary.strip()}\n\n{finding}\n</finding>\n\n"
            f"Fix this, and submit the fix. The app's tests are in {repo.tests.folder}/."
        )
        record = await start(prompt) if start is not None else None
        result = await harness.run(
            build_coder(app, model),
            prompt,
            deps,
            max_steps=max_steps,
            usage=usage,
            raise_outages=True,
            record=record,
            out=out,
            heading=heading,
        )
        if result is None:
            return "The coding agent stopped without a fix."
        if result.output.outcome == "not_fixed" or deps.last is None:
            return f"The coding agent couldn't fix it: {result.output.explanation}"
        return Patch(result.output, workspace.base, await workspace.diff(), str(deps.last))
