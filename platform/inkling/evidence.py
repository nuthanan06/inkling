"""The evidence check: before a finding is accepted, every query it rests on is run again, and each
number it quotes must be in what comes back.

It catches a number the model misread, rounded too far or made up, and a query it changed after
running it. It can't catch a true number that doesn't mean what the claim says; that's for the evals.
"""

from __future__ import annotations

import dataclasses
import textwrap
from collections.abc import Iterator, Sequence
from decimal import Decimal, InvalidOperation
from typing import Any

from pydantic_ai import ModelRetry, RunContext

from inkling.models import Evidence, Finding
from inkling.tools import AnalystDeps, fetch_or_retry, format_rows

SHOWN_ROWS = 20
"""How much of a rerun's result goes back with a wrong number, so the model can see the right one."""


async def check_evidence(ctx: RunContext[AnalystDeps], finding: Finding) -> Finding:
    """Pydantic AI output validator: the finding as it is, or ModelRetry saying what didn't hold up."""
    problems = [
        problem
        for number, item in enumerate(finding.evidence, 1)
        if (problem := await _check(ctx.deps, number, item)) is not None
    ]
    if problems:
        raise ModelRetry(
            "The finding wasn't accepted: its queries were run again, and not everything held up.\n\n"
            + "\n\n".join(problems)
            + "\n\nFix the numbers or the queries, and submit the finding again."
        )
    return finding


async def _check(deps: AnalystDeps, number: int, item: Evidence) -> str | None:
    try:
        columns, rows = await fetch_or_retry(deps, item.sql)
    except ModelRetry as error:
        return f"Evidence {number}: its query fails when run again.\n{textwrap.indent(error.message, '  ')}"
    wrong = [n for n in item.numbers if not any(matches(n, value) for value in numbers_in(rows))]
    if not wrong:
        return None
    listed = ", ".join(_plain(n) for n in wrong)
    shown = format_rows(columns, rows, dataclasses.replace(deps.limits, rows=SHOWN_ROWS))
    return (
        f"Evidence {number} ({item.claim}): {listed} {'is' if len(wrong) == 1 else 'are'} not in its "
        f"query's result. The query returns:\n{textwrap.indent(shown, '  ')}"
    )


def numbers_in(rows: Sequence[Sequence[Any]]) -> Iterator[Decimal]:
    """Every number in the rows: numeric columns, and text that is a number, such as properties->>'x'."""
    for row in rows:
        for value in row:
            if isinstance(value, bool) or value is None:
                continue
            if isinstance(value, int | float | Decimal):
                yield Decimal(str(value))
            elif isinstance(value, str):
                try:
                    yield Decimal(value.strip().replace(",", ""))
                except InvalidOperation:
                    continue


def matches(quoted: float, value: Decimal) -> bool:
    """Whether a quoted number is `value` as it would be written: rounded to as many decimals as the
    quote has, and for a rate, also as a percentage. 0.6667 can be quoted as 0.67, 0.7 or 66.7."""
    if not value.is_finite():
        return False
    written = Decimal(repr(float(quoted))).normalize()
    places = max(0, -int(written.as_tuple().exponent))
    step = Decimal(1).scaleb(-places)
    candidates = [value, value * 100] if abs(value) <= 1 else [value]
    return any(
        abs(candidate.quantize(step, rounding="ROUND_HALF_UP") - written) == 0 for candidate in candidates
    )


def _plain(n: float) -> str:
    return f"{n:g}" if abs(n) < 1e15 else str(n)
