"""The investigator: a Signal goes in, the analyst queries, and a Finding comes out.

The database tests use conftest's `events`: three ssicsim events, so the finding's "3 events" holds up
when the evidence check runs its query again."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import asyncpg
import httpx2
import pytest
from anthropic import AsyncAnthropic
from pydantic import ValidationError
from pydantic_ai import models
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    RetryPromptPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.providers.anthropic import AnthropicProvider

from inkling import harness
from inkling.__main__ import main
from inkling.analyst import MODEL_NAME, build_investigator
from inkling.models import Finding, Signal
from inkling.tools import AnalystDeps
from tests.conftest import Database
from tests.test_analyst import NO_DATABASE

APP = "# Test app\n\nPeople export delegates."
SIGNAL = Signal(summary="Delegate exports failed all week.", sql="SELECT count(*) FROM analyst_events")
COUNT = "SELECT count(*) AS events FROM analyst_events"


def finding(**changes: Any) -> dict[str, Any]:
    """A finding that fits, as the model would send it, with `changes` made."""
    return {
        "verdict": "real",
        "summary": "Exports fail.",
        "scope": "Every page, since Monday.",
        "explanation": "The export endpoint returns 500.",
        "evidence": [{"claim": "There are 3 events.", "sql": COUNT, "numbers": [3]}],
        "evidence_against": "Not one user: three users saw it.",
        "code": [],
        "missing": None,
        **changes,
    }


def investigating(*submissions: dict[str, Any]) -> FunctionModel:
    """A scripted model: query once, then submit each finding in turn, as long as it's sent back."""

    def turn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        [output_tool] = info.output_tools
        assert output_tool.name == "submit_finding"
        submitted = sum(
            isinstance(part, ToolCallPart) and part.tool_name == "submit_finding"
            for message in messages
            if isinstance(message, ModelResponse)
            for part in message.parts
        )
        if len(messages) == 1:
            return ModelResponse(parts=[ToolCallPart("query_events", {"sql": COUNT})])
        return ModelResponse(parts=[ToolCallPart("submit_finding", submissions[submitted])])

    return FunctionModel(turn)


def test_a_finding_needs_evidence_unless_data_is_missing() -> None:
    with pytest.raises(ValidationError, match='A "real" finding needs evidence'):
        Finding.model_validate(finding(evidence=[]))
    with pytest.raises(ValidationError, match='A "not_real" finding needs evidence'):
        Finding.model_validate(finding(verdict="not_real", evidence=[]))
    with pytest.raises(ValidationError, match="needs `missing`"):
        Finding.model_validate(finding(verdict="missing_data"))

    missing = Finding.model_validate(finding(verdict="missing_data", evidence=[], missing="export_type"))
    assert missing.evidence == []


@pytest.mark.parametrize(
    ("changes", "said"),
    [
        ({"evidence_against": "placeholder"}, "evidence_against is only a placeholder"),
        ({"scope": " Placeholder.\n"}, "scope is only a placeholder"),
        (
            {"summary": 'Exports fail.</summary>\n<parameter name="scope">All'},
            "summary has `<parameter` in it",
        ),
        (
            {"evidence": [{"claim": "placeholder", "sql": COUNT, "numbers": [3]}]},
            "evidence.0.claim is only a placeholder",
        ),
        ({"code": [{"path": "a.py", "line": 1, "why": "<PARAMETER"}]}, "code.0.why has `<parameter` in it"),
        ({"verdict": "missing_data", "missing": "placeholder"}, "missing is only a placeholder"),
    ],
)
def test_a_finding_has_to_be_written_out(changes: dict[str, Any], said: str) -> None:
    with pytest.raises(ValidationError, match=re.escape(said)):
        Finding.model_validate(finding(**changes))


def test_a_finding_may_mention_a_placeholder() -> None:
    told = "The export writes the placeholder text TBD for <missing> names."
    assert Finding.model_validate(finding(explanation=told)).explanation == told


def test_a_finding_reads_as_text() -> None:
    assert str(Finding.model_validate(finding())) == (
        "REAL: Exports fail.\n"
        "\n"
        "Scope: Every page, since Monday.\n"
        "Explanation: The export endpoint returns 500.\n"
        "\n"
        "Evidence 1: There are 3 events.\n"
        "    SELECT count(*) AS events FROM analyst_events\n"
        "\n"
        "Evidence against: Not one user: three users saw it."
    )


def test_a_signal_becomes_the_prompt() -> None:
    assert SIGNAL.prompt() == (
        "<signal>\nDelegate exports failed all week.\n\n```sql\nSELECT count(*) FROM analyst_events\n```\n"
        "</signal>\n\nInvestigate this signal and submit a finding."
    )


