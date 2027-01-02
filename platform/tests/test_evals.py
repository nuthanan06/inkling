"""The eval cases and their runner, without a real model: each problem must show up in its case's
events, and the runner must grade a scripted analyst the way the README says."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from statistics import median
from typing import Any

import asyncpg
import pytest
from jsonschema import Draft202012Validator
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, ToolCallPart, UserPromptPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import RequestUsage

from evals import run
from evals.cases import (
    APP_FILE,
    CASES,
    CODE,
    DEPLOY,
    HOLIDAYS,
    NOW,
    SCHOOLS,
    TORONTO,
    VERSION,
    Case,
    exported_rows,
    world,
)
from evals.database import case_database
from inkling.analyst import at_time, instructions_for, model_named
from inkling.models import Finding
from inkling.tools import QueryLimits, fetch_rows
from tests.coder import playing, right_steps, submit
from tests.conftest import Database
from tests.portal import copy_portal, run_tests
from tests.test_seed import SCHEMA

BY_NAME = {case.name: case for case in CASES}


def _iso(at: datetime) -> str:
    """As the events write it."""
    return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


DEPLOYED = _iso(DEPLOY)
EVENTS = {case.name: case.events() for case in CASES}


def test_there_is_a_case_for_every_verdict() -> None:
    assert sorted(case.expected for case in CASES) == ["missing_data", "not_real", *["real"] * 4]


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.name)
def test_every_events_is_valid_for_the_contract(case: Case) -> None:
    validator = Draft202012Validator(
        json.loads(SCHEMA.read_text()), format_checker=Draft202012Validator.FORMAT_CHECKER
    )

    assert [error.message for event in EVENTS[case.name] for error in validator.iter_errors(event)] == []


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.name)
def test_the_world_is_the_same_fortnight_with_the_deploy_stamped(case: Case) -> None:
    events = EVENTS[case.name]

    assert events == sorted(events, key=lambda event: event["timestamp"])
    assert events[-1]["timestamp"] <= _iso(NOW)
    after = {e["context"]["app_version"] for e in events if e["timestamp"] >= DEPLOYED}
    before = {e["context"]["app_version"] for e in events if e["timestamp"] < DEPLOYED}
    assert (before, after) == ({"2.3.0"}, {VERSION})


def test_the_same_case_gives_the_same_events_apart_from_ids() -> None:
    def without_ids(events: list[dict[str, Any]]) -> list[tuple[str, str]]:
        return [(event["name"], event["timestamp"]) for event in events]

    assert without_ids(world()) == without_ids(world())


@pytest.mark.parametrize("case", [c for c in CASES if c.code_path], ids=lambda case: case.name)
def test_each_bugs_file_is_in_the_stand_in_code(case: Case) -> None:
    assert case.code_path is not None
    assert all((CODE / path).is_file() for path in (case.code_path, *case.also))


async def _signal_rows(database: Database, case: Case) -> list[dict[str, Any]]:
    async with case_database(database.admin_url, EVENTS[case.name]) as analyst_url:
        pool = await asyncpg.create_pool(analyst_url, min_size=1, max_size=1)
        try:
            columns, rows = await fetch_rows(pool, case.signal.sql, QueryLimits())
        finally:
            await pool.close()
    return [dict(zip(columns, row, strict=True)) for row in rows]


@pytest.mark.anyio
async def test_the_export_signal_shows_clicks_without_exports_since_the_deploy(database: Database) -> None:
    rows = await _signal_rows(database, BY_NAME["export"])
    deployed = DEPLOY.date()

    after = [row for row in rows if row["day"] >= deployed]
    assert sum(row["clicked"] for row in after) >= 4
    assert sum(row["exported"] for row in after) == 0
    assert all(row["clicked"] == row["exported"] for row in rows if row["day"] < deployed)


@pytest.mark.anyio
async def test_the_slow_signal_shows_the_delegates_table_five_times_slower(database: Database) -> None:
    rows = await _signal_rows(database, BY_NAME["slow"])
    before = median(float(row["p50_ms"]) for row in rows if row["day"] < DEPLOY.date())
    after = median(float(row["p50_ms"]) for row in rows if row["day"] > DEPLOY.date())

    assert 300 <= before <= 900  # what apps/ssicsim.md calls normal
    assert after > 5 * before


@pytest.mark.anyio
async def test_the_email_signal_shows_failures_only_since_the_deploy(database: Database) -> None:
    rows = await _signal_rows(database, BY_NAME["email"])
    deployed = DEPLOY.astimezone(UTC)

    before = [row for row in rows if row["occurred_at"] < deployed]
    after = [row for row in rows if row["occurred_at"] >= deployed]
    assert all(row["failed"] <= 1 for row in before)
    assert [row["failed"] for row in after] == [
        row["recipients"] % 50 if row["recipients"] >= 50 else row["recipients"] for row in after
    ]
    assert sum(row["failed"] > 0 for row in after) >= 2


@pytest.mark.anyio
async def test_the_false_alarm_is_the_holidays_and_nothing_else(database: Database) -> None:
    case = BY_NAME["holiday"]
    rows = await _signal_rows(database, case)
    weekdays = [r["sign_ins"] for r in rows if r["day"] not in HOLIDAYS and r["day"].weekday() < 5]
    holidays = [r["sign_ins"] for r in rows if r["day"] in HOLIDAYS]

    assert len(holidays) == len(HOLIDAYS) and min(holidays) >= 1
    assert sum(holidays) / len(HOLIDAYS) < 0.5 * sum(weekdays) / len(weekdays)
    # The signal's own numbers.
    before = [r["sign_ins"] for r in rows if r["day"] < min(HOLIDAYS)]
    assert "about 2 a day" in case.signal.summary and round(sum(holidays) / len(holidays)) == 2
    assert "about 7 a day before" in case.signal.summary and round(sum(before) / len(before)) == 7
    # And against the same days a week before, which had a weekend in them too.
    week_before = [r["sign_ins"] for r in rows if r["day"] + timedelta(days=7) in HOLIDAYS]
    assert sum(holidays) < 0.5 * sum(week_before)
    # Nothing added: every export completes, and there are no 500s from the export endpoint.
    names = [(e["name"], e["properties"].get("endpoint")) for e in EVENTS[case.name]]
    assert ("api_request_failed", "/api/export/assignments") not in names


@pytest.mark.anyio
async def test_the_rows_signal_shows_an_export_shorter_than_its_table(database: Database) -> None:
    rows = [row for row in await _signal_rows(database, BY_NAME["rows"]) if row["in_export"] is not None]
    missing = {row["day"]: row["in_table"] - row["in_export"] for row in rows}

    assert all(gone == 0 for day, gone in missing.items() if day < DEPLOY.date())
    after = [gone for day, gone in missing.items() if day > DEPLOY.date()]
    assert len(after) >= 2 and all(40 <= gone <= 50 for gone in after)


def test_the_rows_symptom_is_what_the_code_does(tmp_path: Path) -> None:
    for name, bug in (("broken", ()), ("fixed", ("rows",))):
        portal = copy_portal(tmp_path / name, *bug)
        expected = 254 if bug else exported_rows(254)
        (portal / "tests/test_count.py").write_text(f"""
