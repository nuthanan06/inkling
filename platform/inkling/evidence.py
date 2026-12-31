"""The evidence check: before a finding is accepted, every query it rests on is run again, and each
number it quotes must be in what comes back.

It catches a number the model misread, rounded too far or made up, and a query it changed after
running it. It can't catch a true number that doesn't mean what the claim says; that's for the evals.

A claim's numbers aren't all measurements. The day in "Dec 26" isn't checked, a version such as 2.4.0
only has to be in the result or the query, and "6 sends" holds up when the query returns 6 rows.
"""

from __future__ import annotations

import dataclasses
import json
import re
import textwrap
from collections.abc import Iterator, Sequence
from decimal import Decimal, InvalidOperation
from typing import Any

from pydantic_ai import ModelRetry, RunContext

from inkling.models import Evidence, Finding
from inkling.tools import AnalystDeps, fetch_or_retry, format_rows

SHOWN_ROWS = 20
"""How much of a rerun's result goes back with a wrong number, so the model can see the right one."""

_MONTH = (
    r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?|Sept?(?:ember)?"
    r"|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?"
)
# What may follow a number for it to end a date: "Dec 24 to 27." does, "Dec 24 to 27 sign-ins" doesn't.
_DATE_ENDS = (
    r"(?=\s*$|\s*[;:()]|[.,](?!\d)"
    r"|\s+(?:was|were|is|are|had|has|and|or|at|in|on|under|with|while|but|when)\b)"
)
_DATES = re.compile(
    r"\b\d{4}-\d\d-\d\d(?:[T ]\d\d:\d\d(?::\d\d(?:\.\d+)?)?)?"  # 2026-12-26 19:03
    # Dec 26, Dec 24 to 27, Dec 26, 2026. "In Dec 12 exports failed" is 12 exports, not a day.
    rf"|(?<![Ii]n )\b{_MONTH} (?P<first>3[01]|[12]\d|0?[1-9])(?:st|nd|rd|th)?(?![\w%]|[.,]\d)"
    rf"(?P<range>(?:\s*[-\u2013]\s*|\s+(?:to|and|through)\s+)(?P<last>3[01]|[12]\d|0?[1-9])(?:st|nd|rd|th)?{_DATE_ENDS})?"
    rf"(?:,? 20\d\d{_DATE_ENDS})?"
    rf"|\b(?:3[01]|[12]\d|0?[1-9])(?:st|nd|rd|th)? {_MONTH}{_DATE_ENDS}"  # 26 Dec
    r"|\b\d{1,2}:\d\d(?::\d\d)?(?: ?[ap]m\b)?|\b\d{1,2} ?[ap]m\b"  # 19:03, 2 pm
)
_VERSIONS = re.compile(
    r"(?<![\w.])(?:v|[Vv]ersion )?(\d+\.\d+\.\d+)(?![\d%])|\b(?:v|[Vv]ersion )(\d+\.\d+)\b(?!%)"
)
_NUMBERS = re.compile(r"(?<![\w.])\d[\d,]*(?:\.\d+)?")  # not the 02 in sec_02
_AGGREGATES = re.compile(
    r"\b(?:count|sum|avg|min|max|percentile_\w+|mode)\s*\(|\bgroup\s+by\b", re.IGNORECASE
)
_UNITS = re.compile(
    r"\s*(?:%|(?:percent|points?|ms|milliseconds?|s|secs?|seconds?|min|minutes?|h|hours?|x)\b"
    r"|times (?:as|more|less|slower|faster|longer|higher|lower)\b)",
    re.IGNORECASE,
)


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
    complete = len(rows) <= deps.limits.rows
    wrong = unsupported(item, columns, rows, complete=complete)
    if not wrong:
        return None
    listed = ", ".join(_plain(n) for n in wrong)
    shown = format_rows(columns, rows, dataclasses.replace(deps.limits, rows=SHOWN_ROWS))
    return (
        f"Evidence {number} ({item.claim}): {listed} {'is' if len(wrong) == 1 else 'are'} not in its "
        f"query's result. The query returns:\n{textwrap.indent(shown, '  ')}"
    )


