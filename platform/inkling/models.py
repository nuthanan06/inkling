"""What the analyst is handed and what it hands on: a Signal in, a Finding out.

The field descriptions are what the model reads: Pydantic AI turns Finding into the schema of the
submit_finding tool, and a finding that doesn't fit goes back to the model with the reason.
"""

from __future__ import annotations

import textwrap
from collections.abc import Iterator
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

Verdict = Literal["real", "not_real", "missing_data"]


class Signal(BaseModel):
    """Something that looks wrong, and the query that shows it. The scout will write these; for now
    a person or an eval case does."""

    model_config = ConfigDict(extra="forbid")

    summary: str = Field(min_length=1, description="What looks wrong, in a sentence.")
    sql: str = Field(min_length=1, description="The query that shows it, against analyst_events.")

    def prompt(self) -> str:
        return (
            f"<signal>\n{self.summary.strip()}\n\n```sql\n{self.sql.strip()}\n```\n</signal>\n\n"
            "Investigate this signal and submit a finding."
        )


class Evidence(BaseModel):
    """One query and what it shows."""

    model_config = ConfigDict(extra="forbid")

    claim: str = Field(min_length=1, description="What the query shows, in a sentence, with its numbers.")
    sql: str = Field(min_length=1, description="The query, exactly as you ran it with query_events.")
    numbers: list[float] = Field(
        min_length=1,
        description=(
            "Every number in the claim that comes from this query's result, as the result shows it. "
            "Work out rates and differences in the SQL, so the result has them. "
            "To show there are none of something, count it, so the result is 0."
        ),
    )


class CodeRef(BaseModel):
    """A place in the app's code that the explanation rests on."""

    model_config = ConfigDict(extra="forbid")

    path: str = Field(
        min_length=1, description="The file, relative to the root of the code, as search_code shows it."
    )
    line: int = Field(ge=1, description="The line the cause is on, or starts on.")
    why: str = Field(min_length=1, description="What this line has to do with the finding.")


def _texts(value: Any, where: str = "") -> Iterator[tuple[str, str]]:
    """Every string in a dumped model, with where it is, such as `evidence.0.claim`."""
    if isinstance(value, str):
        yield where, value
    elif isinstance(value, dict | list):
        for key, item in value.items() if isinstance(value, dict) else enumerate(value):
            yield from _texts(item, f"{where}.{key}" if where else str(key))


def _check_written_out(submitted: BaseModel) -> None:
    problems = []
    for where, text in _texts(submitted.model_dump()):
        if "<parameter" in text.lower():
            problems.append(f"{where} has `<parameter` in it, so the call was malformed")
        elif text.strip().strip("\"'`.<>[]()").lower() == "placeholder":
            problems.append(f"{where} is only a placeholder")
    if problems:
        raise ValueError(f"{'; '.join(problems)}. Submit it again with every field written out in full.")


class Finding(BaseModel):
    """The analyst's answer to a signal: whether it's real, why, and what shows it."""

    # Every field is required, those that can be empty too: strict mode only makes a model send required
    # fields, and small ones forgot the evidence. The lists come before the long text for the same reason.
    model_config = ConfigDict(extra="forbid")

    verdict: Verdict = Field(
        description=(
            '"real": something in the app is broken and the events show it. "not_real": the signal has a '
            'boring cause, such as one user, a test account or a quiet week. "missing_data": the events '
            "can't settle it either way."
        )
    )
    evidence: list[Evidence] = Field(
        description="The queries the finding rests on, the signal's own included."
    )
    code: list[CodeRef] = Field(
        description=(
            'Where in the code the cause is. A "real" finding needs at least one, when the run has code.'
        ),
    )
    summary: str = Field(min_length=1, description="The finding, in a sentence.")
    scope: str = Field(
        min_length=1, description="Where it happens and where it doesn't: pages, versions, users and time."
    )
    explanation: str = Field(
        min_length=1,
        description="The cause if it's real, the boring cause if it isn't, or why the events can't tell.",
    )
    evidence_against: str = Field(
        min_length=1,
        description="What you checked that could have shown your explanation wrong, and what it showed.",
    )
    missing: str | None = Field(
        description='For "missing_data": the event or property that would settle it. Otherwise null.',
    )

    @model_validator(mode="after")
    def _is_written_out(self) -> Self:
        """No field was filled in just to get past the schema, or cut short by a malformed tool call, which
        leaves the call's own markup, such as `<parameter name="scope">`, in the text."""
        _check_written_out(self)
        return self

    @model_validator(mode="after")
    def _fits_the_verdict(self) -> Self:
        if self.verdict != "missing_data" and not self.evidence:
            raise ValueError(
                f'A "{self.verdict}" finding needs evidence: at least one query and what it shows.'
            )
        if self.verdict == "missing_data" and not (self.missing and self.missing.strip()):
            raise ValueError(
                'A "missing_data" finding needs `missing`: the event or property that would settle it.'
            )
        return self

    def __str__(self) -> str:
        lines = [
            f"{self.verdict.replace('_', ' ').upper()}: {self.summary}",
            "",
            f"Scope: {self.scope}",
            f"Explanation: {self.explanation}",
        ]
        if self.missing:
            lines.append(f"Missing: {self.missing}")
        for number, item in enumerate(self.evidence, 1):
            lines += ["", f"Evidence {number}: {item.claim}", textwrap.indent(item.sql.strip(), "    ")]
        lines += ["", f"Evidence against: {self.evidence_against}"]
        if self.code:
            lines += ["", "Code:", *(f"  {ref.path}:{ref.line}: {ref.why}" for ref in self.code)]
        return "\n".join(lines)


class Fix(BaseModel):
    """The coding agent's answer to an approved finding: what it changed and how that's tested."""

    model_config = ConfigDict(extra="forbid")  # every field required, as in Finding

    outcome: Literal["fixed", "not_fixed"] = Field(
        description='"fixed": the bug is fixed and the tests pass. "not_fixed": you couldn\'t, or shouldn\'t.'
    )
    tests: list[str] = Field(
        description="The test files you added, relative to the root of the code. Empty if you added none."
    )
    title: str = Field(
        min_length=1,
        max_length=100,
        description="What the change does, as a commit's first line: `Send the last batch of emails`.",
    )
    cause: str = Field(min_length=1, description="What was wrong in the code, in a sentence or two.")
    explanation: str = Field(
        min_length=1,
        description='What you changed and why that fixes it. For "not_fixed", why it isn\'t fixed.',
    )
    no_test: str | None = Field(
        description="If you fixed it without adding a test, why a test couldn't show the bug. Otherwise null."
    )
    risks: str = Field(
        min_length=1,
        description="What a reviewer should look at: what else this touches, and what you noticed but left.",
    )

    @model_validator(mode="after")
    def _is_written_out(self) -> Self:
        _check_written_out(self)
        return self

    @model_validator(mode="after")
    def _says_how_its_tested(self) -> Self:
        if self.outcome == "fixed" and not self.tests and not (self.no_test and self.no_test.strip()):
            raise ValueError(
                "A fix needs a test that fails without it, or `no_test` saying why it can't have one."
            )
        return self

    def __str__(self) -> str:
        lines = [
            f"{self.outcome.replace('_', ' ').upper()}: {self.title}",
            "",
            f"Cause: {self.cause}",
            f"Change: {self.explanation}",
            f"Tests: {', '.join(self.tests) or self.no_test or 'none'}",
            f"To review: {self.risks}",
        ]
        return "\n".join(lines)