from server.db import db
from server.export import export
from tests.conftest import STAFF

def test_it(add_delegates, events):
    ids = add_delegates(254)
    sizes = {[*SCHOOLS, 254 - sum(SCHOOLS)]}
    schools = [f"School {{n}}" for n, size in enumerate(sizes) for _ in range(size)]
    for delegate, school in zip(ids, schools, strict=True):
        db.execute("UPDATE delegates SET school = ? WHERE id = ?", school, delegate)
    export(STAFF, "delegates")
    assert events[-1][1]["row_count"] == {expected}
""")
        ran = run_tests(portal, "tests/test_count.py")
        assert ran.returncode == 0, ran.stdout


@pytest.mark.anyio
async def test_the_gone_signal_shows_a_drop_and_no_event_says_why(database: Database) -> None:
    rows = await _signal_rows(database, BY_NAME["gone"])
    left = [row["most"] for row in rows if row["day"] >= date(2026, 12, 28)]
    before = [row["most"] for row in rows if row["day"] < date(2026, 12, 28)]

    assert before == sorted(before)
    assert "from 260 delegates on Dec 27 to 246 on Dec 28" in BY_NAME["gone"].signal.summary
    assert (before[-1], left[0]) == (260, 246)
    removed = [e for e in EVENTS["gone"] if "remove" in e["name"] or "delete" in e["name"]]
    assert removed == [] and "track" not in (CODE / "server/delegates.py").read_text()


@pytest.mark.parametrize("day", sorted(HOLIDAYS), ids=str)
@pytest.mark.parametrize("case", CASES, ids=lambda case: case.name)
def test_every_holiday_has_a_sign_in_and_normal_use(case: Case, day: date) -> None:
    that_day = [
        event
        for event in EVENTS[case.name]
        if datetime.fromisoformat(event["timestamp"]).astimezone(TORONTO).date() == day
    ]

    # Signed in, opened pages and loaded data. Others that day may have hit one of the seed's rare errors.
    normal = [
        user
        for user in {event["user_id"] for event in that_day}
        if {"login_succeeded", "page_viewed", "query_completed"}
        <= {event["name"] for event in that_day if event["user_id"] == user}
    ]
    assert normal


@pytest.mark.parametrize(
    ("case", "finding", "graded"),
    [
        ("export", {"verdict": "real", "code": ["server/export.py"]}, (True, "right")),
        ("export", {"verdict": "real", "code": ["web/src/api.ts", "server/export.py"]}, (True, "right")),
        (
            "export",
            {"verdict": "real", "code": ["web/src/api.ts"]},
            (False, "named web/src/api.ts, not server/export.py"),
        ),
        ("export", {"verdict": "missing_data", "code": []}, (False, "said missing_data, not real")),
        ("rows", {"verdict": "real", "code": ["server/export.py"]}, (True, "right")),
        ("gone", {"verdict": "missing_data", "code": []}, (True, "right")),
        ("holiday", {"verdict": "not_real", "code": []}, (True, "right")),
        ("holiday", {"verdict": "real", "code": ["server/auth.py"]}, (False, "said real, not not_real")),
        ("holiday", None, (False, "stopped without a finding")),
    ],
)
def test_grading(case: str, finding: dict[str, Any] | None, graded: tuple[bool, str]) -> None:
    submitted = None
    if finding is not None:
        submitted = Finding.model_validate(
            {
                "verdict": finding["verdict"],
                "summary": "s",
                "scope": "s",
                "explanation": "s",
                "evidence": [{"claim": "c", "sql": "SELECT 1", "numbers": [1]}],
                "evidence_against": "s",
                "code": [{"path": path, "line": 1, "why": "w"} for path in finding["code"]],
                "missing": "m" if finding["verdict"] == "missing_data" else None,
            }
        )

    assert run.grade(BY_NAME[case], submitted) == graded


def analyst(verdicts: Mapping[str, str]) -> FunctionModel:
    """A scripted analyst that reads which case it's on from the signal, and submits `verdicts[case]`,
    naming the case's file when it says real."""

    def turn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        first = messages[0]
        assert isinstance(first, ModelRequest)
        prompt = next(str(part.content) for part in first.parts if isinstance(part, UserPromptPart))
        case = next(case for case in CASES if case.signal.summary in prompt)
        verdict = verdicts[case.name]
        finding = {
            "verdict": verdict,
            "summary": "s",
            "scope": "s",
            "explanation": "s",
            "evidence": [{"claim": "c", "sql": "SELECT 1", "numbers": [1]}],
            "evidence_against": "s",
            "code": [{"path": case.code_path or "server/auth.py", "line": 1, "why": "w"}]
            if verdict == "real"
            else [],
            "missing": "m" if verdict == "missing_data" else None,
        }
        return ModelResponse(parts=[ToolCallPart("submit_finding", finding)])

    return FunctionModel(turn)