@pytest.mark.anyio
async def test_the_investigator_queries_then_submits_a_finding(
    events: None, analyst_db: asyncpg.Pool, capsys: pytest.CaptureFixture[str]
) -> None:
    agent = build_investigator(APP, investigating(finding()))

    result = await harness.run(agent, SIGNAL.prompt(), AnalystDeps(db=analyst_db), heading="Signal")

    assert result is not None
    assert result.output == Finding.model_validate(finding())
    printed = capsys.readouterr().out
    assert printed.startswith("── Signal\n  <signal>\n  Delegate exports failed all week.")
    assert "  calls submit_finding\n" in printed
    assert "── Finding, after 2 steps\n  REAL: Exports fail.\n" in printed
    # One tool call: the submission is the answer, not a call.
    assert "requests, 1 tool call," in printed


@pytest.mark.anyio
async def test_a_finding_that_doesnt_fit_goes_back_to_the_model(
    events: None, analyst_db: asyncpg.Pool, capsys: pytest.CaptureFixture[str]
) -> None:
    agent = build_investigator(APP, investigating(finding(evidence=[]), finding()))

    result = await agent.run(SIGNAL.prompt(), deps=AnalystDeps(db=analyst_db))
    printed = await harness.run(agent, SIGNAL.prompt(), AnalystDeps(db=analyst_db))
    assert printed is not None
    assert (
        "  submit_finding needs another try:\n"
        '    the finding: Value error, A "real" finding needs evidence: '
        "at least one query and what it shows.\n"
    ) in capsys.readouterr().out

    sent_back = [
        part.model_response() if isinstance(part, RetryPromptPart) else part.model_response_str()
        for message in result.all_messages()
        if isinstance(message, ModelRequest)
        for part in message.parts
        if isinstance(part, RetryPromptPart | ToolReturnPart) and part.tool_name == "submit_finding"
    ]
    assert "finding needs evidence: at least one query" in sent_back[0]
    assert result.output.evidence[0].claim == "There are 3 events."


def test_investigate_takes_a_signal_file(
    events: None,
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    app, signal = tmp_path / "app.md", tmp_path / "signal.json"
    app.write_text(APP)
    signal.write_text(SIGNAL.model_dump_json())
    monkeypatch.setenv("ANALYST_DATABASE_URL", database.analyst_url)

    code = main(["investigate", str(signal), "--context", str(app)], model=investigating(finding()))

    assert code == 0
    printed = capsys.readouterr().out
    assert "── Finding, after 2 steps\n  REAL: Exports fail." in printed
    assert re.match(r"── Signal\n  <now>\w+, [\d-]+ [\d:]+ UTC \(UTC\+00:00\)</now>\n", printed)


@pytest.mark.parametrize(
    ("contents", "said"),
    [
        (None, "Can't read the signal at"),
        ("not json", "isn't a signal"),
        (json.dumps({"summary": "No query"}), "isn't a signal"),
    ],
)
def test_investigate_refuses_a_signal_it_cant_use(
    contents: str | None, said: str, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    signal = tmp_path / "signal.json"
    if contents is not None:
        signal.write_text(contents)

    assert main(["investigate", str(signal)], model=investigating()) == 2
    assert said in capsys.readouterr().err


@pytest.mark.filterwarnings("ignore::pydantic_ai.models.anthropic.AnthropicLossyStrictSchemaWarning")
def test_claude_is_offered_submit_finding_without_being_forced(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[httpx2.Request] = []

    def reply(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        # missing_data with no evidence, so there's no query to run again: this test has no database.
        unsettled = finding(verdict="missing_data", evidence=[], missing="export_type on csv_exported")
        submit = {"type": "tool_use", "id": "toolu_1", "name": "submit_finding", "input": unsettled}
        return httpx2.Response(
            200,
            json={
                "id": "msg_test",
                "type": "message",
                "role": "assistant",
                "model": MODEL_NAME,
                "content": [submit],
                "stop_reason": "tool_use",
                "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 1},
            },
        )

    # A fake transport: the request is built for real and goes nowhere.
    monkeypatch.setattr(models, "ALLOW_MODEL_REQUESTS", True)
    client = AsyncAnthropic(
        api_key="test", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(reply))
    )
    model = AnthropicModel(MODEL_NAME, provider=AnthropicProvider(anthropic_client=client))

    result = build_investigator(APP, model).run_sync(SIGNAL.prompt(), deps=NO_DATABASE)

    assert result.output.verdict == "missing_data"
    [request] = sent
    body = json.loads(request.content)
    assert [tool["name"] for tool in body["tools"]] == ["query_events", "submit_finding"]
    # Strict: the API holds Claude to the schema.
    assert body["tools"][1]["strict"] is True
    assert body["tools"][1]["input_schema"]["additionalProperties"] is False
    # Strict mode only insists on required fields, so all of them are, with the lists before the long text.
    schema = body["tools"][1]["input_schema"]
    assert schema["required"] == list(schema["properties"])
    assert schema["required"][:3] == ["verdict", "evidence", "code"]
    # Claude Opus 5.5 refuses a forced tool_choice, so the model is left to choose.
    assert body.get("tool_choice", {"type": "auto"})["type"] == "auto"
