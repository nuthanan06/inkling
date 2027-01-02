"""Have the coding agent fix each of the evals' bugs, and check every fix with a test it never saw.

    uv run python -m evals.fix

Each run starts from a finding the analyst really made (evals/findings/), as if a person had just approved
it. The agent works in a fresh clone of the portal. When it has submitted, plain code applies its diff to
another clone and runs the bug's hidden test there, and then all of the tests.

A run is right when both pass. A bug passes when at least 4 runs in 5 are right, and the evals pass when 2
bugs in 3 do. Docker has to be running, and every run costs what an `inkling fix` costs. The exit codes are
those of evals.run.
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import math
import os
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic_ai.exceptions import ModelAPIError
from pydantic_ai.models import Model
from pydantic_ai.usage import RunUsage

from evals.cases import APP_FILE, CASES, HIDDEN, Case
from evals.repo import make_repo
from evals.run import PASS_SHARE, RESULTS, dollars, has_price
from inkling.analyst import ModelUnusable, choose_model
from inkling.coding import Patch, write_fix
from inkling.models import Finding
from inkling.outages import explain
from inkling.repo import AppRepo, RepoUnusable, fresh_clone, git
from inkling.sandbox import Sandbox, SandboxUnavailable

FINDINGS = Path(__file__).resolve().parent / "findings"
BUGS = tuple(case for case in CASES if case.expected == "real")
BUGS_SHARE = 2 / 3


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


def saved_finding(case: Case) -> Finding:
    return Finding.model_validate_json((FINDINGS / f"{case.name}.json").read_text())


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


def summary(cases: Sequence[Case], results: Sequence[FixRun], runs: int) -> tuple[str, int]:
    """The table of bugs, and the exit code."""
    needed, lines, passed, open_cases = math.ceil(PASS_SHARE * runs), [], 0, 0
    lines = [f"{'Bug':<8}  Fixed  {'Result':<12}  Steps  Cost", "-" * 48]
    for case in cases:
        scored = [r for r in results if r.case == case.name and r.error is None]
        right = sum(r.right for r in scored)
        if right >= needed:
            outcome = "passed"
            passed += 1
        elif len(scored) - right > runs - needed:
            outcome = "failed"
        else:
            outcome = "not finished" if scored else "not run"
            open_cases += 1
        share = f"{right}/{len(scored)}" if scored else "-"
        steps = f"{sum(r.steps for r in scored) / len(scored):.1f}" if scored else "-"
        costs = [r.cost for r in scored if r.cost is not None]
        cost = dollars(sum(costs) / len(costs)) if costs else "-"
        lines.append(f"{case.name:<8}  {share:<5}  {outcome:<12}  {steps:<5}  {cost}")
    bar = math.ceil(BUGS_SHARE * len(cases))
    if passed >= bar:
        code, said = 0, "Passed"
    elif passed + open_cases < bar:
        code, said = 1, "Failed"
    else:
        code, said = 3, "Not finished"
    lines.append(f"\n{said}: {passed} of {len(cases)} bugs fixed, and it takes {bar}. ")
    return "\n".join(lines), code


async def evaluate(
    cases: Sequence[Case],
    *,
    runs: int,
    model: Model,
    results_dir: Path,
    out: Any,
    max_cost: float | None = None,
) -> int:
    results: list[FixRun] = []
    results_dir.mkdir(parents=True, exist_ok=True)
    saved = results_dir / f"{datetime.now(UTC):%Y-%m-%dT%H-%M-%SZ}-fix.json"
    with tempfile.TemporaryDirectory(prefix="inkling-evals-") as folder:
        repo = await make_repo(Path(folder) / "portal")
        for case, number in ((case, number) for case in cases for number in range(1, runs + 1)):
            run = await fix_case(case, saved_finding(case), number, model=model, repo=repo)
            results.append(run)
            # After every run: a crash mustn't lose runs already paid for.
            saved.write_text(
                json.dumps(
                    {"model": model.model_name, "runs": runs, "results": [asdict(r) for r in results]},
                    indent=2,
                )
            )
            label = "ERROR" if run.error else "right" if run.right else "WRONG"
            print(
                f"  {case.name:<8} run {number}/{runs}  {label}: {run.why}  "
                f"({run.steps} steps, {dollars(run.cost)})",
                file=out,
                flush=True,
            )
            spent = sum(r.cost or 0 for r in results)
            if run.error is not None:
                print("\nStopped: that run isn't scored.", file=out)
                break
            if max_cost is not None and (run.cost is None or spent >= max_cost):
                print(f"\nStopped: {dollars(spent)} spent, and --max-cost is ${max_cost:g}.", file=out)
                break
    text, code = summary(cases, results, runs)
    costs = [run.cost for run in results if run.cost is not None]
    print(
        f"\n{text}\n\nTotal: {dollars(sum(costs) if costs else None)}. Diffs and transcripts: {saved}",
        file=out,
    )
    return code


def main(argv: Sequence[str] | None = None, *, model: Model | None = None) -> int:
    parser = argparse.ArgumentParser(prog="evals.fix", description="Run the coding agent on the evals' bugs.")
    parser.add_argument("--runs", type=int, default=1, help="Runs per bug (default: %(default)s).")
    parser.add_argument(
        "--case", action="append", choices=[c.name for c in BUGS], help="Only this bug; repeat for more."
    )
    parser.add_argument("--model", default=os.environ.get("INKLING_MODEL"), help="As for `inkling ask`.")
    parser.add_argument(
        "--results", type=Path, default=RESULTS, help="Where to save (default: evals/results)."
    )
    parser.add_argument(
        "--max-cost", type=float, help="Start no more runs once this many US dollars are spent."
    )
    args = parser.parse_args(argv)
    if args.runs < 1:
        parser.error("--runs must be at least 1")
    if args.max_cost is not None and args.max_cost <= 0:
        parser.error("--max-cost must be more than 0")
    if model is None:
        try:
            model = choose_model(args.model)
        except ModelUnusable as error:
            print(error, file=sys.stderr)
            return 2
        if args.max_cost is not None and not has_price(model):
            print(f"--max-cost can't work with {model.model_name}: its price isn't known.", file=sys.stderr)
            return 2
    cases = [c for c in BUGS if not args.case or c.name in args.case]
    return asyncio.run(
        evaluate(
            cases,
            runs=args.runs,
            model=model,
            results_dir=args.results,
            out=sys.stdout,
            max_cost=args.max_cost,
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