RIGHT = {case.name: case.expected for case in CASES}


def test_a_right_analyst_passes_every_case(
    database: Database, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.setenv("EVAL_DATABASE_URL", database.admin_url)

    code = run.main(["--runs", "2", "--results", str(tmp_path)], model=analyst(RIGHT))

    printed = capsys.readouterr().out
    assert code == 0
    assert "  export   run 1/2  right: right  (1 steps," in printed
    assert "holiday   not_real      2/2    passed        1.0    -        not_real 2" in printed
    assert "Every case passed: 2 of 2 runs right each." in printed
    [saved] = tmp_path.glob("*.json")
    results = json.loads(saved.read_text())["results"]
    assert len(results) == 12
    assert results[0]["finding"]["verdict"] == "real"
    # The fixed end of the cases' fortnight, not the real time.
    now = "<now>Tuesday, 2026-12-29 23:30 America/Toronto (UTC-05:00)</now>"
    assert all(result["transcript"].startswith(f"── Signal\n  {now}\n") for result in results)


@pytest.mark.usefixtures("without_docker")
def test_from_signal_to_fix(
    database: Database, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.setenv("EVAL_DATABASE_URL", database.admin_url)
    gives_up = submit(outcome="not_fixed", tests=[], explanation="No idea.")
    coder = playing(*right_steps("export"), [gives_up], *right_steps("email"), *right_steps("rows"))
    finds, fixes = analyst(RIGHT).function, coder.function
    assert finds is not None and fixes is not None

    def both(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        finding = info.output_tools[0].name == "submit_finding"
        reply = finds(messages, info) if finding else fixes(messages, info)
        assert isinstance(reply, ModelResponse)
        return reply

    code = run.main(["--runs", "1", "--fix", "--results", str(tmp_path)], model=FunctionModel(both))

    printed = capsys.readouterr().out
    assert code == 1
    assert "export   run 1/1  right: right, and fixed  (5 steps," in printed
    assert "rows     run 1/1  right: right, and fixed" in printed
    assert "holiday  run 1/1  right: right  (1 steps," in printed
    assert (
        "What went wrong:\n  slow run 1: no right fix: The coding agent couldn't fix it: No idea.\n"
        in printed
    )
    [saved] = tmp_path.glob("*.json")
    results = json.loads(saved.read_text())["results"]
    assert [r["right"] for r in results] == [True, False, True, True, True, True]
    assert results[0]["fix"]["diff"].startswith("diff --git") and results[3]["fix"] is None


def test_a_crash_keeps_the_runs_before_it(
    database: Database, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("EVAL_DATABASE_URL", database.admin_url)
    right = analyst(RIGHT).function
    assert right is not None
    calls = 0

    def crashes_on_the_third_run(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        nonlocal calls
        calls += 1
        if calls == 3:
            raise RuntimeError("the laptop slept")
        reply = right(messages, info)
        assert isinstance(reply, ModelResponse)
        return reply

    with pytest.raises(RuntimeError, match="the laptop slept"):
        run.main(
            ["--runs", "5", "--case", "holiday", "--results", str(tmp_path)],
            model=FunctionModel(crashes_on_the_third_run),
        )

    [saved] = tmp_path.iterdir()
    assert [r["run"] for r in json.loads(saved.read_text())["results"]] == [1, 2]


def test_max_cost_stops_before_the_next_run_and_counts_runs_without_a_finding(
    database: Database, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.setenv("EVAL_DATABASE_URL", database.admin_url)
    monkeypatch.setattr(run, "STEPS", 2)

    def never_submits(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        usage = RequestUsage(input_tokens=1000, cache_read_tokens=800, cost=Decimal("0.25"))
        return ModelResponse(parts=[ToolCallPart("query_events", {"sql": "SELECT 1"})], usage=usage)

    code = run.main(
        ["--runs", "5", "--max-cost", "0.9", "--results", str(tmp_path)], model=FunctionModel(never_submits)
    )

    printed = capsys.readouterr().out
    assert code == 1
    assert "run 1/5  WRONG: stopped without a finding  (2 steps, 2,000 tokens in, 1,600 of them" in printed
    assert "Stopped: $1.00 spent, and --max-cost is $0.9." in printed
    # 2 wrong of 5 already rules out 4 right; the other cases never ran, which isn't a failure.
    assert "export    real          0/2    failed        2.0    $0.500   stopped 2\n" in printed
    assert "What went wrong:\n  export run 1: stopped without a finding\n" in printed
    assert "slow      real          -      not run       -      -\n" in printed
    assert "No result for slow, email, holiday, rows, gone: the evals stopped first." in printed
    [saved] = tmp_path.iterdir()
    assert [r["cost"] for r in json.loads(saved.read_text())["results"]] == [0.5, 0.5]


def test_an_outage_isnt_scored_and_stops_the_evals(
    database: Database, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.setenv("EVAL_DATABASE_URL", database.admin_url)
    right = analyst(RIGHT).function
    assert right is not None
    calls = 0

    def goes_down(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        nonlocal calls
        calls += 1
        if calls > 1:
            raise ModelHTTPError(401, "claude", {"message": "invalid x-api-key"})
        reply = right(messages, info)
        assert isinstance(reply, ModelResponse)
        return reply

    code = run.main(["--runs", "5", "--results", str(tmp_path)], model=FunctionModel(goes_down))

    printed = capsys.readouterr().out
    assert calls == 2
    assert code == 3
    assert "run 2/5  ERROR: Couldn't get a reply from the model: status_code: 401" in printed
    assert "WRONG" not in printed and "Not every case passed" not in printed
    assert "export    real          1/1    not finished  1.0    -        real 1\n" in printed
    assert "holiday   not_real      -      not run       -      -\n" in printed
    [saved] = tmp_path.iterdir()
    assert [r["error"] is None for r in json.loads(saved.read_text())["results"]] == [True, False]


def test_postgres_going_down_between_cases_still_sums_up_what_ran(
    database: Database, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.setenv("EVAL_DATABASE_URL", database.admin_url)
    run_case, started = run.run_case, 0

    async def goes_down(case: Case, **options: Any) -> None:
        nonlocal started
        started += 1
        if started > 1:
            options["admin_url"] = "postgresql://postgres@localhost:1/postgres"
        await run_case(case, **options)

    monkeypatch.setattr(run, "run_case", goes_down)

    code = run.main(["--runs", "1", "--results", str(tmp_path)], model=analyst(RIGHT))

    printed = capsys.readouterr().out
    assert code == 3
    assert started == 2
    assert "Stopped: Can't connect to EVAL_DATABASE_URL: nothing is listening there." in printed
    assert "export    real          1/1" in printed
    assert "holiday   not_real      -      not run       -      -\n" in printed
    assert len(list(tmp_path.iterdir())) == 1


def test_max_cost_needs_a_known_price(
    database: Database, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.setenv("EVAL_DATABASE_URL", database.admin_url)
    limited = ["--runs", "5", "--max-cost", "2", "--results", str(tmp_path)]

    assert run.main([*limited, "--model", "anthropic:claude-unheard-of"]) == 2
    assert "--max-cost can't work with claude-unheard-of" in capsys.readouterr().err
    assert run.has_price(model_named(None)) and run.has_price(model_named("anthropic:claude-haiku-5-5"))

    # And if a price only turns out to be missing after a run, that run is the last.
    assert run.main(limited, model=analyst(RIGHT)) == 3
    printed = capsys.readouterr().out
    assert "Stopped: that run's cost is unknown, so --max-cost can't work." in printed
    assert "run 2/5" not in printed


@pytest.mark.anyio
async def test_nothing_the_analyst_sees_says_its_a_test(database: Database) -> None:
    seen = {str(path.relative_to(CODE)): path.read_text() for path in CODE.rglob("*") if path.is_file()}
    seen |= {str(path.relative_to(CODE)): path.name for path in CODE.rglob("*") if path.is_dir()}
    for case in CASES:
        seen[f"{case.name}'s signal"] = at_time(case.signal.prompt(), NOW, APP_FILE.read_text())
        seen[f"{case.name}'s events"] = json.dumps(case.events())
    async with case_database(database.admin_url, []) as url:
        conn = await asyncpg.connect(url)
        seen["the database"] = await conn.fetchval("SELECT current_user || ' ' || current_database()")
        await conn.close()
    seen["the prompt"] = instructions_for(APP_FILE.read_text())

    hint = re.compile(r"(?i)(?<![a-z])(plant(s|ed)?|evals?|seed(s|ed)?|fake|synthetic|stand-in)(?![a-z])")
    hints = {where: found.group() for where, text in seen.items() if (found := hint.search(text))}

    assert hints == {}


def test_an_analyst_that_cries_wolf_fails_the_false_alarm(
    database: Database, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.setenv("EVAL_DATABASE_URL", database.admin_url)

    code = run.main(
        ["--runs", "1", "--case", "holiday", "--case", "export", "--results", str(tmp_path)],
        model=analyst({**RIGHT, "holiday": "real"}),
    )

    printed = capsys.readouterr().out
    assert code == 1
    assert "WRONG: said real, not not_real" in printed
    assert "Not every case passed" in printed


def test_the_runner_needs_a_database(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("EVAL_DATABASE_URL", raising=False)

    assert run.main(["--runs", "1"], model=analyst(RIGHT)) == 2
    assert "EVAL_DATABASE_URL" in capsys.readouterr().err


def test_now_is_fixed_so_runs_compare() -> None:
    assert datetime(2026, 12, 29, 23, 30, tzinfo=NOW.tzinfo) == NOW
