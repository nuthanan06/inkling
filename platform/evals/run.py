"""Run the analyst on every eval case, several times each, and say how often it was right.

    EVAL_DATABASE_URL=postgresql://localhost/postgres uv run python -m evals.run --runs 5

EVAL_DATABASE_URL must be able to create databases and roles: each case gets a database of its own,
dropped afterwards. Every run is a real investigation with the chosen model, so it costs what a
`inkling investigate` costs, times cases times runs.

A run is right when its verdict is the case's, and for a real bug, when the finding names the file the
bug is in. A run that stops without a finding is wrong. A case passes when at least 4 runs in 5 are
right.

If the model's API or the database fails, that run isn't scored and the evals stop. The exit code is 0
if every case passed, 1 if one failed, 2 for a usage mistake, and 3 if none failed but some didn't finish.
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import math
import os
import sys
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import asyncpg
from pydantic_ai.exceptions import ModelAPIError
from pydantic_ai.messages import ModelResponse
from pydantic_ai.models import Model
from pydantic_ai.usage import RequestUsage, RunUsage

from evals.cases import APP_FILE, CASES, CODE, NOW, Case
from evals.database import case_database
from inkling import harness
from inkling.analyst import ModelUnusable, at_time, build_investigator, choose_model
from inkling.models import Finding
from inkling.outages import DatabaseUnavailable, explain
from inkling.tools import AnalystDeps

PASS_SHARE = 0.8
"""A case passes when at least this share of its runs is right: 4 of 5."""
RESULTS = Path(__file__).resolve().parent / "results"
STEPS = 30


@dataclass
class Run:
    case: str
    run: int
    right: bool
    why: str
    verdict: str | None
    steps: int
    input_tokens: int
    """All of them, those read from the cache included."""
    cached_tokens: int
    output_tokens: int
    cost: float | None
    """In US dollars, by Pydantic AI's price list; None for a model that isn't on it."""
    error: str | None
    """The outage that ended the run, if one did. Such a run isn't scored."""
    finding: dict[str, Any] | None
    transcript: str


def grade(case: Case, finding: Finding | None) -> tuple[bool, str]:
    """Whether a run got the case right, and why not."""
    if finding is None:
        return False, "stopped without a finding"
    if finding.verdict != case.expected:
        return False, f"said {finding.verdict}, not {case.expected}"
    if case.code_path is not None and case.code_path not in {ref.path for ref in finding.code}:
        named = ", ".join(sorted({ref.path for ref in finding.code})) or "no file"
        return False, f"named {named}, not {case.code_path}"
    return True, "right"


async def run_case(
    case: Case, *, runs: int, model: Model, admin_url: str, done: Callable[[Run], bool], out: Any
) -> None:
    """Run one case up to `runs` times, handing each run to `done` as soon as it's graded. `done` says
    whether to go on."""
    app = APP_FILE.read_text()
    async with case_database(admin_url, case.events()) as analyst_url:
        pool = await asyncpg.create_pool(analyst_url, min_size=1, max_size=2)
        try:
            for number in range(1, runs + 1):
                transcript = io.StringIO()
                agent = build_investigator(app, model)
                deps = AnalystDeps(db=pool, code=CODE)
                usage = RunUsage()
                error = finding = None
                try:
                    result = await harness.run(
                        agent,
                        at_time(case.signal.prompt(), NOW, app),
                        deps,
                        max_steps=STEPS,
                        usage=usage,
                        raise_outages=True,
                        out=transcript,
                        heading="Signal",
                    )
                    finding = result.output if result is not None else None
                    right, why = grade(case, finding)
                    label = "right" if right else "WRONG"
                except (ModelAPIError, DatabaseUnavailable) as outage:
                    error = explain(outage) if isinstance(outage, ModelAPIError) else str(outage)
                    right, why, label = False, error, "ERROR"
                run = Run(
                    case=case.name,
                    run=number,
                    right=right,
                    why=why,
                    verdict=finding.verdict if finding else None,
                    steps=transcript.getvalue().count("── Step "),
                    input_tokens=usage.input_tokens,
                    cached_tokens=usage.cache_read_tokens,
                    output_tokens=usage.output_tokens,
                    cost=float(usage.cost) if usage.cost is not None else None,
                    error=error,
                    finding=finding.model_dump() if finding else None,
                    transcript=transcript.getvalue(),
                )
                print(
                    f"  {case.name:<8} run {number}/{runs}  {label}: {why}  "
                    f"({run.steps} steps, {run.input_tokens:,} tokens in, "
                    f"{run.cached_tokens:,} of them cached, {run.output_tokens:,} out, {_dollars(run.cost)})",
                    file=out,
                    flush=True,
                )
                if not done(run):
                    return
        finally:
            await pool.close()


def _dollars(cost: float | None) -> str:
    return "cost unknown" if cost is None else f"${cost:.2f}" if cost >= 0.1 else f"${cost:.4f}"


