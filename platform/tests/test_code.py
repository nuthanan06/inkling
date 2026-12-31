"""list_files, search_code and read_file over a small code tree, and the check on the places a finding
names."""

from __future__ import annotations

import asyncio
import dataclasses
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import asyncpg
import pytest
from pydantic_ai import ModelRetry, RunContext
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from inkling import code as code_tools
from inkling import harness
from inkling.__main__ import main
from inkling.analyst import build_analyst, build_investigator
from inkling.code import list_files, read_file, search_code
from inkling.tools import AnalystDeps
from tests.test_finding import APP, SIGNAL, finding

pytestmark = pytest.mark.anyio
EXPORT_TS = """\
import { track } from "inkling";

export async function exportDelegates(rows) {
  const csv = toCsv(rows);
  track("csv_exported", { export_type: "delegates", row_count: rows.length });
  return csv;
}
"""


@pytest.fixture
def code(tmp_path: Path) -> Path:
    """An app's code, with the things the tools must skip: vendored and built folders, git's own
    files, secrets, a binary file, and a symlink out of the tree."""
    root = tmp_path / "app"
    files = {
        "src/export.ts": EXPORT_TS,
        "src/secretariat.ts": 'track("csv_exported", { export_type: "financial" });\n',
        "node_modules/lib/index.js": 'track("csv_exported")\n',
        ".git/config": "csv_exported\n",
        ".env": "API_KEY=csv_exported\n",
        "keys/server.pem": "csv_exported\n",
        ".npmrc": "//registry.npmjs.org/:_authToken=csv_exported\n",
        ".netrc": "password csv_exported\n",
        "server/service-account.json": '{"private_key": "csv_exported"}\n',
        "server/service_account_prod.json": '{"private_key": "csv_exported"}\n',
    }
    for path, text in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
    (root / "logo.png").write_bytes(b"\x89PNG\0csv_exported")
    (tmp_path / "outside.txt").write_text("csv_exported, outside the app\n")
    (root / "src" / "outside.txt").symlink_to(tmp_path / "outside.txt")
    return root


def context(code: Path | None) -> RunContext[AnalystDeps]:
    return cast(
        RunContext[AnalystDeps], SimpleNamespace(deps=AnalystDeps(db=cast(asyncpg.Pool, None), code=code))
    )


async def test_list_shows_the_files_and_skips_what_it_should(code: Path) -> None:
    assert await list_files(context(code)) == (
        "3 files in the app's code.\nlogo.png\nsrc/export.ts\nsrc/secretariat.ts"
    )
    assert await list_files(context(code), "src/") == "2 files in src.\nsrc/export.ts\nsrc/secretariat.ts"


async def test_a_big_folder_is_listed_one_level_deep(code: Path) -> None:
    (code / "src" / "pages").mkdir()
    for number in range(200):
        (code / "src" / "pages" / f"{number}.ts").write_text("")

    assert await list_files(context(code)) == (
        "203 files in the app's code, shown one level deep.\nlogo.png\nsrc/ (202 files)"
    )
    assert await list_files(context(code), "src") == (
        "202 files in src, shown one level deep.\nsrc/export.ts\nsrc/pages/ (200 files)\nsrc/secretariat.ts"
    )


@pytest.mark.parametrize(
    ("folder", "said"),
    [
        ("..", "is outside the app's code"),
        ("/etc", "is outside the app's code"),
        ("node_modules", "a folder that's skipped"),
        (".git", "a folder that's skipped"),
        ("lib", "There's no folder lib"),
        ("src/export.ts", "There's no folder src/export.ts"),
    ],
)
async def test_list_refuses_what_it_shouldnt_show(code: Path, folder: str, said: str) -> None:
    with pytest.raises(ModelRetry, match=said):
        await list_files(context(code), folder)


async def test_search_finds_the_code_and_skips_what_it_should(code: Path) -> None:
    found = await search_code(context(code), "csv_exported")

    assert found == (
        "2 matches.\n"
        'src/export.ts:5: track("csv_exported", { export_type: "delegates", row_count: rows.length });\n'
        'src/secretariat.ts:1: track("csv_exported", { export_type: "financial" });'
    )


async def test_search_takes_a_glob_and_says_when_nothing_matches(code: Path) -> None:
    assert (await search_code(context(code), "csv_exported", glob="*secretariat*")).startswith("1 match.")
    assert await search_code(context(code), "csv_exported", glob="*.py") == (
        "No matches for csv_exported in files matching *.py."
    )


async def test_search_says_when_there_are_more_matches_than_it_shows(code: Path) -> None:
    (code / "src" / "many.ts").write_text("hit\n" * 60)

    found = (await search_code(context(code), "hit")).splitlines()

    assert found[0] == "The first 50 matches; there are more. Narrow the pattern or add a glob."
    assert len(found) == 51


async def test_a_bad_pattern_goes_back_to_the_model(code: Path) -> None:
    with pytest.raises(ModelRetry, match="isn't a valid regular expression"):
        await search_code(context(code), "track(")


