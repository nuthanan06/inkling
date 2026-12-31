"""Run the analyst on every eval case, several times each, and say how often it was right.

    EVAL_DATABASE_URL=postgresql://localhost/postgres uv run python -m evals.run --runs 5

EVAL_DATABASE_URL must be able to create databases and roles: each case gets a database of its own,
dropped afterwards. Every run is a real investigation with the chosen model, so it costs what a
`inkling investigate` costs, times cases times runs.

A run is right when its verdict is the case's, and for a real bug, when the finding names the file the
bug is in. A run that stops without a finding is wrong. A case passes when at least 4 runs in 5 are
right; the exit code is 0 only if every case passes.
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import math
import os
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import asyncpg
from pydantic_ai.exceptions import UserError
from pydantic_ai.models import Model

from evals.cases import APP_FILE, CASES, CODE, Case
from evals.database import case_database
from inkling import harness
from inkling.analyst import build_investigator, model_named
from inkling.models import Finding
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
    output_tokens: int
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


async def run_case(case: Case, *, runs: int, model: Model, admin_url: str, out: Any) -> list[Run]:
    app = APP_FILE.read_text()
    results = []
    async with case_database(admin_url, case.events()) as analyst_url:
        pool = await asyncpg.create_pool(analyst_url, min_size=1, max_size=2)
        try:
            for number in range(1, runs + 1):
                transcript = io.StringIO()
                agent = build_investigator(app, model)
                deps = AnalystDeps(db=pool, code=CODE)
                result = await harness.run(
                    agent, case.signal.prompt(), deps, max_steps=STEPS, out=transcript, heading="Signal"
                )
                finding = result.output if result is not None else None
                right, why = grade(case, finding)
                usage = result.usage if result is not None else None
                run = Run(
                    case=case.name,
                    run=number,
                    right=right,
                    why=why,
                    verdict=finding.verdict if finding else None,
                    steps=transcript.getvalue().count("── Step "),
                    input_tokens=usage.input_tokens if usage else 0,
                    output_tokens=usage.output_tokens if usage else 0,
                    finding=finding.model_dump() if finding else None,
                    transcript=transcript.getvalue(),
                )
                results.append(run)
                print(
                    f"  {case.name:<8} run {number}/{runs}  {'right' if right else 'WRONG'}: {why}  "
                    f"({run.steps} steps, {run.input_tokens:,} tokens in, {run.output_tokens:,} out)",
                    file=out,
                    flush=True,
                )
        finally:
            await pool.close()
    return results


def summary(cases: Sequence[Case], results: Sequence[Run], runs: int) -> tuple[str, bool]:
    needed = math.ceil(PASS_SHARE * runs)
    lines = [f"{'Case':<8}  {'Expected':<9}  Right  Verdicts", "-" * 60]
    every = True
    for case in cases:
        mine = [r for r in results if r.case == case.name]
        right = sum(r.right for r in mine)
        every &= right >= needed
        verdicts = ", ".join(f"{v} {n}" for v, n in _counts(r.verdict or "stopped" for r in mine).items())
        lines.append(f"{case.name:<8}  {case.expected:<9}  {right}/{len(mine):<3}  {verdicts}")
    lines.append(
        f"\n{'Every case passed' if every else 'Not every case passed'}: {needed} of {runs} runs right each."
    )
    return "\n".join(lines), every


def _counts(values: Any) -> dict[str, int]:
    counts: dict[str, int] = {}
    for value in values:
        counts[value] = counts.get(value, 0) + 1
    return counts


async def evaluate(
    cases: Sequence[Case], *, runs: int, model: Model, admin_url: str, results_dir: Path, out: Any
) -> int:
    print(
        f"Running {len(cases)} case{'s' if len(cases) != 1 else ''}, "
        f"{runs} run{'s' if runs != 1 else ''} each.",
        file=out,
    )
    results: list[Run] = []
    for case in cases:
        results += await run_case(case, runs=runs, model=model, admin_url=admin_url, out=out)
    text, every = summary(cases, results, runs)
    results_dir.mkdir(parents=True, exist_ok=True)
    saved = results_dir / f"{datetime.now(UTC):%Y-%m-%dT%H-%M-%SZ}.json"
    saved.write_text(
        json.dumps(
            {"model": model.model_name, "runs": runs, "results": [asdict(r) for r in results]},
            indent=2,
            default=str,
        )
    )
    print(f"\n{text}\n\nEach run's finding and transcript: {saved}", file=out)
    return 0 if every else 1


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
    args = parser.parse_args(argv)
    if args.runs < 1:
        parser.error("--runs must be at least 1")
    admin_url = os.environ.get("EVAL_DATABASE_URL", "").strip()
    if not admin_url:
        print(
            "EVAL_DATABASE_URL isn't set: a Postgres user that can create databases and roles.",
            file=sys.stderr,
        )
        return 2
    if model is None:
        try:
            model = model_named(args.model)
        except (ImportError, UserError) as error:
            print(f"Can't use the model {args.model!r}: {error}", file=sys.stderr)
            return 2
    cases = [c for c in CASES if not args.case or c.name in args.case]
    return asyncio.run(
        evaluate(
            cases, runs=args.runs, model=model, admin_url=admin_url, results_dir=args.results, out=sys.stdout
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