def unsupported(
    item: Evidence, columns: Sequence[str], rows: Sequence[Sequence[Any]], *, complete: bool = True
) -> list[float]:
    """The numbers in a claim that its query's result doesn't back up. `complete` is whether these are
    all the rows: if not, how many there are says nothing."""
    values = list(numbers_in(rows))
    labels, measured = _labels(item, rows)
    count = len(rows) if complete else None
    return [
        n
        for n in item.numbers
        if not any(matches(n, value) for value in values)
        and not (_exact(n) in labels and not _mentions(measured, n))
        and not (n == count and _counts_rows(n, item.sql, measured, columns, rows))
    ]


def _labels(item: Evidence, rows: Sequence[Sequence[Any]]) -> tuple[set[Decimal], str]:
    """The numbers in the claim that are only part of a date, or of a version found in the result or the
    query; and the claim without them, which leaves its measurements."""
    labels: set[Decimal] = set()
    seen = f"{item.sql}\n{rows}"

    def version(match: re.Match[str]) -> str:
        found = match[1] or match[2]
        if not re.search(rf"(?<![\d.]){re.escape(found)}(?!\d)", seen):
            return match[0]
        parts = found.split(".")
        labels.update(Decimal(part) for part in (*parts, ".".join(parts[:2])))
        return " "

    def day(match: re.Match[str]) -> str:
        date, rest = match[0], " "
        if match["last"] and int(match["last"]) <= int(match["first"]):
            # "Fell on Dec 24 to 3." isn't a range, so its 3 is a measurement.
            date, rest = date.replace(match["range"], " ", 1), match["range"]
        labels.update(Decimal(part) for part in re.findall(r"\d+", date))
        return rest

    without_versions = _VERSIONS.sub(version, item.claim)
    return labels, _DATES.sub(day, without_versions)


def _mentions(text: str, n: float) -> list[re.Match[str]]:
    """Where a number is written in a text, whatever its sign."""
    return [m for m in _NUMBERS.finditer(text) if Decimal(m[0].replace(",", "")) == abs(_exact(n))]


def _counts_rows(
    n: float, sql: str, claim: str, columns: Sequence[str], rows: Sequence[Sequence[Any]]
) -> bool:
    """Whether a number equal to the number of rows can be how many there are, rather than a measurement
    that happens to be the same. It can't when a unit follows ("6 ms"), or the name of a numeric column
    ("6 failed"). When the query counts or groups, a row isn't an event, so the claim has to name what a
    row is: "3 versions", for a column app_version."""
    numeric, naming = set[str](), set[str]()
    for at, column in enumerate(columns):
        measures = any(isinstance(row[at], int | float | Decimal) for row in rows)
        (numeric if measures else naming).update(_stem(part) for part in column.lower().split("_"))
    grouped = _AGGREGATES.search(sql) is not None
    mentions = _mentions(claim, n)
    for match in mentions:
        after = claim[match.end() :]
        nouns = {_stem(word) for word in re.findall(r"[a-z]+", after.lower()[:60])[:2]}
        if _UNITS.match(after) or nouns & numeric or (grouped and not nouns & naming):
            return False
    return bool(mentions) or not grouped


def _stem(word: str) -> str:
    return word.removesuffix("s")


def _exact(n: float) -> Decimal:
    return Decimal(repr(float(n)))


def numbers_in(rows: Sequence[Sequence[Any]]) -> Iterator[Decimal]:
    """Every number in the rows: numeric columns, text that is a number, such as properties->>'x', and
    the values inside JSON, such as properties itself."""
    for row in rows:
        for value in row:
            yield from _numbers(value)


def _numbers(value: Any) -> Iterator[Decimal]:
    if isinstance(value, bool) or value is None:
        return
    if isinstance(value, int | float | Decimal):
        yield Decimal(str(value))
    elif isinstance(value, dict):
        for item in value.values():
            yield from _numbers(item)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from _numbers(item)
    elif isinstance(value, str) and value.lstrip().startswith(("{", "[")):  # asyncpg gives JSON as text
        try:
            yield from _numbers(json.loads(value))
        except ValueError:
            return
    elif isinstance(value, str):
        try:
            yield Decimal(value.strip().replace(",", ""))
        except InvalidOperation:
            return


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