async def test_a_slow_pattern_is_stopped_without_freezing_the_program(
    code: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Each line alone takes far longer than the limit, and there are many: the limit is for them all.
    (code / "src" / "slow.ts").write_text(("a" * 60 + "!\n") * 20)
    monkeypatch.setattr(code_tools, "LIMITS", dataclasses.replace(code_tools.LIMITS, search_seconds=0.5))
    ticks = 0

    async def tick() -> None:
        nonlocal ticks
        while True:
            await asyncio.sleep(0.02)
            ticks += 1

    ticking = asyncio.create_task(tick())
    started = time.monotonic()
    with pytest.raises(ModelRetry, match=r"ran for more than 0\.5 seconds"):
        await search_code(context(code), "(a|aa)+$")
    took = time.monotonic() - started
    ticking.cancel()

    assert took < 3
    assert ticks >= 5  # the rest of the program kept running


async def test_read_file_shows_numbered_lines(code: Path) -> None:
    assert await read_file(context(code), "src/export.ts", start=4, lines=2) == (
        "src/export.ts: Lines 4 to 5 of 7.\n"
        "4 |   const csv = toCsv(rows);\n"
        '5 |   track("csv_exported", { export_type: "delegates", row_count: rows.length });'
    )
    assert (await read_file(context(code), "src/export.ts")).startswith(
        "src/export.ts: All 7 lines.\n1 | import"
    )


@pytest.mark.parametrize(
    ("path", "said"),
    [
        ("../outside.txt", "is outside the app's code"),
        ("src/outside.txt", "is outside the app's code"),  # a symlink out of the tree
        (str(Path("/etc/hosts")), "is outside the app's code"),
        (".env", "may hold secrets"),
        ("keys/server.pem", "may hold secrets"),
        (".npmrc", "may hold secrets"),
        (".netrc", "may hold secrets"),
        ("server/service-account.json", "may hold secrets"),
        ("server/service_account_prod.json", "may hold secrets"),
        ("node_modules/lib/index.js", "a folder that's skipped"),
        ("src/missing.ts", "There's no file src/missing.ts"),
        ("src", "There's no file src"),
        ("logo.png", "isn't text"),
    ],
)
async def test_read_file_refuses_what_it_shouldnt_read(code: Path, path: str, said: str) -> None:
    with pytest.raises(ModelRetry, match=said):
        await read_file(context(code), path)


async def test_read_file_says_when_the_start_is_past_the_end(code: Path) -> None:
    with pytest.raises(ModelRetry, match="has 7 lines, so there's nothing from line 9"):
        await read_file(context(code), "src/export.ts", start=9)


def test_the_code_tools_are_offered_only_with_code(code: Path) -> None:
    offered: list[list[str]] = []

    def answer(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        offered.append([tool.name for tool in info.function_tools])
        return ModelResponse(parts=[TextPart("ok")])

    agent = build_analyst(APP, FunctionModel(answer))
    agent.run_sync("?", deps=AnalystDeps(db=cast(asyncpg.Pool, None)))
    agent.run_sync("?", deps=AnalystDeps(db=cast(asyncpg.Pool, None), code=code))

    assert offered == [
        ["query_events"],
        ["query_events", "list_files", "search_code", "read_file", "recent_changes"],
    ]


def looking_at_code(*submissions: dict[str, Any]) -> FunctionModel:
    """Query, search, read, then submit each finding in turn."""
    steps = [
        ToolCallPart("query_events", {"sql": "SELECT count(*) AS events FROM analyst_events"}),
        ToolCallPart("search_code", {"pattern": "csv_exported", "glob": "*.ts"}),
        ToolCallPart("read_file", {"path": "src/export.ts"}),
    ]

    def turn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        replies = sum(isinstance(message, ModelResponse) for message in messages)
        if replies < len(steps):
            return ModelResponse(parts=[steps[replies]])
        return ModelResponse(parts=[ToolCallPart("submit_finding", submissions[replies - len(steps)])])

    return FunctionModel(turn)


WHERE = {"path": "src/export.ts", "line": 5, "why": "The only place csv_exported is sent for delegates."}


async def test_a_finding_that_names_the_code_is_accepted(
    events: None, analyst_db: asyncpg.Pool, code: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    agent = build_investigator(APP, looking_at_code(finding(code=[WHERE])))

    result = await harness.run(agent, SIGNAL.prompt(), AnalystDeps(db=analyst_db, code=code))

    assert result is not None
    printed = capsys.readouterr().out
    assert '  calls search_code:\n    {"pattern":"csv_exported","glob":"*.ts"}\n' in printed
    # The finding is printed indented by 2, so its own indent becomes 4.
    assert "  Code:\n    src/export.ts:5: The only place csv_exported is sent for delegates." in printed


@pytest.mark.parametrize(
    ("submitted", "said"),
    [
        ([], "A real finding says where in the code the cause is"),
        ([{**WHERE, "line": 40}], "Code 1 (src/export.ts:40): the file has only 7 lines."),
        ([{**WHERE, "path": "src/exports.ts"}], "Code 1 (src/exports.ts): There's no file src/exports.ts"),
        ([{**WHERE, "path": "../outside.txt"}], "is outside the app's code"),
    ],
)
async def test_a_finding_whose_code_doesnt_hold_up_goes_back(
    events: None, analyst_db: asyncpg.Pool, code: Path, submitted: list[dict[str, Any]], said: str
) -> None:
    agent = build_investigator(APP, looking_at_code(finding(code=submitted), finding(code=[WHERE])))

    result = await agent.run(SIGNAL.prompt(), deps=AnalystDeps(db=analyst_db, code=code))

    assert said in str(result.all_messages())
    assert result.output.code[0].line == 5


async def test_without_code_a_finding_names_none(events: None, analyst_db: asyncpg.Pool) -> None:
    from tests.test_finding import investigating

    agent = build_investigator(APP, investigating(finding(code=[WHERE]), finding()))

    result = await agent.run(SIGNAL.prompt(), deps=AnalystDeps(db=analyst_db))

    assert "This run has no code" in str(result.all_messages())
    assert result.output.code == []


def test_code_must_be_a_folder(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert (
        main(
            ["ask", "?", "--code", str(tmp_path / "nothing")],
            model=FunctionModel(lambda m, i: ModelResponse([])),
        )
        == 2
    )
    assert "isn't a folder" in capsys.readouterr().err
