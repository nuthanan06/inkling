"""The evidence check: each evidence query is run again, and a finding whose numbers aren't in the
results goes back to the model. Uses conftest's `events`: 2 csv_exported and 1 login_succeeded."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import asyncpg
import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from inkling import harness
from inkling.analyst import build_investigator
from inkling.evidence import matches, numbers_in
from inkling.tools import AnalystDeps
from tests.conftest import Database
from tests.test_finding import APP, SIGNAL, finding, investigating

pytestmark = pytest.mark.anyio
EXPORTS = "SELECT count(*) AS exports FROM analyst_events WHERE name = 'csv_exported'"
SHARE = (
    "SELECT round(count(*) FILTER (WHERE name = 'csv_exported') / count(*)::numeric, 4) AS share "
    "FROM analyst_events"
)


def evidence(claim: str, sql: str, *numbers: float) -> dict[str, object]:
    return {"claim": claim, "sql": sql, "numbers": list(numbers)}


@pytest.mark.parametrize(
    ("quoted", "value", "same"),
    [
        (2, Decimal(2), True),
        (526, Decimal("525.7"), True),  # rounded to a whole number
        (0.67, Decimal("0.6667"), True),
        (0.7, Decimal("0.6667"), True),
        (66.7, Decimal("0.6667"), True),  # a rate, as a percentage
        (67, Decimal("0.6667"), True),
        (0.6, Decimal("0.6667"), False),
        (1100, Decimal(1113), False),  # rounded too far
        (3, Decimal(2), False),
        (200, Decimal(2), False),  # only a rate is also a percentage
    ],
)
def test_a_quoted_number_matches_the_value_as_it_would_be_written(
    quoted: float, value: Decimal, same: bool
) -> None:
    assert matches(quoted, value) is same


def test_numbers_are_found_in_numeric_columns_and_numeric_text() -> None:
    rows = [
        (
            3,
            Decimal("0.6667"),
            2.5,
            "241",
            "1,113",
            "delegates",
            True,
            None,
            datetime(2026, 12, 28, tzinfo=UTC),
        )
    ]

    assert list(numbers_in(rows)) == [
        Decimal(3),
        Decimal("0.6667"),
        Decimal("2.5"),
        Decimal(241),
        Decimal(1113),
    ]


async def test_numbers_that_hold_up_are_accepted(events: None, analyst_db: asyncpg.Pool) -> None:
    right = finding(
        evidence=[
            evidence("2 of the 3 events are exports.", EXPORTS, 2),
            evidence("Exports are 66.7% of events.", SHARE, 66.7),
        ]
    )

    result = await build_investigator(APP, investigating(right)).run(
        SIGNAL.prompt(), deps=AnalystDeps(db=analyst_db)
    )

    assert [item.numbers for item in result.output.evidence] == [[2], [66.7]]


async def test_a_wrong_number_goes_back_with_the_real_result(
    events: None, analyst_db: asyncpg.Pool, capsys: pytest.CaptureFixture[str]
) -> None:
    wrong = finding(evidence=[evidence("There were 5 exports.", EXPORTS, 5)])
    right = finding(evidence=[evidence("There were 2 exports.", EXPORTS, 2)])

    result = await harness.run(
        build_investigator(APP, investigating(wrong, right)), SIGNAL.prompt(), AnalystDeps(db=analyst_db)
    )

    assert result is not None
    assert result.output.evidence[0].claim == "There were 2 exports."
    assert (
        "  submit_finding needs another try:\n"
        "    The finding wasn't accepted: its queries were run again, and not everything held up.\n"
        "\n"
        "    Evidence 1 (There were 5 exports.): 5 is not in its query's result. The query returns:\n"
        "      1 row.\n"
        "      exports\n"
        "      2\n"
        "\n"
        "    Fix the numbers or the queries, and submit the finding again.\n"
    ) in capsys.readouterr().out


async def test_a_claim_that_lists_no_numbers_goes_back(events: None, analyst_db: asyncpg.Pool) -> None:
    unlisted = finding(evidence=[evidence("There were 500 exports.", EXPORTS)])
    agent = build_investigator(APP, investigating(unlisted, finding()))

    result = await agent.run(SIGNAL.prompt(), deps=AnalystDeps(db=analyst_db))

    assert result.output.evidence[0].claim == "There are 3 events."
    assert "at least 1 item" in str(result.all_messages())


async def test_a_query_that_fails_when_run_again_goes_back(events: None, analyst_db: asyncpg.Pool) -> None:
    unreadable = finding(evidence=[evidence("There were 4 events.", "SELECT count(*) FROM events", 4)])
    agent = build_investigator(APP, investigating(unreadable, finding()))

    result = await agent.run(SIGNAL.prompt(), deps=AnalystDeps(db=analyst_db))

    sent_back = str(result.all_messages())
    assert "Evidence 1: its query fails when run again." in sent_back
    assert "Only the view analyst_events can be read." in sent_back


async def test_a_model_that_keeps_quoting_wrong_numbers_is_stopped(
    events: None, analyst_db: asyncpg.Pool, capsys: pytest.CaptureFixture[str]
) -> None:
    wrong = finding(evidence=[evidence("There were 5 exports.", EXPORTS, 5)])
    agent = build_investigator(APP, investigating(*[wrong] * 5))

    assert await harness.run(agent, SIGNAL.prompt(), AnalystDeps(db=analyst_db)) is None

    printed = capsys.readouterr().out
    assert printed.count("submit_finding needs another try:") == 3
    assert "── Stopped after 5 steps, without an answer\n" in printed


async def test_a_database_that_fails_during_the_check_stops_the_run(
    events: None, database: Database, capsys: pytest.CaptureFixture[str]
) -> None:
    pool = await asyncpg.create_pool(database.analyst_url, min_size=1, max_size=1)

    async def turn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        if len(messages) == 1:
            return ModelResponse(parts=[ToolCallPart("query_events", {"sql": EXPORTS})])
        await pool.close()  # after the query, before the check runs it again
        return ModelResponse(parts=[ToolCallPart("submit_finding", finding())])

    agent = build_investigator(APP, FunctionModel(turn))

    assert await harness.run(agent, SIGNAL.prompt(), AnalystDeps(db=pool)) is None
    assert "The database failed, which no change to the query can fix" in capsys.readouterr().out
