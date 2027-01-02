from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

import asyncpg
import httpx2
import pytest
from anthropic import AsyncAnthropic
from pydantic_ai import Agent, models
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.providers.anthropic import AnthropicProvider

from inkling import analyst
from inkling.__main__ import main
from inkling.analyst import (
    INKLING_MD,
    INSTRUCTIONS,
    MODEL_NAME,
    SETTINGS,
    at_time,
    build_analyst,
    claude,
    model_named,
)
from inkling.tools import AnalystDeps
from tests.conftest import Database

CONTEXT = "# Test app\n\nPeople export delegates."
SSICSIM_MD = Path(__file__).resolve().parents[1] / "apps" / "ssicsim.md"
# For runs whose model never calls a tool, so nothing touches the database.
NO_DATABASE = AnalystDeps(db=cast(asyncpg.Pool, None))


def _last_request(messages: list[ModelMessage]) -> ModelRequest:
    last = messages[-1]
    assert isinstance(last, ModelRequest)
    return last


def answer_from_query(sql: str, messages: list[ModelMessage]) -> ModelResponse:
    """A scripted model's turn: query once, then answer with what came back."""
    returned = [part for part in _last_request(messages).parts if isinstance(part, ToolReturnPart)]
    if not returned:
        return ModelResponse(parts=[ToolCallPart("query_events", {"sql": sql})])
    return ModelResponse(parts=[TextPart(f"From the events:\n{returned[0].content}")])


def query_then_answer(sql: str) -> FunctionModel:
    return FunctionModel(lambda messages, info: answer_from_query(sql, messages))