def summary(cases: Sequence[Case], results: Sequence[Run], runs: int) -> tuple[str, int]:
    """The table of cases, and the exit code. Runs that hit an outage aren't scored, and a case that was
    cut short passes or fails only if the runs it did get already settle it."""
    needed = math.ceil(PASS_SHARE * runs)
    lines = [f"{'Case':<8}  {'Expected':<9}  Right  {'Result':<12}  Verdicts", "-" * 72]
    outcomes = {}
    for case in cases:
        scored = [r for r in results if r.case == case.name and r.error is None]
        right = sum(r.right for r in scored)
        if right >= needed:
            outcome = "passed"
        elif len(scored) - right > runs - needed:
            outcome = "failed"
        else:
            outcome = "not finished" if scored else "not run"
        outcomes[case.name] = outcome
        share = f"{right}/{len(scored)}" if scored else "-"
        verdicts = ", ".join(f"{v} {n}" for v, n in _counts(r.verdict or "stopped" for r in scored).items())
        lines.append(f"{case.name:<8}  {case.expected:<9}  {share:<5}  {outcome:<12}  {verdicts}".rstrip())
    unfinished = [name for name, outcome in outcomes.items() if outcome.startswith("not ")]
    if "failed" in outcomes.values():
        lines.append(f"\nNot every case passed: each needs {needed} of {runs} runs right.")
    elif not unfinished:
        lines.append(f"\nEvery case passed: {needed} of {runs} runs right each.")
    if unfinished:
        lines.append(f"\nNo result for {', '.join(unfinished)}: the evals stopped first.")
    return "\n".join(lines), 1 if "failed" in outcomes.values() else 3 if unfinished else 0


def has_price(model: Model) -> bool:
    """Whether --max-cost can work: Pydantic AI knows the model's price, or OpenRouter will report it."""
    if model.system == "openrouter":
        return True
    tokens = RequestUsage(input_tokens=1000, output_tokens=1000)
    try:
        ModelResponse(parts=[], usage=tokens, model_name=model.model_name, provider_name=model.system).cost()
    except LookupError:
        return False
    return True


def _counts(values: Any) -> dict[str, int]:
    counts: dict[str, int] = {}
    for value in values:
        counts[value] = counts.get(value, 0) + 1
    return counts


async def evaluate(
    cases: Sequence[Case],
    *,
    runs: int,
    model: Model,
    admin_url: str,
    results_dir: Path,
    out: Any,
    max_cost: float | None = None,
) -> int:
    print(
        f"Running {len(cases)} case{'s' if len(cases) != 1 else ''}, "
        f"{runs} run{'s' if runs != 1 else ''} each.",
        file=out,
    )
    results: list[Run] = []
    results_dir.mkdir(parents=True, exist_ok=True)
    saved = results_dir / f"{datetime.now(UTC):%Y-%m-%dT%H-%M-%SZ}.json"

    stopped: str | None = None

    def done(run: Run) -> bool:
        nonlocal stopped
        # Saved after every run, not at the end: a crash or Ctrl-C mustn't lose runs already paid for.
        results.append(run)
        text = json.dumps(
            {"model": model.model_name, "runs": runs, "results": [asdict(r) for r in results]},
            indent=2,
            default=str,
        )
        partial = saved.with_suffix(".tmp")
        partial.write_text(text)
        partial.replace(saved)
        spent = sum(run.cost or 0 for run in results)
        if run.error is not None:
            stopped = "the model's API or the database failed, so that run isn't scored."
        elif max_cost is not None and run.cost is None:
            stopped = "that run's cost is unknown, so --max-cost can't work."
        elif max_cost is not None and spent >= max_cost:
            stopped = f"{_dollars(spent)} spent, and --max-cost is ${max_cost:g}."
        return stopped is None

    for case in cases:
        try:
            await run_case(case, runs=runs, model=model, admin_url=admin_url, done=done, out=out)
        except (DatabaseUnavailable, asyncpg.PostgresError, asyncpg.InterfaceError, ConnectionError) as error:
            # Postgres failed outside a run, while a case's database was being made or dropped.
            why = str(error) if isinstance(error, DatabaseUnavailable) else f"Postgres failed: {error}"
            if not results:
                raise DatabaseUnavailable(why) from error  # nothing to sum up: most likely the setup
            stopped = stopped or why
        if stopped is not None:
            break
    if stopped is not None and (len(results) < len(cases) * runs or results[-1].error is not None):
        print(f"\nStopped: {stopped}", file=out)
    text, code = summary(cases, results, runs)
    costs = [run.cost for run in results if run.cost is not None]
    total = _dollars(sum(costs) if costs else None)
    print(f"\n{text}\n\nTotal: {total}. Each run's finding and transcript: {saved}", file=out)
    return code


def main(argv: Sequence[str] | None = None, *, model: Model | None = None) -> int:
    parser = argparse.ArgumentParser(prog="evals.run", description="Run the analyst on the eval cases.")
    parser.add_argument("--runs", type=int, default=5, help="Runs per case (default: %(default)s).")
    parser.add_argument(
        "--case", action="append", choices=[c.name for c in CASES], help="Only this case; repeat for more."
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
    admin_url = os.environ.get("EVAL_DATABASE_URL", "").strip()
    if not admin_url:
        print(
            "EVAL_DATABASE_URL isn't set: a Postgres user that can create databases and roles.",
            file=sys.stderr,
        )
        return 2
    if model is None:
        try:
            model = choose_model(args.model)
        except ModelUnusable as error:
            print(error, file=sys.stderr)
            return 2
        if args.max_cost is not None and not has_price(model):
            print(
                f"--max-cost can't work with {model.model_name}: Pydantic AI doesn't know its price. "
                "Leave --max-cost out to run without a limit.",
                file=sys.stderr,
            )
            return 2
    cases = [c for c in CASES if not args.case or c.name in args.case]
    try:
        return asyncio.run(
            evaluate(
                cases,
                runs=args.runs,
                model=model,
                admin_url=admin_url,
                results_dir=args.results,
                out=sys.stdout,
                max_cost=args.max_cost,
            )
        )
    except DatabaseUnavailable as error:
        print(error, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
