"""The evidence check: each evidence query is run again, and a finding whose numbers aren't in the
results goes back to the model. Uses conftest's `events`: 2 csv_exported and 1 login_succeeded."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import asyncpg
import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from inkling import harness
from inkling.analyst import build_investigator
from inkling.evidence import matches, numbers_in, unsupported
from inkling.models import Evidence
from inkling.tools import AnalystDeps
from tests.conftest import Database, insert_event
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


def test_numbers_inside_json_are_found() -> None:
    rows = [('{"status": 500, "ok": true, "tries": [1, "2"], "endpoint": "/api/v3"}', "{not json", [7, None])]

    assert list(numbers_in(rows)) == [Decimal(500), Decimal(1), Decimal(2), Decimal(7)]


AT = datetime(2026, 12, 26, 19, 3, tzinfo=UTC)
VERSIONS = (["app_version", "first_seen", "events"], [("2.3.0", AT, 1096), ("2.4.0", AT, 205)])
SENDS = (
    ["occurred_at", "template", "recipients", "failed"],
    [
        (AT, "logistics_update", recipients, failed)
        for recipients, failed in ((142, 0), (131, 0), (42, 0), (241, 41), (50, 0), (118, 18))
    ],
)
FAILURES = (
    ["name", "properties"],
    [("api_request_failed", '{"status": 500, "endpoint": "/api/export"}')] * 3,
)
DAILY = (["day", "failures"], [(AT.date(), n) for n in (9, 8, 11, 7, 10, 12)])
LISTING = "SELECT * FROM analyst_events"
GROUPED = "SELECT day, count(*) FROM analyst_events GROUP BY 1"


@pytest.mark.parametrize(
    ("claim", "numbers", "sql", "result", "wrong"),
    [
        # Versions: in the result or the query, but not one from nowhere, and not a measurement like it.
        ("The slowdown starts with 2.4.0.", [2.4], GROUPED, VERSIONS, []),
        ("Version 2.4 had 205 events.", [2.4, 205], GROUPED, VERSIONS, []),
        ("Every failure is on 2.5.0.", [2.5], LISTING + " WHERE v = '2.5.0'", FAILURES, []),
        ("The slowdown starts with 2.6.0.", [2.6], GROUPED, VERSIONS, [2.6]),
        ("On 2.4.0, loads took 2.4 s.", [2.4], GROUPED, VERSIONS, [2.4]),
        ("2.4.0 had 206 events.", [2.4, 206], GROUPED, VERSIONS, [206]),
        # Dates, but not a measurement that happens to share the day's number.
        ("2.4.0 first appeared on Dec 26 at 19:03.", [26, 19], GROUPED, VERSIONS, []),
        ("None fall between Dec 24 and 27.", [24, 27], LISTING, FAILURES, []),
        ("It began on 2026-12-26.", [2026, 12, 26], LISTING, FAILURES, []),
        ("26 exports failed on Dec 26.", [26], LISTING, FAILURES, [26]),
        ("Failures rose from Dec 24 to 27 exports.", [24, 27], LISTING, FAILURES, [27]),
        ("Exports fell on Dec 24 to 3.", [24, 3], GROUPED, DAILY, [3]),
        ("On Dec 26, 5 exports failed.", [26, 5], LISTING, FAILURES, [5]),
        ("In Dec 12 exports failed.", [12], LISTING, FAILURES, [12]),
        # The number of rows, when that's what is being counted.
        ("There are 6 sends in all.", [6], LISTING, SENDS, []),
        ("There were 7 sends.", [7], LISTING, SENDS, [7]),
        ("6 failed.", [6], LISTING, SENDS, [6]),
        ("6% of sends failed.", [6], LISTING, SENDS, [6]),
        ("The slowest took 6 ms.", [6], LISTING, SENDS, [6]),
        ("Failures came on 6 days.", [6], GROUPED, DAILY, []),
        ("There were 6 failures.", [6], GROUPED, DAILY, [6]),
        ("There was 1 export.", [1], "SELECT count(*) FROM analyst_events", (["count"], [(5,)]), [1]),
        ("There were 0 failures.", [0], LISTING, (["name"], []), []),
        # JSON.
        ("Each failure is a 500.", [500], LISTING, FAILURES, []),
        ("Each failure is a 502.", [502], LISTING, FAILURES, [502]),
    ],
)
def test_which_numbers_a_result_backs_up(
    claim: str, numbers: list[float], sql: str, result: tuple[list[str], list[Any]], wrong: list[float]
) -> None:
    item = Evidence(claim=claim, sql=sql, numbers=numbers)

    assert unsupported(item, *result) == wrong


def test_the_number_of_rows_says_nothing_when_there_were_more() -> None:
    item = Evidence(claim="There are 6 sends.", sql=LISTING, numbers=[6])

    assert unsupported(item, *SENDS, complete=False) == [6]


async def test_true_claims_about_versions_dates_rows_and_json_are_accepted(
    events: None, analyst_db: asyncpg.Pool, database: Database
) -> None:
    conn = await asyncpg.connect(database.admin_url)
    try:
        await conn.execute("TRUNCATE events")
        for _ in range(6):
            await insert_event(conn, "ssicsim", "api_request_failed", status=500, app_version="2.4.0")
    finally:
        await conn.close()
    sql = "SELECT occurred_at, properties FROM analyst_events"
    right = finding(
        evidence=[evidence("All 6 sends since Dec 26 failed on 2.4.0 with a 500.", sql, 6, 26, 2.4, 500)]
    )
    wrong = finding(
        evidence=[evidence("All 7 sends since Dec 26 failed on 2.4.0 with a 503.", sql, 7, 26, 2.4, 503)]
    )

    result = await build_investigator(APP, investigating(wrong, right)).run(
        SIGNAL.prompt(), deps=AnalystDeps(db=analyst_db)
    )

    assert result.output.evidence[0].numbers == [6, 26, 2.4, 500]
    assert "): 7, 503 are not in its query" in str(result.all_messages())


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
