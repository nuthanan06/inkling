from __future__ import annotations

import json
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

from inkling.__main__ import main
from inkling.analyst import INSTRUCTIONS, MODEL_NAME, build_analyst, claude
from inkling.tools import AnalystDeps
from tests.conftest import Database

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

    build_analyst(FunctionModel(answer)).run_sync("Anything broken?", deps=NO_DATABASE)

    [info] = seen
    assert info.instructions == INSTRUCTIONS
    [tool] = info.function_tools
    assert tool.name == "query_events"
    assert "analyst_events" in (tool.description or "")
    assert list(tool.parameters_json_schema["properties"]) == ["sql"]
    settings = dict(info.model_settings or {})
    assert settings["anthropic_effort"] == "high"
    assert settings["extra_body"] == {"fallbacks": "default"}
    assert settings["anthropic_betas"] == ["server-side-fallback-2026-07-01"]


@pytest.mark.anyio
async def test_the_analyst_queries_the_events_and_answers_from_them(
    database: Database, analyst_db: asyncpg.Pool
) -> None:
    agent = build_analyst(query_then_answer("SELECT count(*) AS events FROM analyst_events"))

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

    assert build_analyst(model).run_sync("hello", deps=NO_DATABASE).output == "hi"

    [request] = sent
    body = json.loads(request.content)
    assert body["model"] == MODEL_NAME
    assert body["output_config"] == {"effort": "high"}
    assert body["fallbacks"] == "default"
    assert request.headers["anthropic-beta"] == "server-side-fallback-2026-07-01"
    assert body["system"][0]["text"].startswith(INSTRUCTIONS)
    assert [tool["name"] for tool in body["tools"]] == ["query_events"]


def test_ask_answers_from_the_database(
    database: Database, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    questions: list[str] = []
    monkeypatch.setenv("ANALYST_DATABASE_URL", database.analyst_url)

    def noting_the_question(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        prompts = [part for part in _last_request(messages).parts if isinstance(part, UserPromptPart)]
        questions.extend(str(part.content) for part in prompts)
        return answer_from_query("SELECT 41 + 1 AS answer", messages)

    code = main(["ask", "What is it?"], model=FunctionModel(noting_the_question))

    assert code == 0
    assert questions == ["What is it?"]
    assert capsys.readouterr().out == "From the events:\n1 row.\nanswer\n42\n"


def test_ask_needs_the_analyst_database(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("ANALYST_DATABASE_URL", raising=False)

    assert main(["ask", "Anything?"]) == 2
    assert "ANALYST_DATABASE_URL" in capsys.readouterr().err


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