def test_each_request_carries_the_instructions_the_app_and_the_tool() -> None:
    seen: list[AgentInfo] = []

    def answer(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        seen.append(info)
        return ModelResponse(parts=[TextPart("ok")])

    build_analyst(CONTEXT, FunctionModel(answer)).run_sync("Anything broken?", deps=NO_DATABASE)

    [info] = seen
    # The analyst's prompt, what inkling is, then the app, each in its own tags.
    inkling_md = INKLING_MD.read_text().strip()
    assert (
        info.instructions
        == f"{INSTRUCTIONS}\n\n<inkling>\n{inkling_md}\n</inkling>\n\n<app>\n{CONTEXT}\n</app>"
    )
    [tool] = info.function_tools
    assert tool.name == "query_events"
    assert "analyst_events" in (tool.description or "")
    assert list(tool.parameters_json_schema["properties"]) == ["sql"]
    # Not Claude, so none of Claude's own settings: another API would refuse them.
    assert dict(info.model_settings or {}) == {"max_tokens": 16_000}


def test_the_three_files_say_what_they_should() -> None:
    assert INSTRUCTIONS.startswith("You are inkling's analyst.")
    assert INKLING_MD.read_text().startswith("# inkling\n")
    assert "## The agents" in INKLING_MD.read_text()
    # What ask reads by default: the app's own file, not inkling's.
    assert SSICSIM_MD.read_text().startswith("# SSICSIM admin portal")
    assert "## What's normal" in SSICSIM_MD.read_text()


@pytest.mark.anyio
async def test_the_analyst_queries_the_events_and_answers_from_them(
    database: Database, analyst_db: asyncpg.Pool
) -> None:
    agent = build_analyst(CONTEXT, query_then_answer("SELECT count(*) AS events FROM analyst_events"))

    result = await agent.run("How many events are there?", deps=AnalystDeps(db=analyst_db))

    assert result.output.startswith("From the events:\n1 row.\nevents\n")


def test_claude_is_built_without_credentials_and_never_called_in_tests() -> None:
    model = claude()

    assert isinstance(model, AnthropicModel)
    assert model.model_name == MODEL_NAME
    with pytest.raises(RuntimeError, match="ALLOW_MODEL_REQUESTS"):
        Agent(model).run_sync("hello")


def test_the_request_to_claude_asks_for_high_effort_and_refusal_fallbacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[httpx2.Request] = []

    def reply(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        message = {
            "id": "msg_test",
            "type": "message",
            "role": "assistant",
            "model": MODEL_NAME,
            "content": [{"type": "text", "text": "hi"}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
        return httpx2.Response(200, json=message)

    # A fake transport: the request is built for real and goes nowhere.
    monkeypatch.setattr(models, "ALLOW_MODEL_REQUESTS", True)
    client = AsyncAnthropic(
        api_key="test", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(reply))
    )
    model = AnthropicModel(MODEL_NAME, provider=AnthropicProvider(anthropic_client=client))

    assert build_analyst(CONTEXT, model).run_sync("hello", deps=NO_DATABASE).output == "hi"

    [request] = sent
    body = json.loads(request.content)
    assert body["model"] == MODEL_NAME
    assert body["output_config"] == {"effort": "high"}
    assert body["fallbacks"] == "default"
    assert request.headers["anthropic-beta"] == "server-side-fallback-2026-07-01"
    assert body["cache_control"] == {"type": "ephemeral", "ttl": "5m"}
    assert body["system"][0]["cache_control"] == {"type": "ephemeral", "ttl": "5m"}
    assert body["system"][0]["text"].startswith(INSTRUCTIONS)
    assert [tool["name"] for tool in body["tools"]] == ["query_events"]


def test_ask_answers_from_the_database(
    database: Database, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    questions: list[str] = []
    context = tmp_path / "app.md"
    context.write_text(CONTEXT)
    monkeypatch.setenv("ANALYST_DATABASE_URL", database.analyst_url)

    def noting_the_question(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        prompts = [part for part in _last_request(messages).parts if isinstance(part, UserPromptPart)]
        questions.extend(str(part.content) for part in prompts)
        return answer_from_query("SELECT 41 + 1 AS answer", messages)

    code = main(["ask", "What is it?", "--context", str(context)], model=FunctionModel(noting_the_question))

    assert code == 0
    [asked] = questions
    given = re.fullmatch(r"<now>\w+, ([\d-]+ [\d:]+) UTC \(UTC\+00:00\)</now>\n\nWhat is it\?", asked)
    assert given is not None, asked
    assert abs(datetime.now(UTC) - datetime.fromisoformat(f"{given[1]}+00:00")) < timedelta(minutes=2)
    printed = capsys.readouterr().out
    assert printed.startswith("── Question\n  <now>")
    assert "</now>\n\n  What is it?\n── Step 1" in printed
    assert "  calls query_events:\n    SELECT 41 + 1 AS answer\n" in printed
    assert "── Answer, after 2 steps\n  From the events:\n  1 row.\n  answer\n  42\n" in printed


def test_the_time_is_given_in_the_apps_timezone() -> None:
    # Already the 30th in UTC, but still the 29th for the app's users.
    now = datetime(2026, 12, 30, 4, 30, tzinfo=UTC)

    assert at_time("Why?", now, "# App\n\nTimezone: America/Toronto.\n") == (
        "<now>Tuesday, 2026-12-29 23:30 America/Toronto (UTC-05:00)</now>\n\nWhy?"
    )
    assert at_time("Why?", now, "# App").startswith("<now>Wednesday, 2026-12-30 04:30 UTC (UTC+00:00)</now>")
    with pytest.raises(ValueError, match="needs a timezone"):
        at_time("Why?", datetime(2026, 12, 30), "# App")


def test_the_prompt_counts_dates_from_the_time_its_given() -> None:
    assert "count back from the time in `<now>`" in INSTRUCTIONS
    assert "use `now()` in SQL" not in INSTRUCTIONS


def test_ask_needs_the_analyst_database(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("ANALYST_DATABASE_URL", raising=False)

    assert main(["ask", "Anything?"]) == 2
    assert "ANALYST_DATABASE_URL" in capsys.readouterr().err


def test_ask_needs_the_context_file(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.setenv("ANALYST_DATABASE_URL", "postgresql://nobody@localhost/none")

    assert main(["ask", "Anything?", "--context", str(tmp_path / "missing.md")]) == 2
    assert "Can't read the app's file" in capsys.readouterr().err


def test_ask_says_when_the_apps_timezone_isnt_one(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.setenv("ANALYST_DATABASE_URL", "postgresql://nobody@localhost/none")
    context = tmp_path / "app.md"
    context.write_text("# App\n\nTimezone: America/Torronto.\n")

    assert main(["ask", "Anything?", "--context", str(context)]) == 2
    assert "America/Torronto" in capsys.readouterr().err


def test_setup_needs_an_admin_database(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)

    assert main(["setup-analyst", "--app", "ssicsim", "--role", "inkling_analyst"]) == 2
    assert "DATABASE_URL" in capsys.readouterr().err


def test_ask_needs_a_question(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_:
        main(["ask"])

    assert exit_.value.code == 2
    assert "question" in capsys.readouterr().err


def test_ask_exits_1_when_the_run_stops_without_an_answer(
    database: Database, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    context = tmp_path / "app.md"
    context.write_text(CONTEXT)
    monkeypatch.setenv("ANALYST_DATABASE_URL", database.analyst_url)
    never_answers = FunctionModel(
        lambda messages, info: ModelResponse(parts=[ToolCallPart("query_events", {"sql": "SELECT 1"})])
    )

    code = main(["ask", "?", "--context", str(context), "--max-steps", "2"], model=never_answers)

    assert code == 1
    assert "── Stopped after 2 steps, without an answer" in capsys.readouterr().out


def test_ask_says_when_the_database_cant_be_reached(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    context = tmp_path / "app.md"
    context.write_text(CONTEXT)
    monkeypatch.setenv("ANALYST_DATABASE_URL", "postgresql://nobody@127.0.0.1:1/none")

    assert main(["ask", "?", "--context", str(context)]) == 1
    assert "Can't connect to ANALYST_DATABASE_URL" in capsys.readouterr().err


def test_max_steps_must_be_at_least_1(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_:
        main(["ask", "?", "--max-steps", "0"])

    assert exit_.value.code == 2
    assert "--max-steps must be at least 1" in capsys.readouterr().err


def test_claude_gets_its_own_settings() -> None:
    agent = build_analyst(CONTEXT, claude())

    assert agent.model_settings == SETTINGS


def test_a_model_is_picked_by_its_pydantic_ai_name() -> None:
    default, sonnet = model_named(None), model_named("anthropic:claude-sonnet-5-5")

    assert isinstance(default, AnthropicModel) and default.model_name == MODEL_NAME
    assert isinstance(sonnet, AnthropicModel) and sonnet.model_name == "claude-sonnet-5-5"
    assert model_named("test").system == "test"


def test_another_providers_client_doesnt_retry_by_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    # OpenAI's package isn't installed for the tests. Its client has the same max_retries as Anthropic's.
    client = AsyncAnthropic(api_key="test")
    assert client.max_retries == 2
    other = AnthropicModel("other", provider=AnthropicProvider(anthropic_client=client))
    monkeypatch.setattr(analyst, "infer_model", lambda name: other)

    assert model_named("openai:gpt-6.3-astra") is other
    assert client.max_retries == 0


@pytest.mark.parametrize(
    ("name", "said"),
    [
        ("nonsense", "Can't use the model 'nonsense': Unknown model: nonsense"),
        ("openai:gpt-6.3-astra", "'openai:gpt-6.3-astra' needs its extra installed: uv sync --extra openai"),
    ],
)
def test_ask_says_when_a_model_cant_be_used(name: str, said: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["ask", "?", "--model", name]) == 2
    assert said in capsys.readouterr().err


def test_inkling_model_picks_the_default_model(
    database: Database, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    context = tmp_path / "app.md"
    context.write_text(CONTEXT)
    monkeypatch.setenv("ANALYST_DATABASE_URL", database.analyst_url)
    # Pydantic AI's TestModel: no network. It calls every tool with placeholder arguments, so its
    # SQL is "a", which fails until the retries run out. That it got that far shows it was picked.
    monkeypatch.setenv("INKLING_MODEL", "test")

    assert main(["ask", "?", "--context", str(context)]) == 1
    printed = capsys.readouterr().out
    assert (
        "  calls query_events:\n    a\n  query_events needs another try:\n"
        '    Postgres refused the query: syntax error at or near "a"' in printed
    )
